from copy import deepcopy
import fnmatch
import posixpath
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import unquote, urlsplit
from .build_args import (
    BuildArgument, EXPANDABLE_FIELDS, expand_field, known_argument_values,
    redact_values, resolve_arguments, unchanged_field_values,
)

from .release_notes import DEFAULT_RELEASE_NOTES_LABEL

SBOM_FORMATS = ("spdx", "cyclonedx")
DEPENDENCY_LAYER_STRATEGIES = ("single", "explicit", "history")
SIGNING_PROVIDERS = ("cosign", "notation")
NOTATION_SIGNATURE_FORMATS = ("jws", "cose")
MIN_PORT, MAX_PORT = 1, 65535
MAX_OWNER_ID = 4294967295
STAGE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
STAGE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
COPY_MODE = re.compile(r"^0[0-7]{3}$")


def validate_exposed_ports(ports):
    """Reject non-integer, out-of-range or duplicate exposed ports."""
    if not isinstance(ports, list):
        raise ValueError("exposed_ports must be a list of integers.")
    seen = set()
    for port in ports:
        if type(port) is not int:
            raise ValueError(f"exposed port {port!r} is not an integer.")
        if not MIN_PORT <= port <= MAX_PORT:
            raise ValueError(f"exposed port {port} is outside {MIN_PORT}-{MAX_PORT}.")
        if port in seen:
            raise ValueError(f"exposed port {port} is listed more than once.")
        seen.add(port)
MULTI_PLATFORM_TARGETS = ("linux/amd64", "linux/arm64", "linux/arm/v7")
SCAN_SEVERITIES = ("negligible", "low", "medium", "high", "critical")
MULTI_PLATFORM_SCAN_ERROR = (
    "Vulnerability scanning is not supported for multi-platform images; "
    "build and scan each platform separately."
)
MATRIX_SCAN_ERROR = (
    "Vulnerability scanning is not supported for Python version matrices; "
    "build and scan each Python version separately."
)
MATRIX_GIT_TAG_ERROR = (
    "Git-derived tags (tag_from_git) are not supported for Python version matrices; "
    "set an explicit tag or build each Python version separately."
)
_REGISTRY_HOST = re.compile(
    r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::[0-9]{1,5})?"
)


DOCKER_HUB_HOSTS = ("docker.io", "index.docker.io", "registry-1.docker.io")


def _normalize_registry_host(entry, kind: str) -> str:
    """Validate a ``host[:port]`` registry name and return it lowercased."""
    if not isinstance(entry, str) or not _REGISTRY_HOST.fullmatch(entry):
        raise ValueError(
            f"Invalid {kind} {entry!r}: expected host[:port] without "
            "a scheme, path, or credentials."
        )
    try:
        port = urllib.parse.urlsplit(f"//{entry}").port
    except ValueError:
        port = 0
    if port == 0:
        raise ValueError(f"Invalid {kind} port in {entry!r}.")
    return entry.lower()


def canonical_registry(host: str) -> str:
    """Return the lookup key for a registry host, folding Docker Hub aliases."""
    host = host.lower()
    return "docker.io" if host in DOCKER_HUB_HOSTS else host


def normalize_platforms(value: str) -> List[str]:
    """Split a comma-separated platform list, validating and de-duplicating it."""
    from .builder import parse_platform

    if not isinstance(value, str):
        raise ValueError("platform must be a string such as 'linux/amd64'.")
    platforms: List[str] = []
    for entry in value.split(","):
        platform = entry.strip()
        if not platform:
            raise ValueError(
                f"Invalid platform list {value!r}: entries must not be empty."
            )
        parse_platform(platform)
        if platform not in platforms:
            platforms.append(platform)
    return platforms


UNSUPPORTED_IMAGE_OS = ("windows",)


def validate_image_build_platforms(value) -> None:
    """Reject image build targets whose OS this builder cannot produce.

    Only build entry points apply this policy; generic platform parsing and
    offline inspection of existing layouts stay unchanged.
    """
    if not isinstance(value, str):
        return
    unsupported = [
        entry.strip()
        for entry in value.split(",")
        if entry.strip().split("/", 1)[0].lower() in UNSUPPORTED_IMAGE_OS
    ]
    if unsupported:
        raise ValueError(
            "Windows image build targets are not supported: "
            f"{', '.join(unsupported)}. pycontainer-build produces Linux images "
            "only; choose a linux/<arch> platform."
        )


def validate_insecure_registries(registries: List[str]) -> List[str]:
    """Normalize per-host plain-HTTP registry opt-ins (``host[:port]``)."""
    if not isinstance(registries, list):
        raise ValueError("insecure_registries must be a list of host[:port] strings.")
    normalized = []
    for entry in registries:
        host = _normalize_registry_host(entry, "insecure registry")
        if host not in normalized:
            normalized.append(host)
    return normalized


def validate_registry_mirrors(mirrors: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Normalize ``{upstream: [mirror, ...]}`` pull-through mirror settings."""
    if not isinstance(mirrors, dict):
        raise ValueError(
            "registry_mirrors must map an upstream host[:port] to a list of mirror hosts."
        )
    normalized: Dict[str, List[str]] = {}
    for upstream, hosts in mirrors.items():
        key = canonical_registry(_normalize_registry_host(upstream, "mirrored registry"))
        if key in normalized:
            raise ValueError(f"Registry {upstream!r} has more than one mirror list.")
        if not isinstance(hosts, list) or not hosts:
            raise ValueError(
                f"Registry mirrors for {upstream!r} must be a non-empty list of "
                "host[:port] strings."
            )
        ordered: List[str] = []
        for entry in hosts:
            host = _normalize_registry_host(entry, "registry mirror")
            if canonical_registry(host) == key:
                raise ValueError(
                    f"Registry mirror {entry!r} is the upstream registry {upstream!r}."
                )
            if host not in ordered:
                ordered.append(host)
        normalized[key] = ordered
    return normalized

# Linux signal names in the OCI "SIGNAME" format, matching Docker's Linux table.
STOP_SIGNALS = frozenset(
    [
        "SIGABRT", "SIGALRM", "SIGBUS", "SIGCHLD", "SIGCONT", "SIGFPE",
        "SIGHUP", "SIGILL", "SIGINT", "SIGIO", "SIGKILL", "SIGPIPE",
        "SIGPROF", "SIGPWR", "SIGQUIT", "SIGSEGV", "SIGSTKFLT",
        "SIGSTOP", "SIGSYS", "SIGTERM", "SIGTRAP", "SIGTSTP", "SIGTTIN",
        "SIGTTOU", "SIGURG", "SIGUSR1", "SIGUSR2", "SIGVTALRM", "SIGWINCH",
        "SIGXCPU", "SIGXFSZ", "SIGRTMIN", "SIGRTMAX",
    ]
    + [f"SIGRTMIN+{n}" for n in range(1, 16)]
    + [f"SIGRTMAX-{n}" for n in range(1, 15)]
)


def validate_stop_signal(value: str) -> str:
    """Return value if it is a supported OCI SIGNAME, else raise ValueError."""
    if not isinstance(value, str) or value not in STOP_SIGNALS:
        raise ValueError(
            f"stop_signal must be a Linux signal name such as SIGTERM, SIGINT or "
            f"SIGRTMIN+3; got {value!r}."
        )
    return value


def _identity_defect(component: str, name: str) -> Optional[str]:
    if not component:
        return f"{name} is empty"
    if component != component.strip():
        return f"{name} has surrounding whitespace"
    if any(unicodedata.category(ch).startswith("C") for ch in component):
        return f"{name} contains a control or format character"
    return None


def validate_user(value: object) -> object:
    """Validate an OCI Linux User value; None or "" inherits the base image's User.

    Diagnostics describe the defect without echoing the value, which may come
    from build arguments.
    """
    if value is None or value == "":
        return value
    if not isinstance(value, str):
        raise ValueError("user must be a string such as app, 1000, app:staff or 1000:1001.")
    user, colon, group = value.partition(":")
    defect = _identity_defect(user, "the user component")
    if defect is None and colon:
        if ":" in group:
            defect = "it contains more than one ':'"
        else:
            defect = _identity_defect(group, "the group component")
    if defect is not None:
        raise ValueError(
            f"user must be user, uid, user:group, uid:gid, uid:group or user:gid; {defect}."
        )
    return value


def validate_volume(path: str) -> str:
    """Return path if it is a normalized absolute container path, else raise ValueError."""
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path == "/"
        or path.startswith("//")
        or "\\" in path
        or any(unicodedata.category(ch).startswith("C") for ch in path)
        or posixpath.normpath(path) != path
    ):
        raise ValueError(
            "volumes entries must be normalized absolute container paths other "
            f"than '/', without '.', '..', empty segments, backslashes or control "
            f"characters; got {path!r}."
        )
    return path


def _track_list_mutation(method):
    def tracked(self, *args, **kwargs):
        result = method(self, *args, **kwargs)
        self.specified = True
        return result
    return tracked


class _TrackedList(list):
    def __init__(self, values=()):
        super().__init__(values)
        self.specified = False

    def __deepcopy__(self, memo):
        copied = type(self)()
        memo[id(self)] = copied
        list.extend(copied, (deepcopy(value, memo) for value in self))
        copied.__dict__.update(deepcopy(self.__dict__, memo))
        return copied

    append = _track_list_mutation(list.append)
    clear = _track_list_mutation(list.clear)
    extend = _track_list_mutation(list.extend)
    insert = _track_list_mutation(list.insert)
    pop = _track_list_mutation(list.pop)
    remove = _track_list_mutation(list.remove)
    reverse = _track_list_mutation(list.reverse)
    sort = _track_list_mutation(list.sort)
    __delitem__ = _track_list_mutation(list.__delitem__)
    __iadd__ = _track_list_mutation(list.__iadd__)
    __imul__ = _track_list_mutation(list.__imul__)
    __setitem__ = _track_list_mutation(list.__setitem__)


class _DefaultPorts(_TrackedList):
    """Keep the mutable list API while distinguishing an untouched default."""

    def __init__(self, values=()):
        super().__init__(values)
        self.specified = bool(self)


class _GeneratedList(_TrackedList):
    def __init__(self, values=(), *, generated=False):
        super().__init__(values)
        self.generated = generated
        self.snapshot = tuple(self)

    @property
    def untouched(self):
        return self.generated and not self.specified and tuple(self) == self.snapshot


class _GeneratedLabels(dict):
    def __init__(self, values=(), *, generated=False):
        super().__init__(values)
        self.generated = generated
        self.snapshot = self.get("framework")
        self.specified = False

    def __deepcopy__(self, memo):
        copied = type(self)(deepcopy(dict(self), memo), generated=self.generated)
        memo[id(self)] = copied
        copied.snapshot = self.snapshot
        copied.specified = self.specified
        return copied

    @property
    def untouched(self):
        return (
            self.generated and not self.specified
            and self.get("framework") == self.snapshot
        )

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if key == "framework":
            self.specified = True

    def __delitem__(self, key):
        super().__delitem__(key)
        if key == "framework":
            self.specified = True

    def update(self, *args, **kwargs):
        values = dict(*args, **kwargs)
        super().update(values)
        if "framework" in values:
            self.specified = True

    def clear(self):
        if "framework" in self:
            self.specified = True
        super().clear()

    def pop(self, key, *default):
        present = key in self
        result = super().pop(key, *default)
        if key == "framework" and present:
            self.specified = True
        return result

    def popitem(self):
        key, value = super().popitem()
        if key == "framework":
            self.specified = True
        return key, value

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def __ior__(self, other):
        self.update(other)
        return self


_FRAMEWORK_FIELDS = {
    "entrypoint": "_framework_generated_entrypoint",
    "cmd": "_framework_generated_cmd",
    "exposed_ports": "_framework_generated_ports",
}


def _ports_configured(ports):
    return ports is not None and (
        not isinstance(ports, _DefaultPorts) or ports.specified
    )


def _is_generated_field(config, name):
    value = getattr(config, name)
    previous = getattr(config, _FRAMEWORK_FIELDS[name], None)
    return (
        isinstance(value, _GeneratedList) and value.untouched
        and (previous is None or value is previous)
    )


def _is_generated_label(config):
    labels = config.labels
    previous = getattr(config, "_framework_generated_labels", None)
    return (
        isinstance(labels, _GeneratedLabels) and labels.untouched
        and (previous is None or labels is previous)
    )


class _FrameworkState:
    """Track generated fields across dataclass copies and serialization."""

    def __init__(self, values, generated, labels, generated_label):
        self.values = values
        self.generated = generated
        self.labels = labels
        self.generated_label = generated_label

    def __deepcopy__(self, memo):
        return {
            "ports_configured": _ports_configured(self.values["exposed_ports"]),
            "generated": {
                name: list(value)
                for name, value in self.values.items()
                if self.generated[name]
            },
            "generated_label": self.labels["framework"] if self.generated_label else None,
        }


_EXTRA_NAME = re.compile(r"^([a-z0-9]|[a-z0-9][a-z0-9._-]*[a-z0-9])$", re.IGNORECASE)


def validate_root_extra_names(extras) -> List[str]:
    """Return sorted, deduplicated PEP 685 canonical extra names."""
    if not isinstance(extras, list):
        raise ValueError("root_extras must be a list of extra names.")
    canonical = set()
    for name in extras:
        if not isinstance(name, str) or not _EXTRA_NAME.fullmatch(name):
            raise ValueError(f"root_extras entry {name!r} is not a valid extra name.")
        canonical.add(re.sub(r"[-_.]+", "-", name).lower())
    return sorted(canonical)


def _container_path(value, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if not value.startswith("/") or "\\" in value or "\0" in value or ".." in value.split("/"):
        raise ValueError(
            f"{field_name} must be an absolute POSIX path without '..' segments, "
            "NUL characters or backslashes"
        )
    if value != "/" and ("//" in value or "." in value.rstrip("/").split("/")):
        raise ValueError(
            f"{field_name} must be a normalized path without empty or '.' segments"
        )
    if field_name == "dest" and any(ch in value for ch in "*?[]"):
        raise ValueError("dest must not contain glob metacharacters")
    return value


def _validate_src_glob(value: str) -> None:
    if "**" in value:
        raise ValueError("src globbing does not support '**'")
    segments = value.split("/")
    for segment in segments[:-1]:
        if any(ch in segment for ch in "*?[]"):
            raise ValueError("src globs are allowed only in the last path segment")
    open_bracket = False
    contents = []
    for character in value:
        if character == "[":
            if open_bracket:
                raise ValueError("src contains a malformed bracket expression")
            open_bracket = True
            contents = []
        elif character == "]":
            if not open_bracket or not contents or (
                contents == ["!"] or contents == ["^"]
            ):
                raise ValueError("src contains a malformed bracket expression")
            open_bracket = False
        elif open_bracket:
            contents.append(character)
    if open_bracket:
        raise ValueError("src contains a malformed bracket expression")
    for expression in re.findall(r"\[([^\]]*)\]", segments[-1]):
        body = expression[1:] if expression[:1] in "!^" else expression
        for start, end in re.findall(r"(.)-(.)", body):
            if start > end:
                raise ValueError("src contains a malformed bracket expression")


@dataclass(frozen=True)
class StageConfig:
    name: str
    base: str

    def __post_init__(self):
        if not isinstance(self.name, str) or not STAGE_NAME.fullmatch(self.name):
            raise ValueError(
                "name must be a string matching ^[a-z][a-z0-9_-]{0,62}$"
            )
        if self.name == "final":
            raise ValueError("name 'final' is reserved")
        if not isinstance(self.base, str) or not STAGE_DIGEST.search(self.base):
            raise ValueError(
                "base must be pinned with @sha256:<64 lowercase hex>; "
                "tag-only references and other digest algorithms are not supported"
            )
        from .registry_client import parse_image_reference

        try:
            parse_image_reference(self.base)
        except ValueError as exc:
            raise ValueError(f"base is not a valid image reference: {exc}") from None


@dataclass(frozen=True)
class CopyFromConfig:
    stage: str
    src: str
    dest: str
    owner: Optional[str] = None
    mode: Optional[str] = None

    def __post_init__(self):
        if not isinstance(self.stage, str):
            raise ValueError("stage must be a string")
        src = _container_path(self.src, "src")
        dest = _container_path(self.dest, "dest")
        _validate_src_glob(src)
        if dest == "/" or dest == "/proc" or dest.startswith("/proc/") or (
            dest == "/sys" or dest.startswith("/sys/")
        ) or dest == "/dev" or dest.startswith("/dev/"):
            raise ValueError("dest must not be /, /proc, /sys, /dev or anything under them")
        if (src.endswith("/") or any(ch in posixpath.basename(src.rstrip("/")) for ch in "*?[")) and not dest.endswith("/"):
            raise ValueError("a src with a trailing '/' or glob requires dest to end with '/'")
        if self.owner is not None:
            parts = self.owner.split(":") if isinstance(self.owner, str) else []
            if (
                len(parts) != 2
                or any(not re.fullmatch(r"[0-9]+", part) for part in parts)
                or any(int(part) > MAX_OWNER_ID for part in parts)
            ):
                raise ValueError("owner must be 'uid:gid' with numeric values from 0 to 4294967295")
        if self.mode is not None and (
            not isinstance(self.mode, str) or not COPY_MODE.fullmatch(self.mode)
        ):
            raise ValueError(
                "mode must be an octal string from 0000 through 0777"
            )

    def is_multi_target(self) -> bool:
        """Whether src expands to several destination entries (glob or directory contents)."""
        return self.src.endswith("/") or any(
            ch in posixpath.basename(self.src) for ch in "*?["
        )

    def destination_key(self) -> Optional[str]:
        """Return the single static destination path, or None for multi-target sources."""
        if self.is_multi_target():
            return None
        if self.dest.endswith("/"):
            return posixpath.normpath(posixpath.join(self.dest, posixpath.basename(self.src)))
        return posixpath.normpath(self.dest)


def validate_stage_settings(
    target: Optional[str],
    stages: list[StageConfig],
    copy_from: list[CopyFromConfig],
) -> None:
    """Validate relationships that span stage and copy entries."""
    stage_names = [stage.name for stage in stages]
    if len(stage_names) != len(set(stage_names)):
        duplicates = sorted(
            name for name in set(stage_names) if stage_names.count(name) > 1
        )
        raise ValueError(f"duplicate stage name: {duplicates[0]!r}")
    if stages and target is None:
        raise ValueError(
            "target is required when stages are declared; add target = \"final\""
        )
    if target is not None and target != "final":
        raise ValueError(
            "target only supports \"final\" until source stages can be built"
        )
    declared = set(stage_names)
    for entry in copy_from:
        if entry.stage not in declared:
            raise ValueError(f"copy_from.stage references unknown stage {entry.stage!r}")

    destinations: dict[str, int] = {}
    for index, entry in enumerate(copy_from):
        destination = entry.destination_key()
        if destination is None:
            continue
        if destination in destinations:
            raise ValueError(
                f"copy_from[{index}] has the same destination as "
                f"copy_from[{destinations[destination]}]: {destination}"
            )
        destinations[destination] = index

    multi_target_specs: dict[tuple[str, str, str], int] = {}
    for index, entry in enumerate(copy_from):
        if entry.destination_key() is not None:
            continue
        spec = (entry.stage, entry.src, posixpath.normpath(entry.dest))
        if spec in multi_target_specs:
            raise ValueError(
                f"copy_from[{index}] repeats copy_from[{multi_target_specs[spec]}]: "
                f"{entry.src} -> {entry.dest}"
            )
        multi_target_specs[spec] = index

    for index, entry in enumerate(copy_from):
        if entry.destination_key() is not None or entry.src.endswith("/"):
            continue
        pattern = posixpath.basename(entry.src)
        directory = posixpath.normpath(entry.dest)
        for destination, other in destinations.items():
            if posixpath.dirname(destination) == directory and fnmatch.fnmatchcase(
                posixpath.basename(destination), pattern
            ):
                raise ValueError(
                    f"copy_from[{index}] glob {entry.src} may write the same destination "
                    f"as copy_from[{other}]: {destination}"
                )

    file_destinations = {
        entry.destination_key(): index
        for index, entry in enumerate(copy_from)
        if entry.destination_key() is not None and not entry.dest.endswith("/")
    }
    for index, entry in enumerate(copy_from):
        destination = entry.destination_key() or posixpath.normpath(entry.dest)
        if entry.destination_key() is None and destination in file_destinations:
            raise ValueError(
                f"copy_from[{index}] directory destination {destination} is the file "
                f"destination from copy_from[{file_destinations[destination]}]"
            )
        ancestors = destination.split("/")[1:]
        for length in range(1, len(ancestors)):
            parent = "/" + "/".join(ancestors[:length])
            if parent in file_destinations and file_destinations[parent] != index:
                raise ValueError(
                    f"copy_from[{index}] destination {destination} is below file "
                    f"destination {parent} from copy_from[{file_destinations[parent]}]"
                )


def unused_stage_warnings(
    stages: list[StageConfig], copy_from: list[CopyFromConfig]
) -> list[tuple[int, str]]:
    used = {entry.stage for entry in copy_from}
    return [
        (index, f"stage {stage.name!r} is declared but unused")
        for index, stage in enumerate(stages)
        if stage.name not in used
    ]


@dataclass
class BuildConfig:
    tag: str = "local/test:latest"
    base_image: str = "python:3.11-slim"
    target: Optional[str] = None
    stages: list[StageConfig] = field(default_factory=list)
    copy_from: list[CopyFromConfig] = field(default_factory=list)
    context_dir: str = "."
    workdir: str = "/app"
    entrypoint: Optional[List[str]] = None
    env: Dict[str, str] = field(default_factory=dict)
    exposed_ports: Optional[List[int]] = None
    include_paths: Optional[List[str]] = None
    exclude_paths: List[str] = field(default_factory=list)
    exclude_defaults: bool = True
    output_dir: str = "dist/image"
    use_cache: bool = True
    cache_dir: Optional[str] = None
    max_cache_size_mb: int = 5000
    cache_from: Optional[str] = None
    cache_to: Optional[str] = None
    labels: Optional[Dict[str, str]] = None
    user: Optional[str] = None
    cmd: Optional[List[str]] = None
    include_deps: bool = False
    requirements_file: Optional[str] = None
    lockfile: Optional[str] = None
    use_lockfile: bool = True
    allow_pdm_filename_only: bool = False
    dependency_layer_strategy: str = "single"
    stable_dependencies: List[str] = field(default_factory=list)
    frequent_dependencies: List[str] = field(default_factory=list)
    dependency_history_ref: Optional[str] = None
    root_extras: List[str] = field(default_factory=list)
    strip_type_stubs: bool = False
    verbose: bool = False
    dry_run: bool = False
    platform: str = "linux/amd64"
    reproducible: bool = True
    generate_sbom: Union[bool, str] = False
    system_packages: List[str] = field(default_factory=list)
    detect_system_packages: bool = True
    tags: Optional[List[str]] = None
    semver_tags: bool = False
    latest_tag: bool = False
    python_versions: List[str] = field(default_factory=list)
    python_matrix: Dict[str, str] = field(default_factory=dict)
    default_python_version: Optional[str] = None
    tag_from_git: bool = False
    git_fallback: Optional[str] = None
    allow_dirty: bool = False
    # Not a dataclass field: asdict() round-trips must not carry the snapshot.
    _git_tag_snapshot = None
    sign: bool = False
    sign_provider: Optional[str] = None
    sign_key: Optional[str] = None
    sign_plugin: Optional[str] = None
    sign_key_id: Optional[str] = None
    sign_timestamp_url: Optional[str] = None
    sign_timestamp_root_cert: Optional[str] = None
    sign_signature_format: Optional[str] = None
    sign_verify_key: Optional[str] = None
    sign_certificate_identity: Optional[str] = None
    sign_certificate_oidc_issuer: Optional[str] = None
    provenance: bool = False
    provenance_require_complete: bool = False
    attest_provenance: bool = False
    provenance_verify_key: Optional[str] = None
    provenance_certificate_identity: Optional[str] = None
    provenance_certificate_oidc_issuer: Optional[str] = None
    validate: Dict[str, Any] = field(default_factory=dict)
    squash: bool = False
    analyze_layers: bool = False
    manifest_annotations: Optional[Dict[str, str]] = None
    index_annotations: Optional[Dict[str, str]] = None
    scan: bool = False
    scan_executable: str = "grype"
    scan_threshold: str = "high"
    scan_unknown: str = "fail"
    scan_report_format: str = "json"
    scan_report: Optional[str] = None
    scan_offline: bool = False
    scan_db_dir: Optional[str] = None
    scan_db_max_age_hours: int = 120
    record_history: bool = False
    history_dir: Optional[str] = None
    insecure_registries: List[str] = field(default_factory=list)
    registry_ca_file: Optional[str] = None
    registry_mirrors: Dict[str, List[str]] = field(default_factory=dict)
    security: Optional[dict] = None
    stop_signal: Optional[str] = None
    volumes: List[str] = field(default_factory=list)
    healthcheck: Optional[dict] = None
    release_notes_file: Optional[str] = None
    release_notes_label: str = DEFAULT_RELEASE_NOTES_LABEL
    build_args: Optional[Dict[str, BuildArgument]] = field(default=None, repr=False)
    file_rules: List[Dict[str, Union[str, List[str]]]] = field(default_factory=list)
    _framework_default_env: Dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    _framework_generated_state: Optional[Union[Dict[str, object], _FrameworkState]] = field(
        default=None, repr=False, compare=False
    )
    _build_args_expansion_state: Optional[Dict[str, object]] = field(
        default=None, repr=False, compare=False
    )
    base_image_trust: Optional[Dict[str, str]] = None

    def __setattr__(self, name, value):
        if (
            name == "exposed_ports" and isinstance(value, _DefaultPorts)
            and self.__dict__.get("_framework_initialized", False)
        ):
            value = list(value)
        object.__setattr__(self, name, value)

    def __getstate__(self):
        self._remember_build_argument_values()
        return self.__dict__.copy()

    def __getattribute__(self, name):
        if name == "_framework_generated_state":
            values = {
                field_name: object.__getattribute__(self, field_name)
                for field_name in _FRAMEWORK_FIELDS
            }
            generated = {
                field_name: _is_generated_field(self, field_name)
                for field_name in _FRAMEWORK_FIELDS
            }
            return _FrameworkState(values, generated, self.labels, _is_generated_label(self))
        if name == "_build_args_expansion_state":
            instance = object.__getattribute__(self, "__dict__")
            redactions = object.__getattribute__(self, "_remember_build_argument_values")()
            expanded = instance.get("_build_args_expanded", False)
            values = instance["_build_args_values"]
            if not expanded and not redactions and not any(
                value is not None for value in values.values()
            ):
                return None
            return {
                "values": {
                    field_name: unchanged_field_values(
                        object.__getattribute__(self, field_name),
                        values[field_name],
                    )
                    for field_name in EXPANDABLE_FIELDS
                },
                "redactions": list(redactions),
            }
        return object.__getattribute__(self, name)

    def __post_init__(self):
        from .file_rules import FileRuleError, evaluate_file_rules
        from .image_validation import SIZE_THRESHOLDS

        if isinstance(self.validate, dict):
            self.validate = {
                name: str(value) if name in SIZE_THRESHOLDS and isinstance(value, Decimal) else value
                for name, value in self.validate.items()
            }

        state = self.__dict__["_build_args_expansion_state"]
        if state is not None and (
            not isinstance(state, dict)
            or set(state) != {"values", "redactions"}
            or not isinstance(state["values"], dict)
            or set(state["values"]) != set(EXPANDABLE_FIELDS)
            or not isinstance(state["redactions"], list)
            or any(not isinstance(value, str) for value in state["redactions"])
        ):
            raise ValueError("Invalid serialized build-argument expansion state.")
        redactions = ([] if state is None else state["redactions"])
        self._resolved_build_args: Dict[str, str] = {}
        if self.build_args is not None:
            try:
                self._resolved_build_args = resolve_arguments(self.build_args)
            except ValueError as exc:
                raise ValueError(redact_values(
                    str(exc), [*redactions, *known_argument_values(self.build_args)]
                )) from None
        self._build_args_redactions = tuple(dict.fromkeys(
            value for value in [*redactions, *self._resolved_build_args.values()] if value
        ))
        self._build_args_expanded = state is not None or self.build_args is not None
        self.__dict__["_build_args_expansion_state"] = None
        try:
            if self.build_args is not None:
                for name in EXPANDABLE_FIELDS:
                    value = getattr(self, name)
                    if state is None:
                        expanded = expand_field(value, self._resolved_build_args, name)
                    else:
                        expanded = expand_field(value, self._resolved_build_args, name, state["values"][name])
                    if expanded != value:
                        setattr(self, name, expanded)
            self._validate()
            self._conditional_includes, self._conditional_excludes = evaluate_file_rules(
                self.file_rules, self._resolved_build_args, self.platform
            )
        except FileRuleError as exc:
            raise FileRuleError(self.redact(str(exc))) from None
        except ValueError as exc:
            raise ValueError(self.redact(str(exc))) from None
        if self.build_args is None:
            values = state["values"] if state is not None else dict.fromkeys(EXPANDABLE_FIELDS)
        else:
            values = {name: getattr(self, name) for name in EXPANDABLE_FIELDS}
        self._build_args_values = deepcopy(values)

    def _remember_generated_expansion(self):
        for name in ("entrypoint", "cmd"):
            if _is_generated_field(self, name):
                self._build_args_values[name] = list(getattr(self, name))
        if _is_generated_label(self):
            labels = self._build_args_values["labels"]
            labels = dict(labels) if isinstance(labels, dict) else {}
            labels["framework"] = self.labels["framework"]
            self._build_args_values["labels"] = labels

    def _validate(self):
        from .release_notes import validate_release_notes_settings
        from .system_packages import validate_system_packages

        generated_state = self.__dict__["_framework_generated_state"]
        configured = None
        if isinstance(generated_state, _FrameworkState):
            if self.exposed_ports is generated_state.values["exposed_ports"]:
                configured = _ports_configured(self.exposed_ports)
            else:
                configured = self.exposed_ports is not None
            for name, previous in generated_state.values.items():
                value = getattr(self, name)
                if isinstance(value, _GeneratedList):
                    if value is not previous or not generated_state.generated[name]:
                        object.__setattr__(self, name, list(value))
                    else:
                        object.__setattr__(self, _FRAMEWORK_FIELDS[name], value)
        elif isinstance(generated_state, dict):
            configured = generated_state.get("ports_configured")
            snapshots = generated_state.get("generated")
            if not isinstance(configured, bool) or not isinstance(snapshots, dict):
                raise ValueError("Invalid serialized framework defaults.")
            for name in _FRAMEWORK_FIELDS:
                snapshot = snapshots.get(name)
                value = getattr(self, name)
                if isinstance(snapshot, list) and isinstance(value, list) and value == snapshot:
                    value = _GeneratedList(value, generated=True)
                    object.__setattr__(self, name, value)
                    object.__setattr__(self, _FRAMEWORK_FIELDS[name], value)
        elif generated_state is not None:
            raise ValueError("Invalid serialized framework defaults.")
        else:
            configured = self.exposed_ports is not None
            for name in _FRAMEWORK_FIELDS:
                value = getattr(self, name)
                if isinstance(value, _GeneratedList):
                    object.__setattr__(self, name, list(value))
            self._framework_default_env = {}

        if isinstance(generated_state, _FrameworkState):
            if (
                isinstance(self.labels, _GeneratedLabels)
                and self.labels is generated_state.labels
                and generated_state.generated_label
            ):
                object.__setattr__(self, "_framework_generated_labels", self.labels)
            elif isinstance(self.labels, _GeneratedLabels):
                self.labels = dict(self.labels)
        elif isinstance(generated_state, dict):
            label = generated_state.get("generated_label")
            if (
                isinstance(label, str) and isinstance(self.labels, dict)
                and self.labels.get("framework") == label
            ):
                self.labels = _GeneratedLabels(self.labels, generated=True)
                object.__setattr__(self, "_framework_generated_labels", self.labels)
            elif isinstance(self.labels, _GeneratedLabels):
                self.labels = dict(self.labels)
        elif isinstance(self.labels, _GeneratedLabels):
            self.labels = dict(self.labels)

        ports = self.exposed_ports
        if configured is None:
            configured = _ports_configured(ports)
        elif not configured and ports:
            configured = True
        if ports is None or (
            not configured and not isinstance(ports, _DefaultPorts)
        ):
            ports = _DefaultPorts()
            object.__setattr__(self, "exposed_ports", ports)
        elif configured and isinstance(ports, _DefaultPorts):
            ports = list(ports)
            object.__setattr__(self, "exposed_ports", ports)
        if isinstance(ports, _DefaultPorts):
            ports.specified = configured

        if self.base_image_trust is not None:
            from .base_trust import validate_trust_policy

            validate_trust_policy(self.base_image_trust)
        self.validate_metadata()
        validate_release_notes_settings(self.release_notes_file, self.release_notes_label)
        self.system_packages = validate_system_packages(self.system_packages)
        self.validate_signing()
        self.validate_provenance()
        if self.scan_threshold not in SCAN_SEVERITIES:
            raise ValueError("scan_threshold must be one of: " + ", ".join(SCAN_SEVERITIES))
        if self.scan_unknown not in ("fail", "ignore"):
            raise ValueError("scan_unknown must be fail or ignore")
        if self.scan_report_format not in ("json", "sarif"):
            raise ValueError("scan_report_format must be json or sarif")
        if type(self.scan_db_max_age_hours) is not int or self.scan_db_max_age_hours <= 0:
            raise ValueError("scan_db_max_age_hours must be a positive integer")
        if not isinstance(self.scan_executable, str) or not self.scan_executable.strip():
            raise ValueError("scan_executable must be a nonempty executable path or name")
        self.insecure_registries = validate_insecure_registries(
            self.insecure_registries
        )
        self.registry_mirrors = validate_registry_mirrors(self.registry_mirrors)
        if not isinstance(self.stages, list) or not all(
            isinstance(stage, (StageConfig, dict)) for stage in self.stages
        ):
            raise ValueError("stages must be a list of stage tables")
        if not isinstance(self.copy_from, list) or not all(
            isinstance(entry, (CopyFromConfig, dict)) for entry in self.copy_from
        ):
            raise ValueError("copy_from must be a list of copy tables")
        try:
            self.stages = [
                item if isinstance(item, StageConfig) else StageConfig(**item)
                for item in self.stages
            ]
            self.copy_from = [
                item if isinstance(item, CopyFromConfig) else CopyFromConfig(**item)
                for item in self.copy_from
            ]
        except (TypeError, ValueError) as exc:
            raise ValueError(str(exc)) from None
        validate_stage_settings(self.target, self.stages, self.copy_from)
        if self.registry_ca_file is not None:
            from .registry_client import create_registry_ssl_context

            if not isinstance(self.registry_ca_file, str) or not self.registry_ca_file:
                raise ValueError("registry_ca_file must be a non-empty path string.")
            create_registry_ssl_context(self.registry_ca_file)
        if self.security is not None:
            from .security import validate_security

            for platform in normalize_platforms(self.platform):
                self.security = validate_security(self.security, platform)
        if self.stop_signal is not None:
            validate_stop_signal(self.stop_signal)
        if not isinstance(self.volumes, list):
            raise ValueError("volumes must be a list of absolute container paths.")
        self.volumes = list(dict.fromkeys(validate_volume(p) for p in self.volumes))
        self.validate_healthcheck()
        if not isinstance(self.generate_sbom, (bool, str)):
            raise ValueError(
                "generate_sbom must be a boolean or one of: spdx, cyclonedx"
            )
        if isinstance(self.generate_sbom, str) and self.generate_sbom not in SBOM_FORMATS:
            raise ValueError(
                "generate_sbom must be a boolean or one of: spdx, cyclonedx"
            )
        if not isinstance(self.tag_from_git, bool) or not isinstance(self.allow_dirty, bool):
            raise ValueError("tag_from_git and allow_dirty must be booleans.")
        if self.tag_from_git and (self.python_versions or self.python_matrix or self.default_python_version):
            raise ValueError(MATRIX_GIT_TAG_ERROR)
        if self.git_fallback not in (None, "sha"):
            raise ValueError("git_fallback must be 'sha' when specified.")
        if not self.tag_from_git and (self.git_fallback is not None or self.allow_dirty):
            raise ValueError("--git-fallback and --allow-dirty require --tag-from-git.")
        if self.tag_from_git:
            from .tags import git_tag_snapshot, replace_primary_tag

            self._git_tag_snapshot = git_tag_snapshot(
                self.context_dir, self.git_fallback, self.allow_dirty
            )
            self.tag = replace_primary_tag(self.tag, self._git_tag_snapshot[2])
        if self.lockfile and self.requirements_file:
            raise ValueError("lockfile and requirements_file are mutually exclusive.")
        if self.lockfile and not self.use_lockfile:
            raise ValueError("lockfile cannot be combined with use_lockfile = false.")
        if self.dependency_layer_strategy not in DEPENDENCY_LAYER_STRATEGIES:
            raise ValueError(
                "dependency_layer_strategy must be one of: "
                + ", ".join(DEPENDENCY_LAYER_STRATEGIES)
            )
        groups = []
        for field_name in ("stable_dependencies", "frequent_dependencies"):
            values = getattr(self, field_name)
            if not isinstance(values, list) or not all(
                isinstance(value, str)
                and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", value)
                for value in values
            ):
                raise ValueError(f"{field_name} must be a list of distribution names.")
            normalized = [re.sub(r"[-_.]+", "-", value).lower() for value in values]
            if len(normalized) != len(set(normalized)):
                raise ValueError(f"{field_name} contains duplicate distribution names.")
            groups.append(set(normalized))
        if groups[0] & groups[1]:
            raise ValueError("A distribution cannot be both stable and frequent.")
        if self.dependency_layer_strategy == "single" and any(groups):
            raise ValueError("Dependency groups require the explicit or history strategy.")
        if self.dependency_layer_strategy != "single" and not self.include_deps:
            raise ValueError("Grouped dependency layers require include_deps = true.")
        if self.dependency_history_ref is not None and (
            self.dependency_layer_strategy != "history"
            or not isinstance(self.dependency_history_ref, str)
            or not self.dependency_history_ref.strip()
        ):
            raise ValueError("dependency_history_ref requires the history strategy and a non-empty ref.")
        self.root_extras = validate_root_extra_names(self.root_extras)
        if self.root_extras and not self.include_deps:
            raise ValueError("root_extras requires include_deps (--include-deps).")
        if self.tags or self.semver_tags or self.latest_tag:
            from .tags import resolve_tags

            resolve_tags(self.tag, self.tags, self.semver_tags, self.latest_tag)
        if self.cache_from is not None or self.cache_to is not None:
            from .remote_cache import parse_cache_spec

            for name in ("cache_from", "cache_to"):
                value = getattr(self, name)
                if value is not None:
                    parse_cache_spec(value, name)
            if not self.reproducible:
                raise ValueError(
                    "cache_from and cache_to require reproducible builds; "
                    "non-reproducible layers embed host timestamps and ownership."
                )
        platforms = normalize_platforms(self.platform)
        self.validate_build_platforms()
        if self.python_versions or self.python_matrix or self.default_python_version:
            if self.scan:
                raise ValueError(MATRIX_SCAN_ERROR)
            from .python_matrix import matrix_targets

            matrix_targets(self)
        if len(platforms) > 1:
            unsupported = [p for p in platforms if p not in MULTI_PLATFORM_TARGETS]
            if unsupported:
                raise ValueError(
                    "Multi-platform builds support only "
                    f"{', '.join(MULTI_PLATFORM_TARGETS)}; unsupported target(s): "
                    f"{', '.join(unsupported)}."
                )
            if self.generate_sbom:
                raise ValueError(
                    "SBOM generation is not supported for multi-platform builds; "
                    "build each platform separately to generate its SBOM."
                )
            if self.scan:
                raise ValueError(MULTI_PLATFORM_SCAN_ERROR)
        object.__setattr__(self, "_framework_initialized", True)

    def validate_signing(self) -> None:
        if not isinstance(self.sign, bool):
            raise ValueError("sign must be a boolean.")
        if self.sign_provider is not None and self.sign_provider not in SIGNING_PROVIDERS:
            raise ValueError("sign_provider must be cosign or notation.")
        if not self.sign:
            return
        if self.sign_provider is None:
            raise ValueError("Signing requires an explicit sign_provider.")
        self._validate_references(
            "sign_key", "sign_plugin", "sign_key_id",
            "sign_timestamp_url", "sign_timestamp_root_cert", "sign_signature_format",
            "sign_verify_key", "sign_certificate_identity", "sign_certificate_oidc_issuer",
        )
        if self.sign_provider == "cosign":
            if any(
                value is not None
                for value in (
                    self.sign_plugin, self.sign_key_id, self.sign_timestamp_url,
                    self.sign_timestamp_root_cert, self.sign_signature_format,
                )
            ):
                raise ValueError("Cosign does not use Notation plugin, timestamp, or format options.")
            keyless_trust = (self.sign_certificate_identity, self.sign_certificate_oidc_issuer)
            if self.sign_key is not None:
                if self.sign_verify_key is None or any(keyless_trust):
                    raise ValueError(
                        "Cosign key signing requires sign_verify_key, the public key used to "
                        "verify the signature, and no keyless certificate options."
                    )
            elif self.sign_verify_key is not None or not all(keyless_trust):
                raise ValueError(
                    "Cosign keyless signing requires sign_certificate_identity and "
                    "sign_certificate_oidc_issuer for verification."
                )
        elif any(
            value is not None
            for value in (
                self.sign_verify_key, self.sign_certificate_identity,
                self.sign_certificate_oidc_issuer,
            )
        ):
            raise ValueError(
                "Notation verification uses its trust policy; Cosign verification "
                "options are not supported."
            )
        elif (
            (self.sign_key is None) == (self.sign_plugin is None)
            or (self.sign_plugin is None) != (self.sign_key_id is None)
        ):
            raise ValueError(
                "Notation requires either a named sign_key or both sign_plugin "
                "and sign_key_id."
            )
        if self.sign_timestamp_url is not None:
            timestamp_url = urlsplit(self.sign_timestamp_url)
            if timestamp_url.scheme not in {"http", "https"} or not timestamp_url.hostname:
                raise ValueError("sign_timestamp_url must be an HTTP(S) URL.")
        if self.sign_timestamp_root_cert is not None and self.sign_timestamp_url is None:
            raise ValueError("sign_timestamp_root_cert requires sign_timestamp_url.")
        if (
            self.sign_signature_format is not None
            and self.sign_signature_format not in NOTATION_SIGNATURE_FORMATS
        ):
            raise ValueError("sign_signature_format must be jws or cose.")

    def _validate_references(self, *names: str) -> None:
        for name in names:
            value = getattr(self, name)
            if value is None:
                continue
            if (
                not isinstance(value, str)
                or not value
                or value != value.strip()
                or any(character in value for character in "\0\r\n")
                or "PRIVATE KEY" in value.upper()
            ):
                raise ValueError(f"{name} must be a non-empty reference, not secret material.")
            if value.lower().startswith("pkcs11:"):
                decoded = unquote(value).lower()
                if "pin-value=" in decoded or "pin-source=" in decoded:
                    raise ValueError(
                        f"{name} must not contain a PKCS#11 PIN; use COSIGN_PKCS11_PIN."
                    )
            if "://" in value:
                parsed = urlsplit(value)
                if parsed.username or parsed.password or parsed.query or parsed.fragment:
                    raise ValueError(f"{name} must not contain credentials or URL parameters.")

    def validate_provenance(self) -> None:
        for name in ("provenance", "provenance_require_complete", "attest_provenance"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean.")
        if self.provenance_require_complete or self.attest_provenance:
            self.provenance = True
        verifier_names = (
            "provenance_verify_key", "provenance_certificate_identity",
            "provenance_certificate_oidc_issuer",
        )
        self._validate_references(*verifier_names)
        if not self.attest_provenance:
            if any(getattr(self, name) is not None for name in verifier_names):
                raise ValueError("Provenance verification options require attest_provenance.")
            return
        if not self.sign or self.sign_provider != "cosign":
            raise ValueError(
                "attest_provenance requires sign = true with sign_provider = cosign; "
                "Notation has no in-toto attestation path."
            )
        if all(getattr(self, name) is None for name in verifier_names):
            # Default to the signature trust policy so the same key is not configured twice.
            self.provenance_verify_key = self.sign_verify_key
            self.provenance_certificate_identity = self.sign_certificate_identity
            self.provenance_certificate_oidc_issuer = self.sign_certificate_oidc_issuer
        identity = self.provenance_certificate_identity
        issuer = self.provenance_certificate_oidc_issuer
        if (self.provenance_verify_key is None) == (identity is None and issuer is None) or (
            (identity is None) != (issuer is None)
        ):
            raise ValueError(
                "attest_provenance requires either provenance_verify_key or both "
                "provenance_certificate_identity and provenance_certificate_oidc_issuer."
            )

    def validate_build_platforms(self) -> None:
        """Revalidate the image build targets, including after direct mutation."""
        from .file_rules import FileRuleError, evaluate_file_rules

        try:
            validate_image_build_platforms(self.platform)
            if hasattr(self, "_conditional_includes"):
                selection = evaluate_file_rules(
                    self.file_rules, self._resolved_build_args, self.platform
                )
                if selection != (self._conditional_includes, self._conditional_excludes):
                    raise FileRuleError(
                        "file_rules inputs changed after configuration; create a new BuildConfig."
                    )
        except FileRuleError as exc:
            failure = FileRuleError(self.redact(str(exc)))
        except ValueError as exc:
            failure = ValueError(self.redact(str(exc)))
        else:
            return
        raise failure

    def target_platforms(self) -> List[str]:
        """Return the normalized, de-duplicated target platforms in request order."""
        return normalize_platforms(self.platform)

    def _remember_build_argument_values(self):
        self._build_args_redactions = tuple(dict.fromkeys(
            value for value in [
                *self._build_args_redactions, *known_argument_values(self.build_args)
            ] if value
        ))
        return self._build_args_redactions

    def redact(self, message: str) -> str:
        """Keep build input values out of diagnostic output."""
        return redact_values(message, self._remember_build_argument_values())

    def _has_build_argument_values(self) -> bool:
        return bool(self.build_args or self._build_args_redactions)

    def _needs_build_argument_redaction(self) -> bool:
        return bool(self._remember_build_argument_values())

    def cache_identity(self, backend: str = "pycontainer-oci-v1") -> str:
        import hashlib
        import json

        storage_fields = {"context_dir", "output_dir", "cache_dir"}
        identity = {
            name: getattr(self, name)
            for name in EXPANDABLE_FIELDS if name not in storage_fields
        }
        identity["backend"] = backend
        if self.file_rules:
            identity["file_rules"] = {
                "include": sorted(self._conditional_includes),
                "exclude": sorted(self._conditional_excludes),
            }
        encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def validate_metadata(self) -> None:
        from .metadata import validate_metadata

        for name in ("labels", "manifest_annotations", "index_annotations"):
            validate_metadata(
                getattr(self, name),
                name,
                protect_reference=name != "labels",
            )
        validate_user(self.user)

    def validate_healthcheck(self) -> None:
        """Validate and canonicalize health-check settings, including after mutation."""
        from .healthcheck import validate_healthcheck

        self.healthcheck = validate_healthcheck(self.healthcheck)

    def all_tags(self) -> List[str]:
        """Return every full image reference this build is tagged with."""
        from .tags import resolve_tags

        return resolve_tags(self.tag, self.tags, self.semver_tags, self.latest_tag)

    def has_exposed_ports(self) -> bool:
        """Return whether ports were explicitly configured or detected."""
        return _ports_configured(self.exposed_ports)

    def validate_git_tag(self) -> None:
        """Check that the Git state used to configure this build has not changed."""
        if not self.tag_from_git:
            return
        from .registry_client import parse_image_reference
        from .tags import GitTagError, git_tag_snapshot

        snapshot = git_tag_snapshot(self.context_dir, self.git_fallback, self.allow_dirty)
        if snapshot != self._git_tag_snapshot:
            raise GitTagError(
                "Git context, HEAD or exact tag changed after configuration; "
                "create a fresh build configuration."
            )
        if parse_image_reference(self.tag)[2] != snapshot[2]:
            raise GitTagError("The Git-derived primary image tag changed after configuration.")

    def validate_git_tag_reference(self, *, check_head: bool) -> None:
        """Check the build's selected Git tag before publishing its image."""
        if not self.tag_from_git:
            return
        from .registry_client import parse_image_reference
        from .tags import GitTagError, validate_git_tag_reference

        snapshot = self._git_tag_snapshot
        if snapshot is None or parse_image_reference(self.tag)[2] != snapshot[2]:
            raise GitTagError("The Git-derived primary image tag changed after configuration.")
        validate_git_tag_reference(snapshot, check_head=check_head)

    def validate_git_worktree(self, generated_paths) -> None:
        """Check for source changes while allowing untracked build artifacts."""
        if not self.tag_from_git:
            return
        from pathlib import Path
        from .tags import _validate_worktree_status

        _validate_worktree_status(Path(self.context_dir), self.allow_dirty, generated_paths)
