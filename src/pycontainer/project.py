import configparser, keyword, logging, os, shlex, tomllib, re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import List, Optional, Tuple
from urllib.parse import unquote
from .fs_utils import (
    DEFAULT_CONTEXT_EXCLUDES,
    VIRTUALENV_EXCLUDES,
    iter_files,
    path_is_excluded,
    read_text_limited,
    relative_context_path,
    context_file_path,
    conda_prefix,
    _raise_walk_error,
)

logger = logging.getLogger(__name__)
_REQUIREMENT_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
_VCS_REQUIREMENT = re.compile(r"^(?:git|hg|svn|bzr)\+")


class ProjectMetadataError(ValueError):
    """Invalid dependency metadata discovered in the build context."""


class MissingRequirementsFileError(FileNotFoundError):
    """A requirements file referenced by project metadata is missing."""


@dataclass(frozen=True)
class ProjectEntrypoint:
    command: List[str]
    source_root: Optional[str] = None
    clear_cmd: bool = False


_CONSOLE_LAUNCHER = """import importlib
import sys

script, module, callable_path, *arguments = sys.argv[1:]
callable_object = importlib.import_module(module)
for attribute in callable_path.split("."):
    callable_object = getattr(callable_object, attribute)
sys.argv = [script, *arguments]
sys.exit(callable_object())
"""


def _read_pyproject(path):
    content = read_text_limited(path, encoding="utf-8")
    try:
        return tomllib.loads(content)
    except tomllib.TOMLDecodeError as error:
        raise ProjectMetadataError(f"Invalid pyproject.toml: {error}") from error


def requirement_name(requirement):
    requirement = requirement.strip()
    if _VCS_REQUIREMENT.match(requirement):
        egg = re.search(r"[#&]egg=([^&\s]+)", requirement)
        if not egg:
            return None
        requirement = unquote(egg.group(1))
    match = _REQUIREMENT_NAME.match(requirement)
    return re.sub(r"[-_.]+", "-", match.group(1)).lower() if match else None


def declared_dependency_names(
    context_dir,
    requirements_file="requirements.txt",
    *,
    exclude_paths=None,
    exclude_defaults=True,
    log_redact=str,
):
    """Read declared runtime dependency names without resolving or installing them."""
    from .dependencies import (
        MAX_REQUIREMENTS_BYTES,
        MAX_REQUIREMENTS_NESTING,
        _REQUIREMENT_VARIABLE,
        _expand_requirement_variables,
        _logical_requirement_lines,
        _redacted_os_error,
    )

    ctx = Path(context_dir)
    root = ctx.resolve()
    logical_root = Path(os.path.abspath(ctx))
    excludes = list(DEFAULT_CONTEXT_EXCLUDES) if exclude_defaults else []
    if exclude_paths is not None:
        excludes.extend(exclude_paths)
    names = set()
    visited = set()
    total_bytes = 0

    def selected_file(relative, *, display=None):
        relative = relative_context_path(relative)
        if path_is_excluded(relative, excludes):
            return None
        path = ctx / relative
        try:
            if not path.is_file():
                return None
            contained = path.resolve().is_relative_to(root)
        except OSError as error:
            if display is not None and display != relative:
                raise OSError("Cannot access an environment-based requirements file.") from None
            redacted_error = _redacted_os_error(error, log_redact)
            if redacted_error is not error:
                raise redacted_error from None
            raise
        except RuntimeError as error:
            if display is not None and display != relative:
                raise OSError("Cannot access an environment-based requirements file.") from None
            message = log_redact(str(error))
            if message != str(error):
                raise RuntimeError(message) from None
            raise
        if not contained:
            if conda_prefix(ctx, relative) is not None:
                raise ProjectMetadataError(
                    "Conda staging is unsupported. Export pip-compatible requirements "
                    "with `python -m pip freeze > requirements.txt` inside the build context."
                )
            raise ProjectMetadataError(
                log_redact(
                    f"Dependency file is outside the build context: {display or relative}; "
                    "requirements must stay inside the build context."
                )
            )
        return path

    def read_requirements(relative, *, required=False, environment_path=False, ancestors=frozenset()):
        nonlocal total_bytes
        try:
            relative = relative_context_path(relative)
        except ValueError as error:
            message = log_redact(str(error))
            if message != str(error):
                raise ValueError(message) from None
            raise
        display = "<environment-based requirements file>" if environment_path else relative
        shown = log_redact(str(display))
        path = selected_file(relative, display=display)
        if path is None:
            if required and not path_is_excluded(relative, excludes):
                raise MissingRequirementsFileError(f"Requirements file not found: {shown}")
            return
        if relative in ancestors:
            raise ProjectMetadataError(f"Requirements include cycle in {shown}.")
        if relative in visited:
            return
        if len(ancestors) >= MAX_REQUIREMENTS_NESTING:
            raise ProjectMetadataError(
                f"Requirements includes exceed the maximum nesting depth of {MAX_REQUIREMENTS_NESTING}."
            )
        visited.add(relative)
        size, lines = _logical_requirement_lines(
            path, display=shown, log_redact=log_redact,
            max_bytes=MAX_REQUIREMENTS_BYTES - total_bytes,
            environment_path=environment_path, size_error=ProjectMetadataError,
        )
        total_bytes += size
        for line_number, line in lines:
            expanded = _expand_requirement_variables(line)
            try:
                parts = shlex.split(expanded, comments=True)
            except ValueError as error:
                raise ProjectMetadataError(
                    f"Invalid requirement syntax in {shown} at line {line_number}"
                ) from error
            if not parts:
                continue
            first = parts[0]
            nested = None
            if first in ("-r", "--requirement"):
                if len(parts) != 2:
                    raise ProjectMetadataError(
                        f"Invalid requirements include in {shown} at line {line_number}"
                    )
                nested = parts[1]
            elif first.startswith("--requirement="):
                nested = first.partition("=")[2]
            elif first.startswith("-r") and len(first) > 2:
                nested = first[2:]
            if nested is not None:
                if _REQUIREMENT_VARIABLE.search(nested):
                    logger.warning(
                        "%s", log_redact(
                            f"Cannot inspect an unresolved requirements include in {display} "
                            f"at line {line_number}"
                        ),
                    )
                    continue
                if "://" in nested:
                    logger.warning(
                        "%s", log_redact(f"Cannot inspect a remote requirements include in {display}")
                    )
                else:
                    nested_path = Path(nested)
                    windows_path = PureWindowsPath(nested)
                    if (
                        not nested
                        or nested_path.is_absolute()
                        or windows_path.drive
                        or windows_path.root
                    ):
                        raise ProjectMetadataError(
                            f"Invalid requirements include in {shown} at line {line_number}"
                        )
                    logical_path = Path(os.path.abspath(ctx / relative.parent / nested_path))
                    environment_include = environment_path or expanded != line
                    try:
                        contained = (
                            logical_path.is_relative_to(logical_root)
                            and logical_path.resolve().is_relative_to(root)
                        )
                    except (OSError, RuntimeError):
                        if environment_include:
                            raise ProjectMetadataError(
                                "Cannot access an environment-based requirements include."
                            ) from None
                        raise
                    if not contained:
                        raise ProjectMetadataError(
                            f"Requirements include in {shown} escapes the build context"
                        )
                    read_requirements(
                        logical_path.relative_to(logical_root),
                        required=True,
                        environment_path=environment_include,
                        ancestors=ancestors | {relative},
                    )
            elif not first.startswith("-") or first in ("-e", "--editable"):
                declaration = expanded
                if first in ("-e", "--editable"):
                    declaration = expanded.strip()[len(first):].strip()
                name = requirement_name(declaration)
                if name:
                    names.add(name)

    read_requirements(requirements_file or "requirements.txt")

    pyproject = selected_file("pyproject.toml")
    if pyproject:
        data = _read_pyproject(pyproject)
        project = data.get("project", {})
        if not isinstance(project, dict):
            raise ProjectMetadataError("[project] must be a TOML table.")
        dependencies = project.get("dependencies", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) for item in dependencies
        ):
            raise ProjectMetadataError("[project].dependencies must be a list of strings")
        for dependency in dependencies:
            name = requirement_name(dependency)
            if name:
                names.add(name)
        tool = data.get("tool", {})
        if not isinstance(tool, dict):
            raise ProjectMetadataError("[tool] must be a TOML table.")
        poetry = tool.get("poetry", {})
        if not isinstance(poetry, dict):
            raise ProjectMetadataError("[tool.poetry] must be a TOML table.")
        poetry_dependencies = poetry.get("dependencies", {})
        if not isinstance(poetry_dependencies, dict):
            raise ProjectMetadataError("[tool.poetry.dependencies] must be a TOML table.")
        for name, value in poetry_dependencies.items():
            if name != "python" and not (
                isinstance(value, dict) and value.get("optional", False)
            ):
                normalized = requirement_name(name)
                if normalized:
                    names.add(normalized)

    setup_cfg = selected_file("setup.cfg")
    if setup_cfg:
        parser = configparser.ConfigParser(interpolation=None)
        content = read_text_limited(setup_cfg, encoding="utf-8")
        try:
            parser.read_string(content)
        except configparser.Error as error:
            message = f"Invalid setup.cfg: {error}"
            redacted = log_redact(message)
            if redacted != message:
                raise ProjectMetadataError(redacted) from None
            raise ProjectMetadataError(message) from error
        value = parser.get("options", "install_requires", fallback="")
        if value.strip().startswith("file:"):
            for included_file in value.strip()[len("file:"):].split(","):
                read_requirements(included_file.strip(), required=True)
        else:
            dependencies = value.splitlines() if "\n" in value else value.split(";")
            for dependency in dependencies:
                name = requirement_name(dependency)
                if name:
                    names.add(name)
    return names

CONDA_FILES = ("environment.yml", "environment.yaml", "conda-lock.yml")


def detect_conda_inputs(
    context_dir, *, exclude_paths=(), exclude_defaults=True, selected_paths=(),
):
    """Detect supported Conda signal names, without parsing environment files."""
    ctx = Path(context_dir)
    excludes = [
        path for path in DEFAULT_CONTEXT_EXCLUDES if path not in VIRTUALENV_EXCLUDES
    ] if exclude_defaults else []
    excludes.extend(exclude_paths)
    signals = set()
    roots = [ctx]
    absolute_context = ctx.absolute()
    resolved_context = ctx.resolve()
    for selected in selected_paths:
        relative = relative_context_path(selected)
        if path_is_excluded(relative, excludes):
            continue
        path = ctx / relative
        is_file = path.is_file()
        is_dir = path.is_dir()
        if not (is_file or is_dir):
            continue
        prefix = conda_prefix(ctx, relative)
        if prefix is not None:
            try:
                marker = (prefix / "conda-meta").relative_to(absolute_context)
            except ValueError:
                if any(
                    path_is_excluded(parent / "conda-meta", excludes)
                    for parent in (relative, *relative.parents)
                ):
                    continue
                marker = relative
            if not path_is_excluded(marker, excludes):
                signals.add(marker)
            continue
        if is_file and relative.name in CONDA_FILES:
            signals.add(relative)
        elif is_dir and path.resolve() != resolved_context / relative:
            roots.append(path)
    for scan_root in roots:
        for root, directories, filenames in os.walk(scan_root, onerror=_raise_walk_error):
            root_path = Path(root)
            relative = root_path.relative_to(ctx)
            metadata = relative / "conda-meta"
            if "conda-meta" in directories:
                if not path_is_excluded(metadata, excludes):
                    signals.add(metadata)
                directories[:] = []
            else:
                directories[:] = sorted(
                    directory for directory in directories
                    if not path_is_excluded(relative / directory, excludes)
                )
                for directory in directories:
                    metadata = relative / directory / "conda-meta"
                    if (
                        not path_is_excluded(metadata, excludes)
                        and (root_path / directory / "conda-meta").is_dir()
                    ):
                        signals.add(metadata)
            for name in CONDA_FILES:
                path = relative / name
                if name in filenames and not path_is_excluded(path, excludes):
                    signals.add(path)
    return sorted(signals, key=lambda path: path.as_posix())

def detect_python_version(context_dir):
    """Detect Python version from pyproject.toml requires-python field."""
    ctx=Path(context_dir); py=context_file_path(ctx, ctx/'pyproject.toml')
    if py.exists():
        data=tomllib.loads(read_text_limited(py))
        proj=data.get("project",{})
        if not isinstance(proj, dict):
            raise ValueError("[project] must be a TOML table.")
        requires_py=proj.get("requires-python")
        if requires_py is not None and not isinstance(requires_py, str):
            raise ValueError("[project].requires-python must be a string.")
        if requires_py:
            match=re.search(r'(\d+\.\d+)', requires_py)
            if match: return match.group(1)
    return "3.11"

def _valid_dotted_identifier(value):
    return bool(value) and all(
        part.isidentifier() and not keyword.iskeyword(part)
        for part in value.split(".")
    )


def _script_module_candidates(module, *, module_only=False):
    relative = Path(*module.split("."))
    package_file = relative / ("__main__.py" if module_only else "__init__.py")
    local = (relative.with_suffix(".py"), package_file)
    return tuple(
        Path(source_root) / candidate
        for source_root in (Path(), Path("src"))
        for candidate in local
    )


def resolve_project_entrypoint(context_dir, *, files=None):
    ctx=Path(context_dir); py=ctx/'pyproject.toml'
    selected=None if files is None else {Path(path).as_posix() for path in files}
    if selected is None or "pyproject.toml" in selected:
        py=context_file_path(ctx, py)
    if (selected is None or "pyproject.toml" in selected) and py.exists():
        data=_read_pyproject(py)
        proj=data.get("project",{})
        if not isinstance(proj, dict):
            raise ProjectMetadataError("[project] must be a TOML table.")
        scripts=proj.get("scripts", {})
        if not isinstance(scripts, dict):
            raise ProjectMetadataError("[project].scripts must be a TOML table.")
        if scripts:
            name,target=next(iter(scripts.items()))
            if not isinstance(target, str):
                raise ProjectMetadataError(
                    f"[project].scripts {name!r} must be a string."
                )
            module, separator, callable_path = target.partition(":")
            if separator and target.count(":") != 1:
                raise ProjectMetadataError(
                    f"Project script {name!r} target {target!r} must use "
                    "a valid dotted module and dotted callable identifier."
                )
            if not _valid_dotted_identifier(module):
                raise ProjectMetadataError(
                    f"Project script {name!r} module {module!r} must be "
                    "a valid dotted identifier."
                )
            if separator and not _valid_dotted_identifier(callable_path):
                raise ProjectMetadataError(
                    f"Project script {name!r} callable {callable_path!r} must be "
                    "a valid dotted identifier."
                )

            candidates = _script_module_candidates(module, module_only=not separator)
            existing = [
                path for path in candidates
                if (ctx / path).is_file()
            ]
            chosen = (
                [path for path in existing if selected is None or path.as_posix() in selected]
            )
            source_root = None
            if separator:
                if not existing:
                    raise ProjectMetadataError(
                        f"Project script {name!r} callable module {module!r} was not found "
                        "as a root or src module/package; select the module or specify "
                        "an explicit entrypoint."
                    )
                if existing and not chosen:
                    paths = ", ".join(path.as_posix() for path in existing)
                    raise ProjectMetadataError(
                        f"Project script {name!r} callable module {module!r} exists "
                        f"but is not selected ({paths}); include it or specify an "
                        "explicit entrypoint."
                    )
                if len(chosen) != 1:
                    paths = ", ".join(path.as_posix() for path in chosen)
                    raise ProjectMetadataError(
                        f"Project script {name!r} callable module {module!r} is ambiguous "
                        f"because multiple selected files match it ({paths})."
                    )
                if chosen[0].parts and chosen[0].parts[0] == "src":
                    source_root = "src"
                return ProjectEntrypoint(
                    ["python", "-c", _CONSOLE_LAUNCHER, str(name), module, callable_path],
                    source_root,
                    clear_cmd=True,
                )

            if chosen and len(chosen) == 1 and chosen[0].parts and chosen[0].parts[0] == "src":
                source_root = "src"
            if existing and not chosen and selected is not None:
                raise ProjectMetadataError(
                    f"Entrypoint module {target!r} exists in the build context "
                    "but is not selected; include it or specify an explicit entrypoint."
                )
            return ProjectEntrypoint(["python", "-m", target], source_root)
    return ProjectEntrypoint(["python", "-m", "app"])


def detect_entrypoint(context_dir, *, files=None):
    return resolve_project_entrypoint(context_dir, files=files).command

def default_include_paths(
    context_dir,
    exclude_paths=None,
    *,
    exclude_defaults=True,
    requirements_file="requirements.txt",
    log_redact=str,
    notebook_exclude_paths=(),
):
    ctx=Path(context_dir)
    excludes=list(DEFAULT_CONTEXT_EXCLUDES) if exclude_defaults else []
    if exclude_paths is not None:
        excludes.extend(exclude_paths)
    c=[]
    for name in ("src","app","package"):
        if (ctx/name).exists() and not path_is_excluded(name, excludes):
            c.append(name)
    c.extend(
        path.name
        for path in sorted(ctx.glob("*.py"))
        if not path_is_excluded(path.name, excludes)
        and path.name not in c
    )
    for f in ("pyproject.toml","requirements.txt","setup.cfg"):
        if (ctx/f).exists() and not path_is_excluded(f, excludes):
            c.append(f)
    if not c:
        c.append(".")
    notebook_excludes = [*excludes, *notebook_exclude_paths]
    dependencies = declared_dependency_names(
        ctx, requirements_file, exclude_paths=notebook_excludes, exclude_defaults=False,
        log_redact=log_redact,
    )
    include_notebooks = bool({"jupyterlab", "notebook"} & dependencies)
    if include_notebooks or logger.isEnabledFor(logging.DEBUG):
        noted_notebook = False

        def select_notebook(path, relative):
            nonlocal noted_notebook
            if path.suffix != ".ipynb":
                return False
            if include_notebooks:
                return True
            if not noted_notebook:
                logger.debug(
                    "%s", log_redact(
                        "Notebooks found but no jupyterlab or notebook dependency is declared."
                    )
                )
                noted_notebook = True
            return False

        for path, relative in iter_files(
            ctx, ["."], exclude_paths=notebook_excludes, exclude_defaults=False,
            file_filter=select_notebook,
        ):
            if c != ["."]:
                c.append(relative.as_posix())
    return c

def find_dependencies(
    context_dir: Path,
    requirements_file: Optional[str]="requirements.txt",
    *,
    exclude_paths=None,
    exclude_defaults=True,
    prefer_requirements=False,
) -> List[Tuple[Path, Path]]:
    """Find dependency files to include in dependency layer."""
    ctx=Path(context_dir); deps=[]
    excludes = (
        [
            exclude
            for exclude in DEFAULT_CONTEXT_EXCLUDES
            if exclude not in VIRTUALENV_EXCLUDES
        ]
        if exclude_defaults
        else []
    )
    if exclude_paths is not None:
        excludes.extend(exclude_paths)
    requirements_relative=relative_context_path(requirements_file or "requirements.txt")
    req_path=ctx/requirements_relative
    if prefer_requirements and req_path.is_file():
        return [(req_path, requirements_relative)]
    
    venv_dirs=['venv','.venv','env']
    for venv in venv_dirs:
        venv_path=ctx/venv
        if venv_path.exists():
            for item, relative in iter_files(
                ctx,
                [venv],
                exclude_paths=excludes,
                exclude_defaults=False,
            ):
                if (
                    "site-packages" in relative.parts
                    and relative.parts.index("site-packages") > 0
                    and "__pycache__" not in relative.parts
                    and relative.suffix != ".pyc"
                ):
                    deps.append((item, relative))
            if deps:
                break
    
    if not deps:
        if req_path.is_file() and conda_prefix(ctx, requirements_relative) is None:
            deps.append((req_path, requirements_relative))
    
    return deps
