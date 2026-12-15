"""Opt-in, digest-bound listener claim records.

A record states the TCP listener port that could be established statically for each built
image. It is a caller-supplied advisory claim: its digests bind it to exact image bytes, but
they do not authenticate it, prove the source is reachable, or prove that a process binds the
port. Unknown or ambiguous resolution produces no claim.
"""

import ast
import errno
import hashlib
import io
import json
import os
import posixpath
import re
import stat
import tarfile
import zlib
from pathlib import Path, PurePosixPath

from .builder import _atomic_write_bytes, _generated_exposed_ports
from .cache import app_layer_arcname
from .framework import GRADIO_PORT, MAX_FRAMEWORK_SOURCE_BYTES, _gradio_app, _import_aliases
from .image_validation import (
    _UNKNOWN,
    PYTHON_EXECUTABLE,
    ImageValidationError,
    _compression,
    _exposed_port,
    _listeners,
    _option_values,
    _port_number,
    _reject_json_constant,
    _server,
    _unique_json_object,
    _VerifiedLayout,
)


SCHEMA = "pycontainer-build/listener-record"
VERSION = 1
MAX_RECORD_BYTES = 256 * 1024
MAX_RECORD_DEPTH = 8
MAX_RECORD_IMAGES = 64
MAX_RECORD_LISTENERS = 16
MAX_LAYER_MEMBERS = 1_000_000
SCAN_CHUNK_BYTES = 64 * 1024

INTENTS = ("unset", "default", "empty", "configured")
COMMAND = "command"
FRAMEWORK_DEFAULT = "framework-default"
SOURCE_LITERAL = "source-literal"
ENVIRONMENT = "environment"
ORIGINS = (COMMAND, FRAMEWORK_DEFAULT, SOURCE_LITERAL, ENVIRONMENT)

GRADIO_ENVIRONMENT = "GRADIO_SERVER_PORT"
SERVER_ENVIRONMENT = {
    "uvicorn": "UVICORN_PORT",
    "flask": "FLASK_RUN_PORT",
    "streamlit": "STREAMLIT_SERVER_PORT",
}
ENVIRONMENT_NAMES = frozenset({*SERVER_ENVIRONMENT.values(), GRADIO_ENVIRONMENT})
# Options that set the port, or that make the environment variable not decide the TCP listener.
SERVER_PORT_OPTIONS = {
    "uvicorn": ("--port", "--uds", "--fd", "--env-file"),
    "flask": ("--port", "-p"),
    "streamlit": ("--server.port",),
}
FLASK_ENV_FILE_OPTIONS = ("-e", "--env-file")
INFORMATIONAL_OPTIONS = frozenset({"--help", "-h", "--version"})
# Lowercased markers that mean application files may change the Gradio port environment.
SOURCE_MARKERS = (b"gradio_server_port", b"dotenv", b"putenv")
ENVIRONMENT_FUNCTIONS = frozenset({"putenv", "unsetenv"})
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PLATFORM_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TRUST_NOTE = (
    "A caller-supplied claim bound to image digests. It is not authenticated and is not "
    "proof that any process binds the port."
)


class ListenerRecordError(ValueError):
    """A listener record is malformed, oversized or unsupported, so it supplies no claim."""


def read_listener_record(path):
    """Read an explicitly requested record; a missing or unreadable file raises OSError."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise OSError(errno.EINVAL, "Listener record is not a regular file", str(path))
        return source.read(MAX_RECORD_BYTES + 1)


def _exceeds_depth(data):
    depth = 0
    in_string = escaped = False
    for byte in data:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in (0x5B, 0x7B):
            depth += 1
            if depth > MAX_RECORD_DEPTH:
                return True
        elif byte in (0x5D, 0x7D):
            depth -= 1
    return False


def _fields(value, subject, required, optional=()):
    if not isinstance(value, dict):
        raise ListenerRecordError(f"The record {subject} is not an object.")
    if not set(required) <= value.keys():
        raise ListenerRecordError(f"The record {subject} is missing a required field.")
    if value.keys() - set(required) - set(optional):
        raise ListenerRecordError(f"The record {subject} has an unknown field.")
    return value


def _digest(value, subject):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ListenerRecordError(f"The record has an invalid {subject}.")


def _record_port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ListenerRecordError("The record has a port that is not an integer from 1 to 65535.")


def _platform_key(platform):
    return platform["os"], platform["architecture"], platform.get("variant")


def _parse_listeners(listeners):
    if not isinstance(listeners, list):
        raise ListenerRecordError("The record listeners are not a list.")
    if len(listeners) > MAX_RECORD_LISTENERS:
        raise ListenerRecordError(
            f"The record lists more than {MAX_RECORD_LISTENERS} listeners for one image."
        )
    ports = set()
    for listener in listeners:
        origin = listener.get("origin") if isinstance(listener, dict) else None
        if not isinstance(origin, str) or origin not in ORIGINS:
            raise ListenerRecordError("The record has a listener with an unsupported origin.")
        if origin == ENVIRONMENT:
            _fields(listener, "listener", ("origin", "env"))
            if not isinstance(listener["env"], str) or listener["env"] not in ENVIRONMENT_NAMES:
                raise ListenerRecordError(
                    "The record names an environment variable outside the allowlist."
                )
            continue
        _fields(listener, "listener", ("origin", "port"))
        _record_port(listener["port"])
        if listener["port"] in ports:
            raise ListenerRecordError("The record repeats a listener port.")
        ports.add(listener["port"])
    if len(listeners) > 1 and any(listener["origin"] != COMMAND for listener in listeners):
        raise ListenerRecordError("Only command listeners may be combined in one record entry.")


def _parse_image(image):
    _fields(
        image, "image",
        ("manifest_digest", "config_digest", "platform", "exposed_ports_intent", "listeners"),
    )
    _digest(image["manifest_digest"], "manifest digest")
    _digest(image["config_digest"], "config digest")
    platform = _fields(image["platform"], "platform", ("os", "architecture"), ("variant",))
    for value in platform.values():
        if not isinstance(value, str) or not PLATFORM_PART.fullmatch(value):
            raise ListenerRecordError("The record has an invalid platform.")
    if image["exposed_ports_intent"] not in INTENTS:
        raise ListenerRecordError("The record has an unsupported exposed-port intent.")
    _parse_listeners(image["listeners"])


def parse_listener_record(data):
    """Return a validated version-1 record, or raise ListenerRecordError."""
    if len(data) > MAX_RECORD_BYTES:
        raise ListenerRecordError(f"The record exceeds the {MAX_RECORD_BYTES}-byte size limit.")
    if _exceeds_depth(data):
        raise ListenerRecordError(f"The record exceeds the nesting depth limit of {MAX_RECORD_DEPTH}.")
    try:
        record = json.loads(
            bytes(data).decode("utf-8"),
            object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ListenerRecordError("The record is not valid UTF-8 JSON without repeated keys.") from None
    if not isinstance(record, dict):
        raise ListenerRecordError("The record is not a JSON object.")
    version = record.get("version")
    if type(version) is not int or version != VERSION:
        raise ListenerRecordError("The record has an unsupported version.")
    if record.get("schema") != SCHEMA:
        raise ListenerRecordError("The record has an unsupported schema identifier.")
    _fields(record, "document", ("schema", "version", "index_digest", "images"))
    if record["index_digest"] is not None:
        _digest(record["index_digest"], "index digest")
    images = record["images"]
    if not isinstance(images, list) or not images:
        raise ListenerRecordError("The record lists no images.")
    if len(images) > MAX_RECORD_IMAGES:
        raise ListenerRecordError(f"The record lists more than {MAX_RECORD_IMAGES} images.")
    if record["index_digest"] is None and len(images) != 1:
        raise ListenerRecordError("A record without an index digest must list exactly one image.")
    for image in images:
        _parse_image(image)
    if len({image["manifest_digest"] for image in images}) != len(images):
        raise ListenerRecordError("The record repeats an image manifest.")
    if len({_platform_key(image["platform"]) for image in images}) != len(images):
        raise ListenerRecordError("The record repeats an image platform.")
    return record


def _argv(runtime):
    return [*(runtime.get("Entrypoint") or []), *(runtime.get("Cmd") or [])]


def _environment_values(runtime, name):
    return [
        entry.split("=", 1)[1] for entry in runtime.get("Env") or []
        if entry.split("=", 1)[0] == name
    ]


def _environment_port(runtime, name):
    """Return a canonical port set exactly once by ``name`` in the image Env, else None."""
    values = _environment_values(runtime, name)
    if len(values) != 1:
        return None
    port = _port_number(values[0])
    return port if port is not None and str(port) == values[0] else None


def _server_environment(argv):
    """Return the allowlisted variable that alone sets a recognized server's port, else None."""
    server = _server(argv)
    if server is None or any(arg in INFORMATIONAL_OPTIONS for arg in argv):
        return None
    name, args = server
    if name not in SERVER_ENVIRONMENT or _option_values(args, SERVER_PORT_OPTIONS[name]) != []:
        return None
    if name == "flask" and _option_values(argv, FLASK_ENV_FILE_OPTIONS) != []:
        return None
    return SERVER_ENVIRONMENT[name]


def _python_script(argv):
    """Return ``script`` for exactly ``python script``, else None."""
    if len(argv) != 2 or not PYTHON_EXECUTABLE.fullmatch(posixpath.basename(argv[0])):
        return None
    script = argv[1]
    if not script or script.startswith("-") or ".." in PurePosixPath(script).parts:
        return None
    return script


def _member_name(name):
    """Normalize a tar member name; None means it contains a parent reference."""
    parts = [part for part in name.split("/") if part not in ("", ".")]
    return None if ".." in parts else "/".join(parts)


class _HashingReader(io.RawIOBase):
    def __init__(self, source):
        super().__init__()
        self.source = source
        self.hash = hashlib.sha256()
        self.size = 0

    def readable(self):
        return True

    def read(self, size=-1, /) -> bytes:
        data = self.source.read(size)
        self.hash.update(data)
        self.size += len(data)
        return data


class _Scope:
    """The paths that decide one Gradio claim."""

    def __init__(self, target, workdir):
        self.target = target
        self.script_dir = posixpath.dirname(target)
        self.workdir = workdir + "/"
        self.dependencies = workdir + "/.python/"

    def key(self):
        return self.target, self.workdir


def _contains_marker(stream):
    overlap = max(map(len, SOURCE_MARKERS)) - 1
    tail = b""
    while chunk := stream.read(SCAN_CHUNK_BYTES):
        part = tail + chunk.lower()
        if any(marker in part for marker in SOURCE_MARKERS):
            return True
        tail = part[-overlap:]
    return False


def _scan_member(tar, member, name, scope, top, facts):
    parent, base = posixpath.split(name)
    if parent == scope.script_dir and (base == "gradio" or base.startswith("gradio.")):
        facts["shadowed"] = True
    if name.startswith(scope.script_dir + "/gradio/"):
        facts["shadowed"] = True
    # A non-directory ancestor in any layer can redirect the script path.
    if scope.target.startswith(name + "/") and not member.isdir():
        facts["conflict"] = True
    if top and base.startswith(".wh."):
        removed = parent if base == ".wh..wh..opq" else posixpath.join(parent, base[4:])
        if scope.target == removed or scope.target.startswith(removed + "/"):
            facts["conflict"] = True
    regular = member.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
    if top and name == scope.target:
        facts["targets"] += 1
        source = tar.extractfile(member) if regular and member.size <= MAX_FRAMEWORK_SOURCE_BYTES else None
        if source is None:
            facts["conflict"] = True
            return
        content = source.read(MAX_FRAMEWORK_SOURCE_BYTES + 1)
        facts["content"] = content
        if len(content) != member.size:
            facts["conflict"] = True
        lowered = content.lower()
        facts["markers"] = facts["markers"] or any(marker in lowered for marker in SOURCE_MARKERS)
        return
    if (
        regular and not facts["markers"] and name.startswith(scope.workdir)
        and not name.startswith(scope.dependencies)
    ):
        source = tar.extractfile(member)
        facts["markers"] = source is not None and _contains_marker(source)


def _scan_layer(layout, layer, scope, top):
    """Stream one verified layer blob; None means it cannot be inspected."""
    digest, size, media_type = layer
    compression = _compression(media_type)
    if compression not in ("none", "gzip"):
        return None
    facts = {"targets": 0, "content": None, "conflict": False, "shadowed": False, "markers": False}
    with layout._blob_path(digest).open("rb") as blob:
        reader = _HashingReader(blob)
        try:
            with tarfile.open(fileobj=reader, mode="r|gz" if compression == "gzip" else "r|") as tar:
                for count, member in enumerate(tar, 1):
                    name = _member_name(member.name)
                    if count > MAX_LAYER_MEMBERS or name is None:
                        return None
                    _scan_member(tar, member, name, scope, top, facts)
        except (tarfile.TarError, EOFError, zlib.error):
            return None
        while reader.read(1024 * 1024):
            pass
    if f"sha256:{reader.hash.hexdigest()}" != digest or reader.size != size:
        raise ImageValidationError("An image layer changed while the listener record was written.")
    return facts


def _parse_python(content):
    try:
        return ast.parse(content)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _mutates_environment(tree):
    """True unless every use of ``environ`` only reads it."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if isinstance(node, ast.alias) and (
            node.name in ENVIRONMENT_FUNCTIONS or node.name == "environ" and node.asname
        ):
            return True
        name = (
            node.attr if isinstance(node, ast.Attribute)
            else node.id if isinstance(node, ast.Name) else None
        )
        if name in ENVIRONMENT_FUNCTIONS:
            return True
        if name != "environ":
            continue
        parent = parents.get(node)
        if parent is None:
            return True
        if isinstance(parent, ast.Subscript) and parent.value is node and isinstance(parent.ctx, ast.Load):
            continue
        call = parents.get(parent)
        if (
            isinstance(parent, ast.Attribute) and parent.attr == "get"
            and isinstance(call, ast.Call) and call.func is parent
        ):
            continue
        if (
            isinstance(parent, ast.Compare) and node in parent.comparators
            and all(isinstance(op, (ast.In, ast.NotIn)) for op in parent.ops)
        ):
            continue
        return True
    return False


def _supported_pythonpath(runtime, workdir):
    values = _environment_values(runtime, "PYTHONPATH")
    if not values:
        return True
    site = f"/{workdir}/.python/site-packages"
    return len(values) == 1 and all(part == site for part in values[0].split(":"))


def _gradio_scope(runtime, config, argv):
    detection = getattr(config, "_framework_detection", None)
    script = _python_script(argv)
    working = runtime.get("WorkingDir") or ""
    workdir = posixpath.normpath("/" + config.workdir).strip("/")
    if (
        detection is None or detection.name != "Gradio" or len(detection.entrypoint) != 2
        or script is None or not working.startswith("/") or ".." in PurePosixPath(working).parts
        or not workdir or not _supported_pythonpath(runtime, workdir)
    ):
        return None
    target = posixpath.normpath(posixpath.join(working, script)).lstrip("/")
    expected = posixpath.normpath(app_layer_arcname(config.workdir, Path(detection.entrypoint[1])))
    return _Scope(target, workdir) if target == expected.lstrip("/") else None


def _gradio_claim(layout, runtime, layers, config, argv, scans):
    """Claim a Gradio port only when the emitted script establishes it statically."""
    scope = _gradio_scope(runtime, config, argv)
    if scope is None or not layers:
        return []
    facts = []
    for position, layer in enumerate(layers):
        top = position == len(layers) - 1
        key = (layer[0], scope.key(), top)
        if key not in scans:
            scans[key] = _scan_layer(layout, layer, scope, top)
        facts.append(scans[key])
    if any(fact is None or fact["shadowed"] or fact["conflict"] for fact in facts):
        return []
    top = facts[-1]
    if top["targets"] != 1 or top["content"] is None:
        return []
    tree = _parse_python(top["content"])
    if tree is None:
        return []
    *_, modules, classes, mounts = _import_aliases(tree)
    launched, _, mounted, ports, unknown_port = _gradio_app(tree, modules, classes, mounts)
    launches = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "launch"
    ]
    detection = config._framework_detection
    if (
        not launched or mounted or unknown_port or len(ports) > 1 or len(launches) != 1
        or launches[0].args or bool(ports) != detection.port_from_source
    ):
        return []
    if ports:
        port = next(iter(ports))
        return [{"origin": SOURCE_LITERAL, "port": port}] if [port] == list(detection.ports) else []
    if any(fact["markers"] for fact in facts) or _mutates_environment(tree):
        return []
    if not _environment_values(runtime, GRADIO_ENVIRONMENT):
        return [{"origin": FRAMEWORK_DEFAULT, "port": GRADIO_PORT}]
    if _environment_port(runtime, GRADIO_ENVIRONMENT) is None:
        return []
    return [{"origin": ENVIRONMENT, "env": GRADIO_ENVIRONMENT}]


def _image_listeners(layout, runtime, layers, config, scans):
    argv = _argv(runtime)
    direct = _listeners(argv)
    if isinstance(direct, set):
        if len(direct) > MAX_RECORD_LISTENERS:
            return []
        return [{"origin": COMMAND, "port": port} for port in sorted(direct)]
    if direct is _UNKNOWN:
        variable = _server_environment(argv)
        if variable is None or _environment_port(runtime, variable) is None:
            return []
        return [{"origin": ENVIRONMENT, "env": variable}]
    return _gradio_claim(layout, runtime, layers, config, argv, scans) if argv else []


def _exposed_ports_intent(config):
    if not config.has_exposed_ports():
        return "unset"
    if _generated_exposed_ports(config, config.exposed_ports):
        return "default"
    return "configured" if list(config.exposed_ports) else "empty"


def _layout_changed():
    return ImageValidationError("The built image no longer matches the OCI layout.")


def listener_record_bytes(builder):
    """Return deterministic record bytes for the images ``builder`` just wrote."""
    images = list(getattr(builder, "platform_images", None) or [])
    if not images:
        raise ValueError("No built image is available for a listener record.")
    layout = _VerifiedLayout(builder.config.output_dir)
    _, entries = layout.verify()
    index_digest = builder.index_digest
    if index_digest is None:
        if len(images) != 1 or builder.manifest_digest != images[0].manifest_digest:
            raise _layout_changed()
        descriptors = entries
    else:
        if index_digest not in layout.indexes or all(entry["digest"] != index_digest for entry in entries):
            raise _layout_changed()
        descriptors = layout.indexes[index_digest]
    intent = _exposed_ports_intent(builder.config)
    scans = {}
    records = []
    for image in images:
        digest = image.manifest_digest
        candidates = [descriptor for descriptor in descriptors if descriptor["digest"] == digest]
        if not candidates or layout.config_digests.get(digest) != image.config_digest:
            raise _layout_changed()
        platforms = {layout._resolved_platform(descriptor) for descriptor in candidates}
        built = _platform_key(image.platform)
        platform = platforms.pop()
        if platforms or platform[:2] != built[:2] or built[2] is not None and platform[2] != built[2]:
            raise _layout_changed()
        _, runtime, _, layers = layout.images[digest]
        records.append({
            "manifest_digest": digest,
            "config_digest": image.config_digest,
            "platform": {
                key: value for key, value in zip(("os", "architecture", "variant"), platform, strict=True)
                if value is not None
            },
            "exposed_ports_intent": intent,
            "listeners": _image_listeners(layout, runtime, layers, builder.config, scans),
        })
    records.sort(key=lambda item: tuple(part or "" for part in _platform_key(item["platform"])))
    record = {"schema": SCHEMA, "version": VERSION, "index_digest": index_digest, "images": records}
    data = (json.dumps(record, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")
    parse_listener_record(data)
    return data


def check_record_destination(path):
    """Raise ValueError unless ``path`` is missing or a regular file holding a valid record.

    Atomic replacement would otherwise silently replace a project input or another output.
    The check narrows, but cannot close, the window for a concurrent writer.
    """
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        raise ValueError("The destination exists and is not a regular file, so it was not replaced.")
    try:
        parse_listener_record(read_listener_record(path))
    except ListenerRecordError as error:
        raise ValueError(
            f"The destination exists and is not a listener record, so it was not replaced: {error}"
        ) from None


def write_listener_record(builder, path):
    """Atomically replace ``path`` with the record for the images ``builder`` just wrote.

    The destination is checked again just before publication because the build may have
    created a file there since the command started.
    """
    data = listener_record_bytes(builder)
    check_record_destination(path)
    _atomic_write_bytes(Path(path), data)


def _intent_consistent(intent, runtime):
    exposed = runtime.get("ExposedPorts") or {}
    if intent == "empty":
        return not exposed
    if intent == "configured":
        return bool(exposed)
    return True


def _claims_consistent(listeners, runtime):
    if not listeners:
        return True
    argv = _argv(runtime)
    direct = _listeners(argv)
    origin = listeners[0]["origin"]
    if origin == COMMAND:
        return isinstance(direct, set) and {listener["port"] for listener in listeners} == direct
    if isinstance(direct, set):
        return False
    if origin == ENVIRONMENT:
        if direct is _UNKNOWN:
            expected = _server_environment(argv)
        else:
            expected = GRADIO_ENVIRONMENT if _python_script(argv) else None
        return listeners[0]["env"] == expected and _environment_port(runtime, expected) is not None
    if direct is not None or _python_script(argv) is None:
        return False
    if origin == FRAMEWORK_DEFAULT:
        return listeners[0]["port"] == GRADIO_PORT and not _environment_values(runtime, GRADIO_ENVIRONMENT)
    return True


def _mismatch(entry, runtime):
    exposed = set()
    for key in runtime.get("ExposedPorts") or {}:
        port = _exposed_port(key)
        if port is not None and port[1] == "tcp":
            exposed.add(port[0])
    claim = entry["listeners"][0]
    if claim["origin"] == ENVIRONMENT:
        claimed = {_environment_port(runtime, claim["env"])}
        label = f"the listener set by {claim['env']}"
    else:
        claimed = {listener["port"] for listener in entry["listeners"]}
        label = f"a {claim['origin']} listener on " + ", ".join(f"{port}/tcp" for port in sorted(claimed))
    unexposed, unused = claimed - exposed, exposed - claimed
    if not unexposed and not unused:
        return None
    parts = [f"claims {label} without exposing it" if unexposed else "",
             "exposes " + ", ".join(f"{port}/tcp" for port in sorted(unused))
             + " without a claimed listener" if unused else ""]
    message = "Recorded listener claim (not an observed bind): the record " + " and ".join(
        part for part in parts if part
    ) + "."
    if entry["exposed_ports_intent"] == "empty":
        message += " Exposed ports were explicitly cleared; that does not mean nothing listens."
    return message


def _public_claims(listeners):
    return [dict(listener) for listener in listeners]


def evaluate_listener_record(data, *, digest, config_digest, platform, index_digest, runtime):
    """Return the report section and any (rule ID, message) for one selected image."""
    section = {
        "status": "invalid", "reason": None, "exposed_ports_intent": None,
        "claims": [], "applied": False, "note": TRUST_NOTE,
    }
    try:
        record = parse_listener_record(data)
    except ListenerRecordError as error:
        section["reason"] = str(error)
        return section, []
    entry = next(
        (image for image in record["images"] if image["manifest_digest"] == digest), None
    )
    if record["index_digest"] != index_digest:
        reason = "The record is bound to a different image index."
    elif entry is None:
        reason = "The record has no entry for the selected image manifest."
    elif entry["config_digest"] != config_digest:
        reason = "The record is bound to a different image config."
    elif _platform_key(entry["platform"]) != tuple(platform):
        reason = "The record is bound to a different platform."
    elif not _intent_consistent(entry["exposed_ports_intent"], runtime):
        reason = "The record's exposed-port intent does not match the image config."
    elif not _claims_consistent(entry["listeners"], runtime):
        reason = "The record's listener claim does not match the image command or environment."
    else:
        reason = None
    if reason is not None or entry is None:
        section.update(status="mismatched", reason=reason)
        return section, []
    applied = bool(entry["listeners"]) and not isinstance(_listeners(_argv(runtime)), set)
    section.update(
        status="matched", exposed_ports_intent=entry["exposed_ports_intent"],
        claims=_public_claims(entry["listeners"]), applied=applied,
    )
    message = _mismatch(entry, runtime) if applied else None
    return section, ([("PCB014", message)] if message else [])
