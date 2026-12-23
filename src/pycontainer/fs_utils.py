import errno
import fnmatch
import hashlib
import io
import os
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import dropwhile
from pathlib import Path, PureWindowsPath


DEFAULT_CONTEXT_EXCLUDES = (
    "**/.git",
    "**/.hg",
    "**/.svn",
    "**/.venv",
    "**/venv",
    "**/env",
    "**/__pycache__",
    "**/.pytest_cache",
    "**/.mypy_cache",
    "**/.ruff_cache",
    "**/.tox",
    "**/.nox",
    "**/.pycontainer",
    "**/.cache",
    "**/.hypothesis",
    "**/.ipynb_checkpoints",
    "**/build",
    "**/dist",
    "**/tests",
    "**/test",
    "**/fixtures",
    "setup.py",
    "**/test.py",
    "**/test_*.py",
    "**/*_test.py",
)
VIRTUALENV_EXCLUDES = ("**/.venv", "**/venv", "**/env")
MAX_PROJECT_FILE_BYTES = 16 * 1024 * 1024


class FileTooLargeError(ValueError):
    """Raised when a file read into memory exceeds its size bound."""


@dataclass(frozen=True)
class LiteralContextPath:
    """One exact context-relative file path, compared literally instead of as a pattern.

    Deliberately not a ``str`` so wildcard characters in the name are never globbed and
    de-duplication cannot merge it with an equal user pattern.
    """

    parts: tuple


def read_bytes_limited(path, limit=None):
    """Read a whole file into memory, refusing files larger than ``limit`` bytes."""
    limit = MAX_PROJECT_FILE_BYTES if limit is None else limit
    with open(path, "rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise FileTooLargeError(f"{path} is larger than {limit} bytes.")
    return data


def read_text_limited(path, limit=None, encoding=None):
    """Bounded equivalent of ``Path.read_text``: same decoding and newline handling."""
    data = read_bytes_limited(path, limit)
    return io.TextIOWrapper(io.BytesIO(data), encoding=encoding).read()


def ensure_dir(path):
    p=Path(path); p.mkdir(parents=True, exist_ok=True); return p


def relative_context_path(path):
    normalized = str(path).replace("\\", "/").removeprefix("./").rstrip("/")
    relative = Path(normalized or ".")
    windows_path = PureWindowsPath(normalized)
    if (
        relative.is_absolute()
        or windows_path.drive
        or windows_path.root
        or ".." in relative.parts
    ):
        raise ValueError(f"Context paths must be relative and stay inside the context: {path!r}")
    return relative


def context_file_path(context_dir, path):
    """Reject file links that escape the context or have no target."""
    context = Path(context_dir)
    path = Path(path)
    try:
        resolved = path.resolve(strict=True)
        resolved_context = context.resolve(strict=True)
    except FileNotFoundError as exc:
        if path.is_symlink():
            raise ValueError(f"{path.name} is a dangling link; it must resolve inside the build context.") from exc
        return path
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Unable to resolve {path.name} inside the build context: {exc}") from exc
    if not resolved.is_relative_to(resolved_context):
        raise ValueError(f"{path.name} must resolve inside the build context.")
    return path


def _glob_matches(path_parts, pattern_parts):
    if not pattern_parts:
        return not path_parts
    if pattern_parts[0] == "**":
        return _glob_matches(path_parts, pattern_parts[1:]) or (
            bool(path_parts) and _glob_matches(path_parts[1:], pattern_parts)
        )
    return bool(path_parts) and fnmatch.fnmatchcase(
        path_parts[0], pattern_parts[0]
    ) and _glob_matches(path_parts[1:], pattern_parts[1:])


def path_is_excluded(relative_path, excludes):
    """Return whether a path or any parent directory matches a pattern."""
    parts = Path(relative_path).as_posix().split("/")
    for exclude in excludes:
        if isinstance(exclude, LiteralContextPath):
            if tuple(parts) == exclude.parts:
                return True
            continue
        pattern = str(exclude).replace("\\", "/").removeprefix("./").rstrip("/")
        if not pattern:
            continue
        if pattern == ".":
            return True
        has_glob = any(character in pattern for character in "*?[")
        if pattern.startswith("**/") and pattern.count("/") == 1:
            component_pattern = pattern[3:]
            if any(character in component_pattern for character in "*?["):
                if any(
                    fnmatch.fnmatchcase(part, component_pattern) for part in parts
                ):
                    return True
            elif component_pattern in parts:
                return True
            continue
        if has_glob and "/" not in pattern and any(
            fnmatch.fnmatchcase(part, pattern) for part in parts
        ):
            return True
        pattern_parts = pattern.split("/")
        for end in range(1, len(parts) + 1):
            candidate_parts = parts[:end]
            if has_glob:
                if _glob_matches(candidate_parts, pattern_parts):
                    return True
            elif candidate_parts[: len(pattern_parts)] == pattern_parts:
                return True
    return False


def _raise_walk_error(error):
    raise error


def _conda_prefix_in_context(base, relative):
    """Check context-relative ancestors and resolved link targets."""
    for parent in (relative, *relative.parents):
        candidate = base / parent
        if (candidate / "conda-meta").is_dir():
            return candidate.absolute()
    absolute = (base / relative).absolute()
    try:
        resolved = absolute.resolve()
    except RuntimeError:
        raise ValueError(
            f"Context symlink {relative.as_posix()!r} is cyclic."
        ) from None
    if resolved != absolute:
        for parent in (resolved, *resolved.parents):
            if (parent / "conda-meta").is_dir():
                return parent
    return None


def conda_prefix(base, relative):
    """Find a Conda prefix containing a context path without reading metadata."""
    base = Path(base)
    relative = relative_context_path(relative)
    prefix = _conda_prefix_in_context(base, relative)
    if prefix is not None:
        return prefix
    for parent in base.absolute().parents:
        if (parent / "conda-meta").is_dir():
            return parent
    return None


def context_exclude_paths(
    context_dir,
    *,
    output_dir=None,
    cache_dir=None,
    output_files=(),
    exclude_paths=(),
    exclude_defaults=True,
):
    """Return root-relative paths and patterns excluded from context scans.

    Each of ``output_files`` that resolves inside the context is excluded as one literal path,
    even before it exists; one outside the context adds nothing.
    """
    excludes: list[str] = list(DEFAULT_CONTEXT_EXCLUDES) if exclude_defaults else []
    context = Path(os.path.abspath(context_dir))
    for generated_path in (output_dir, cache_dir):
        if generated_path is None:
            continue
        absolute_path = Path(os.path.abspath(generated_path))
        for root, path in (
            (context, absolute_path),
            (context.resolve(), absolute_path.resolve()),
        ):
            try:
                excludes.append(path.relative_to(root).as_posix())
            except ValueError:
                continue

    # Scans never traverse directory links, so only the resolved location can be collected.
    literal_paths = []
    for output_file in output_files:
        try:
            relative = Path(os.path.abspath(output_file)).resolve().relative_to(context.resolve())
        except ValueError:
            continue
        literal_paths.append(LiteralContextPath(relative.parts))

    for path in exclude_paths:
        excludes.append(relative_context_path(path).as_posix())
    return tuple(dict.fromkeys([*excludes, *literal_paths]))


def _is_directory_link(path):
    """Detect directory symlinks and Windows junctions (mount points)."""
    if not path.is_dir():
        return False
    reparse_tag = getattr(path.lstat(), "st_reparse_tag", 0)
    return path.is_symlink() or reparse_tag == getattr(
        stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003
    )


def _check_root_links(base, relative):
    """Reject context paths reached through, or naming, a directory link."""
    current = Path(base)
    for index, part in enumerate(relative.parts):
        current = current / part
        if _is_directory_link(current) or (
            current.is_symlink() and index < len(relative.parts) - 1
        ):
            raise ValueError(
                f"Context path {relative.as_posix()!r} traverses a symlink or "
                "junction directory; directory links are never followed."
            )


def _check_selected_link(base, path, relative):
    """Require a selected file symlink to resolve to a file inside the context."""
    link_target = os.readlink(path)
    windows_target = PureWindowsPath(link_target)
    if os.path.isabs(link_target) or windows_target.drive or windows_target.root:
        raise ValueError(
            f"Selected symlink {relative.as_posix()!r} must use a relative target."
        )
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError(
            f"Selected symlink {relative.as_posix()!r} is dangling or cyclic."
        ) from None
    if not target.is_relative_to(Path(base).resolve()) or not target.is_file():
        raise ValueError(
            f"Selected symlink {relative.as_posix()!r} must point to a file inside "
            "the build context."
        )


def _check_conda_root(base, relative):
    """Reject an include path at or inside a Conda environment prefix."""
    if conda_prefix(base, relative) is not None:
        raise ValueError(
            f"Include path {relative.as_posix()!r} is inside a Conda "
            "environment; host Conda environments are never copied into "
            "the image."
        )


def glob_root(pattern):
    """Return the literal leading directory a context glob can match beneath."""
    parts = []
    for part in relative_context_path(pattern).parts:
        if any(character in part for character in "*?["):
            break
        parts.append(part)
    return Path(*parts) if parts else Path(".")


def iter_files(
    base,
    relative_paths,
    *,
    exclude_paths=None,
    exclude_defaults=True,
    match_patterns=None,
    file_filter=None,
):
    """Yield unique context files, pruning excluded directories during traversal.

    Directory symlinks and junctions are never followed: an include path that
    names or traverses one is rejected and nested ones are pruned. Selected
    file symlinks must use a relative target resolving to a file inside the
    context. ``match_patterns`` and ``file_filter`` are applied before file
    validation.
    """
    base = Path(base)
    excludes = list(DEFAULT_CONTEXT_EXCLUDES) if exclude_defaults else []
    if exclude_paths is not None:
        excludes.extend(exclude_paths)

    def selected(path, relative):
        if match_patterns is not None and not path_is_excluded(relative, match_patterns):
            return False
        if path.is_symlink():
            if _conda_prefix_in_context(base, relative) is not None:
                return False
            _check_selected_link(base, path, relative)
        return path.is_file()

    seen = set()
    for relative_path in relative_paths:
        relative = relative_context_path(relative_path)
        if path_is_excluded(relative, excludes):
            continue
        if match_patterns is not None:
            _check_conda_root(base, relative)
        if conda_prefix(base, relative) is not None:
            continue
        absolute = base / relative
        _check_root_links(base, relative)
        if absolute.is_dir():
            for root, directories, filenames in os.walk(
                absolute, topdown=True, onerror=_raise_walk_error
            ):
                root_path = Path(root)
                root_relative = root_path.relative_to(base)
                directories[:] = sorted(
                    directory
                    for directory in directories
                    if not path_is_excluded(root_relative / directory, excludes)
                    and not _is_directory_link(root_path / directory)
                    and _conda_prefix_in_context(base, root_relative / directory) is None
                )
                for filename in sorted(filenames):
                    child = root_path / filename
                    child_relative = child.relative_to(base)
                    relative_name = child_relative.as_posix()
                    if (
                        relative_name not in seen
                        and not path_is_excluded(child_relative, excludes)
                        and (file_filter is None or file_filter(child, child_relative))
                        and selected(child, child_relative)
                    ):
                        seen.add(relative_name)
                        yield child, child_relative
        elif absolute.is_file() or absolute.is_symlink():
            child_relative = absolute.relative_to(base)
            relative_name = child_relative.as_posix()
            if (
                relative_name not in seen
                and not path_is_excluded(child_relative, excludes)
                and (file_filter is None or file_filter(absolute, child_relative))
                and selected(absolute, child_relative)
            ):
                seen.add(relative_name)
                yield absolute, child_relative


def select_context_files(base, include_paths, excludes, conditional_includes=()):
    """Return the single deterministic (absolute, relative) application selection.

    Ordinary include paths keep their existing order; files added only by
    active conditional include globs follow in POSIX path order. Every exclude
    pattern wins over both. ``excludes`` must already contain any default
    patterns. A selected file symlink must target another selected file, so
    exclusions win over links.
    """
    files = list(
        iter_files(base, include_paths, exclude_paths=excludes, exclude_defaults=False)
    )
    if conditional_includes:
        seen = {relative.as_posix() for _, relative in files}
        roots = sorted({glob_root(pattern).as_posix() for pattern in conditional_includes})
        added = [
            (path, relative)
            for path, relative in iter_files(
                base,
                roots,
                exclude_paths=excludes,
                exclude_defaults=False,
                match_patterns=conditional_includes,
            )
            if relative.as_posix() not in seen
        ]
        files.extend(sorted(added, key=lambda item: item[1].as_posix()))
    # Lexical membership keeps the link valid inside the image. A ``..`` after
    # a descending component could climb out of a pruned directory link that
    # the image lacks, so targets may only climb first and then descend, and
    # never above the context root, which the image root mirrors. The lexical
    # check is case-exact so a link valid on Windows cannot dangle on Linux.
    lexical_paths = {os.path.abspath(path) for path, _ in files}
    resolved_paths = {
        os.path.normcase(os.path.realpath(path))
        for path, _ in files
        if not path.is_symlink()
    }
    for path, relative in files:
        if path.is_symlink():
            text = os.readlink(path)
            parts = [
                part
                for part in text.replace(os.altsep or os.sep, os.sep).split(os.sep)
                if part not in ("", ".")
            ]
            climbs = len(parts) - len(list(dropwhile(lambda part: part == "..", parts)))
            target = path.parent / text
            if (
                ".." in parts[climbs:]
                or climbs >= len(relative.parts)
                or os.path.abspath(target) not in lexical_paths
                or os.path.normcase(os.path.realpath(target)) not in resolved_paths
            ):
                raise ValueError(
                    f"Selected symlink {relative.as_posix()!r} must target "
                    "another selected file."
                )
    return files


@contextmanager
def file_lock(path, *, blocking=True):
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            # Poll the nonblocking CRT lock so blocking callers retry only contention.
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not blocking:
                        raise BlockingIOError(
                            error.errno, "Lock is already held", str(lock_path)
                        ) from error
                    time.sleep(0.05)

            try:
                # Windows can lock beyond EOF, so initialize only after locking.
                lock.seek(0, os.SEEK_END)
                if lock.tell() == 0:
                    lock.write(b"\0")
                    lock.flush()
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            operation = fcntl.LOCK_EX
            if not blocking:
                operation |= fcntl.LOCK_NB
            try:
                fcntl.flock(lock.fileno(), operation)
            except OSError as error:
                if not blocking and error.errno in (errno.EACCES, errno.EAGAIN):
                    raise BlockingIOError(
                        error.errno, "Lock is already held", str(lock_path)
                    ) from error
                raise

            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def output_directory_lock_path(output_dir):
    output_path = Path(output_dir).resolve()
    output_key = hashlib.sha256(os.fsencode(str(output_path))).hexdigest()
    return output_path.parent / f".pycontainer-build-{output_key}.lock"


@contextmanager
def output_directory_lock(output_dir):
    lock_path = output_directory_lock_path(output_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    lock = file_lock(lock_path, blocking=False)
    try:
        lock.__enter__()
    except BlockingIOError as error:
        raise RuntimeError(
            f"Another build is using output directory {Path(output_dir).resolve()}; "
            "concurrent writes to the same output are not supported."
        ) from error
    try:
        yield
    finally:
        lock.__exit__(None, None, None)
