"""Offline container structure tests for an OCI image layout.

Configs use the container-structure-test (CST) ``schemaVersion: "2.0.0"`` format.
Only checks that need no container runtime are supported: ``metadataTest``,
``fileExistenceTests`` and ``fileContentTests``. Every layout blob is verified
first, then the layers are merged once and tests read that merged filesystem.
Nothing is extracted to, or read from, the host filesystem besides the layout.
"""
import importlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .image_validation import _reject_json_constant, _unique_json_object, _VerifiedLayout
from .layer_inspect import (
    Entry,
    Filesystem,
    LayerInspectionError,
    LayerReport,
    _resolve_merged_path,
    merge_layers,
    read_merged_file,
)

SCHEMA_VERSION = "2.0.0"
MAX_CONFIG_BYTES = 1024 * 1024
MAX_TESTS = 1_000
MAX_PATTERN_LENGTH = 1_024
MAX_CONTENT_BYTES = 16 * 1024 * 1024
YAML_HINT = 'YAML configs need the optional parser: pip install "pycontainer-build[yaml]"'

TEST_LISTS = ("fileExistenceTests", "fileContentTests")
TOP_LEVEL_KEYS = {"schemaVersion", "metadataTest", *TEST_LISTS}
UNSUPPORTED_TESTS = {
    "commandTests": "requires a container runtime; not supported offline",
    "licenseTests": "are not supported",
}
METADATA_KEYS = {"env", "labels", "entrypoint", "cmd", "workdir", "user", "exposedPorts", "unexposedPorts"}
EXISTENCE_KEYS = {"name", "path", "shouldExist", "permissions", "uid", "gid", "isExecutableBy"}
CONTENT_KEYS = {"name", "path", "expectedContents", "excludedContents"}
PAIR_KEYS = {"key", "value", "isRegex"}
EXECUTABLE_BITS = {"owner": 0o100, "group": 0o010, "other": 0o001, "any": 0o111}


class StructureTestConfigError(ValueError):
    """Raised when a structure-test config is unreadable, unsupported or invalid."""


@dataclass
class _Test:
    kind: str
    name: str
    spec: Dict[str, Any]
    path: str = ""
    patterns: Dict[str, List[re.Pattern]] = field(default_factory=dict)


@dataclass
class _Image:
    digest: str
    platform: str
    runtime: Dict[str, Any]
    layers: List[Tuple[Path, str]]
    fs: Filesystem


def _safe(text: str) -> str:
    return text if text.isprintable() else json.dumps(text, ensure_ascii=True)[1:-1]


# --- config parsing ---------------------------------------------------------


def _read_config(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise StructureTestConfigError(f"Config {str(path)!r} is missing or not a regular file.")
    with path.open("rb") as source:
        data = source.read(MAX_CONFIG_BYTES + 1)
    if len(data) > MAX_CONFIG_BYTES:
        raise StructureTestConfigError(f"Config {str(path)!r} exceeds the {MAX_CONFIG_BYTES}-byte limit.")
    return data


def _parse_json(data: bytes, where: str):
    try:
        return json.loads(data, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise StructureTestConfigError(f"{where} is not valid JSON: {error}") from None


def _plain_yaml_loader(yaml):
    """Build a SafeLoader that only yields the shapes JSON can express."""

    class PlainLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            event = self.peek_event()
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
                raise yaml.YAMLError("anchors and aliases are not supported")
            if getattr(event, "tag", None) is not None:
                raise yaml.YAMLError(f"explicit tag {event.tag!r} is not supported")
            return super().compose_node(parent, index)

        def construct_mapping(self, node, deep=False):
            seen = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    raise yaml.YAMLError("merge keys are not supported")
                key = self.construct_object(key_node, deep=True)
                if not isinstance(key, str):
                    raise yaml.YAMLError(f"mapping key {key!r} is not a string")
                if key in seen:
                    raise yaml.YAMLError(f"duplicate mapping key {key!r}")
                seen.add(key)
            return super().construct_mapping(node, deep=deep)

    return PlainLoader


def _check_plain(value, where: str) -> None:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, float) and not math.isfinite(item):
            raise StructureTestConfigError(f"{where} contains a non-finite number.")
        elif item is not None and not isinstance(item, (str, int, float)):
            raise StructureTestConfigError(
                f"{where} contains a {type(item).__name__} value; quote it as a string."
            )


def _parse_yaml(data: bytes, where: str):
    try:
        yaml = importlib.import_module("yaml")
    except ImportError:
        raise StructureTestConfigError(f"{where}: {YAML_HINT}") from None
    try:
        result = yaml.load(data, Loader=_plain_yaml_loader(yaml))
    except RecursionError:
        raise StructureTestConfigError(f"{where} is nested too deeply.") from None
    except yaml.YAMLError as error:
        problem = getattr(error, "problem", None) or str(error)
        raise StructureTestConfigError(f"{where} is not valid YAML: {problem}") from None
    _check_plain(result, where)
    return result


def _string(value, where: str, *, empty: bool = True) -> str:
    if not isinstance(value, str) or (not empty and not value):
        raise StructureTestConfigError(f"{where} must be a{'' if empty else ' non-empty'} string.")
    return value


def _string_list(value, where: str) -> List[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise StructureTestConfigError(f"{where} must be a list of strings.")
    return value


def _pattern(value, where: str) -> re.Pattern:
    _string(value, where)
    if len(value) > MAX_PATTERN_LENGTH:
        raise StructureTestConfigError(f"{where} exceeds {MAX_PATTERN_LENGTH} characters.")
    try:
        return re.compile(value)
    except (re.error, RecursionError, OverflowError) as error:
        raise StructureTestConfigError(f"{where} is not a valid Python regular expression: {error}") from None


def _image_path(value, where: str) -> str:
    """Return a root-relative path, normalized lexically, or raise for unsafe input."""
    _string(value, where, empty=False)
    if "\x00" in value:
        raise StructureTestConfigError(f"{where} contains a NUL byte.")
    if not value.startswith("/"):
        raise StructureTestConfigError(f"{where} must be an absolute image path.")
    parts: List[str] = []
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                raise StructureTestConfigError(f"{where} escapes the image root.")
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def _object(value, where: str, allowed: set) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise StructureTestConfigError(f"{where} must be a mapping.")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise StructureTestConfigError(
            f"{where} has unsupported field(s): {', '.join(_safe(key) for key in unknown)}."
        )
    return value


def _named(item, where: str, index: int, allowed: set) -> Tuple[str, Dict[str, Any]]:
    label = f"{where}[{index}]"
    if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]:
        label = f"{where} {_safe(item['name'])!r}"
    spec = _object(item, label, allowed)
    _string(spec.get("name"), f"{label} name", empty=False)
    return label, spec


def _metadata_test(value, where: str) -> _Test:
    label = f"{where} metadataTest"
    spec = _object(value, label, METADATA_KEYS)
    patterns: Dict[str, List[re.Pattern]] = {}
    for key in ("env", "labels"):
        if key not in spec:
            continue
        if not isinstance(spec[key], list):
            raise StructureTestConfigError(f"{label} {key} must be a list.")
        for index, pair in enumerate(spec[key]):
            pair_where = f"{label} {key}[{index}]"
            _object(pair, pair_where, PAIR_KEYS)
            _string(pair.get("key"), f"{pair_where} key", empty=False)
            _string(pair.get("value"), f"{pair_where} value")
            regex = pair.get("isRegex", False)
            if not isinstance(regex, bool):
                raise StructureTestConfigError(f"{pair_where} isRegex must be a boolean.")
            if regex:
                patterns.setdefault(key, []).append(_pattern(pair["value"], f"{pair_where} value"))
    for key in ("entrypoint", "cmd", "exposedPorts", "unexposedPorts"):
        if key in spec:
            _string_list(spec[key], f"{label} {key}")
    for key in ("workdir", "user"):
        if key in spec:
            _string(spec[key], f"{label} {key}")
    return _Test("metadata", "Metadata Test", spec, patterns=patterns)


def _existence_test(item, where: str, index: int) -> _Test:
    label, spec = _named(item, f"{where} fileExistenceTests", index, EXISTENCE_KEYS)
    path = _image_path(spec.get("path"), f"{label} path")
    if not isinstance(spec.get("shouldExist"), bool):
        raise StructureTestConfigError(f"{label} shouldExist is required and must be a boolean.")
    if "permissions" in spec:
        _string(spec["permissions"], f"{label} permissions", empty=False)
    for key in ("uid", "gid"):
        if key in spec and (type(spec[key]) is not int or spec[key] < 0):
            raise StructureTestConfigError(f"{label} {key} must be a non-negative integer.")
    if "isExecutableBy" in spec and spec["isExecutableBy"] not in EXECUTABLE_BITS:
        raise StructureTestConfigError(
            f"{label} isExecutableBy must be one of {', '.join(EXECUTABLE_BITS)}."
        )
    checks = sorted({"permissions", "uid", "gid", "isExecutableBy"} & set(spec))
    if checks and not spec["shouldExist"]:
        raise StructureTestConfigError(f"{label} sets {', '.join(checks)} but shouldExist is false.")
    return _Test("fileExistence", spec["name"], spec, path)


def _content_test(item, where: str, index: int) -> _Test:
    label, spec = _named(item, f"{where} fileContentTests", index, CONTENT_KEYS)
    path = _image_path(spec.get("path"), f"{label} path")
    patterns = {}
    for key in ("expectedContents", "excludedContents"):
        values = _string_list(spec.get(key, []), f"{label} {key}")
        patterns[key] = [_pattern(value, f"{label} {key}[{i}]") for i, value in enumerate(values)]
    return _Test("fileContent", spec["name"], spec, path, patterns)


def _unsupported(config: Dict[str, Any], key: str, where: str) -> StructureTestConfigError:
    names = [
        _safe(item["name"]) for item in config[key]
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    ] if isinstance(config[key], list) else []
    named = f" ({', '.join(repr(name) for name in names[:5])})" if names else ""
    return StructureTestConfigError(f"{where}: {key}{named} {UNSUPPORTED_TESTS[key]}.")


def parse_config(config, where: str) -> List[_Test]:
    """Validate one parsed CST config and return its tests in evaluation order."""
    if not isinstance(config, dict):
        raise StructureTestConfigError(f"{where} must contain a mapping.")
    for key in UNSUPPORTED_TESTS:
        if key in config:
            raise _unsupported(config, key, where)
    unknown = sorted(set(config) - TOP_LEVEL_KEYS)
    if unknown:
        raise StructureTestConfigError(
            f"{where} has unsupported top-level key(s): {', '.join(_safe(key) for key in unknown)}."
        )
    version = config.get("schemaVersion")
    if version != SCHEMA_VERSION:
        raise StructureTestConfigError(
            f"{where} schemaVersion {_safe(json.dumps(version))} is not supported; use \"{SCHEMA_VERSION}\"."
        )
    for key in TEST_LISTS:
        if key in config and not isinstance(config[key], list):
            raise StructureTestConfigError(f"{where} {key} must be a list.")
    count = sum(len(config.get(key, [])) for key in TEST_LISTS) + ("metadataTest" in config)
    if count > MAX_TESTS:
        raise StructureTestConfigError(f"{where} defines {count} tests; the limit is {MAX_TESTS}.")
    tests = []
    if "metadataTest" in config:
        tests.append(_metadata_test(config["metadataTest"], where))
    tests.extend(_existence_test(item, where, i) for i, item in enumerate(config.get("fileExistenceTests", [])))
    tests.extend(_content_test(item, where, i) for i, item in enumerate(config.get("fileContentTests", [])))
    return tests


def load_config(path: Path) -> List[_Test]:
    where = f"Config {_safe(str(path))!r}"
    suffix = path.suffix.lower()
    if suffix not in (".json", ".yaml", ".yml"):
        raise StructureTestConfigError(f"{where} must end in .json, .yaml or .yml.")
    data = _read_config(path)
    parsed = _parse_json(data, where) if suffix == ".json" else _parse_yaml(data, where)
    return parse_config(parsed, where)


# --- image loading ----------------------------------------------------------


def load_image(output, tag: Optional[str] = None, platform: Optional[str] = None) -> _Image:
    """Verify every reachable layout blob, select one image and merge its layers."""
    layout = _VerifiedLayout(output)
    index, entries = layout.verify()
    digest, selected, runtime, _ = layout.select(index, entries, tag, platform)
    config, runtime, _, descriptors = layout.images[digest]
    diff_ids = config["rootfs"]["diff_ids"]
    layers = [(layout._blob_path(blob), media_type) for blob, _, media_type in descriptors]
    reports = [
        LayerReport(number, blob, media_type, size, diff_ids[number - 1])
        for number, (blob, size, media_type) in enumerate(descriptors, 1)
    ]
    fs = merge_layers(layers, reports=reports)
    return _Image(digest, "/".join(part for part in selected if part), runtime, layers, fs)


# --- evaluation -------------------------------------------------------------


def mode_string(entry: Entry) -> Optional[str]:
    """Format an entry like Go's os.FileMode.String(), which CST compares against."""
    mode, kind = entry.mode, entry.kind
    if mode is None:
        return None
    # Go's prefix letters, in Go's order: d L D p u g c t.
    flags = (
        ("d", kind == "dir"), ("L", kind == "symlink"), ("D", kind in ("char", "block")),
        ("p", kind == "fifo"), ("u", mode & 0o4000), ("g", mode & 0o2000),
        ("c", kind == "char"), ("t", mode & 0o1000),
    )
    prefix = "".join(letter for letter, present in flags if present) or "-"
    rwx = "".join(
        char if mode & (1 << (8 - position)) else "-"
        for position, char in enumerate("rwxrwxrwx")
    )
    return prefix + rwx


def _lstat(fs: Filesystem, path: str) -> Tuple[Optional[Entry], str]:
    """Look up ``path`` without following its final component, like lstat(2)."""
    if not path:
        return fs.root.entry, ""
    parent, _, name = path.rpartition("/")
    try:
        node = _resolve_merged_path(fs, parent) if parent else fs.root
    except LayerInspectionError as error:
        return None, str(error)
    child = (node.children or {}).get(name)
    return (child.entry, "") if child else (None, "")


def _existence(test: _Test, image: _Image) -> List[str]:
    spec, shown = test.spec, f"/{test.path}"
    entry, reason = _lstat(image.fs, test.path)
    if entry is None:
        if not spec["shouldExist"]:
            return []
        return [f"{shown} does not exist" + (f" ({reason})" if reason else "")]
    if not spec["shouldExist"]:
        return [f"{shown} exists but should not"]
    errors = []
    if "permissions" in spec:
        actual = mode_string(entry)
        if actual is None:
            errors.append(f"{shown} has no recorded mode (implicit directory)")
        elif actual != spec["permissions"]:
            errors.append(f"{shown} permissions are {actual}, expected {spec['permissions']}")
    for key in ("uid", "gid"):
        if key in spec and getattr(entry, key) != spec[key]:
            errors.append(f"{shown} {key} is {getattr(entry, key)}, expected {spec[key]}")
    if "isExecutableBy" in spec:
        who = spec["isExecutableBy"]
        if entry.mode is None or not entry.mode & EXECUTABLE_BITS[who]:
            errors.append(f"{shown} is not executable by {who}")
    return errors


def _content(test: _Test, image: _Image) -> List[str]:
    shown = f"/{test.path}"
    try:
        entry = _resolve_merged_path(image.fs, test.path).entry
    except LayerInspectionError as error:
        return [str(error)]
    if entry.kind == "dir":
        return [f"{shown} is a directory"]
    if entry.kind not in ("file", "hardlink") or entry.inode is None:
        return [f"{shown} is not a regular file"]
    if entry.inode.size > MAX_CONTENT_BYTES:
        return [f"{shown} is {entry.inode.size} bytes, exceeding the {MAX_CONTENT_BYTES}-byte content limit"]
    # Integrity failures while reading propagate: they invalidate the image, not one test.
    text = read_merged_file(image.layers, image.fs, test.path, MAX_CONTENT_BYTES).decode(
        "utf-8", "surrogateescape"
    )
    errors = [
        f"expected content matching {pattern.pattern!r} not found in {shown}"
        for pattern in test.patterns["expectedContents"] if not pattern.search(text)
    ]
    errors += [
        f"excluded content matching {pattern.pattern!r} found in {shown}"
        for pattern in test.patterns["excludedContents"] if pattern.search(text)
    ]
    return errors


def _pair_errors(kind: str, expected: Sequence[dict], actual: Dict[str, str], patterns) -> List[str]:
    compiled = iter(patterns)
    errors = []
    for pair in expected:
        key, value = pair["key"], pair["value"]
        pattern = next(compiled) if pair.get("isRegex") else None
        if key not in actual:
            errors.append(f"{kind} {key!r} is not set")
        elif pattern is not None and not pattern.search(actual[key]):
            errors.append(f"{kind} {key!r} is {actual[key]!r}, expected to match {value!r}")
        elif pattern is None and actual[key] != value:
            errors.append(f"{kind} {key!r} is {actual[key]!r}, expected {value!r}")
    return errors


def _ports(runtime: Dict[str, Any]) -> set:
    ports = set()
    for key in runtime.get("ExposedPorts") or {}:
        number, _, protocol = key.partition("/")
        ports.update({number, f"{number}/{protocol or 'tcp'}"})
    return ports


def _port_key(value: str) -> str:
    number, separator, protocol = value.partition("/")
    return f"{number}/{protocol.lower()}" if separator else number


def _metadata(test: _Test, image: _Image) -> List[str]:
    spec, runtime = test.spec, image.runtime
    errors: List[str] = []
    if "env" in spec:
        env = dict(item.partition("=")[::2] for item in runtime.get("Env") or [])
        errors += _pair_errors("env", spec["env"], env, test.patterns.get("env", []))
    if "labels" in spec:
        errors += _pair_errors("label", spec["labels"], runtime.get("Labels") or {}, test.patterns.get("labels", []))
    for key, field_name in (("entrypoint", "Entrypoint"), ("cmd", "Cmd")):
        actual = runtime.get(field_name) or []
        if key in spec and actual != spec[key]:
            errors.append(f"{key} is {json.dumps(actual)}, expected {json.dumps(spec[key])}")
    for key, field_name in (("workdir", "WorkingDir"), ("user", "User")):
        actual = runtime.get(field_name) or ""
        if key in spec and actual != spec[key]:
            errors.append(f"{key} is {actual!r}, expected {spec[key]!r}")
    ports = _ports(runtime)
    errors += [f"port {port} is not exposed" for port in spec.get("exposedPorts", []) if _port_key(port) not in ports]
    errors += [f"port {port} is exposed" for port in spec.get("unexposedPorts", []) if _port_key(port) in ports]
    return errors


EVALUATORS = {"metadata": _metadata, "fileExistence": _existence, "fileContent": _content}
PASS_MESSAGES = {
    "metadata": "image metadata matches",
    "fileExistence": "file existence and attributes match",
    "fileContent": "file contents match",
}


def run_tests(tests: Sequence[_Test], image: _Image) -> Dict[str, Any]:
    """Evaluate tests against one merged image and return the report."""
    results = []
    for test in tests:
        errors = EVALUATORS[test.kind](test, image)
        results.append({
            "name": test.name,
            "type": test.kind,
            "status": "fail" if errors else "pass",
            "message": "; ".join(errors) if errors else PASS_MESSAGES[test.kind],
        })
    failed = sum(result["status"] == "fail" for result in results)
    return {
        "image": image.digest,
        "platform": image.platform,
        "results": results,
        "summary": {"total": len(results), "passed": len(results) - failed, "failed": failed},
    }


def render_text(report: Dict[str, Any]) -> str:
    lines = [f"Image {report['image']} ({report['platform']})"]
    lines += [
        f"{result['status'].upper()} {_safe(result['name'])}: {_safe(result['message'])}"
        for result in report["results"]
    ]
    summary = report["summary"]
    lines.append(f"{summary['total']} tests: {summary['passed']} passed, {summary['failed']} failed.")
    return "\n".join(lines)


def exit_code(report: Dict[str, Any]) -> int:
    return int(bool(report["summary"]["failed"]))
