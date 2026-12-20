"""Install locked wheels only from the artifact URLs a lockfile records (PDM ``static_urls``).

Each selected wheel is fetched from its recorded HTTPS URL without redirects or
fallback sources, verified against the locked hash in host temp space, and then
installed by name and version from that private wheelhouse with pip's locked,
isolated mode (``--no-index``). URLs never appear in diagnostics.
"""
import hashlib
import http.client
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

from .dependencies import (
    INSTALL_TIMEOUT_SECONDS,
    MAX_STAGED_BYTES,
    MISSING_PIP_MESSAGE,
    _LOCKFILE_STAGING_PREFIX,
    install_requirements,
    target_wheel_platforms,
)
from .lockfiles import LockedFile, LockedPackage, LockfileError, LockfileMissingPipError
from .registry_client import NoRedirect

# The core has no runtime dependencies: importing this module (via the builder) must work
# without packaging or pip. Static-URL installs then fail explicitly before any download.
try:
    from packaging.tags import compatible_tags, cpython_tags
    from packaging.utils import parse_wheel_filename
except ImportError:  # pragma: no cover - exercised when only pip is installed
    try:
        from pip._vendor.packaging.tags import compatible_tags, cpython_tags
        from pip._vendor.packaging.utils import parse_wheel_filename
    except ImportError:
        compatible_tags = cpython_tags = parse_wheel_filename = None

DOWNLOAD_TIMEOUT_SECONDS = 60
_CHUNK_SIZE = 1024 * 1024
# pip expands the manylinux2014 floor to these legacy x86_64 aliases for --platform.
_LEGACY_X86_64 = ("manylinux2010_x86_64", "manylinux1_x86_64")


def ssl_context() -> ssl.SSLContext:
    """TLS verification for artifact hosts; tests substitute a private CA."""
    return ssl.create_default_context()


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context()), NoRedirect)


def _supported_tags(python_version: str, platforms: Sequence[str]) -> List[str]:
    major, minor = (int(part) for part in python_version.split("."))
    expanded = list(platforms)
    if "manylinux2014_x86_64" in expanded:
        expanded.extend(_LEGACY_X86_64)
    interpreter = f"cp{major}{minor}"
    tags = [
        *cpython_tags((major, minor), abis=[interpreter], platforms=expanded),
        *compatible_tags((major, minor), interpreter=interpreter, platforms=expanded),
    ]
    return list(dict.fromkeys(str(tag) for tag in tags))


def select_wheel(package: LockedPackage, supported: Sequence[str]) -> LockedFile:
    """Choose the most specific target-compatible recorded wheel, then the highest build tag."""
    rank = {tag: position for position, tag in enumerate(supported)}
    candidates = []
    for artifact in dict.fromkeys(package.files):
        _, _, build, tags = parse_wheel_filename(artifact.filename)
        positions = [rank[str(tag)] for tag in tags if str(tag) in rank]
        if positions:
            candidates.append((min(positions), build, artifact))
    if not candidates:
        raise LockfileError(
            f"pdm.lock records no wheel for {package.name} {package.version} that is compatible "
            "with the target platform, Python and libc; source builds are unsupported."
        )
    best_rank = min(position for position, _, _ in candidates)
    best_build = max(build for position, build, _ in candidates if position == best_rank)
    best = [artifact for position, build, artifact in candidates if (position, build) == (best_rank, best_build)]
    if len(best) > 1:
        raise LockfileError(
            f"pdm.lock records more than one equally specific wheel for {package.name} "
            f"{package.version}; relock so one artifact is selected."
        )
    return best[0]


def _download(artifact: LockedFile, label: str, destination: Path, opener, budget: List[int], deadline: float) -> None:
    failure = (
        f"Could not download the recorded wheel for {label} from its recorded URL; "
        "no other source is tried."
    )
    algorithm, _, expected = artifact.hash.partition(":")
    digest = hashlib.new(algorithm)
    request = urllib.request.Request(
        artifact.url, headers={"Accept-Encoding": "identity", "User-Agent": "pycontainer"}
    )
    reason = None
    try:
        timeout = max(0.1, min(DOWNLOAD_TIMEOUT_SECONDS, deadline - time.monotonic()))
        with opener.open(request, timeout=timeout) as response, open(destination, "xb") as output:
            if response.status != 200:
                reason = f"HTTP {response.status}"
            else:
                while True:
                    if time.monotonic() > deadline:
                        reason = f"exceeded {INSTALL_TIMEOUT_SECONDS} seconds"
                        break
                    # read1 returns after one socket read, so a trickling server cannot hold a
                    # single call open past the deadline by more than the socket timeout.
                    chunk = response.read1(_CHUNK_SIZE)
                    if not chunk:
                        break
                    budget[0] += len(chunk)
                    if budget[0] > MAX_STAGED_BYTES:
                        reason = f"recorded wheels exceed {MAX_STAGED_BYTES} bytes"
                        break
                    digest.update(chunk)
                    output.write(chunk)
    except urllib.error.HTTPError as exc:
        reason = f"HTTP {exc.code}"
    except (urllib.error.URLError, http.client.HTTPException, socket.timeout, ssl.SSLError, OSError) as exc:
        reason = type(exc).__name__
    if reason is None and digest.hexdigest() != expected:
        reason = "the downloaded wheel does not match its locked hash"
    if reason is not None:
        destination.unlink(missing_ok=True)
        raise LockfileError(f"{failure} ({reason})") from None


def install_locked_artifacts(
    packages: Iterable[LockedPackage],
    destination: Path,
    context_dir: Path,
    os_name: str,
    arch: str,
    python_version: str,
    base_image: str,
    base_config: Optional[dict],
    *,
    variant: Optional[str] = None,
    base_image_tag_verified: bool = False,
    environment_snapshot: Optional[Mapping[str, str]] = None,
) -> Tuple[LockedFile, ...]:
    """Fetch and verify each package's recorded wheel, then install only those wheels."""
    if cpython_tags is None:
        raise LockfileMissingPipError(MISSING_PIP_MESSAGE.format(python=sys.executable))
    packages = list(packages)
    platforms = target_wheel_platforms(
        os_name, arch, base_image, base_config,
        base_image_tag_verified=base_image_tag_verified, variant=variant,
    )
    supported = _supported_tags(python_version, platforms)
    selected = [(package, select_wheel(package, supported)) for package in packages]
    if not selected:
        destination.mkdir(parents=True, exist_ok=True)
        return ()
    opener = _opener()
    budget = [0]
    deadline = time.monotonic() + INSTALL_TIMEOUT_SECONDS
    with tempfile.TemporaryDirectory(prefix="pycontainer-artifacts-") as wheelhouse, \
            tempfile.TemporaryDirectory(prefix=_LOCKFILE_STAGING_PREFIX, dir=context_dir.resolve()) as staging:
        lines = ["# Generated by pycontainer from recorded lockfile artifacts; do not edit."]
        for package, artifact in selected:
            _download(
                artifact, f"{package.name} {package.version}", Path(wheelhouse) / artifact.filename,
                opener, budget, deadline,
            )
            lines.append(f"{package.name}=={package.version} --hash={artifact.hash}")
        requirements = Path(staging) / "locked-artifacts.txt"
        requirements.write_text("\n".join(lines) + "\n", encoding="utf-8")
        install_requirements(
            requirements, destination, context_dir, os_name, arch, python_version,
            base_image, base_config, variant=variant, locked=True,
            base_image_tag_verified=base_image_tag_verified,
            environment_snapshot=environment_snapshot,
            wheelhouse=Path(wheelhouse),
        )
    return tuple(artifact for _, artifact in selected)
