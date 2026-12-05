"""Read Poetry, Pipenv, PDM and uv lockfiles into hash-pinned requirements.

The selected lock is validated against its project manifest, evaluated for the
target image environment, and rendered as one ``--index-url`` requirements
set per recorded package index, each with ``name==version --hash=...`` lines
that the target-aware, wheel-only pip staging installs with ``--no-deps``.
"""
import hashlib
import io
import json
import re
import sys
import tokenize
import tomllib
from dataclasses import dataclass, field, replace
from importlib import metadata
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

from .credentials import url_has_credentials
from ._venv_closure import (
    ClosureError as _MarkerStructureError,
    _canonical_extras,
    _walk as _walk_marker,
)
from .dependencies import _MARKER_MACHINES, _read_staged_distributions, validate_target_platform
from .fs_utils import context_file_path
from .registry_client import is_loopback_host

try:
    from packaging.markers import InvalidMarker, Marker, UndefinedComparison
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.utils import InvalidWheelFilename, parse_wheel_filename
    from packaging.version import InvalidVersion, Version
except ImportError:  # pragma: no cover - exercised when only pip is installed
    try:
        from pip._vendor.packaging.markers import InvalidMarker, Marker, UndefinedComparison
        from pip._vendor.packaging.requirements import InvalidRequirement, Requirement
        from pip._vendor.packaging.specifiers import InvalidSpecifier, SpecifierSet
        from pip._vendor.packaging.utils import InvalidWheelFilename, parse_wheel_filename
        from pip._vendor.packaging.version import InvalidVersion, Version
    except ImportError:
        Marker = Requirement = SpecifierSet = Version = parse_wheel_filename = None
        InvalidMarker = InvalidRequirement = InvalidSpecifier = InvalidVersion = UndefinedComparison = ValueError
        InvalidWheelFilename = ValueError


LOCKFILE_KINDS = {
    "poetry.lock": "poetry",
    "Pipfile.lock": "pipenv",
    "pdm.lock": "pdm",
    "uv.lock": "uv",
}
MAX_LOCKFILE_BYTES = 16 * 1024 * 1024
PYPI_INDEX = "https://pypi.org/simple"
_PYPI_INDEXES = {PYPI_INDEX, "https://pypi.python.org/simple"}
_PIPFILE_SECTIONS = {"source", "packages", "dev-packages", "requires", "scripts", "pipfile", "pipenv"}
_DEFAULT_PIPFILE_SOURCE = {"name": "pypi", "url": "https://pypi.org/simple", "verify_ssl": True}
_HASH_LENGTHS = {"sha256": 64, "sha384": 96, "sha512": 128}
_UNKNOWN_MARKER_VARIABLES = ("platform_release", "platform_version")
_PLACEHOLDER = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
_PIPFILE_MARKERS = {
    "implementation_name", "implementation_version", "os_name", "platform_machine",
    "platform_python_implementation", "platform_release", "platform_system", "platform_version",
    "python_full_version", "python_version", "sys_platform",
}


class LockfileError(ValueError):
    """The selected lockfile cannot be used for a reproducible target install."""


@dataclass(frozen=True)
class LockedFile:
    """A recorded wheel artifact; its URL is never shown in diagnostics."""
    filename: str
    url: str = field(repr=False)
    hash: str = ""


@dataclass(frozen=True)
class LockedPackage:
    name: str
    version: str
    hashes: Tuple[str, ...]
    index: Optional[str] = None  # None is the public PyPI index.
    # Recorded wheel URLs (PDM static_urls); installs use only these artifacts.
    files: Tuple[LockedFile, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class LockSelection:
    kind: str
    path: Path
    packages: Tuple[LockedPackage, ...]
    # Roots belong to the same parsed manifest that selected these packages.
    verification_roots: Optional[Tuple[Tuple[str, ...], str]] = field(default=None, repr=False)
    # Canonical (PEP 685) root-project extras that seeded the selection.
    root_extras: Tuple[str, ...] = ()
    static_urls: bool = False

    @property
    def index_urls(self) -> Tuple[str, ...]:
        """Recorded non-PyPI indexes, in first-use order."""
        return tuple(_ordered_unique(package.index for package in self.packages))

    def requirement_sets(self) -> Tuple[Tuple[str, str], ...]:
        """One ``(index, requirements text)`` per recorded source; each installs only from its index."""
        if self.static_urls:
            raise LockfileError(
                f"{self.path.name} records artifact URLs; install it from those artifacts, not an index."
            )
        groups: Dict[Optional[str], List[LockedPackage]] = {}
        for package in self.packages:
            groups.setdefault(package.index, []).append(package)
        result = []
        for index in sorted(groups, key=lambda value: value or ""):
            url = index or PYPI_INDEX
            lines = [f"# Generated by pycontainer from {self.path.name}; do not edit.", f"--index-url {url}"]
            parts = urlsplit(url)
            if parts.scheme == "http":
                lines.append(f"--trusted-host {parts.hostname}")
            for package in groups[index]:
                hashes = " ".join(f"--hash={value}" for value in package.hashes)
                lines.append(f"{package.name}=={package.version} {hashes}")
            result.append((url, "\n".join(lines) + "\n"))
        return tuple(result)


def canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def detect_lockfile(context_dir: Path) -> Optional[str]:
    """Return the single supported lockfile at the context root, if any."""
    found = sorted(name for name in LOCKFILE_KINDS if (Path(context_dir) / name).is_file())
    if len(found) > 1:
        raise LockfileError(
            f"Multiple lockfiles found ({', '.join(found)}); select one with "
            "--lockfile or [build].lockfile, or disable them with --no-lockfile."
        )
    return found[0] if found else None


def target_environment(
    os_name: str, arch: str, python_version: str, python_full_version: Optional[str],
    *, variant: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """Marker values for the target image; unknown values stay ``None``."""
    try:
        validate_target_platform(os_name, arch, variant)
    except ValueError as exc:
        raise LockfileError(str(exc)) from exc
    return {
        "implementation_name": "cpython",
        "implementation_version": python_full_version,
        "os_name": "posix",
        "platform_machine": _MARKER_MACHINES[arch],
        "platform_python_implementation": "CPython",
        "platform_release": None,
        "platform_system": "Linux",
        "platform_version": None,
        "python_full_version": python_full_version,
        "python_version": python_version,
        "sys_platform": "linux",
    }


def load_lockfile(
    context_dir: Path, relative: Path, environment: Dict[str, Optional[str]],
    *, root_extras: Sequence[str] = (), allow_pdm_filename_only: bool = False,
) -> LockSelection:
    """Validate a lock against its manifest and select the target's packages."""
    path, kind, reader = _lock_reader(context_dir, relative)
    _require_extras_support(kind, root_extras)
    full_version = environment.get("python_full_version")
    if (
        full_version is None
        or not re.fullmatch(r"\d+\.\d+\.\d+", full_version)
        or full_version.rsplit(".", 1)[0] != environment.get("python_version")
    ):
        raise LockfileError(
            "Lockfile staging needs a consistent, final full target Python version; use a base image "
            "with PYTHON_VERSION=<major>.<minor>.<patch> metadata."
        )
    manifest_name = "Pipfile" if kind == "pipenv" else "pyproject.toml"
    manifest = _read_toml(_manifest(path, manifest_name, context_dir))
    extras = validate_root_extras(manifest, root_extras)
    reader_options = (
        {"allow_pdm_filename_only": allow_pdm_filename_only} if kind == "pdm" else {}
    )
    if extras:
        packages = reader(path, environment, context_dir, manifest, root_extras=extras, **reader_options)
    else:
        packages = reader(path, environment, context_dir, manifest, **reader_options)
    roots = _verification_roots_from_manifest(kind, manifest, environment, extras)
    # Decided by the lock strategy, not the target's selection, so an empty selection still
    # bypasses the dependency cache.
    static_urls = kind == "pdm" and "static_urls" in _read_toml(path).get("metadata", {}).get("strategy", [])
    return LockSelection(
        kind, Path(relative), _finalize(packages, path.name), roots,
        root_extras=extras, static_urls=static_urls,
    )


def preflight_lockfile(
    context_dir: Path, relative: Path, *, root_extras: Sequence[str] = (),
    allow_pdm_filename_only: bool = False,
) -> bool:
    """Check locally verifiable freshness before a dry run, without a target image."""
    path, kind, reader = _lock_reader(context_dir, relative)
    _require_extras_support(kind, root_extras)
    if root_extras:
        manifest = _read_toml(_manifest(path, "pyproject.toml", context_dir))
        reader(path, None, context_dir, manifest, root_extras=validate_root_extras(manifest, root_extras))
    else:
        if kind == "pdm":
            reader(
                path, None, context_dir,
                allow_pdm_filename_only=allow_pdm_filename_only,
            )
        else:
            reader(path, None, context_dir)
    return (
        kind == "pdm"
        and allow_pdm_filename_only
        and "static_urls" not in _read_toml(path).get("metadata", {}).get("strategy", [])
    )


def _require_extras_support(kind: str, root_extras: Sequence[str]) -> None:
    if root_extras and kind != "uv":
        raise LockfileError(
            f"Root extras are supported only with uv.lock; the selected {kind} lockfile "
            "cannot stage them. Remove root_extras/--extra or use a uv.lock."
        )


def validate_root_extras(pyproject: dict, requested: Sequence[str]) -> Tuple[str, ...]:
    """Return the canonical requested extras after checking the root manifest declares them."""
    if not requested:
        return ()
    project = pyproject.get("project", {})
    if not isinstance(project, dict):
        raise LockfileError("Invalid [project] in pyproject.toml.")
    dynamic = project.get("dynamic", [])
    if isinstance(dynamic, list) and "optional-dependencies" in dynamic:
        raise LockfileError(
            "Root extras require static [project.optional-dependencies]; dynamic "
            "optional dependencies are unsupported."
        )
    optional = project.get("optional-dependencies", {})
    if not isinstance(optional, dict) or any(
        not isinstance(items, list) or any(not isinstance(item, str) for item in items)
        for items in optional.values()
    ):
        raise LockfileError("Invalid [project.optional-dependencies] in pyproject.toml.")
    declared: Dict[str, str] = {}
    for name in optional:
        canonical = canonical_name(name)
        if canonical in declared:
            raise LockfileError(
                f"pyproject.toml declares extras {declared[canonical]!r} and {name!r}, which "
                f"normalize to the same name {canonical!r}."
            )
        declared[canonical] = name
    extras = tuple(sorted({canonical_name(extra) for extra in requested}))
    unknown = [extra for extra in extras if extra not in declared]
    if unknown:
        available = ", ".join(sorted(declared)) or "none"
        raise LockfileError(
            f"Unknown root extra(s) {', '.join(unknown)}; pyproject.toml declares: {available}."
        )
    return extras


def _root_extra_requirements(pyproject: dict, extra: str) -> List[str]:
    optional = pyproject.get("project", {}).get("optional-dependencies", {})
    return [
        item for name, items in optional.items() if canonical_name(name) == extra for item in items
    ]


def _lock_reader(context_dir: Path, relative: Path):
    path = Path(context_dir) / relative
    kind = LOCKFILE_KINDS.get(path.name)
    if kind is None:
        raise LockfileError(
            f"Unsupported lockfile name {path.name!r}; expected one of: "
            f"{', '.join(sorted(LOCKFILE_KINDS))}."
        )
    if not path.is_file():
        raise LockfileError(f"Lockfile not found: {relative.as_posix()}")
    if not path.resolve().is_relative_to(Path(context_dir).resolve()):
        raise LockfileError(f"Lockfile must be inside the build context: {relative.as_posix()}")
    if path.stat().st_size > MAX_LOCKFILE_BYTES:
        raise LockfileError(f"Lockfile exceeds the {MAX_LOCKFILE_BYTES}-byte limit: {path.name}")
    if Marker is None:
        raise LockfileError("Lockfile staging requires pip in the Python interpreter running pycontainer.")
    reader = {"poetry": _load_poetry, "pipenv": _load_pipenv, "pdm": _load_pdm, "uv": _load_uv}[kind]
    return path, kind, reader


def _finalize(packages: Iterable[LockedPackage], source: str) -> Tuple[LockedPackage, ...]:
    selected: Dict[str, LockedPackage] = {}
    for package in packages:
        existing = selected.get(package.name)
        if existing and existing.version != package.version:
            raise LockfileError(
                f"{source} selects both {package.name} {existing.version} and "
                f"{package.version} for the target environment."
            )
        if existing and existing.index != package.index:
            raise LockfileError(
                f"{source} selects {package.name} {package.version} from more than one "
                "package index; relock so each package has a single source."
            )
        if existing:
            package = LockedPackage(
                package.name,
                package.version,
                tuple(sorted(set(existing.hashes) | set(package.hashes))),
                package.index,
                tuple(dict.fromkeys(existing.files + package.files)),
            )
        selected[package.name] = package
    return tuple(selected[name] for name in sorted(selected))


def _read_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise LockfileError(f"Unable to parse {path.name}: {exc}") from exc


def _manifest(lock_path: Path, name: str, context_dir: Path) -> Path:
    manifest = lock_path.parent / name
    try:
        context_file_path(context_dir, manifest)
    except ValueError as exc:
        raise LockfileError(str(exc)) from exc
    if not manifest.is_file():
        raise LockfileError(f"{lock_path.name} requires {name} next to it to verify the lock is current.")
    return manifest


def _stale(lock_name: str, command: str) -> LockfileError:
    return LockfileError(
        f"{lock_name} is out of date with its project manifest; run `{command}` and rebuild."
    )


def _marker_tokens(marker: str, source: str):
    try:
        return list(tokenize.generate_tokens(io.StringIO(marker).readline))
    except (tokenize.TokenError, IndentationError) as exc:
        raise LockfileError(f"Cannot parse environment marker in {source}: {marker!r}") from exc


def _marker_applies(
    marker: Optional[str], environment: Dict[str, Optional[str]], source: str, extra: str = ""
) -> bool:
    if marker is None or not str(marker).strip():
        return True
    try:
        parsed = Marker(str(marker))
    except InvalidMarker as exc:
        raise LockfileError(f"Invalid environment marker in {source}: {marker!r}") from exc
    names = set()
    try:
        _walk_marker(parsed._markers, names, set(), set())
        parsed._markers = _canonical_extras(parsed._markers, canonical_name)
    except (AttributeError, TypeError, _MarkerStructureError) as exc:
        raise LockfileError(f"Cannot inspect environment marker in {source}: {marker!r}") from exc
    unknown = names - set(environment) - {"extra"}
    if unknown:
        raise LockfileError(
            f"Cannot evaluate marker {str(parsed)!r} in {source}; "
            f"unknown target variables: {', '.join(sorted(unknown))}."
        )
    for variable, value in environment.items():
        if value is None and variable in names:
            raise LockfileError(
                f"Cannot evaluate marker {str(parsed)!r} in {source} for the target "
                f"image because {variable} is unknown."
            )
    values = {key: value or "" for key, value in environment.items()}
    values["extra"] = canonical_name(extra)
    try:
        return parsed.evaluate(values)
    except (InvalidSpecifier, InvalidVersion, UndefinedComparison) as exc:
        raise LockfileError(f"Cannot evaluate environment marker in {source}: {marker!r}") from exc


def _require_python(specifier: Optional[str], environment: Dict[str, Optional[str]], source: str) -> None:
    if not specifier:
        return
    try:
        allowed = SpecifierSet(specifier)
    except InvalidSpecifier as exc:
        raise LockfileError(f"Invalid requires-python {specifier!r} in {source}.") from exc
    version = environment["python_full_version"]
    if not allowed.contains(version, prereleases=True):
        raise LockfileError(
            f"{source} requires Python {specifier}, but the target image provides {version}."
        )


def _hashes(values: Iterable[str], source: str) -> Tuple[str, ...]:
    result = set()
    for value in values:
        algorithm, separator, digest = str(value).partition(":")
        algorithm = algorithm.lower()
        digest = digest.lower()
        if (
            not separator
            or _HASH_LENGTHS.get(algorithm) != len(digest)
            or not re.fullmatch(r"[0-9a-f]+", digest)
        ):
            raise LockfileError(f"Unsupported artifact hash {value!r} for {source}.")
        result.add(f"{algorithm}:{digest}")
    if not result:
        raise LockfileError(f"{source} has no artifact hashes; relock with hashes enabled.")
    return tuple(sorted(result))


def _index_url(url: str, source: str) -> Optional[str]:
    url = str(url)
    if any(ord(char) < 0x21 or ord(char) == 0x7F for char in url):
        raise LockfileError(f"Package index URL for {source} contains whitespace or control characters.")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.fragment:
        raise LockfileError(f"Unsupported package index URL for {source}.")
    userinfo = parts.netloc.rsplit("@", 1)[0].split(":", 1) if "@" in parts.netloc else []
    query_pairs = [pair.partition("=") for pair in parts.query.split("&") if pair]
    query_values = [value for _, _, value in query_pairs]
    if any("$" in name or "%24" in name.lower() for name, _, _ in query_pairs):
        raise LockfileError(
            f"Package index URL for {source} uses a placeholder in a query name; only "
            "credentials and query values may be ${VARIABLE} placeholders."
        )
    if url_has_credentials(url) or any(
        _PLACEHOLDER.sub("", part) for part in [*userinfo, *query_values]
    ):
        raise LockfileError(
            f"Package index URL for {source} contains literal credentials or query values; use "
            "${VARIABLE} placeholders, netrc or keyring instead."
        )
    if parts.scheme == "http" and (userinfo or query_values or _PLACEHOLDER.search(url)):
        raise LockfileError(f"Package index credentials for {source} require HTTPS.")
    if parts.scheme == "http" and not is_loopback_host(parts.hostname):
        # pip would send matching netrc credentials over plain HTTP.
        raise LockfileError(
            f"Package index for {source} requires HTTPS; plain HTTP is accepted only for loopback hosts."
        )
    location = parts.netloc.rsplit("@", 1)[-1] + parts.path
    if "$" in location or "%24" in location.lower():
        raise LockfileError(
            f"Package index URL for {source} uses a placeholder in its host or path; only "
            "credentials and query values may be ${VARIABLE} placeholders."
        )
    normalized = url.rstrip("/")
    return None if normalized.lower() in _PYPI_INDEXES else normalized


def _package(name: str, version, hashes, source: str, index: Optional[str] = None) -> LockedPackage:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name):
        raise LockfileError(f"{source} has an invalid package name: {name!r}.")
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9.!+_-]+", version):
        raise LockfileError(f"{source} has no exact registry version for {name}.")
    return LockedPackage(canonical_name(name), version, _hashes(hashes, f"{name} {version}"), index)


def _ordered_unique(values: Iterable[Optional[str]]) -> List[str]:
    return list(dict.fromkeys(value for value in values if value))


# --- Poetry ---------------------------------------------------------------

_POETRY_PROJECT_KEYS = ("requires-python", "dependencies", "optional-dependencies")
_POETRY_KEYS = ("dependencies", "source", "extras", "dev-dependencies", "group")
_POETRY_LEGACY_KEYS = ("dependencies", "source", "extras", "dev-dependencies")


def poetry_content_hash(pyproject: dict, *, with_dependency_groups: bool = True) -> str:
    """Poetry 2.x ``Locker._get_content_hash`` over the relevant pyproject data."""
    project = pyproject.get("project", {})
    groups = pyproject.get("dependency-groups", {}) if with_dependency_groups else {}
    poetry = pyproject.get("tool", {}).get("poetry", {})
    relevant_project = {key: project[key] for key in _POETRY_PROJECT_KEYS if project.get(key) is not None}
    relevant_poetry = {}
    for key in _POETRY_KEYS:
        value = poetry.get(key)
        if value is None and (key not in _POETRY_LEGACY_KEYS or relevant_project or groups):
            continue
        relevant_poetry[key] = value
    relevant = {}
    if relevant_project:
        relevant["project"] = relevant_project
    if groups:
        relevant["dependency-groups"] = groups
    if relevant:
        relevant["tool"] = {"poetry": relevant_poetry}
    else:
        relevant = relevant_poetry
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()


def _poetry_specifier(value, kind: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LockfileError(f"poetry.lock has no valid {kind} constraint; relock with Poetry.")
    specifier = value.strip()
    if specifier == "*":
        return ""
    match = re.fullmatch(r"([\^~])\s*(\d+(?:\.\d+){0,2})", specifier)
    if match:
        try:
            parts = [int(part) for part in match.group(2).split(".")]
        except ValueError as exc:
            raise LockfileError(f"Invalid Poetry {kind} constraint {value!r}.") from exc
        if match.group(1) == "^":
            pivot = next((index for index, part in enumerate(parts) if part), len(parts) - 1)
        else:
            pivot = min(1, len(parts) - 1)
        upper = parts[:pivot] + [parts[pivot] + 1]
        specifier = f">={match.group(2)},<{'.'.join(str(part) for part in upper)}"
    elif re.fullmatch(r"[0-9][A-Za-z0-9.!+_-]*(?:\.\*)?", specifier):
        specifier = "==" + specifier
    try:
        SpecifierSet(specifier)
    except InvalidSpecifier as exc:
        raise LockfileError(
            f"Unsupported Poetry {kind} constraint {value!r}; use a PEP 440 range, "
            "exact or wildcard version, or a single caret or tilde constraint and relock."
        ) from exc
    return specifier


def _poetry_dependency_options(value, source: str):
    options = value if isinstance(value, list) else [value]
    if not options:
        raise LockfileError(f"Invalid Poetry dependency in {source}.")
    for option in options:
        if isinstance(option, str):
            yield {"version": option}
        elif isinstance(option, dict):
            yield option
        else:
            raise LockfileError(f"Invalid Poetry dependency in {source}.")


def _poetry_option_applies(option: dict, environment, source: str, extra: str = "") -> bool:
    marker = option.get("markers")
    if option.get("optional") and (not extra or not marker):
        return False
    if not _marker_applies(marker, environment, source, extra):
        return False
    if option.get("optional"):
        names = {
            token.string for token in _marker_tokens(str(Marker(str(marker))), source)
            if token.type == tokenize.NAME
        }
        if "extra" not in names:
            return False
    python = option.get("python")
    if python is not None and not SpecifierSet(_poetry_specifier(python, "Python")).contains(
        environment["python_full_version"], prereleases=True
    ):
        return False
    platform = option.get("platform")
    if platform is not None:
        if not isinstance(platform, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", platform):
            raise LockfileError(f"Unsupported Poetry platform constraint in {source}: {platform!r}.")
        if platform != environment["sys_platform"]:
            return False
    return True


def _check_poetry_complete(pyproject: dict, entries: List[dict], environment) -> None:
    by_name: Dict[str, List[Tuple[int, dict]]] = {}
    for index, entry in enumerate(entries):
        by_name.setdefault(canonical_name(entry["name"]), []).append((index, entry))
    pending = [(index, "") for index in range(len(entries))]
    visited = set()

    def require(name, specifier, extras, source):
        name = canonical_name(name)
        try:
            candidates = [
                (index, entry) for index, entry in by_name.get(name, [])
                if specifier.contains(entry["version"], prereleases=True)
            ]
        except InvalidVersion as exc:
            raise LockfileError(f"poetry.lock package {name} has an invalid version.") from exc
        if not candidates:
            raise LockfileError(
                f"poetry.lock does not lock {name}{specifier} for the target required by {source}; "
                "run `poetry lock`."
            )
        for extra in extras:
            if not isinstance(extra, str) or not extra:
                raise LockfileError(f"Invalid Poetry dependency extra in {source}.")
            pending.extend((index, canonical_name(extra)) for index, _ in candidates)

    def require_pep508(text, source, extra=""):
        if not isinstance(text, str):
            raise LockfileError(f"Invalid requirement in {source}: {text!r}")
        try:
            requirement = Requirement(text)
        except InvalidRequirement as exc:
            raise LockfileError(f"Invalid requirement in {source}: {text!r}") from exc
        marker = str(requirement.marker) if requirement.marker else None
        if not _marker_applies(marker, environment, source, extra):
            return
        if requirement.url:
            raise LockfileError(f"Direct URL requirement {requirement.name} in {source} is unsupported.")
        require(requirement.name, requirement.specifier, requirement.extras, source)

    def require_poetry(name, option, source, extra=""):
        if not _poetry_option_applies(option, environment, source, extra):
            return
        unsupported = set(option) - {
            "version", "markers", "python", "platform", "optional", "extras", "source", "allow-prereleases"
        }
        if unsupported:
            raise LockfileError(f"Unsupported Poetry dependency option {sorted(unsupported)[0]!r} in {source}.")
        extras = option.get("extras", [])
        if not isinstance(extras, list):
            raise LockfileError(f"Invalid Poetry dependency extras in {source}.")
        specifier = SpecifierSet(_poetry_specifier(option.get("version", "*"), f"dependency {name}"))
        require(name, specifier, extras, source)

    for text in pyproject.get("project", {}).get("dependencies", []):
        require_pep508(text, "pyproject.toml")
    legacy = pyproject.get("tool", {}).get("poetry", {}).get("dependencies", {})
    if not isinstance(legacy, dict):
        raise LockfileError("Invalid Poetry dependencies in pyproject.toml.")
    for name, definition in legacy.items():
        if name.lower() == "python":
            continue
        for option in _poetry_dependency_options(definition, "pyproject.toml"):
            require_poetry(name, option, "pyproject.toml")

    while pending:
        index, extra = pending.pop()
        if (index, extra) in visited:
            continue
        visited.add((index, extra))
        entry = entries[index]
        source = f"poetry.lock package {entry['name']}"
        dependencies = entry.get("dependencies", {})
        if not isinstance(dependencies, dict):
            raise LockfileError(f"Invalid Poetry dependencies in {source}.")
        for name, definition in dependencies.items():
            for option in _poetry_dependency_options(definition, source):
                require_poetry(name, option, source, extra)
        if extra:
            extra_table = entry.get("extras", {})
            if not isinstance(extra_table, dict):
                raise LockfileError(f"Invalid Poetry extras in {source}.")
            for name, requirements in extra_table.items():
                if canonical_name(name) == extra:
                    if not isinstance(requirements, list):
                        raise LockfileError(f"Invalid Poetry extra {name!r} in {source}.")
                    for text in requirements:
                        require_pep508(text, source, extra)


def _load_poetry(path: Path, environment, context_dir: Path, manifest=None):
    lock = _read_toml(path)
    pyproject = manifest if manifest is not None else _read_toml(
        _manifest(path, "pyproject.toml", context_dir)
    )
    metadata = lock.get("metadata", {})
    version = str(metadata.get("lock-version", ""))
    match = re.fullmatch(r"(\d+)\.(\d+)", version)
    if not match or int(match.group(1)) != 2 or int(match.group(2)) < 1:
        raise LockfileError(
            f"poetry.lock lock-version {version or '<missing>'} is unsupported; "
            "relock with Poetry 2.0 or newer (lock-version 2.1)."
        )
    expected = metadata.get("content-hash")
    fresh = expected == poetry_content_hash(pyproject)
    if not fresh:
        header = path.read_text(encoding="utf-8").split("\n", 1)[0]
        generated = re.search(r"Poetry (\d+)\.(\d+)", header)
        if generated and (int(generated.group(1)), int(generated.group(2))) < (2, 3):
            fresh = expected == poetry_content_hash(pyproject, with_dependency_groups=False)
    if not fresh:
        raise _stale("poetry.lock", "poetry lock")
    constraints = [_poetry_specifier(metadata.get("python-versions"), "Python")]
    legacy = pyproject.get("tool", {}).get("poetry", {}).get("dependencies", {})
    if not isinstance(legacy, dict):
        raise LockfileError("Invalid Poetry dependencies in pyproject.toml.")
    legacy_python = legacy.get("python")
    if legacy_python is not None:
        constraints.append(_poetry_specifier(legacy_python, "Python"))
    if environment is None:
        return []
    _require_python(pyproject.get("project", {}).get("requires-python"), environment, "pyproject.toml")
    for constraint in constraints:
        _require_python(constraint, environment, "poetry.lock")
    declared, pypi_enabled = _poetry_sources(pyproject)

    packages, selected_entries = [], []
    for entry in lock.get("package", []):
        name = entry.get("name", "<unnamed>")
        if "main" not in entry.get("groups", []):
            continue
        markers = entry.get("markers")
        marker = markers.get("main") if isinstance(markers, dict) else markers
        if not _marker_applies(marker, environment, f"poetry.lock package {name}"):
            continue
        if not isinstance(entry.get("name"), str) or not entry["name"]:
            raise LockfileError("poetry.lock has a package without a valid name.")
        _require_python(
            _poetry_specifier(entry.get("python-versions"), "Python"),
            environment, f"poetry.lock package {name}",
        )
        source = entry.get("source")
        index = None
        if source:
            if source.get("type") != "legacy":
                raise LockfileError(
                    f"poetry.lock package {name} uses an unsupported {source.get('type')} "
                    "source; only registry packages are supported."
                )
            index = _index_url(source.get("url", ""), f"poetry.lock package {name}")
            if index not in declared:
                raise _stale("poetry.lock", "poetry lock")
        elif not pypi_enabled:
            raise LockfileError(
                f"poetry.lock package {name} records no source, but PyPI is not a configured "
                "Poetry source; relock so its package index is recorded."
            )
        packages.append(
            _package(
                name, entry.get("version"), [item.get("hash") for item in entry.get("files", [])],
                "poetry.lock", index,
            )
        )
        selected_entries.append(entry)
    _check_poetry_complete(pyproject, selected_entries, environment)
    return packages


def _poetry_sources(pyproject: dict) -> Tuple[set, bool]:
    """Declared Poetry source URLs and whether the implicit PyPI source is enabled."""
    sources = pyproject.get("tool", {}).get("poetry", {}).get("source", [])
    declared = {
        _index_url(source.get("url", ""), f"Poetry source {source.get('name', '')}")
        for source in sources
        if source.get("url")
    }
    explicit_pypi = any(
        str(source.get("name", "")).lower() == "pypi" and not source.get("url") for source in sources
    )
    primary = any(source.get("priority", "primary") in {"primary", "default"} for source in sources if source.get("url"))
    return declared, explicit_pypi or not primary


# --- Pipenv ---------------------------------------------------------------

def _parse_requirement(text: str, source: str, *, allow_url: bool = False):
    try:
        requirement = Requirement(text)
    except (InvalidRequirement, TypeError) as exc:
        raise LockfileError(f"Invalid requirement in {source}: {text!r}.") from exc
    if requirement.url and not allow_url:
        raise LockfileError(f"Direct URL requirement {requirement.name} in {source} is unsupported.")
    return requirement


def _pipfile_requirements(pipfile: dict) -> List:
    declarations = pipfile.get("packages", {})
    if not isinstance(declarations, dict):
        raise LockfileError("Invalid [packages] in Pipfile.")
    roots = []
    for name, declaration in declarations.items():
        if isinstance(declaration, str):
            version, extras, markers = declaration, [], []
        elif isinstance(declaration, dict):
            unsupported = set(declaration) - {"version", "extras", "markers", "index"} - _PIPFILE_MARKERS
            if unsupported:
                raise LockfileError(
                    f"Unsupported Pipfile dependency option {sorted(unsupported)[0]!r} for {name}."
                )
            version = declaration.get("version", "*")
            extras = declaration.get("extras", [])
            markers = []
            if declaration.get("markers"):
                markers.append(f"({declaration['markers']})")
            for variable in sorted(_PIPFILE_MARKERS & set(declaration)):
                expression = declaration[variable]
                if not isinstance(expression, str):
                    raise LockfileError(f"Invalid Pipfile marker for {name}: {variable}.")
                markers.append(f"({variable} {expression})")
        else:
            raise LockfileError(f"Invalid Pipfile dependency {name!r}.")
        if not isinstance(version, str) or not isinstance(extras, list) or any(
            not isinstance(extra, str) or not extra for extra in extras
        ):
            raise LockfileError(f"Invalid Pipfile dependency {name!r}.")
        extra_text = f"[{','.join(extras)}]" if extras else ""
        marker_text = f"; {' and '.join(markers)}" if markers else ""
        roots.append(_parse_requirement(
            f"{name}{extra_text}{'' if version == '*' else version}{marker_text}", "Pipfile"
        ))
    return roots


def _project_requirements(pyproject: dict, source: str, *, allow_dynamic: bool = False) -> List:
    project = pyproject.get("project", {})
    if not isinstance(project, dict):
        raise LockfileError(f"Invalid [project] in {source}.")
    dynamic = project.get("dynamic", [])
    if not isinstance(dynamic, list) or any(not isinstance(item, str) for item in dynamic):
        raise LockfileError(f"Invalid dynamic project metadata in {source}.")
    if "dependencies" in dynamic and not allow_dynamic:
        raise LockfileError(f"Dynamic dependencies are unsupported for {source}; declare them explicitly.")
    dependencies = project.get("dependencies", [])
    if not isinstance(dependencies, list) or any(not isinstance(item, str) for item in dependencies):
        raise LockfileError(f"Invalid project dependencies in {source}.")
    return [_parse_requirement(item, source) for item in dependencies]


def _poetry_legacy_requirements(pyproject: dict, environment) -> List:
    legacy = pyproject.get("tool", {}).get("poetry", {}).get("dependencies", {})
    if not isinstance(legacy, dict):
        raise LockfileError("Invalid Poetry dependencies in pyproject.toml.")
    if "dependencies" in pyproject.get("project", {}).get("dynamic", []) and not any(
        name.lower() != "python" for name in legacy
    ):
        raise LockfileError("Dynamic Poetry dependencies must be declared in tool.poetry.dependencies.")
    roots = []
    for name, definition in legacy.items():
        if name.lower() == "python":
            continue
        for option in _poetry_dependency_options(definition, "pyproject.toml"):
            if not _poetry_option_applies(option, environment, "pyproject.toml"):
                continue
            extras = option.get("extras", [])
            if not isinstance(extras, list) or any(not isinstance(extra, str) or not extra for extra in extras):
                raise LockfileError(f"Invalid Poetry dependency extras for {name} in pyproject.toml.")
            extra_text = f"[{','.join(extras)}]" if extras else ""
            version = _poetry_specifier(option.get("version", "*"), f"dependency {name}")
            roots.append(_parse_requirement(f"{name}{extra_text}{version}", "pyproject.toml"))
    return roots


def _check_locked_requirement(requirement, packages, environment, source, lock_name, extras=("",)):
    marker = str(requirement.marker) if requirement.marker else None
    if not any(_marker_applies(marker, environment, source, extra) for extra in extras):
        return
    name = canonical_name(requirement.name)
    try:
        matches = [
            package for package in packages.get(name, ())
            if requirement.specifier.contains(package.version, prereleases=True)
        ]
    except InvalidVersion as exc:
        raise LockfileError(f"{lock_name} has an invalid locked version for {name}.") from exc
    if not matches:
        raise LockfileError(
            f"{lock_name} does not lock {requirement} for the target required by {source}; relock."
        )


def _packages_by_name(packages: Iterable[LockedPackage]) -> Dict[str, List[LockedPackage]]:
    result: Dict[str, List[LockedPackage]] = {}
    for package in packages:
        result.setdefault(package.name, []).append(package)
    return result


def pipfile_hash(pipfile: dict) -> str:
    """Pipenv (plette) ``Pipfile.get_hash`` over the parsed Pipfile."""
    data = {
        "_meta": {
            "sources": pipfile.get("source", [_DEFAULT_PIPFILE_SOURCE]),
            "requires": pipfile.get("requires", {}),
        },
        "default": pipfile.get("packages", {}),
        "develop": pipfile.get("dev-packages", {}),
    }
    for category, values in pipfile.items():
        if category not in _PIPFILE_SECTIONS and category not in ("default", "develop"):
            data[category] = values
    content = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _load_pipenv(path: Path, environment, context_dir: Path, manifest=None):
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise LockfileError(f"Unable to parse Pipfile.lock: {exc}") from exc
    pipfile = manifest if manifest is not None else _read_toml(
        _manifest(path, "Pipfile", context_dir)
    )
    meta = lock.get("_meta", {})
    if meta.get("pipfile-spec") != 6:
        raise LockfileError("Pipfile.lock pipfile-spec is unsupported; relock with a current Pipenv.")
    if meta.get("hash", {}).get("sha256") != pipfile_hash(pipfile):
        raise _stale("Pipfile.lock", "pipenv lock")
    if environment is None:
        return []
    requires = meta.get("requires", {})
    if requires.get("python_version") and requires["python_version"] != environment["python_version"]:
        raise LockfileError(
            f"Pipfile.lock requires Python {requires['python_version']}, but the target "
            f"image provides {environment['python_full_version']}."
        )
    if requires.get("python_full_version") and requires["python_full_version"] != environment["python_full_version"]:
        raise LockfileError(
            f"Pipfile.lock requires Python {requires['python_full_version']}, but the target "
            f"image provides {environment['python_full_version']}."
        )
    source_entries = meta.get("sources", [])
    if not isinstance(source_entries, list) or any(not isinstance(source, dict) for source in source_entries):
        raise LockfileError("Pipfile.lock has invalid package sources.")
    sources = {source.get("name"): source.get("url") for source in source_entries}
    # Pipenv resolves packages without an explicit index from its first (default) source.
    default_index = next(iter(sources), None)
    if len(sources) > 1 and pipfile.get("pipenv", {}).get("install_search_all_sources"):
        default_index = None

    packages = []
    for name, entry in sorted(lock.get("default", {}).items()):
        if not isinstance(entry, dict):
            raise LockfileError(f"Pipfile.lock package {name} has an invalid entry.")
        unsupported = sorted({"editable", "git", "path", "file", "ref"} & set(entry))
        if unsupported:
            raise LockfileError(
                f"Pipfile.lock package {name} uses an unsupported {unsupported[0]} "
                "source; only registry packages are supported."
            )
        if not _marker_applies(entry.get("markers"), environment, f"Pipfile.lock package {name}"):
            continue
        version = str(entry.get("version", ""))
        if not version.startswith("=="):
            raise LockfileError(f"Pipfile.lock has no exact version for {name}.")
        index = entry.get("index", default_index)
        if index is None:
            raise LockfileError(
                f"Pipfile.lock package {name} records no index and no default source can be "
                "determined (install_search_all_sources or no sources), so its artifact source "
                "cannot be established; pin it to an index in the Pipfile and relock."
            )
        if index not in sources:
            raise LockfileError(f"Pipfile.lock package {name} references unknown index {index!r}.")
        packages.append(
            _package(
                name, version[2:], entry.get("hashes", []), "Pipfile.lock",
                _index_url(sources[index], f"Pipfile.lock index {index}"),
            )
        )
    by_name = _packages_by_name(packages)
    for requirement in _pipfile_requirements(pipfile):
        _check_locked_requirement(requirement, by_name, environment, "Pipfile", "Pipfile.lock")
    return packages


# --- PDM ------------------------------------------------------------------

def pdm_content_hash(pyproject: dict) -> str:
    """PDM ``PyProject.content_hash`` over the relevant pyproject data."""
    project = pyproject.get("project", {})
    settings = pyproject.get("tool", {}).get("pdm", {})
    groups: Dict[str, list] = {}
    for group, deps in pyproject.get("dependency-groups", {}).items():
        groups[canonical_name(group)] = list(deps)
    for group, deps in settings.get("dev-dependencies", {}).items():
        groups.setdefault(canonical_name(group), []).extend(deps)
    data = {
        "sources": settings.get("source", []),
        "dependencies": project.get("dependencies", []),
        "dev-dependencies": groups,
        "optional-dependencies": project.get("optional-dependencies", {}),
        "requires-python": project.get("requires-python", ""),
        "resolution": settings.get("resolution", {}),
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()


_MAX_ARTIFACT_URL_CHARS = 2048


def _artifact_filename(url, label: str) -> str:
    """Validate a recorded HTTPS artifact URL and return its plain filename; never echo the URL."""
    if (
        not isinstance(url, str)
        or len(url) > _MAX_ARTIFACT_URL_CHARS
        or any(ord(char) < 0x21 or ord(char) >= 0x7F for char in url)
    ):
        raise LockfileError(f"{label} has an invalid artifact URL; relock with PDM.")
    try:
        parts = urlsplit(url)
        parts.port
    except ValueError:
        raise LockfileError(f"{label} has an invalid artifact URL; relock with PDM.") from None
    if parts.scheme != "https" or not parts.hostname:
        raise LockfileError(f"{label} artifact URL must use HTTPS; relock with PDM.")
    if (
        "@" in parts.netloc
        or "?" in url
        or "#" in url
        or "$" in url
        or "%24" in url.lower()
        or url_has_credentials(url)
    ):
        raise LockfileError(
            f"{label} artifact URL contains credentials, a query, a fragment or a placeholder, "
            "which are unsupported; record plain HTTPS artifact URLs."
        )
    filename = unquote(parts.path.rsplit("/", 1)[-1])
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+!-]*", filename):
        raise LockfileError(f"{label} artifact URL does not end in a plain filename; relock with PDM.")
    return filename


def _pdm_recorded_artifacts(
    lock: dict, strategy: list, *, allow_filename_only: bool = False,
) -> Optional[List[Tuple[LockedFile, ...]]]:
    """Validate every recorded artifact URL; return each package's wheels for ``static_urls`` locks.

    Filename-only locks return ``None`` only when explicitly allowed. Diagnostics name entry
    positions, never package names or URLs.
    """
    static = "static_urls" in strategy
    packages = lock.get("package", [])
    if not isinstance(packages, list) or any(not isinstance(entry, dict) for entry in packages):
        raise LockfileError("pdm.lock package entries are invalid; relock with PDM.")
    recorded = []
    for number, entry in enumerate(packages, 1):
        if "url" in entry:
            raise LockfileError(
                f"pdm.lock package entry {number} is a direct URL reference; only registry packages "
                "and artifact URLs on package files are supported."
            )
        files = entry.get("files", [])
        if not isinstance(files, list) or any(not isinstance(item, dict) for item in files):
            raise LockfileError("pdm.lock has invalid package files entries; relock with PDM.")
        wheels = []
        for position, item in enumerate(files, 1):
            label = f"pdm.lock package entry {number} file {position}"
            if not static:
                if "url" in item:
                    raise LockfileError(
                        f"{label} records artifact URLs without the static_urls strategy; relock with PDM."
                    )
                continue
            if set(item) != {"url", "hash"}:
                raise LockfileError(
                    f"{label} must record exactly a url and hash under the static_urls strategy "
                    "(artifact URLs); relock with PDM."
                )
            filename = _artifact_filename(item["url"], label)
            digest = _hashes([item["hash"]], label)[0]
            if not filename.endswith(".whl"):
                continue
            try:
                wheel_name, wheel_version, _, _ = parse_wheel_filename(filename)
                matches = (
                    wheel_name == canonical_name(str(entry.get("name", "")))
                    and wheel_version == Version(str(entry.get("version", "")))
                )
            except (InvalidWheelFilename, InvalidVersion):
                matches = False
            if not matches:
                raise LockfileError(f"{label} wheel does not match its package name and version.")
            wheels.append(LockedFile(filename, item["url"], digest))
        if static and not wheels:
            raise LockfileError(
                f"pdm.lock package entry {number} records no wheel URL; "
                "sdists and other source builds are unsupported."
            )
        recorded.append(tuple(wheels))
    if not static and not allow_filename_only:
        raise LockfileError(
            "pdm.lock filename-only entries lack per-artifact provenance. "
            "Use --allow-pdm-filename-only (config: allow_pdm_filename_only) as a temporary "
            "opt-out, or relock with `pdm lock --strategy static_urls`."
        )
    return recorded if static else None


def _load_pdm(
    path: Path, environment, context_dir: Path, manifest=None, *,
    allow_pdm_filename_only: bool = False,
):
    lock = _read_toml(path)
    pyproject = manifest if manifest is not None else _read_toml(
        _manifest(path, "pyproject.toml", context_dir)
    )
    metadata = lock.get("metadata", {})
    if not str(metadata.get("lock_version", "")).startswith("4."):
        raise LockfileError("pdm.lock lock_version is unsupported; relock with PDM 2.11 or newer.")
    strategy = metadata.get("strategy", [])
    if not isinstance(strategy, list) or any(not isinstance(item, str) for item in strategy):
        raise LockfileError("pdm.lock metadata strategy is invalid; relock with PDM.")
    if "inherit_metadata" not in strategy:
        raise LockfileError(
            "pdm.lock was created without the inherit_metadata strategy, so target "
            "markers are not recorded; relock with `pdm lock --strategy inherit_metadata`."
        )
    recorded = _pdm_recorded_artifacts(
        lock, strategy, allow_filename_only=allow_pdm_filename_only
    )
    algorithm, _, expected = str(metadata.get("content_hash", "")).partition(":")
    if algorithm != "sha256" or expected != pdm_content_hash(pyproject):
        raise _stale("pdm.lock", "pdm lock")
    targets = metadata.get("targets", [])
    if any(set(target) - {"requires_python"} for target in targets):
        raise LockfileError("pdm.lock platform-specific targets are unsupported; lock for requires-python only.")
    # static_urls locks name each artifact's origin, so no project index is consulted.
    index = None if recorded is not None else _pdm_index(path, pyproject, context_dir)
    if environment is None:
        return []
    _require_python(pyproject.get("project", {}).get("requires-python"), environment, "pyproject.toml")
    if targets and not any(
        SpecifierSet(target.get("requires_python", "")).contains(
            environment["python_full_version"], prereleases=True
        )
        for target in targets
    ):
        raise LockfileError(
            f"pdm.lock has no target for Python {environment['python_full_version']}; "
            "add one with `pdm lock --python <specifier> --append`."
        )

    packages, selected_entries = [], []
    for number, entry in enumerate(lock.get("package", [])):
        name = entry.get("name", "<unnamed>")
        unsupported = sorted({"path", "url", "git", "editable", "revision"} & set(entry))
        if unsupported:
            raise LockfileError(
                f"pdm.lock package {name} uses an unsupported {unsupported[0]} source; "
                "only registry packages are supported."
            )
        if "default" not in entry.get("groups", []):
            continue
        if not _marker_applies(entry.get("marker"), environment, f"pdm.lock package {name}"):
            continue
        _require_python(entry.get("requires_python"), environment, f"pdm.lock package {name}")
        package = _package(
            name, entry.get("version"), [item.get("hash") for item in entry.get("files", [])],
            "pdm.lock", index,
        )
        if recorded is not None:
            package = replace(package, files=recorded[number])
        packages.append(package)
        selected_entries.append(entry)
    by_name = _packages_by_name(packages)
    for requirement in _project_requirements(pyproject, "pyproject.toml"):
        _check_locked_requirement(requirement, by_name, environment, "pyproject.toml", "pdm.lock")
    for entry in selected_entries:
        source = f"pdm.lock package {entry['name']}"
        dependencies = entry.get("dependencies", [])
        extras = entry.get("extras", [])
        if (
            not isinstance(dependencies, list)
            or any(not isinstance(item, str) for item in dependencies)
            or not isinstance(extras, list)
            or any(not isinstance(extra, str) or not extra for extra in extras)
        ):
            raise LockfileError(f"Invalid dependencies or extras in {source}.")
        for text in dependencies:
            _check_locked_requirement(
                _parse_requirement(text, source), by_name, environment, source, "pdm.lock",
                extras=tuple(extras) or ("",),
            )
    return packages


def _pdm_index(path: Path, pyproject: dict, context_dir: Path) -> Optional[str]:
    """PDM locks do not record a package's index, so only a single project index is accepted."""
    pdm_toml = path.parent / "pdm.toml"
    if pdm_toml.is_symlink() or pdm_toml.exists():
        pdm_toml = _manifest(path, "pdm.toml", context_dir)
    if pdm_toml.is_file() and "pypi" in _read_toml(pdm_toml):
        raise LockfileError("pdm.toml [pypi] index settings are unsupported; declare one [[tool.pdm.source]].")
    sources = pyproject.get("tool", {}).get("pdm", {}).get("source", [])
    indexes = []
    for source in sources:
        if source.get("type", "index") != "index":
            raise LockfileError("PDM find_links sources are unsupported; use a package index.")
        indexes.append(_index_url(source.get("url", ""), f"PDM source {source.get('name', '')}"))
    if not any(str(source.get("name", "")).lower() == "pypi" for source in sources):
        indexes.insert(0, None)
    indexes = list(dict.fromkeys(indexes))
    if len(indexes) != 1:
        raise LockfileError(
            "pdm.lock does not record which package index supplied each package, so it is "
            "supported only with a single effective index; configure one [[tool.pdm.source]] "
            "named pypi or use another lock format."
        )
    return indexes[0]


def _locked_verification_backend() -> Optional[str]:
    if Marker is None or Requirement is None or SpecifierSet is None or Version is None:
        return None
    module = Requirement.__module__
    if module == "pip._vendor.packaging.requirements":
        prefix, distribution_name = "pip._vendor.packaging", "pip"
        package_path = Path("pip") / "_vendor" / "packaging"
    elif module == "packaging.requirements":
        prefix, distribution_name = "packaging", "packaging"
        package_path = Path("packaging")
    else:
        return None
    try:
        distribution = metadata.distribution(distribution_name)
        if not distribution.version:
            return None
        for name, cls in (
            ("markers", Marker),
            ("requirements", Requirement),
            ("specifiers", SpecifierSet),
            ("version", Version),
        ):
            expected_module = f"{prefix}.{name}"
            if cls.__module__ != expected_module:
                return None
            actual_file = getattr(sys.modules.get(expected_module), "__file__", None)
            if actual_file is None:
                return None
            expected_file = distribution.locate_file(package_path / f"{name}.py")
            if Path(actual_file).resolve(strict=True) != Path(expected_file).resolve(strict=True):
                return None
    except (metadata.PackageNotFoundError, OSError, TypeError):
        return None
    return "pip-vendored" if distribution_name == "pip" else f"packaging:{distribution.version}"


def _verification_roots_from_manifest(
    kind: str, manifest: dict, environment, root_extras: Sequence[str] = ()
) -> Tuple[Tuple[str, ...], str]:
    if kind == "pipenv":
        roots = _pipfile_requirements(manifest)
        root_source = "Pipfile"
    else:
        roots = _project_requirements(
            manifest, "pyproject.toml", allow_dynamic=kind == "poetry"
        )
        if kind == "poetry":
            roots.extend(_poetry_legacy_requirements(manifest, environment))
        root_source = "pyproject.toml"
        for extra in root_extras:
            for text in _root_extra_requirements(manifest, extra):
                requirement = _parse_requirement(text, root_source)
                marker = str(requirement.marker) if requirement.marker else None
                if not _marker_applies(marker, environment, root_source, extra):
                    continue
                # The selected extra is already applied; keep only the requirement itself.
                requirement.marker = None
                roots.append(requirement)
    return tuple(str(root) for root in roots), root_source


def _locked_verification_roots(selection: LockSelection, context_dir: Path, environment):
    lock_path = Path(context_dir) / selection.path
    manifest_name = "Pipfile" if selection.kind == "pipenv" else "pyproject.toml"
    _manifest(lock_path, manifest_name, context_dir)
    roots = selection.verification_roots
    if roots is None:
        raise LockfileError("Locked dependency selection is missing its manifest-root snapshot.")
    requirements, root_source = roots
    return [_parse_requirement(root, root_source) for root in requirements], root_source


def verify_locked_installation(
    selection: LockSelection, context_dir: Path, site_packages: Path, environment,
    *, verification_roots=None,
) -> None:
    """Verify the wheel closure against the roots used to select the lock."""
    roots, root_source = _locked_verification_roots(selection, context_dir, environment)
    if verification_roots is not None:
        supplied_roots, supplied_source = verification_roots
        if (
            supplied_source != root_source
            or tuple(map(str, supplied_roots)) != tuple(map(str, roots))
        ):
            raise LockfileError("Locked manifest roots changed after dependency selection.")

    expected = {package.name: package for package in selection.packages}
    installed = {}
    try:
        distributions = _read_staged_distributions(site_packages)
    except ValueError as exc:
        raise LockfileError(f"Invalid staged package metadata: {exc}") from exc
    for distribution in distributions:
        metadata = distribution["path"]
        headers = distribution["headers"]
        if any(len(headers[field]) != 1 for field in ("Metadata-Version", "Name", "Version")) or len(
            headers["Requires-Python"]
        ) > 1:
            raise LockfileError(f"Invalid staged package metadata: {metadata}.")
        name, version = headers["Name"][0], headers["Version"][0]
        if not name or not version:
            raise LockfileError(f"Staged package metadata is missing Name or Version: {metadata}.")
        name = canonical_name(name.strip())
        if name in installed or name not in expected:
            raise LockfileError(f"Unexpected or duplicate staged package {name} in {selection.path.name}.")
        try:
            metadata_version = Version(headers["Metadata-Version"][0].strip())
            directory_name, separator, directory_version = distribution["directory"].rpartition("-")
            if (
                metadata_version.release[0] not in {1, 2}
                or not separator
                or canonical_name(directory_name) != name
                or Version(directory_version) != Version(version.strip())
            ):
                raise LockfileError(f"Invalid staged package metadata: {metadata}.")
            if Version(version.strip()) != Version(expected[name].version):
                raise LockfileError(
                    f"Staged package {name} does not match the version in {selection.path.name}."
                )
        except InvalidVersion as exc:
            raise LockfileError(f"Staged package {name} has an invalid version.") from exc
        requires_python = headers["Requires-Python"]
        _require_python(requires_python[0] if requires_python else None, environment, f"staged package {name}")
        installed[name] = [
            _parse_requirement(text, f"staged package {name}", allow_url=True)
            for text in headers["Requires-Dist"]
        ]
    missing = sorted(set(expected) - set(installed))
    if missing:
        raise LockfileError(
            f"{selection.path.name} selected packages missing from staged wheel metadata: "
            f"{', '.join(missing)}."
        )

    pending = [(name, "") for name in sorted(installed)]
    seen = set()

    def require(requirement, source, extra=""):
        marker = str(requirement.marker) if requirement.marker else None
        if not _marker_applies(marker, environment, source, extra):
            return
        if requirement.url:
            raise LockfileError(f"Direct URL requirement {requirement.name} in {source} is unsupported.")
        name = canonical_name(requirement.name)
        package = expected.get(name)
        try:
            compatible = package is not None and requirement.specifier.contains(
                package.version, prereleases=True
            )
        except InvalidVersion as exc:
            raise LockfileError(f"{selection.path.name} has an invalid version for {name}.") from exc
        if not compatible:
            raise LockfileError(
                f"{source} requires {requirement} for the target, but {selection.path.name} "
                "does not contain a compatible staged package."
            )
        pending.extend((name, canonical_name(extra)) for extra in requirement.extras)

    for requirement in roots:
        require(requirement, root_source)
    while pending:
        name, extra = pending.pop()
        if (name, extra) in seen:
            continue
        seen.add((name, extra))
        for requirement in installed[name]:
            require(requirement, f"staged package {name}", extra)


# --- uv -------------------------------------------------------------------

def _requirement_key(
    name: str, extras: Sequence[str], specifier: str, marker: Optional[str], environment, scenarios, source: str
) -> Tuple:
    try:
        specifiers = SpecifierSet(specifier or "")
    except InvalidSpecifier as exc:
        raise LockfileError(f"Invalid version specifier in {source}: {specifier!r}") from exc
    applies = () if environment is None else tuple(
        _marker_applies(marker, environment, source, extra) for extra in scenarios
    )
    return (canonical_name(name), tuple(sorted(canonical_name(extra) for extra in extras)), specifiers, applies)


def _pep508_key(text: str, environment, scenarios, source: str, extra: Optional[str] = None) -> Tuple:
    try:
        requirement = Requirement(text)
    except InvalidRequirement as exc:
        raise LockfileError(f"Invalid requirement in {source}: {text!r}") from exc
    if requirement.url:
        raise LockfileError(f"Direct URL requirement {requirement.name} in {source} is unsupported.")
    marker = str(requirement.marker) if requirement.marker else None
    if extra is not None:
        clause = f"extra == '{extra}'"
        marker = f"({marker}) and {clause}" if marker else clause
    return _requirement_key(
        requirement.name, sorted(requirement.extras), str(requirement.specifier), marker, environment, scenarios, source
    )


def _lock_requirement_key(entry: dict, environment, scenarios, source: str) -> Tuple:
    if not {"url", "git", "path", "directory", "editable"}.isdisjoint(entry):
        raise LockfileError(f"uv.lock requirement {entry.get('name')} uses an unsupported source.")
    return _requirement_key(
        entry.get("name", ""), entry.get("extras", []), entry.get("specifier", ""),
        entry.get("marker"), environment, scenarios, source,
    )


def _check_uv_fresh(lock: dict, root: dict, pyproject: dict, environment) -> None:
    project = pyproject.get("project", {})
    if project.get("requires-python"):
        try:
            matches = (
                bool(lock.get("requires-python"))
                and SpecifierSet(lock["requires-python"]) == SpecifierSet(project["requires-python"])
            )
        except InvalidSpecifier as exc:
            raise LockfileError("Invalid requires-python in pyproject.toml or uv.lock.") from exc
        if not matches:
            raise _stale("uv.lock", "uv lock")
    optional = project.get("optional-dependencies", {})
    scenarios = ("", *sorted(canonical_name(extra) for extra in optional))
    expected = sorted(
        [_pep508_key(item, environment, scenarios, "pyproject.toml") for item in project.get("dependencies", [])]
        + [
            _pep508_key(item, environment, scenarios, "pyproject.toml", canonical_name(extra))
            for extra, items in optional.items()
            for item in items
        ],
        key=repr,
    )
    metadata = root.get("metadata", {})
    actual = sorted(
        (_lock_requirement_key(item, environment, scenarios, "uv.lock") for item in metadata.get("requires-dist", [])),
        key=repr,
    )
    expected_groups = {}
    groups = dict(pyproject.get("dependency-groups", {}))
    legacy = pyproject.get("tool", {}).get("uv", {}).get("dev-dependencies")
    if legacy:
        groups.setdefault("dev", []).extend(legacy)
    for group, items in groups.items():
        if any(not isinstance(item, str) for item in items):
            raise LockfileError("uv dependency-group includes are unsupported for lockfile staging.")
        expected_groups[canonical_name(group)] = sorted(
            (_pep508_key(item, environment, ("",), "pyproject.toml") for item in items), key=repr
        )
    actual_groups = {
        canonical_name(group): sorted(
            (_lock_requirement_key(item, environment, ("",), "uv.lock") for item in items), key=repr
        )
        for group, items in metadata.get("requires-dev", {}).items()
    }
    if expected != actual or expected_groups != actual_groups:
        raise _stale("uv.lock", "uv lock")


def _check_uv_complete(pyproject: dict, environment, selected, visited, root_extras=(), extra_edges=None) -> None:
    """Fail when the locked root graph omits a manifest dependency for the target.

    Selected root-extra requirements must be satisfied by that extra's own locked
    root edges, not merely by a package reached through another dependency.
    """
    versions: Dict[str, List[str]] = {}
    for name, version in selected:
        versions.setdefault(name, []).append(version)
    manifest_roots = [(text, "") for text in pyproject.get("project", {}).get("dependencies", [])]
    manifest_roots += [
        (text, extra) for extra in root_extras for text in _root_extra_requirements(pyproject, extra)
    ]
    for text, root_extra in manifest_roots:
        try:
            requirement = Requirement(text)
        except InvalidRequirement as exc:
            raise LockfileError(f"Invalid requirement in pyproject.toml: {text!r}") from exc
        marker = str(requirement.marker) if requirement.marker else None
        if not _marker_applies(marker, environment, "pyproject.toml", root_extra):
            continue
        name = canonical_name(requirement.name)
        matches = [v for v in versions.get(name, []) if requirement.specifier.contains(v, prereleases=True)]
        extras = {canonical_name(extra) for extra in requirement.extras}
        covered = {
            canonical_name(extra)
            for state_name, state_version, state_extras in visited
            if state_name == name and state_version in matches
            for extra in state_extras
        }
        nonempty_extras = {
            canonical_name(extra)
            for (entry_name, entry_version), entry in selected.items()
            if entry_name == name and entry_version in matches
            for extra, dependencies in entry.get("optional-dependencies", {}).items()
            if dependencies
        }
        if not matches or not (extras & nonempty_extras) <= covered:
            raise LockfileError(
                f"uv.lock does not lock {requirement} for the target environment; run `uv lock`."
            )
        if root_extra:
            edges = [
                edge for edge in (extra_edges or {}).get(root_extra, ())
                if edge[0] == name and edge[1] in matches
            ]
            edge_extras = {canonical_name(extra) for edge in edges for extra in edge[2]}
            if not edges or not (extras & nonempty_extras) <= edge_extras:
                raise LockfileError(
                    f"uv.lock does not lock {requirement} for root extra {root_extra!r} "
                    "for the target environment; run `uv lock`."
                )


def _uv_environment_markers(values, source: str) -> set[str]:
    if values is None:
        return set()
    if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values):
        raise LockfileError(f"Invalid supported environments in {source}.")
    markers = set()
    for value in values:
        try:
            marker = str(Marker(value))
        except InvalidMarker as exc:
            raise LockfileError(f"Invalid environment marker in {source}: {value!r}") from exc
        tokens = _marker_tokens(marker, source)
        # These bounds are equivalent for final CPython releases; do not rewrite quoted values.
        for index in range(len(tokens) - 3, -1, -1):
            variable, operator, version = tokens[index:index + 3]
            if (
                variable.type == tokenize.NAME
                and variable.string == "python_version"
                and operator.type == tokenize.OP
                and operator.string in {">=", "<"}
                and version.type == tokenize.STRING
                and re.fullmatch(r"""(['"])\d+\.\d+\1""", version.string)
            ):
                if variable.start[0] != 1:
                    raise LockfileError(f"Cannot normalize environment marker in {source}: {value!r}")
                start, end = variable.start[1], variable.end[1]
                marker = marker[:start] + "python_full_version" + marker[end:]
        markers.add(marker)
    return markers


def _check_uv_environments(lock: dict, settings: dict, environment) -> None:
    configured = _uv_environment_markers(settings.get("environments"), "tool.uv.environments")
    locked = _uv_environment_markers(lock.get("supported-markers"), "uv.lock")
    if configured != locked:
        raise LockfileError(
            "Cannot verify uv.lock supported environments match tool.uv.environments; "
            "run `uv lock` or use unrestricted environments."
        )
    if environment is not None and locked:
        applies = [
            _marker_applies(marker, environment, "uv.lock supported environments") for marker in sorted(locked)
        ]
        if not any(applies):
            raise LockfileError("uv.lock does not support the target environment; update the environments and relock.")


def _check_uv_indexes(path: Path, lock: dict, settings: dict) -> None:
    if (path.parent / "uv.toml").exists() or {"index-url", "extra-index-url", "find-links"} & settings.keys():
        raise LockfileError("uv.lock staging requires project indexes to use [[tool.uv.index]] in pyproject.toml.")
    indexes = settings.get("index", [])
    allowed = {
        _index_url(index.get("url", ""), "tool.uv.index")
        for index in indexes
    }
    if not any(index.get("default") for index in indexes):
        allowed.add(None)  # uv's implicit PyPI index
    for entry in lock.get("package", []):
        registry = entry.get("source", {}).get("registry")
        if registry and _index_url(registry, "uv.lock package registry") not in allowed:
            raise _stale("uv.lock", "uv lock")


def _uv_package_index(lock: dict) -> Tuple[Dict[str, List[dict]], dict]:
    by_name: Dict[str, List[dict]] = {}
    roots = []
    for entry in lock.get("package", []):
        source = entry.get("source", {})
        if source.get("virtual") == "." or source.get("editable") == ".":
            roots.append(entry)
        by_name.setdefault(canonical_name(entry.get("name", "")), []).append(entry)
    if len(roots) != 1:
        raise LockfileError("uv.lock must contain exactly one root project package.")
    return by_name, roots[0]


def _uv_root_optional(root: dict, root_extras: Sequence[str]) -> Dict[str, list]:
    root_optional: Dict[str, list] = {}
    for extra, dependencies in (root.get("optional-dependencies", {}) if root_extras else {}).items():
        if canonical_name(extra) in root_optional:
            raise LockfileError(f"uv.lock root declares extra {canonical_name(extra)!r} more than once.")
        root_optional[canonical_name(extra)] = dependencies
    return root_optional


def _uv_selected_graph(
    by_name: Dict[str, List[dict]],
    root: dict,
    environment: Dict[str, Optional[str]],
    root_extras: Sequence[str] = (),
) -> Tuple[Dict[Tuple[str, str], dict], set, Dict[str, List[Tuple[str, str, Tuple[str, ...]]]]]:
    root_optional = _uv_root_optional(root, root_extras)
    selected: Dict[Tuple[str, str], dict] = {}
    root_name = root.get("name")
    pending = [(dependency, root_name, None) for dependency in root.get("dependencies", [])]
    for extra in root_extras:
        pending.extend(
            (dependency, f"{root_name}[{extra}]", extra) for dependency in root_optional.get(extra, ())
        )
    visited = set()
    # Each selected extra's own resolved root edges; reaching a package elsewhere is not enough.
    extra_edges: Dict[str, List[Tuple[str, str, Tuple[str, ...]]]] = {extra: [] for extra in root_extras}
    while pending:
        dependency, parent, root_extra = pending.pop()
        name = canonical_name(dependency.get("name", ""))
        if not _marker_applies(dependency.get("marker"), environment, f"uv.lock dependency of {parent}"):
            continue
        candidates = [
            entry
            for entry in by_name.get(name, [])
            if dependency.get("version") in (None, entry.get("version"))
            and dependency.get("source") in (None, entry.get("source"))
        ]
        candidates = [
            entry
            for entry in candidates
            if any(
                _marker_applies(marker, environment, f"uv.lock package {name}")
                for marker in entry.get("resolution-markers", [None])
            )
        ]
        if len(candidates) != 1:
            raise LockfileError(f"uv.lock dependency {name} of {parent} does not identify one locked package.")
        entry = candidates[0]
        extras = tuple(sorted(dependency.get("extra", [])))
        state = (name, entry.get("version"), extras)
        if root_extra is not None:
            extra_edges[root_extra].append(state)
        if state in visited:
            continue
        visited.add(state)
        selected[(name, entry.get("version"))] = entry
        pending.extend((child, name, None) for child in entry.get("dependencies", []))
        optional = entry.get("optional-dependencies", {})
        for extra in extras:
            pending.extend((child, name, None) for child in optional.get(extra, ()))
    return selected, visited, extra_edges


def _load_uv(path: Path, environment, context_dir: Path, manifest=None, *, root_extras=()):
    lock = _read_toml(path)
    pyproject = manifest if manifest is not None else _read_toml(
        _manifest(path, "pyproject.toml", context_dir)
    )
    _project_requirements(pyproject, "pyproject.toml")
    if lock.get("version") != 1:
        raise LockfileError("uv.lock version is unsupported; relock with a current uv.")
    if "manifest" in lock:
        raise LockfileError("uv workspaces, constraints and overrides are unsupported for lockfile staging.")
    uv_settings = pyproject.get("tool", {}).get("uv", {})
    unsupported = sorted(
        {"sources", "workspace", "override-dependencies", "constraint-dependencies"} & set(uv_settings)
    )
    if unsupported:
        raise LockfileError(f"uv tool.uv.{unsupported[0]} is unsupported for lockfile staging.")
    _check_uv_environments(lock, uv_settings, environment)
    _check_uv_indexes(path, lock, uv_settings)

    by_name, root = _uv_package_index(lock)
    project_name = pyproject.get("project", {}).get("name")
    if not project_name or canonical_name(project_name) != canonical_name(root.get("name", "")):
        raise _stale("uv.lock", "uv lock")
    _check_uv_fresh(lock, root, pyproject, environment)
    _uv_root_optional(root, root_extras)
    if environment is None:
        return []
    _require_python(lock.get("requires-python"), environment, "uv.lock")

    selected, visited, extra_edges = _uv_selected_graph(by_name, root, environment, root_extras)
    _check_uv_complete(pyproject, environment, selected, visited, root_extras, extra_edges)

    packages = []
    for (name, _), entry in sorted(selected.items()):
        registry = entry.get("source", {}).get("registry")
        if not registry:
            kind = next(iter(entry.get("source", {})), "unknown")
            raise LockfileError(
                f"uv.lock package {name} uses an unsupported {kind} source; only "
                "registry packages are supported."
            )
        index = _index_url(registry, f"uv.lock package {name}")
        artifacts = list(entry.get("wheels", []))
        if not artifacts:
            raise LockfileError(
                f"uv.lock package {name} {entry.get('version')} has no locked wheels; "
                "source distributions are not supported."
            )
        packages.append(
            _package(name, entry.get("version"), [item.get("hash") for item in artifacts], "uv.lock", index)
        )
    return packages
