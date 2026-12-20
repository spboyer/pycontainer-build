import copy, hashlib, json, os, re, shutil, tarfile, tempfile, logging, traceback
from dataclasses import asdict, dataclass, field
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar
from pathlib import Path
from types import MemberDescriptorType
from typing import Any, Callable, Optional, List, Dict, Tuple, Literal, overload
from .config import (
    BuildConfig, MULTI_PLATFORM_SCAN_ERROR, canonical_registry, _is_generated_label,
    validate_exposed_ports,
)
from .tags import GitTagError
from .system_packages import report_system_packages
from .blob_store import (
    BlobIntegrityError,
    HASH_CHUNK_SIZE as _HASH_CHUNK_SIZE,
    blob_matches as _blob_matches,
    create_temporary_file as _create_temporary_file,
    digest_filename as _digest_filename,
    hash_file as _hash_file,
    publish_content_addressed as _publish_content_addressed,
)
from .fs_utils import (
    VIRTUALENV_EXCLUDES,
    context_exclude_paths,
    ensure_dir,
    output_directory_lock,
    output_directory_lock_path,
    relative_context_path,
    select_context_files,
)


class LayerIntegrityError(BlobIntegrityError):
    """Raised when a staged layer does not match its expected content."""


class UnsupportedPlatformError(ValueError):
    """Raised when a base image cannot satisfy the requested platform."""


OCI_INDEX_MEDIA_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
IMAGE_MANIFEST_MEDIA_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
IMAGE_CONFIG_MEDIA_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}


def _write_content_addressed_bytes(
    destination: Path, content: bytes, digest: str
) -> Tuple[str, int]:
    staged = _create_temporary_file(destination.parent, destination.name)
    try:
        with staged.open("wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        actual_digest, size = _hash_file(staged)
        if actual_digest != digest:
            raise LayerIntegrityError(
                f"Staged blob hashes to {actual_digest}, not {digest}."
            )
        return _publish_content_addressed(staged, destination, digest, size)
    finally:
        staged.unlink(missing_ok=True)


def _atomic_write_bytes(destination: Path, content: bytes) -> None:
    descriptor, name = tempfile.mkstemp(
        prefix=f".{destination.name}-", suffix=".tmp", dir=destination.parent
    )
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


def _generated_exposed_ports(config, exposed_ports):
    """True while ``exposed_ports`` is still the unedited framework-generated default."""
    return (
        getattr(config, "_framework_ports_generated", False)
        and exposed_ports is getattr(config, "_framework_generated_ports", None)
        and not getattr(exposed_ports, "specified", False)
        and tuple(exposed_ports) == getattr(config, "_framework_ports_snapshot", ())
    )


def parse_platform_variant(platform: str) -> Optional[str]:
    """Return an optional platform variant after validating the platform string."""
    parse_platform(platform)
    parts = platform.split("/")
    return parts[2] if len(parts) == 3 else None


def _diagnostic_needs_redaction(value, redact) -> bool:
    pending = [value]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, dict):
            pending.extend(current.keys())
            pending.extend(current.values())
        elif isinstance(current, (tuple, list, set, frozenset)):
            pending.extend(current)
        elif isinstance(current, os.PathLike):
            pending.append(os.fspath(current))
        else:
            text = (
                current.decode("utf-8", errors="surrogateescape")
                if isinstance(current, bytes)
                else current if isinstance(current, str) else repr(current)
            )
            if redact(text) != text:
                return True
    return False


def _redacted_os_error(error: OSError, redact) -> OSError:
    """Rebuild an OSError with redacted text while keeping errno and filenames."""
    def text(value):
        if value is None:
            return None
        if not isinstance(value, (str, bytes, os.PathLike)):
            return "<redacted>" if _diagnostic_needs_redaction(value, redact) else value
        value = os.fspath(value)
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="surrogateescape")
        return redact(value)

    filename, filename2 = text(error.filename), text(error.filename2)
    if isinstance(error.errno, int) and error.strerror is not None:
        args = (text(error.errno), text(error.strerror), filename)
    else:
        args = (redact(str(error)),)
    standard_types = (
        OSError, BlockingIOError, ChildProcessError, ConnectionError,
        BrokenPipeError, ConnectionAbortedError, ConnectionRefusedError,
        ConnectionResetError, FileExistsError, FileNotFoundError,
        InterruptedError, IsADirectoryError, NotADirectoryError,
        PermissionError, ProcessLookupError, TimeoutError,
    )
    # Custom constructors may regenerate the very text being redacted.
    error_type = type(error) if type(error) in standard_types else OSError
    replacement = error_type(*args)
    winerror = getattr(error, "winerror", None)
    if winerror is not None:
        replacement.winerror = text(winerror)
    if filename is not None and replacement.filename is None:
        replacement.filename = filename
    if filename2 is not None:
        replacement.filename2 = filename2
    characters_written = getattr(error, "characters_written", None)
    if isinstance(characters_written, int) and not _diagnostic_needs_redaction(
        characters_written, redact
    ):
        replacement.characters_written = characters_written
    return replacement


def _validate_registry_descriptor(
    descriptor: Dict, description: str
) -> Tuple[str, int, str]:
    if not isinstance(descriptor, dict):
        raise RegistryRequestError(f"{description} is not a descriptor object.")
    digest = descriptor.get("digest")
    try:
        _digest_filename(digest)
    except ValueError as error:
        raise RegistryRequestError(f"{description} has an invalid digest.") from error
    size = descriptor.get("size")
    if type(size) is not int or size < 0:
        raise RegistryRequestError(f"{description} has an invalid size.")
    media_type = descriptor.get("mediaType")
    if not isinstance(media_type, str) or not media_type:
        raise RegistryRequestError(f"{description} has an invalid media type.")
    return digest, size, media_type


def _select_index_descriptor(
    index: Dict, os_name: str, arch: str, variant: Optional[str],
    subject: str = "Base image",
) -> Tuple[Dict, Optional[str]]:
    """Pick the one index descriptor for a platform; ``subject`` names the image in errors."""
    descriptors = index.get("manifests")
    if not isinstance(descriptors, list):
        raise RegistryRequestError(f"{subject} index does not contain a manifest list.")

    candidates = []
    available = []
    for descriptor in descriptors:
        if not isinstance(descriptor, dict):
            raise RegistryRequestError(f"{subject} index contains an invalid descriptor.")
        platform = descriptor.get("platform")
        if not isinstance(platform, dict):
            continue
        descriptor_os = platform.get("os")
        descriptor_arch = platform.get("architecture")
        descriptor_variant = platform.get("variant")
        if (
            not isinstance(descriptor_os, str)
            or not descriptor_os
            or not isinstance(descriptor_arch, str)
            or not descriptor_arch
        ):
            continue
        if descriptor_variant is not None and (
            not isinstance(descriptor_variant, str) or not descriptor_variant
        ):
            raise RegistryRequestError(
                f"{subject} index contains an invalid platform variant."
            )
        available.append(
            f"{descriptor_os}/{descriptor_arch}"
            + (f"/{descriptor_variant}" if descriptor_variant else "")
        )
        if descriptor_os == os_name and descriptor_arch == arch:
            candidates.append((descriptor, descriptor_variant))

    if variant is not None:
        candidates = [item for item in candidates if item[1] == variant]
    else:
        unqualified = [item for item in candidates if item[1] is None]
        if len(unqualified) == 1:
            candidates = unqualified

    if len(candidates) == 1:
        return candidates[0]
    target = f"{os_name}/{arch}" + (f"/{variant}" if variant else "")
    available_text = ", ".join(sorted(set(available))) or "none"
    if not candidates:
        raise UnsupportedPlatformError(
            f"{subject} has no exact manifest for {target}. "
            f"Available platforms: {available_text}."
        )
    raise UnsupportedPlatformError(
        f"{subject} has multiple manifests matching {target}; specify an exact "
        f"variant. Available platforms: {available_text}."
    )
from .oci import (
    OCI_INDEX_MEDIA_TYPE,
    OCI_MANIFEST_MEDIA_TYPE,
    OCILayer,
    OCIManifestDescriptor,
    build_config_json,
    build_image_index_json,
    build_index_json,
    build_layout_index_json,
    build_manifest_json,
    build_oci_layout,
    parse_platform,
)
from .project import (
    CONDA_FILES, MissingRequirementsFileError, detect_conda_inputs,
    default_include_paths, find_dependencies, resolve_project_entrypoint,
)
from .fs_utils import conda_prefix, relative_context_path
from .framework import _configured_command, _environment_port, apply_framework_defaults
from .release_notes import release_notes_labels
from .registry_client import (
    RegistryClient,
    RegistryRequestError,
    parse_image_reference,
)
from .auth import get_mirror_auth, get_registry_auth
from . import artifact
from . import provenance as slsa
from .base_trust import (
    TrustVerificationError,
    canonical_repository,
    validate_trust_policy,
    verify_base_image,
)
from .signing import SigningError, create_signer
from .registry_mirrors import MirroredPullClient
from .local_image import (
    LocalImageError,
    check_local_image_bounds,
    open_local_image_source,
    parse_local_image_reference,
    verify_layer_diff_ids,
)
from .cache import LayerCache, app_layer_arcname, emitted_hardlinks, ordered_app_files
from .remote_cache import (
    RegistryLayerCache,
    RemoteCacheError,
    app_layer_cache_key,
    parse_cache_spec,
)
from .dependency_cache import (
    MAX_INVENTORY_BYTES,
    DependencyCacheMiss,
    decode_inventory,
    dependency_cache_key,
    encode_inventory,
    materialize_requirements_snapshot,
)
from .dependency_groups import (
    GROUPS,
    decode_group_bundle,
    encode_group_bundle,
    group_bundle_key,
    group_layer_key,
    partition_staged_files,
    plan_groups,
)
from .history import BuildHistory, BuildTiming
from .sbom import generate_sbom
from .squash import SquashError, squash_layers
from .layer_analysis import analyze_platform, shared_blobs
from .tags import local_reference_names
from .security import SECURITY_DIR, render_security_fragments, write_security_fragments
from .dependencies import (
    _LOCKFILE_STAGING_PREFIX,
    PipConfigurationSnapshotError,
    create_console_entrypoints,
    ensure_pip_available,
    install_locked_requirements,
    install_requirements,
    reject_credentialed_direct_urls,
    reject_shipped_credentials,
    staged_packages,
    stage_virtualenv,
    strip_type_stubs,
    target_python_full_version,
    target_python_version,
    target_libc_config,
    target_wheel_platform,
    validate_target_platform,
)
from .locked_artifacts import install_locked_artifacts
from .lockfiles import (
    _locked_verification_backend,
    _locked_verification_roots,
    LockfileError,
    detect_lockfile, load_lockfile, preflight_lockfile, target_environment,
    verify_locked_installation,
)

DEFAULT_REQUIREMENTS_FILE = "requirements.txt"

logger=logging.getLogger(__name__)

def _configured_streamlit_port(arguments):
    port = None
    normalized = [str(arg).replace("\\", "/").removeprefix("./") for arg in arguments]
    executable, command_arguments, _, _ = _configured_command(normalized)
    if executable != "streamlit":
        return None
    for index, argument in enumerate(command_arguments):
        if argument == "--":
            break
        if argument.startswith("--server.port="):
            port = _environment_port(argument.partition("=")[2], "--server.port")
        elif argument == "--server.port":
            value = command_arguments[index + 1] if index + 1 < len(command_arguments) else None
            port = _environment_port(value, "--server.port")
    return port


def write_app_files(tar, files, workdir: str, reproducible: bool, opener=None) -> List[Tuple[Path, Path]]:
    """Write application files to ``tar`` exactly as the application layer stores them.

    ``opener`` replaces ``open(path, "rb")`` so callers can observe the content as it is written.
    Returns the written files in member order, for ``emitted_hardlinks``.
    """
    opener = opener or (lambda path, _info: open(path, "rb"))
    written = []
    for abs_path, rel in ordered_app_files(files, reproducible):
        info = tar.gettarinfo(abs_path, arcname=app_layer_arcname(workdir, rel))
        if info is None:
            raise ValueError(f"Selected application file {rel.as_posix()!r} has an unsupported type.")
        written.append((abs_path, rel))
        if info.issym():
            info.linkname = info.linkname.replace(os.sep, "/")
        if reproducible:
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
        if info.isreg():
            with opener(abs_path, info) as source:
                tar.addfile(info, source)
        else:
            tar.addfile(info)
    return written


UNCOMPRESSED_LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar"
SQUASH_HISTORY_CREATOR = "pycontainer-build --squash"
COPY_LAYER_CACHE_VERSION = 1


def _append_squash_history(
    cfg: Dict,
    base_layer_count: int,
    source_layer_count: int,
    copy_sources: Optional[List[str]] = None,
) -> None:
    """Describe the squashed layer only when base history already aligns with its layers."""
    history = cfg.get("history")
    if not isinstance(history, list):
        return
    layered = [entry for entry in history if not (isinstance(entry, dict) and entry.get("empty_layer"))]
    if len(layered) not in (base_layer_count, base_layer_count + source_layer_count):
        return
    if len(layered) == base_layer_count + source_layer_count:
        to_remove = source_layer_count
        for index in range(len(history) - 1, -1, -1):
            entry = history[index]
            if not (isinstance(entry, dict) and entry.get("empty_layer")):
                del history[index]
                to_remove -= 1
                if not to_remove:
                    break
    record = {
        "created_by": SQUASH_HISTORY_CREATOR,
        "comment": f"Squashed {source_layer_count} builder-created layers; base layers unchanged.",
    }
    if copy_sources:
        record["comment"] += " Copy sources: " + "; ".join(copy_sources)
    history.append(record)


def _append_builder_history(
    cfg: Dict, base_layer_count: int, builder_records: List[Dict]
) -> None:
    """Make the copy build's non-empty history align one-for-one with its layers."""
    history = cfg.setdefault("history", [])
    if not isinstance(history, list):
        raise LayerIntegrityError("Base image history is not a list.")
    layered = [
        entry for entry in history
        if not (isinstance(entry, dict) and entry.get("empty_layer"))
    ]
    if len(layered) > base_layer_count:
        raise LayerIntegrityError(
            "Base image has more non-empty history entries than filesystem layers."
        )
    for _ in range(base_layer_count - len(layered)):
        history.append({
            "created_by": "base image layer (history unavailable)",
            "empty_layer": False,
        })
    history.extend(builder_records)


def _verify_builder_image_consistency(
    cfg: Dict, layers: List[OCILayer]
) -> None:
    history = cfg.get("history")
    if not isinstance(history, list):
        raise LayerIntegrityError("Copy build image history is unavailable.")
    non_empty = [
        entry for entry in history
        if not (isinstance(entry, dict) and entry.get("empty_layer"))
    ]
    if len(non_empty) != len(layers):
        raise LayerIntegrityError(
            f"Image history has {len(non_empty)} non-empty entries for "
            f"{len(layers)} filesystem layers."
        )
    for layer in layers[len(layers) - len(non_empty):]:
        if layer.media_type == UNCOMPRESSED_LAYER_MEDIA_TYPE:
            digest, _ = _hash_file(Path(layer.tar_path))
            if digest != layer.digest:
                raise LayerIntegrityError(
                    f"Builder layer {layer.digest} hashes to {digest}."
                )


@dataclass
class PlatformImage:
    """One platform-specific image manifest built for an image index."""

    platform: Dict[str, str]
    manifest_digest: str
    manifest_size: int
    config_digest: str
    config_size: int
    layers: List[OCILayer]
    app_layer_count: int
    base_exposed_ports: List[str] = field(default_factory=list)
    dependency_layer_digests: List[str] = field(default_factory=list)
    copy_layer_digest: Optional[str] = None


def _read_verified_blob(layers_dir: Path, digest: str, size: int, description: str) -> bytes:
    path = layers_dir / _digest_filename(digest)
    if path.is_symlink() or not path.is_file():
        raise LayerIntegrityError(f"{description} blob {digest} is missing.")
    content = path.read_bytes()
    actual = "sha256:" + hashlib.sha256(content).hexdigest()
    if actual != digest or len(content) != size:
        raise LayerIntegrityError(
            f"{description} blob {digest} does not match its descriptor."
        )
    return content


def _verify_platform_image(
    layers_dir: Path, image: PlatformImage, check_diff_ids: bool = False
) -> None:
    """Check manifest, config, platform, layer and DiffID agreement for one image."""
    target = "/".join(
        image.platform[key]
        for key in ("os", "architecture", "variant")
        if key in image.platform
    )
    manifest = json.loads(
        _read_verified_blob(
            layers_dir, image.manifest_digest, image.manifest_size, f"{target} manifest"
        )
    )
    if manifest.get("mediaType") != OCI_MANIFEST_MEDIA_TYPE:
        raise LayerIntegrityError(f"{target} manifest has an unexpected media type.")
    expected_config = {
        "mediaType": "application/vnd.oci.image.config.v1+json",
        "digest": image.config_digest,
        "size": image.config_size,
    }
    if manifest.get("config") != expected_config:
        raise LayerIntegrityError(f"{target} manifest config descriptor does not match.")
    if manifest.get("layers") != [layer.to_descriptor() for layer in image.layers]:
        raise LayerIntegrityError(f"{target} manifest layers do not match the build.")
    config = json.loads(
        _read_verified_blob(
            layers_dir, image.config_digest, image.config_size, f"{target} config"
        )
    )
    if (
        config.get("os") != image.platform.get("os")
        or config.get("architecture") != image.platform.get("architecture")
        or config.get("variant") != image.platform.get("variant")
    ):
        raise LayerIntegrityError(
            f"{target} config platform does not match its index descriptor."
        )
    diff_ids = config.get("rootfs", {}).get("diff_ids")
    if not isinstance(diff_ids, list) or len(diff_ids) != len(image.layers):
        raise LayerIntegrityError(
            f"{target} config has {len(diff_ids or [])} DiffIDs for "
            f"{len(image.layers)} layers."
        )
    for position, (layer, diff_id) in enumerate(zip(image.layers, diff_ids), 1):
        if layer.media_type == UNCOMPRESSED_LAYER_MEDIA_TYPE and diff_id != layer.digest:
            raise LayerIntegrityError(
                f"{target} layer {position} DiffID does not match its uncompressed digest."
            )
        if not _blob_matches(
            layers_dir / _digest_filename(layer.digest), layer.digest, layer.size
        ):
            raise LayerIntegrityError(
                f"{target} layer {position} blob {layer.digest} is missing or corrupt."
            )
    if check_diff_ids:
        # Compressed base layers need decompression; done once, before publication.
        try:
            snapshot_layers=[
                OCILayer(
                    layer.media_type, layer.digest, layer.size,
                    str(layers_dir / _digest_filename(layer.digest)),
                )
                for layer in image.layers
            ]
            verify_layer_diff_ids(snapshot_layers, config)
        except (BlobIntegrityError, LocalImageError) as error:
            raise LayerIntegrityError(
                f"{target} layer DiffIDs their content: {error}"
            ) from error


def _verify_image_index(
    layers_dir: Path,
    index_digest: str,
    index_size: int,
    images: List[PlatformImage],
    check_diff_ids: bool = False,
) -> None:
    """Check that an index blob references exactly the verified platform images."""
    index = json.loads(
        _read_verified_blob(layers_dir, index_digest, index_size, "Image index")
    )
    expected = [
        {
            "mediaType": OCI_MANIFEST_MEDIA_TYPE,
            "digest": image.manifest_digest,
            "size": image.manifest_size,
            "platform": image.platform,
        }
        for image in images
    ]
    if index.get("manifests") != expected:
        raise LayerIntegrityError("Image index descriptors do not match the built images.")
    platforms = [tuple(sorted(image.platform.items())) for image in images]
    if len(set(platforms)) != len(platforms):
        raise LayerIntegrityError("Image index contains duplicate platforms.")
    for image in images:
        _verify_platform_image(layers_dir, image, check_diff_ids)


class StageDiagnostics:
    """Metadata-only state collected during an opted-in stage build."""

    SCHEMA_VERSION = 1
    FINAL = "final"

    def __init__(
        self, config: BuildConfig, mode: Literal["on-failure", "always"],
        *, python: Optional[str] = None,
    ):
        self.config = config
        self.mode: Literal["on-failure", "always"] = mode
        self.python = python
        self._build_phase_finished = False
        self._post_build_failure = False
        # A matrix parent only aggregates per-Python children; it owns no stage records.
        self.matrix = python is None and bool(config.python_versions)
        self._variants: Dict[str, "StageDiagnostics"] = {}
        self._active_variant: Optional[str] = None
        if python is not None:
            self.state: Dict[str, Any] = {
                "python": python,
                "status": "not reached",
                "failure": None,
            }
        else:
            self.state = {
                "schemaVersion": self.SCHEMA_VERSION,
                "mode": mode,
                "status": "in-progress",
                "failure": None,
            }
        if not self.matrix:
            self.state["stages"] = []
            self.state["finalImage"] = {
                "status": "not reached",
                "platforms": [],
            }
        self._stage_records = {}
        self._stage_views = {}
        self._final_views = {}
        if self.matrix:
            return
        copies = {
            stage.name: [
                (index, spec)
                for index, spec in enumerate(config.copy_from)
                if spec.stage == stage.name
            ]
            for stage in config.stages
        }
        for platform in config.target_platforms():
            for stage in config.stages:
                if not copies[stage.name]:
                    continue
                record = {
                    "name": stage.name,
                    "base": self._redact(stage.base),
                    "resolvedDigest": None,
                    "platform": platform,
                    "status": "not reached",
                    "view": "not reached",
                    "copyFrom": [
                        {
                            "index": index,
                            "src": spec.src,
                            "dest": spec.dest,
                            "status": "not reached",
                            "nearestPaths": [],
                        }
                        for index, spec in copies[stage.name]
                    ],
                }
                self.state["stages"].append(record)
                self._stage_records[(platform, stage.name)] = record

    def should_report(self) -> bool:
        return (
            not self._post_build_failure
            and (self.mode == "always" or self.state["status"] == "failed")
        )

    def _redact(self, message: str) -> str:
        text = self.config.redact(message)
        text = re.sub(
            r"(?i)(authorization\s*:\s*)[^\r\n]+", r"\1<redacted>", text
        )
        text = re.sub(r"(?i)\bbearer\s+[^\s,;]+", "Bearer <redacted>", text)
        text = re.sub(
            r"(?i)((?:password|token)\s*[:=]\s*)[^\s,;&]+",
            r"\1<redacted>",
            text,
        )
        return re.sub(r"(?<=://)[^/@\s]+@", "<redacted>@", text)

    def stage_started(self, platform: str, stage) -> None:
        record = self._stage_records[(platform, stage.name)]
        record["status"] = "resolving"

    def stage_resolved(self, platform: str, image) -> None:
        record = self._stage_records[(platform, image.name)]
        record["resolvedDigest"] = image.digest
        record["platform"] = "/".join(
            image.platform[key]
            for key in ("os", "architecture", "variant")
            if key in image.platform
        )
        record["status"] = "resolved"

    def stage_view(self, platform: str, stage_name: str, view) -> None:
        self._stage_views[(platform, stage_name)] = view
        record = self._stage_records[(platform, stage_name)]
        record["view"] = "available"

    def copy_outcome(
        self, platform: str, stage_name: str, copy_index: int, status: str
    ) -> None:
        record = self._stage_records[(platform, stage_name)]
        item = next(copy for copy in record["copyFrom"] if copy["index"] == copy_index)
        item["status"] = status
        if status == "no-match":
            view = self._stage_views.get((platform, stage_name))
            if view is not None:
                item["nearestPaths"] = view.nearest(item["src"])

    def copy_conflict(self, platform: str, copy_index: int) -> None:
        for (record_platform, _stage), record in self._stage_records.items():
            if record_platform != platform:
                continue
            item = next(
                (copy for copy in record["copyFrom"] if copy["index"] == copy_index),
                None,
            )
            if item is not None:
                item["status"] = "conflict"
                return

    def final_layout_started(self, platforms: List[str]) -> None:
        final = self.state["finalImage"]
        final["status"] = "writing"
        final["platforms"] = [
            {"platform": platform, "digest": None, "status": "not reached"}
            for platform in platforms
        ]

    def final_layout_written(self, images: List[PlatformImage]) -> None:
        final = self.state["finalImage"]
        final["status"] = "written"
        final["platforms"] = []
        for image in images:
            platform = "/".join(
                image.platform[key]
                for key in ("os", "architecture", "variant")
                if key in image.platform
            )
            entry = {
                "platform": platform,
                "digest": image.manifest_digest,
                "status": "available",
            }
            final["platforms"].append(entry)
            try:
                from .layer_inspect import merge_layers

                filesystem = merge_layers([
                    (Path(layer.tar_path), layer.media_type) for layer in image.layers
                ])
            except (OSError, ValueError, RuntimeError) as error:
                entry["status"] = "inspection failed"
                entry["message"] = self._redact(str(error))
            else:
                self._final_views[platform] = filesystem
        self.state["status"] = "succeeded"

    def for_python(self, version: str, config: BuildConfig) -> "StageDiagnostics":
        """Return the diagnostics scope for one Python matrix child."""
        child = StageDiagnostics(config, self.mode, python=version)
        self._variants[version] = child
        return child

    def variant_started(self, version: str) -> None:
        self._active_variant = version
        self._variants[version].state["status"] = "in-progress"

    def variant_finished(self, version: str) -> None:
        child = self._variants[version]
        if child.state["status"] == "in-progress":
            child.state["status"] = "succeeded"
        self._active_variant = None

    def fail(self, error: BaseException) -> None:
        if self._build_phase_finished:
            self._post_build_failure = True
            return
        self.state["status"] = "failed"
        self.state["failure"] = {
            "type": type(error).__name__,
            "message": self._redact(str(error)),
        }
        if self.matrix:
            if self._active_variant is not None:
                self._variants[self._active_variant].fail(error)
                self._active_variant = None
            return
        for stage in self.state["stages"]:
            if stage["status"] == "resolving":
                stage["status"] = "failed"
        if self.state["finalImage"]["status"] == "writing":
            self.state["finalImage"]["status"] = "failed"

    def succeed(self) -> None:
        if self.state["status"] == "in-progress":
            self.state["status"] = "succeeded"
        self._build_phase_finished = True

    def build_phase_finished(self) -> None:
        self._build_phase_finished = True
        if self.state["status"] == "in-progress":
            self.state["status"] = "succeeded"

    def to_dict(self) -> Dict[str, Any]:
        report = copy.deepcopy(self.state)
        if self.matrix:
            report["variants"] = [child.to_dict() for child in self._variants.values()]
        return report

    def stage_views(self):
        return self._stage_views

    def final_views(self):
        return self._final_views

    def browser_targets(self) -> List[Tuple[str, str, Optional[str], Any]]:
        """``(name, platform, digest, view)`` per browsable view; ``view`` is None when not reached.

        Matrix children qualify names as ``py<version>/<stage>`` and ``py<version>/final``.
        """
        if self.matrix:
            return [
                (f"py{version}/{name}", platform, digest, view)
                for version, child in self._variants.items()
                for name, platform, digest, view in child.browser_targets()
            ]
        targets: List[Tuple[str, str, Optional[str], Any]] = [
            (record["name"], record["platform"], record["resolvedDigest"],
             self._stage_views.get(key))
            for key, record in self._stage_records.items()
        ]
        platforms = self.state["finalImage"]["platforms"]
        targets.extend(
            (self.FINAL, item["platform"], item["digest"],
             self._final_views.get(item["platform"]))
            for item in platforms
        )
        if not platforms:
            targets.append((self.FINAL, "", None, None))
        return targets


class ImageBuilder:
    def __init__(
        self, config: BuildConfig, *, output_files=(),
        stage_diagnostics_mode: Optional[Literal["on-failure", "always"]] = None,
        stage_diagnostics: Optional[StageDiagnostics] = None,
    ):
        """``output_files`` are files this build writes, never inputs, even inside the context."""
        self._base_config_blobs=set()
        config.validate_build_platforms()
        config.validate_metadata()
        config.validate_healthcheck()
        self.stage_diagnostics = stage_diagnostics or (
            StageDiagnostics(config, stage_diagnostics_mode)
            if stage_diagnostics_mode is not None else None
        )
        self._history = (
            BuildHistory(config.history_dir)
            if config.record_history and not config.dry_run
            else None
        )
        self._history_timer = (
            ContextVar("pycontainer_build_history", default=None)
            if self._history else None
        )
        if self._history:
            self._history.validate_location(config.context_dir, config.output_dir)
            timing = BuildTiming()
            try:
                with timing.phase("initialization"):
                    self._initialize(config, output_files)
            except BaseException:
                self._record_failed_history(timing, config)
                raise
        else:
            self._initialize(config, output_files)

    def _initialize(self, config: BuildConfig, output_files=()):
        context_dir=Path(config.context_dir)
        default_cache_dir=Path.home()/".pycontainer"/"cache"
        cache_dir=(
            Path(config.cache_dir).expanduser()
            if config.cache_dir
            else default_cache_dir
        )
        ordinary_excludes=context_exclude_paths(
            context_dir,
            output_dir=config.output_dir,
            cache_dir=cache_dir,
            output_files=output_files,
            exclude_paths=config.exclude_paths,
            exclude_defaults=config.exclude_defaults,
        )
        self.ordinary_context_excludes=ordinary_excludes
        self.context_excludes=(
            *ordinary_excludes,
            *config._conditional_excludes,
            f"{_LOCKFILE_STAGING_PREFIX}*",
        )
        self.dependency_excludes=tuple(
            exclude
            for exclude in self.context_excludes
            if not (
                config.exclude_defaults
                and exclude in VIRTUALENV_EXCLUDES
                and exclude not in config.exclude_paths
                and exclude not in config._conditional_excludes
            )
        )
        self.release_notes_labels=release_notes_labels(config)
        self.config=config
        self._refresh_context_selection()
        self.verbose=getattr(config, 'verbose', False)
        self.dry_run=getattr(config, 'dry_run', False)
        self._base_evidence={}
        self._wheel_evidence={}
        self._evidence_incomplete=[]
        self._evidence_platform=config.platform
        if config.use_cache and not self.dry_run:
            self.cache=LayerCache(cache_dir=cache_dir, max_size_mb=config.max_cache_size_mb)
        else:
            self.cache=None
        self.remote_cache_from=None
        self.remote_cache_to=None
        if not self.dry_run:
            log_options={
                "log_redact": self.config.redact,
                "redact_exception_context": self.config._needs_build_argument_redaction,
            }
            if config.cache_from and config.use_cache:
                self.remote_cache_from=RegistryLayerCache(
                    parse_cache_spec(config.cache_from, "cache_from"),
                    client_factory=self._registry_client,
                    **log_options,
                )
            if config.cache_to:
                ref=parse_cache_spec(config.cache_to, "cache_to")
                self.remote_cache_to=(
                    self.remote_cache_from
                    if self.remote_cache_from and self.remote_cache_from.ref==ref
                    else RegistryLayerCache(
                        ref, client_factory=self._registry_client, **log_options
                    )
                )

    def _print(self, message: str):
        print(self.config.redact(message))

    def _records_cache_sources(self):
        return not (
            self.config.build_args or self.config._needs_build_argument_redaction()
        )

    def _refresh_context_selection(self):
        config=self.config
        config.validate_build_platforms()
        context_dir=Path(config.context_dir)
        self.context_include_paths=(
            config.include_paths
            if config.include_paths is not None
            else default_include_paths(
                context_dir,
                exclude_paths=self.ordinary_context_excludes,
                exclude_defaults=config.exclude_defaults,
                requirements_file=config.requirements_file,
                log_redact=config.redact,
                notebook_exclude_paths=(
                    *config._conditional_excludes,
                    f"{_LOCKFILE_STAGING_PREFIX}*",
                ),
            )
        )
        self.context_files=select_context_files(
            context_dir,
            self.context_include_paths,
            self.context_excludes,
            config._conditional_includes,
        )
        apply_framework_defaults(
            config,
            context_dir,
            self.context_include_paths,
            self.context_excludes,
            exclude_defaults=False,
            files=[path for path, _ in self.context_files],
        )
        if "framework" in self.release_notes_labels and _is_generated_label(config):
            # The configured release-notes key takes precedence over the framework default.
            config.labels.pop("framework", None)

    def _entrypoint(self):
        # Like Docker, a configured cmd without entrypoint runs under the base Entrypoint.
        self._project_entrypoint_source_root = None
        self._project_entrypoint_clear_cmd = False
        if self.config.entrypoint is not None:
            return self.config.entrypoint
        if self.config.cmd is not None:
            return None
        resolved = resolve_project_entrypoint(
            self.config.context_dir,
            files={relative for _, relative in self.context_files},
        )
        self._project_entrypoint_source_root = resolved.source_root
        self._project_entrypoint_clear_cmd = resolved.clear_cmd
        return resolved.command

    def _resolved_cmd(self):
        if getattr(self, "_project_entrypoint_clear_cmd", False):
            return []
        return self.config.cmd

    def _strip_type_stubs(self, site_packages: Path) -> List[str]:
        redact = self.config.redact
        try:
            return strip_type_stubs(site_packages, log_redact=redact)
        except (OSError, ValueError) as error:
            diagnostics = ["".join(traceback.format_exception(error))]
            pending = [error]
            seen = set()
            while pending:
                current = pending.pop()
                if current is None or id(current) in seen:
                    continue
                seen.add(id(current))
                fields = tuple(
                    getattr(current, name, None)
                    for name in (
                        "errno", "strerror", "filename", "filename2",
                        "winerror", "characters_written",
                    )
                )
                slots = tuple(
                    getattr(current, name, None)
                    for base in type(current).__mro__
                    for name, descriptor in vars(base).items()
                    if isinstance(descriptor, MemberDescriptorType)
                )
                diagnostics.append((current.args, vars(current), fields, slots))
                pending.extend((current.__cause__, current.__context__))
            if not _diagnostic_needs_redaction(diagnostics, redact):
                raise
            failure = error
        # Reconstruct outside the handler so reconstruction failures cannot chain it.
        if isinstance(failure, OSError):
            replacement = _redacted_os_error(failure, redact)
        else:
            replacement = ValueError(redact(str(failure)))
        raise replacement

    def _record_failed_history(self, timing, config):
        try:
            self._history.validate_location(config.context_dir, config.output_dir)
            self._history.append(timing.record("failed"))
        except BaseException as error:
            # Recording must never replace the original build failure.
            logger.error("Build history could not be saved or confirmed: %s", config.redact(str(error)))

    def _runtime_command_settings(self, entry, base_config):
        """Return the entrypoint, exposed ports and environment the image config records."""
        image_env = dict(self.config.env)
        base_env = {
            item.split("=", 1)[0]: item.split("=", 1)[1]
            for item in (base_config or {}).get("config", {}).get("Env", [])
            if "=" in item
        }
        detection = getattr(self.config, "_framework_detection", None)
        if detection and detection.name == "Gradio":
            for name, value in getattr(self.config, "_framework_default_env", {}).items():
                if name not in image_env and name not in base_env:
                    image_env[name] = value

        exposed_ports = (
            self.config.exposed_ports if self.config.has_exposed_ports() else None
        )
        generated_entrypoint = (
            getattr(self.config, "_framework_entrypoint_generated", False)
            and entry is getattr(self.config, "_framework_generated_entrypoint", None)
            and not getattr(entry, "specified", False)
            and tuple(entry) == getattr(self.config, "_framework_entrypoint_snapshot", ())
        )
        generated_ports = _generated_exposed_ports(self.config, exposed_ports)
        if (
            detection and detection.name == "Jupyter" and entry
            and generated_entrypoint
        ):
            image_user = self.config.user or (base_config or {}).get("config", {}).get("User", "")
            if image_user.partition(":")[0] in ("", "0", "root"):
                entry = [*entry, "--allow-root"]
        if detection and detection.name == "Streamlit":
            command_port = (
                _configured_streamlit_port([*(entry or []), *(self.config.cmd or [])])
                if generated_ports and not generated_entrypoint else None
            )
            base_port = None
            if (
                "STREAMLIT_SERVER_PORT" not in self.config.env
                and "STREAMLIT_SERVER_PORT" in base_env
                and (
                    generated_ports and command_port is None
                    or generated_entrypoint and exposed_ports == []
                )
            ):
                base_port = _environment_port(base_env["STREAMLIT_SERVER_PORT"], "STREAMLIT_SERVER_PORT")
            if generated_entrypoint:
                entry = list(entry)
                if base_port is not None and (generated_ports or exposed_ports == []):
                    entry[-1] = f"--server.port={base_port}"
                if (
                    "STREAMLIT_SERVER_ADDRESS" not in self.config.env
                    and "STREAMLIT_SERVER_ADDRESS" in base_env
                ):
                    entry[-2] = f"--server.address={base_env['STREAMLIT_SERVER_ADDRESS']}"
            if generated_ports:
                if command_port is not None:
                    exposed_ports = [command_port]
                elif base_port is not None:
                    exposed_ports = [base_port]
        if (
            detection and detection.name == "Gradio"
            and not detection.port_from_source
            and generated_ports
            and "GRADIO_SERVER_PORT" not in self.config.env
            and "GRADIO_SERVER_PORT" in base_env
        ):
            exposed_ports = [_environment_port(base_env["GRADIO_SERVER_PORT"], "GRADIO_SERVER_PORT")]
        return entry, exposed_ports, image_env, base_env

    def _time_history_phase(self, name):
        timing = self._history_timer.get() if self._history_timer else None
        return timing.phase(name) if timing else nullcontext()

    def build(self):
        self.config.validate_git_tag()
        self.config.validate_build_platforms()
        validate_exposed_ports(self.config.exposed_ports)
        self.config.validate_metadata()
        self.config.validate_healthcheck()
        self._dependency_source_cache = None
        timing = BuildTiming() if self._history else None
        token = self._history_timer.set(timing) if timing else None
        try:
            try:
                self._conda_warning_emitted = False
                if self.config.scan and len(self.config.target_platforms()) > 1:
                    raise ValueError(MULTI_PLATFORM_SCAN_ERROR)
                if conda_prefix(self.config.context_dir, ".") is not None:
                    raise ValueError(
                        "The build context is inside a host Conda environment; use a "
                        "source-only build context to avoid copying host environment files. "
                        "Conda staging is unsupported. Export pip-compatible requirements "
                        "with `python -m pip freeze > requirements.txt` and select that "
                        "file with --requirements and --include-deps."
                    )
                self._refresh_context_selection()
                if self.config.include_deps:
                    self._check_conda_dependencies()
                    if self.config.dependency_layer_strategy != "single":
                        self._grouped_dependency_source()
                    try:
                        kind, value = self._dependency_source()
                    except FileNotFoundError:
                        kind = value = None
                    if kind is not None and not self.dry_run:
                        ensure_pip_available()
                    if kind == "lock":
                        assert isinstance(value, Path)
                        preflight_lockfile(
                            Path(self.config.context_dir), value,
                            root_extras=tuple(self.config.root_extras),
                        )
                if self.dry_run:
                    if self.config.python_versions:
                        from .python_matrix import PythonMatrixBuilder

                        self._python_matrix=PythonMatrixBuilder(
                            self.config, history_timer=self._history_timer,
                            release_notes_snapshot=self.release_notes_labels,
                            stage_diagnostics=self.stage_diagnostics,
                        )
                        result = self._python_matrix.build()
                        if self.stage_diagnostics:
                            self.stage_diagnostics.build_phase_finished()
                        return result
                    logger.info("DRY RUN: Would build image %s", self.config.redact(self.config.tag))
                    self._show_build_plan()
                    return self.config.tag
                if self._history:
                    self._history.validate_location(
                        self.config.context_dir, self.config.output_dir
                    )
                if self.config.python_versions:
                    from .python_matrix import PythonMatrixBuilder

                    self._python_matrix=PythonMatrixBuilder(
                        self.config, history_timer=self._history_timer,
                        release_notes_snapshot=self.release_notes_labels,
                        stage_diagnostics=self.stage_diagnostics,
                    )
                    result=self._python_matrix.build()
                    if self.stage_diagnostics:
                        self.stage_diagnostics.build_phase_finished()
                else:
                    with output_directory_lock(self.config.output_dir):
                        security_fragments=render_security_fragments(
                            self.config.security, self.config.context_dir
                        )
                        result = self._build_image()
                        if self.stage_diagnostics:
                            self.stage_diagnostics.build_phase_finished()
                        if self.config.scan:
                            from .scanning import scanned_image

                            with scanned_image(
                                Path(self.config.output_dir), self.manifest_digest, self.config
                            ):
                                logger.info(self.config.redact(
                                    f"Vulnerability gate passed for {self.manifest_digest}"
                                ))
                        for fragment_path in write_security_fragments(
                            Path(self.config.output_dir), security_fragments
                        ):
                            logger.info(self.config.redact(
                                f"✓ Security fragment saved to {fragment_path} (not enforced by the image)"
                            ))
            except BaseException:
                if timing:
                    self._record_failed_history(timing, self.config)
                raise

            if timing:
                self._history.validate_location(
                    self.config.context_dir, self.config.output_dir
                )
                self._history.append(timing.record("success"))
            return result
        finally:
            if timing:
                self._history_timer.reset(token)

    def _build_image(self):
        self._image_entrypoint = self._entrypoint()
        self._dependency_source_cache = None
        self._lock_selection_cache = {}
        self._requirement_files = []
        output=ensure_dir(self.config.output_dir)
        blobs=ensure_dir(output/'blobs')
        layers_dir=ensure_dir(blobs/'sha256')
        refs_dir=ensure_dir(output/'refs'/'tags')

        platforms=self.config.target_platforms()
        self._registry_base_snapshot=None
        self._resolved_base_from_tag=False
        self._base_image_tag_verified=False
        self._local_base_snapshot=None
        self._app_layer=None
        self._provenance_started=slsa.utc_now()
        self._base_evidence={}
        self._wheel_evidence={}
        self._evidence_incomplete=[]
        self.provenance_statement=None
        self.provenance_path=None
        (output/slsa.STATEMENT_FILENAME).unlink(missing_ok=True)
        self._generated_cache_files=[]
        self._base_config_blobs.clear()
        self._layer_reports=[]
        if self.config.root_extras:
            self._preflight_root_extras()
        if len(platforms)>1:
            self._build_multi_platform(output, layers_dir, refs_dir, platforms)
            if self.stage_diagnostics:
                self.stage_diagnostics.final_layout_written(self.platform_images)
            self._write_provenance(output)
            return self.config.tag

        image=self._build_platform_image(layers_dir, platforms[0])
        self._check_provenance_complete()
        self.config.validate_git_tag_reference(check_head=True)
        self._validate_git_worktree(layers_dir, [image])
        if self.config.analyze_layers:
            self._write_layer_analysis(output, [image])

        if self.stage_diagnostics:
            self.stage_diagnostics.final_layout_started(platforms)
        oci_layout=build_oci_layout()
        _atomic_write_bytes(
            output/'oci-layout',
            json.dumps(oci_layout,separators=(',',':')).encode(),
        )
        ref_names=local_reference_names(self.config.tag, self.config.all_tags())
        index=build_index_json(
            image.manifest_digest,
            image.manifest_size,
            ref_names[0],
            image.platform["architecture"],
            image.platform["os"],
            variant=image.platform.get("variant"),
            annotations=self.config.index_annotations,
            ref_names=ref_names,
        )
        _atomic_write_bytes(
            output/'index.json',
            json.dumps(index,separators=(',',':')).encode(),
        )

        for tag_ref in self.config.all_tags():
            _, _, tag_name=parse_image_reference(tag_ref)
            _atomic_write_bytes(refs_dir/tag_name, image.manifest_digest.encode())

        self.manifest_digest=image.manifest_digest
        self.config_digest=image.config_digest
        self.layers=image.layers
        self.index_digest=None
        self.platform_images=[image]
        if self.stage_diagnostics:
            self.stage_diagnostics.final_layout_written(self.platform_images)

        if getattr(self.config, 'generate_sbom', False):
            sbom_path=output/'sbom.json'
            logger.info("Generating SBOM...")
            with self._time_history_phase("sbom"):
                generate_sbom(
                    Path(self.config.context_dir),
                    sbom_path,
                    format=(
                        self.config.generate_sbom
                        if isinstance(self.config.generate_sbom, str)
                        else "spdx"
                    ),
                    package_inventory=getattr(self, "_staged_packages", []),
                )
            logger.info(self.config.redact(f"✓ SBOM saved to {sbom_path}"))

        self._write_provenance(output)
        return self.config.tag

    def _check_provenance_complete(self) -> None:
        """Fail closed before any layout reference or tag is written."""
        if self.config.provenance and self.config.provenance_require_complete:
            slsa.require_complete(self._evidence_incomplete)

    def _mark_incomplete(self, material: str, reason: str) -> None:
        if self.config.provenance:
            self._evidence_incomplete.append({"material": material, "reason": reason})

    def _mark_locked_evidence_incomplete(self) -> None:
        self._mark_incomplete(
            f"dependencies:{self._evidence_platform}",
            "locked installation does not report installed wheel hashes",
        )

    def _provenance_external_parameters(self) -> Dict:
        local=parse_local_image_reference(self.config.base_image)
        parameters={
            "baseImage": f"local:{local.transport}" if local else self.config.base_image,
            "platforms": self.config.target_platforms(),
            "tags": self.config.all_tags(),
            "workdir": self.config.workdir,
            "includeDependencies": bool(self.config.include_deps),
            "reproducible": bool(self.config.reproducible),
        }
        requirements=self.config.requirements_file
        if not requirements and getattr(self, "_requirement_files", None):
            try:
                requirements=self._requirement_files[0].relative_to(Path(self.config.context_dir).resolve())
            except ValueError:
                requirements=None
        if self.config.include_deps and requirements:
            parameters["requirementsFile"]=Path(requirements).as_posix()
        return parameters

    def _write_provenance(self, output: Path) -> None:
        """Write an unsigned statement of observed inputs for the built subject."""
        if not self.config.provenance:
            return
        local=parse_local_image_reference(self.config.base_image)
        base_name="local-base-image" if local else self.config.base_image
        dependencies=[]
        byproducts=[]
        for image in self.platform_images:
            platform="/".join(
                image.platform[key] for key in ("os","architecture","variant") if key in image.platform
            )
            base=self._base_evidence.get(platform)
            if base:
                annotations={
                    "kind": "base-image",
                    "platform": platform,
                    "platformManifestDigest": base["manifest"],
                    "configDigest": base["config"],
                }
                if local:
                    annotations["transport"]=local.transport
                dependencies.append(slsa.descriptor(base_name, base["resolved"], annotations))
            for wheel in self._wheel_evidence.get(platform) or []:
                dependencies.append(slsa.descriptor(
                    wheel["filename"], f"sha256:{wheel['sha256']}",
                    {
                        "kind": "installed-wheel",
                        "platform": platform,
                        "distribution": wheel["name"],
                        "version": wheel["version"],
                        "size": wheel["size"],
                    },
                ))
            byproducts.append(slsa.descriptor(
                f"manifest:{platform}", image.manifest_digest, {"configDigest": image.config_digest}
            ))
            for digest in image.dependency_layer_digests:
                byproducts.append(slsa.descriptor(
                    f"dependency-layer:{platform}", digest
                ))
            if image.copy_layer_digest:
                byproducts.append(slsa.descriptor(
                    f"stage-copy-layer:{platform}", image.copy_layer_digest,
                    {"kind": "stage-copy-layer", "platform": platform},
                ))
        if self._app_layer is not None:
            dependencies.append(slsa.descriptor(
                "build-context", self._app_layer.digest,
                {"kind": "build-context-layer", "digestOf": "uncompressed layer tar"},
            ))
        sbom_path=output/'sbom.json'
        if getattr(self.config, 'generate_sbom', False) and sbom_path.is_file():
            byproducts.append(slsa.descriptor(
                "sbom.json", "sha256:"+hashlib.sha256(sbom_path.read_bytes()).hexdigest()
            ))
        registry, repo, _=parse_image_reference(self.config.tag)
        statement=slsa.build_statement(
            subject_name=f"{registry}/{repo}",
            subject_digest=self.manifest_digest,
            external_parameters=self._provenance_external_parameters(),
            resolved_dependencies=dependencies,
            byproducts=byproducts,
            incomplete=list(self._evidence_incomplete),
            started_on=self._provenance_started,
            finished_on=slsa.utc_now(),
            version=slsa.builder_version(),
        )
        path=output/slsa.STATEMENT_FILENAME
        _atomic_write_bytes(path, slsa.statement_bytes(statement))
        self.provenance_statement=statement
        self.provenance_path=path

    def _build_multi_platform(self, output: Path, layers_dir: Path, refs_dir: Path, platforms: List[str]):
        """Build every platform in isolation, then publish one index only if all succeed."""
        images=[]
        for platform in platforms:
            self._print(f"Building platform {platform}...")
            images.append(self._build_platform_image(layers_dir, platform))

        index_digest, index_size=self._write_image_index(layers_dir, images)
        _verify_image_index(layers_dir, index_digest, index_size, images, check_diff_ids=True)
        self._verify_local_base_unchanged(layers_dir)
        self._check_provenance_complete()
        self.config.validate_git_tag_reference(check_head=True)
        self._validate_git_worktree(layers_dir, images, index_digest)
        if self.config.analyze_layers:
            self._write_layer_analysis(output, images)

        if self.stage_diagnostics:
            self.stage_diagnostics.final_layout_started(platforms)
        _atomic_write_bytes(
            output/'oci-layout',
            json.dumps(build_oci_layout(),separators=(',',':')).encode(),
        )
        ref_names=local_reference_names(self.config.tag, self.config.all_tags())
        layout_index=build_layout_index_json(
            index_digest, index_size, ref_names, annotations=self.config.index_annotations
        )
        _atomic_write_bytes(
            output/'index.json',
            json.dumps(layout_index,separators=(',',':')).encode(),
        )
        for tag_ref in self.config.all_tags():
            _, _, tag_name=parse_image_reference(tag_ref)
            _atomic_write_bytes(refs_dir/tag_name, index_digest.encode())

        self.index_digest=index_digest
        self.index_size=index_size
        self.manifest_digest=index_digest
        self.config_digest=None
        self.platform_images=images
        self.layers=list({layer.digest: layer for image in images for layer in image.layers}.values())
        self._print(f"✓ Image index created for {', '.join(platforms)} ({index_digest[:19]}...)")
        return self.config.tag

    def _validate_git_worktree(self, layers_dir: Path, images, index_digest=None) -> None:
        if not self.config.tag_from_git:
            return
        digests = {image.manifest_digest for image in images}
        digests.update(image.config_digest for image in images)
        digests.update(layer.digest for image in images for layer in image.layers)
        digests.update(self._base_config_blobs)
        if index_digest:
            digests.add(index_digest)
        generated = [layers_dir / _digest_filename(digest) for digest in digests]
        generated.append(output_directory_lock_path(self.config.output_dir))
        if self.cache:
            generated.extend((self.cache.index_file, self.cache.lock_file))
            if self._app_layer:
                generated.append(self.cache.blobs_dir / _digest_filename(self._app_layer.digest))
            generated.extend(self._generated_cache_files)
        self.config.validate_git_worktree(generated)

    def _write_image_index(self, layers_dir: Path, images: List["PlatformImage"]) -> Tuple[str, int]:
        descriptors=[
            OCIManifestDescriptor(OCI_MANIFEST_MEDIA_TYPE, image.manifest_digest, image.manifest_size, dict(image.platform))
            for image in images
        ]
        index_bytes=json.dumps(
            build_image_index_json(descriptors, annotations=self.config.index_annotations),
            separators=(',',':'),
        ).encode()
        index_digest="sha256:"+hashlib.sha256(index_bytes).hexdigest()
        _write_content_addressed_bytes(layers_dir/_digest_filename(index_digest), index_bytes, index_digest)
        return index_digest, len(index_bytes)

    def _build_platform_image(self, layers_dir: Path, platform: str) -> "PlatformImage":
        """Build config and manifest blobs for one platform without touching tags."""
        self._target_platform=platform
        self._staged_packages=[]
        self._dependency_site_packages=False
        self._base_image_tag_verified=False
        os_name, arch = parse_platform(platform)
        self._last_base_evidence=None
        if self.config.include_deps:
            validate_target_platform(os_name, arch, parse_platform_variant(platform))
        with self._time_history_phase("base_image"):
            base_layers, base_config = self._pull_base_image(layers_dir, os_name, arch)
        if hasattr(self, "expected_python_version"):
            from .python_matrix import verify_python_version

            verify_python_version(
                self.config.base_image, base_config, self.expected_python_version, platform
            )
        base_exposed = ((base_config or {}).get("config") or {}).get("ExposedPorts")
        base_exposed_ports = list(base_exposed) if isinstance(base_exposed, dict) else []
        variant = (
            base_config.get("variant") if base_config else None
        ) or parse_platform_variant(platform)
        evidence_platform=f"{os_name}/{arch}"+(f"/{variant}" if variant else "")
        local_base=parse_local_image_reference(self.config.base_image)
        if self._last_base_evidence is None:
            self._mark_incomplete(f"base-image:{evidence_platform}", "base image digest evidence unavailable")
        elif local_base is not None and local_base.transport != "oci":
            self._mark_incomplete(
                f"base-image:{evidence_platform}",
                "docker-archive manifests are synthesized locally, not observed",
            )
        else:
            self._base_evidence[evidence_platform]=self._last_base_evidence
        self._evidence_platform=evidence_platform
        locked_names = ()
        if self.config.include_deps and self._uses_lockfile():
            locked_names = tuple(
                package.name
                for package in self._lock_selection(
                    base_config, os_name, arch, variant=variant,
                    base_image_tag_verified=self._has_verified_base_image_tag(),
                ).packages
            )
        report_system_packages(self.config, base_layers, locked_names, redact=self.config.redact)
        
        entry = self._image_entrypoint
        app_layers=[]
        builder_history=[]
        if self.config.include_deps:
            with self._time_history_phase("dependencies"):
                staging_config = target_libc_config(
                    os_name, arch, self.config.base_image, base_config, base_layers,
                    base_image_tag_verified=self._has_verified_base_image_tag(),
                    variant=variant,
                )
                if self.config.dependency_layer_strategy == "single":
                    deps_layer=self._create_deps_layer(
                        layers_dir, base_config=staging_config, os_name=os_name, arch=arch,
                        variant=variant,
                    )
                    if deps_layer: app_layers.append(deps_layer)
                else:
                    app_layers.extend(self._create_grouped_deps_layers(
                        layers_dir, base_config=staging_config, os_name=os_name, arch=arch,
                        variant=variant,
                    ))
            builder_history.extend(
                {
                    "created_by": "pycontainer dependency layer",
                    "empty_layer": False,
                }
                for _ in app_layers
            )

        copy_sources = []
        dependency_layer_digests = [layer.digest for layer in app_layers]
        copy_layer_digest = None
        if self.config.copy_from:
            base_diff_ids = ((base_config or {}).get("rootfs") or {}).get(
                "diff_ids"
            ) or []
            if not isinstance(base_diff_ids, list):
                raise LayerIntegrityError(
                    "Base image rootfs.diff_ids is not a list."
                )
            lower_diff_ids = [*base_diff_ids, *(layer.digest for layer in app_layers)]
            with self._time_history_phase("copy_from"):
                copy_layer, copy_history, copy_sources = self._create_copy_layer(
                    layers_dir, platform, [*base_layers, *app_layers], lower_diff_ids
                )
            app_layers.append(copy_layer)
            builder_history.append(copy_history)
            copy_layer_digest = copy_layer.digest
        
        # The application tar is byte-identical for every target, so build it once.
        # Conditional file rules are rejected for multi-target builds, so the
        # selected application files never differ between targets.
        if self._app_layer is None:
            with self._time_history_phase("application"):
                self._app_layer=self._create_app_layer(layers_dir)
        app_layers.append(self._app_layer)
        builder_history.append({
            "created_by": "pycontainer application layer",
            "empty_layer": False,
        })

        source_layers=list(app_layers)
        squash_stats=None
        if self.config.squash and len(app_layers)>1:
            squashed, squash_stats=self._squash_builder_layers(layers_dir, app_layers)
            app_layers=[squashed]
            self._print(
                f"✓ Squashed {len(source_layers)} builder layers into one "
                f"({squash_stats.source_bytes} -> {squashed.size} bytes)"
            )
        elif self.config.squash:
            logger.info("Only one builder-created layer; --squash leaves the layout unchanged.")
        
        all_layers=base_layers+app_layers

        entry, exposed_ports, image_env, base_env = self._runtime_command_settings(entry, base_config)
        detection = getattr(self.config, "_framework_detection", None)

        dependency_site = getattr(self, "_dependency_site_packages", False)
        source_roots = (
            getattr(self, "_project_entrypoint_source_root", None),
            detection.source_root if detection and detection.name == "Celery" else None,
        )
        source_root = next((root for root in source_roots if root), None)
        if dependency_site or source_root:
            prefix = self.config.workdir.rstrip("/") + "/.python"
            site_path = f"{prefix}/site-packages"
            bin_path = f"{prefix}/bin"
            current_pythonpath = image_env.get(
                "PYTHONPATH", base_env.get("PYTHONPATH", "")
            )
            image_env["PYTHONPATH"] = ":".join(
                part for part in (
                    site_path if dependency_site else None,
                    f"{self.config.workdir.rstrip('/')}/{source_root}" if source_root else None,
                    current_pythonpath,
                ) if part
            )
            if dependency_site:
                current_path = image_env.get(
                    "PATH",
                    base_env.get(
                        "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
                    ),
                )
                image_env["PATH"] = f"{bin_path}:{current_path}"
                if detection and detection.name == "Jupyter":
                    for name, present, relative in (
                        ("JUPYTER_PATH", self._staged_jupyter_data, "share/jupyter"),
                        ("JUPYTER_CONFIG_PATH", self._staged_jupyter_config, "etc/jupyter"),
                    ):
                        if present:
                            current = image_env.get(name, base_env.get(name, ""))
                            image_env[name] = ":".join(
                                part for part in (current, f"{site_path}/{relative}") if part
                            )
                    if self._staged_jupyter_lab and "JUPYTERLAB_DIR" not in base_env:
                        image_env.setdefault("JUPYTERLAB_DIR", f"{site_path}/share/jupyter/lab")

        cfg = build_config_json(arch,os_name,image_env,self.config.workdir,entry,exposed_ports,
                                labels=self.config.labels,user=self.config.user,cmd=self._resolved_cmd(),base_config=base_config,
                                layer_diff_ids=[layer.digest for layer in app_layers],
                                stop_signal=self.config.stop_signal,volumes=self.config.volumes,
                                generated_labels=self.release_notes_labels,
                                healthcheck=self.config.healthcheck)
        if self.config.copy_from:
            base_records = len(base_layers)
            if squash_stats is not None:
                _append_builder_history(cfg, base_records, builder_history)
                _append_squash_history(
                    cfg, base_records, len(source_layers), copy_sources
                )
            else:
                _append_builder_history(cfg, base_records, builder_history)
            _verify_builder_image_consistency(cfg, all_layers)
        elif squash_stats is not None:
            _append_squash_history(cfg, len(base_layers), len(source_layers))
        if variant:
            cfg["variant"]=variant
        cfg_bytes=json.dumps(cfg,separators=(',',':')).encode()
        cfg_digest="sha256:"+hashlib.sha256(cfg_bytes).hexdigest()
        cfg_path=layers_dir/cfg_digest.split(":",1)[1]
        _write_content_addressed_bytes(cfg_path, cfg_bytes, cfg_digest)

        manifest=build_manifest_json(
            cfg_digest,len(cfg_bytes),all_layers,
            annotations=self.config.manifest_annotations,
        )
        manifest_bytes=json.dumps(manifest,separators=(',',':')).encode()
        manifest_digest="sha256:"+hashlib.sha256(manifest_bytes).hexdigest()
        manifest_path=layers_dir/manifest_digest.split(":",1)[1]
        _write_content_addressed_bytes(manifest_path, manifest_bytes, manifest_digest)

        platform_descriptor={"architecture": arch, "os": os_name}
        if variant:
            platform_descriptor["variant"]=variant
        image=PlatformImage(
            platform=platform_descriptor,
            manifest_digest=manifest_digest,
            manifest_size=len(manifest_bytes),
            config_digest=cfg_digest,
            config_size=len(cfg_bytes),
            layers=all_layers,
            app_layer_count=len(app_layers),
            base_exposed_ports=base_exposed_ports,
            dependency_layer_digests=(
                [] if squash_stats is not None else dependency_layer_digests
            ),
            copy_layer_digest=(
                None if squash_stats is not None else copy_layer_digest
            ),
        )
        if self.config.analyze_layers:
            self._layer_reports.append(analyze_platform(image, source_layers, squash_stats))
        return image

    def _squash_builder_layers(self, layers_dir: Path, layers: List[OCILayer]):
        """Publish one uncompressed layer equivalent to the builder-created layers."""
        for layer in layers:
            if layer.media_type!=UNCOMPRESSED_LAYER_MEDIA_TYPE:
                raise SquashError(f"Cannot squash builder layer with media type {layer.media_type}.")
        tmp=_create_temporary_file(layers_dir,"squash-layer")
        try:
            with tmp.open("wb") as target:
                stats=squash_layers([Path(layer.tar_path) for layer in layers], target)
                target.flush()
                os.fsync(target.fileno())
            digest, size=_hash_file(tmp)
            final=layers_dir/_digest_filename(digest)
            _publish_content_addressed(tmp, final, digest, size)
            return OCILayer(UNCOMPRESSED_LAYER_MEDIA_TYPE, digest, size, str(final)), stats
        finally:
            tmp.unlink(missing_ok=True)

    def _write_layer_analysis(self, output: Path, images: List["PlatformImage"]) -> None:
        report={
            "squash_requested": bool(self.config.squash),
            "platforms": self._layer_reports,
            "shared_blobs": shared_blobs(images),
        }
        _atomic_write_bytes(
            output/'layer-analysis.json',
            (json.dumps(report,indent=2,sort_keys=True)+"\n").encode(),
        )
        for platform in self._layer_reports:
            squash=platform["squash"]
            line=(
                f"Layer analysis {platform['platform']}: {len(platform['layers'])} layers, "
                f"{platform['compressed_bytes']} blob bytes"
            )
            if "measured_bytes" in squash:
                line+=(
                    f"; builder layers {squash['source_bytes']} bytes, squashed "
                    f"{squash['measured_bytes']} (predicted {squash['predicted_bytes']})"
                )
            elif "unsquashable" in squash:
                line+=f"; builder layers cannot be squashed: {squash['unsquashable']}"
            self._print(line)
            for warning in platform["warnings"]:
                self._print(f"  warning: {warning}")
        self._print(f"✓ Layer analysis saved to {output/'layer-analysis.json'}")
    
    def _requested_platform(self) -> str:
        return getattr(self, "_target_platform", None) or self.config.platform

    def _registry_client(self, registry: str, repo: str, auth, policy=None) -> RegistryClient:
        """Create a registry client honoring insecure-host and CA settings."""
        insecure=registry.lower() in self.config.insecure_registries
        trust_options = {}
        if policy is not None:
            trust_options = {
                "strict_auth": True,
                "trusted_auth_realm": policy.get("auth_realm"),
            }
        log_options = {"log_redact": self.config.redact}
        client=RegistryClient(
            registry,
            repo,
            auth_token=auth.bearer_token,
            username=auth.username,
            password=auth.password,
            insecure=insecure,
            ca_file=self.config.registry_ca_file,
            **trust_options,
            **log_options,
        )
        warned=self.__dict__.setdefault('_warned_insecure_registries', set())
        if insecure and registry.lower() not in warned:
            warned.add(registry.lower())
            logger.warning(self.config.redact(
                f"WARNING: using plain HTTP for insecure registry {registry}; "
                "traffic is unencrypted and unauthenticated by TLS."
            ))
        return client

    def _base_image_client(self, registry: str, repo: str):
        """Return a pull client that tries configured mirrors before upstream."""
        log_options = {"log_redact": self.config.redact}

        def upstream_client():
            auth=get_registry_auth(
                registry, include_generic_environment=False, **log_options
            )
            return self._registry_client(registry, repo, auth)

        mirrors=self.config.registry_mirrors.get(canonical_registry(registry), [])
        if not mirrors:
            return upstream_client()

        def mirror_client(host):
            return lambda: self._registry_client(host, repo, get_mirror_auth(host, **log_options))

        endpoints=[(host, mirror_client(host)) for host in mirrors]
        endpoints.append((registry, upstream_client))
        return MirroredPullClient(registry, endpoints, **log_options)

    def _pull_base_image(self, layers_dir: Path, os_name: str, arch: str) -> Tuple[List[OCILayer], Optional[Dict]]:
        """Pull or load the base image, return (base_layers, base_config)."""
        self._base_image_name=self.config.base_image
        requested_variant = parse_platform_variant(self._requested_platform())
        local=parse_local_image_reference(self.config.base_image)
        policy = self.config.base_image_trust
        if policy is not None:
            validate_trust_policy(policy)
            if local is not None:
                raise TrustVerificationError(
                    "Required registry trust cannot verify a local base image."
                )
        if local is None:
            registry, repo, reference=parse_image_reference(self.config.base_image)
            if policy is not None:
                if canonical_repository(registry, repo) != policy["repository"]:
                    raise TrustVerificationError(
                        "Base-image repository does not match the required trust policy."
                    )
                if self.config.registry_mirrors.get(canonical_registry(registry), []):
                    raise TrustVerificationError(
                        "Required base-image trust cannot be combined with registry "
                        "mirrors for the base registry."
                    )
                # Generic REGISTRY_* variables target the destination, not the base registry.
                auth=get_registry_auth(registry, include_generic_environment=False)
                client=self._registry_client(registry, repo, auth, policy)
            else:
                client=self._base_image_client(registry, repo)
            return self._read_base_image(client, reference, layers_dir, os_name, arch)

        target = f"{os_name}/{arch}" + (
            f"/{requested_variant}" if requested_variant else ""
        )
        self._print(f"Loading local base image {self.config.base_image} for {target}...")
        with open_local_image_source(
            local, layers_dir, Path(self.config.output_dir), os_name, arch, requested_variant,
            progress=self._print,
        ) as source:
            self._pin_local_base_snapshot(getattr(source, "snapshot_digest", None))
            base_layers, base_config = self._read_base_image(
                source, None, layers_dir, os_name, arch
            )
            verify_layer_diff_ids(base_layers, base_config)
            self._base_image_name=source.source_name
        return base_layers, base_config

    def _pin_local_base_snapshot(self, snapshot: Optional[str]) -> None:
        """Require every platform to select from the same local layout index."""
        if snapshot is None:
            return
        pinned=getattr(self, "_local_base_snapshot", None)
        if pinned is None:
            self._local_base_snapshot=snapshot
        elif snapshot != pinned:
            raise LocalImageError(
                f"Local base image {self.config.base_image} changed during the "
                f"multi-platform build (index {pinned[:19]}... became {snapshot[:19]}...); "
                "rebuild once the layout is stable."
            )

    def _verify_local_base_unchanged(self, layers_dir: Path) -> None:
        """Re-read a pinned local layout index before publishing the image index."""
        if getattr(self, "_local_base_snapshot", None) is None:
            return
        local=parse_local_image_reference(self.config.base_image)
        with open_local_image_source(
            local, layers_dir, Path(self.config.output_dir), None, None
        ) as source:
            self._pin_local_base_snapshot(getattr(source, "snapshot_digest", None))

    def _read_base_image(self, client, reference: Optional[str], layers_dir: Path, os_name: str, arch: str) -> Tuple[List[OCILayer], Optional[Dict]]:
        """Resolve and validate a base image through a registry or local source."""
        local = reference is None
        platform = self._requested_platform()
        requested_variant = parse_platform_variant(platform)
        target = f"{os_name}/{arch}" + (
            f"/{requested_variant}" if requested_variant else ""
        )
        # Every registry platform selects from the first verified base snapshot; the
        # mutable tag is never requested again, so a moved tag cannot mix bases.
        snapshot = None if local else getattr(self, "_registry_base_snapshot", None)
        if not local:
            self._print(f"Pulling base image {self.config.base_image} for {target}...")
        policy = self.config.base_image_trust
        manifest_bytes = None
        if snapshot is None:
            expected_digest = (
                reference if reference and reference.startswith("sha256:") else None
            )
            if policy is not None:
                if local:
                    raise TrustVerificationError(
                        "Required registry trust cannot verify a local base image."
                    )
                manifest, resolved_digest, manifest_bytes = client.pull_manifest_bytes(
                    reference, expected_digest=expected_digest
                )
            else:
                manifest, resolved_digest = client.pull_manifest(
                    reference, expected_digest=expected_digest
                )
        else:
            manifest, resolved_digest = copy.deepcopy(snapshot[0]), snapshot[1]
            manifest_bytes = snapshot[2]
        if policy is not None:
            verify_base_image(
                policy,
                canonical_repository(client.registry, client.repository),
                resolved_digest,
                manifest,
                manifest_bytes,
                client,
            )
        if local:
            self._base_image_tag_verified = False
        elif snapshot is None:
            self._registry_base_snapshot = (
                copy.deepcopy(manifest), resolved_digest, manifest_bytes
            )
            # Only a registry pull by tag can vouch for the tag; a user-supplied
            # tag@digest or digest is pulled by digest and never proves its tag.
            # RegistryClient verifies sha256 and sha512 digests against the bytes.
            self._resolved_base_from_tag = (
                not reference.startswith("sha256:")
                and isinstance(resolved_digest, str)
                and resolved_digest.startswith(("sha256:", "sha512:"))
            )
            self._base_image_tag_verified = self._resolved_base_from_tag
        else:
            self._base_image_tag_verified = bool(
                getattr(self, "_resolved_base_from_tag", False)
            )

        selected_variant = None
        selected_from_index = False
        if manifest.get("mediaType") in OCI_INDEX_MEDIA_TYPES:
            selected_from_index = True
            descriptor, selected_variant = _select_index_descriptor(
                manifest, os_name, arch, requested_variant
            )
            manifest_digest, manifest_size, descriptor_media_type = (
                _validate_registry_descriptor(
                    descriptor, "Selected base image manifest descriptor"
                )
            )
            if descriptor_media_type not in IMAGE_MANIFEST_MEDIA_TYPES:
                raise RegistryRequestError(
                    "Selected base image descriptor does not reference an image manifest."
                )
            if policy is not None:
                manifest, _, _ = client.pull_manifest_bytes(
                    manifest_digest,
                    expected_digest=manifest_digest,
                    expected_size=manifest_size,
                )
            else:
                manifest, _ = client.pull_manifest(
                    manifest_digest,
                    expected_digest=manifest_digest,
                    expected_size=manifest_size,
                )
            if manifest.get("mediaType") != descriptor_media_type:
                raise RegistryRequestError(
                    "Selected base image manifest media type does not match its index descriptor."
                )
        elif manifest.get("mediaType") not in IMAGE_MANIFEST_MEDIA_TYPES:
            raise RegistryRequestError(
                f"Base image has unsupported manifest media type "
                f"{manifest.get('mediaType')!r}."
            )

        if manifest.get("schemaVersion") != 2:
            raise RegistryRequestError("Base image manifest has an unsupported schema version.")

        config_digest, config_size, config_media_type = _validate_registry_descriptor(
            manifest.get("config"), "Base image config descriptor"
        )
        if config_media_type not in IMAGE_CONFIG_MEDIA_TYPES:
            raise RegistryRequestError(
                f"Base image config has unsupported media type {config_media_type!r}."
            )

        layer_descriptors = manifest.get("layers")
        if not isinstance(layer_descriptors, list):
            raise RegistryRequestError("Base image manifest does not contain a layer list.")
        validated_layers = [
            _validate_registry_descriptor(
                descriptor, f"Base image layer {index}"
            )
            for index, descriptor in enumerate(layer_descriptors, 1)
        ]
        if local:
            check_local_image_bounds(config_size, [size for _, size, _ in validated_layers])

        config_path=layers_dir/_digest_filename(config_digest)
        client.pull_blob(config_digest, config_path, config_size)
        self._base_config_blobs.add(config_digest)
        try:
            base_config=json.loads(config_path.read_bytes())
        except (json.JSONDecodeError, UnicodeDecodeError):
            invalid_base_config = True
        else:
            invalid_base_config = False
        if invalid_base_config:
            raise RegistryRequestError("Base image config is not valid JSON.")
        if not isinstance(base_config, dict):
            raise RegistryRequestError("Base image config is not a JSON object.")

        config_os = base_config.get("os")
        config_arch = base_config.get("architecture")
        if config_os != os_name or config_arch != arch:
            raise UnsupportedPlatformError(
                "Pulled base image config platform "
                f"{config_os!r}/{config_arch!r} does not match requested {target}."
            )
        config_variant = base_config.get("variant")
        if config_variant is not None and (
            not isinstance(config_variant, str) or not config_variant
        ):
            raise RegistryRequestError("Base image config has an invalid platform variant.")
        if (
            selected_from_index
            and config_variant is not None
            and config_variant != selected_variant
        ):
            raise UnsupportedPlatformError(
                "Pulled base image config variant "
                f"{config_variant!r} does not match index variant "
                f"{selected_variant!r}."
            )
        resolved_variant = (
            selected_variant if selected_from_index else config_variant
        )
        if requested_variant is not None and resolved_variant != requested_variant:
            raise UnsupportedPlatformError(
                "Resolved base image variant "
                f"{resolved_variant!r} does not match requested variant "
                f"{requested_variant!r}."
            )
        if resolved_variant is not None:
            base_config["variant"] = resolved_variant

        base_layers=[]
        for i, (layer_digest, layer_size, media_type) in enumerate(
            validated_layers, 1
        ):
            layer_path=layers_dir/_digest_filename(layer_digest)
            if not layer_path.exists() or layer_path.is_symlink():
                self._print(f"  {'Copying' if local else 'Pulling'} layer {i}/{len(layer_descriptors)} ({layer_digest[:19]}...)")
            client.pull_blob(layer_digest, layer_path, layer_size)
            base_layers.append(
                OCILayer(media_type, layer_digest, layer_size, str(layer_path))
            )
        
        self._print(f"✓ Base image {'loaded' if local else 'pulled'} ({len(base_layers)} layers)")
        if self.verbose and isinstance(client, MirroredPullClient):
            served=", ".join(client.serving_hosts) or "local blob store"
            self._print(f"  Served by: {served}")
        self._last_base_evidence={
            "resolved": resolved_digest,
            "manifest": manifest_digest if selected_from_index else resolved_digest,
            "config": config_digest,
        } if isinstance(resolved_digest, str) and resolved_digest.startswith("sha256:") else None
        return base_layers, base_config
    
    def push(self, registry_url: Optional[str]=None, auth_token: Optional[str]=None, username: Optional[str]=None, password: Optional[str]=None, show_progress: bool=True, *, _output_locked: bool=False):
        """Push built image to registry."""
        self.config.validate_build_platforms()
        if hasattr(self, "_python_matrix"):
            return self._python_matrix.push(
                registry_url, auth_token, username, password, show_progress
            )
        if not hasattr(self, 'manifest_digest'):
            raise RuntimeError("Must call build() before push()")
        self.pushed_refs=[]
        self.signed_ref=None
        self.config.validate_git_tag_reference(check_head=False)
        if self.config.scan:
            if getattr(self, "index_digest", None):
                raise ValueError(MULTI_PLATFORM_SCAN_ERROR)
            from .scanning import scanned_image

            with nullcontext() if _output_locked else output_directory_lock(self.config.output_dir):
                with scanned_image(
                    Path(self.config.output_dir), self.manifest_digest, self.config
                ) as (snapshot, descriptor):
                    return self._push_image(registry_url, auth_token, username, password, show_progress, snapshot, descriptor)
        return self._push_image(registry_url, auth_token, username, password, show_progress)

    def _push_destination(self, registry_url=None):
        target=registry_url or self.config.tag
        if registry_url and self.config.tag_from_git:
            from .tags import replace_primary_tag

            version=parse_image_reference(self.config.tag)[2]
            if "@" in registry_url:
                raise GitTagError("--registry cannot use a digest with --tag-from-git.")
            if (
                ":" in registry_url.rsplit("/", 1)[-1]
                and parse_image_reference(registry_url)[2] != version
            ):
                raise GitTagError(
                    f"--registry tag must match the Git-derived version {version!r}."
                )
            target=replace_primary_tag(registry_url, version)
        registry, repo, tag=parse_image_reference(target)
        push_tags=[tag]
        for tag_ref in self.config.all_tags()[1:]:
            extra_tag=parse_image_reference(tag_ref)[2]
            if extra_tag not in push_tags: push_tags.append(extra_tag)
        return target, registry, repo, push_tags

    def planned_push_targets(self, registry_url=None):
        """Resolve push references without checking credentials or contacting a registry."""
        if hasattr(self, "_python_matrix"):
            return self._python_matrix.planned_push_targets(registry_url)
        target, registry, repo, push_tags = self._push_destination(registry_url)
        del target
        return [f"{registry}/{repo}:{tag}" for tag in push_tags]

    def _push_image(self, registry_url, auth_token, username, password, show_progress, output=None, descriptor=None):
        output=output or Path(self.config.output_dir)
        layers_dir=output/'blobs'/'sha256'
        target, registry, repo, push_tags = self._push_destination(registry_url)
        tag = push_tags[0]

        signer=None
        attestor=None
        self.attested_ref=None
        if self.config.sign:
            self.pushed_refs=[]
            if "@" in target:
                raise ValueError("A signed push target must specify a tag, not a digest.")
            if registry.lower() in self.config.insecure_registries:
                raise ValueError("Signed pushes require an HTTPS registry.")
            signer=create_signer(self.config)
            if self.config.attest_provenance:
                if getattr(self, "provenance_statement", None) is None:
                    raise ValueError("Provenance attestation requires a provenance statement from build().")
                if self.provenance_statement["subject"][0]["name"] != f"{registry}/{repo}":
                    raise ValueError(
                        "Provenance subject names a different repository than the push target; "
                        "build with --tag set to the push target."
                    )
                attestor=slsa.create_attestor(self.config)

        if getattr(self, "index_digest", None):
            self.pushed_refs=[]

        log_options = {"log_redact": self.config.redact}
        auth=get_registry_auth(
            registry,
            bearer_token=auth_token,
            username=username,
            password=password,
            **log_options,
        )
        client=self._registry_client(registry, repo, auth)
        
        if show_progress: self._print(f"Pushing to {registry}/{repo}:{tag}")

        if signer:
            self._push_signed_image(
                client, layers_dir, push_tags, f"{registry}/{repo}", signer, show_progress, attestor,
            )
            return f"{registry}/{repo}:{tag}"

        if getattr(self, "index_digest", None):
            self._push_image_index(client, layers_dir, push_tags, f"{registry}/{repo}", show_progress)
            return f"{registry}/{repo}:{tag}"

        manifest_digest=descriptor["digest"] if descriptor else self.manifest_digest
        manifest_path=layers_dir/manifest_digest.split(":",1)[1]
        manifest_data=manifest_path.read_bytes()
        if descriptor:
            manifest=json.loads(manifest_data)
            layers=manifest["layers"]
            config_digest=manifest["config"]["digest"]
        else:
            layers=[layer.to_descriptor() for layer in self.layers]
            config_digest=self.config_digest

        for i, layer in enumerate(layers, 1):
            digest=layer["digest"]
            if show_progress: self._print(f"  Pushing layer {i}/{len(layers)} ({digest[:19]}...)")
            blob_path=layers_dir/digest.split(":",1)[1]
            skipped=not client.push_blob(digest, blob_path, check_exists=True)
            if show_progress and skipped: self._print("    Layer exists, skipped")
        
        if show_progress: self._print(f"  Pushing config ({config_digest[:19]}...)")
        cfg_path=layers_dir/config_digest.split(":",1)[1]
        client.push_blob(config_digest, cfg_path, check_exists=True)
        
        if show_progress: self._print(f"  Pushing manifest ({manifest_digest[:19]}...)")
        for i, push_tag in enumerate(push_tags):
            try:
                self.config.validate_git_tag_reference(check_head=False)
            except GitTagError as error:
                confirmed=", ".join(f"{registry}/{repo}:{tag}" for tag in push_tags[:i]) or "(none)"
                remaining=", ".join(f"{registry}/{repo}:{tag}" for tag in push_tags[i:])
                raise GitTagError(
                    f"Git tag validation failed before manifest tag publication. "
                    f"Confirmed pushed: {confirmed}. Not attempted: {remaining}. "
                    f"Previously pushed tags were not rolled back. Cause: {error}"
                ) from error
            client.push_manifest(push_tag, manifest_data)
            self.pushed_refs.append(f"{registry}/{repo}:{push_tag}")
            if show_progress: self._print(f"✓ Pushed {registry}/{repo}:{push_tag}")

        return f"{registry}/{repo}:{tag}"

    @staticmethod
    def _verify_published_manifest(client, reference: str, digest: str, size: int, media_type: str) -> None:
        manifest, actual_digest=client.pull_manifest(
            reference, expected_digest=digest, expected_size=size
        )
        if actual_digest != digest or manifest.get("mediaType") != media_type:
            raise BlobIntegrityError(
                "Registry manifest digest or media type does not match the built image."
            )
        client.verify_manifest_descriptor(reference, digest, size, media_type)

    def _push_signed_image(self, client, layers_dir: Path, push_tags: List[str], repository: str, signer, show_progress: bool, attestor=None) -> None:
        is_index=bool(getattr(self, "index_digest", None))
        digest=self.index_digest if is_index else self.manifest_digest
        size=self.index_size if is_index else self.platform_images[0].manifest_size
        media_type=OCI_INDEX_MEDIA_TYPE if is_index else OCI_MANIFEST_MEDIA_TYPE
        subject=f"{repository}@{digest}"
        if any(
            re.fullmatch(r"sha256-[0-9a-f]{64}(?:\.(?:sig|att|sbom))?", tag)
            for tag in push_tags
        ):
            raise ValueError(
                "Requested image tags conflict with signature or referrers storage tags."
            )

        if is_index:
            _verify_image_index(
                layers_dir, digest, size, self.platform_images, check_diff_ids=True
            )
        else:
            _verify_platform_image(layers_dir, self.platform_images[0], check_diff_ids=True)
        data=_read_verified_blob(layers_dir, digest, size, "Signed image")
        blobs={}
        for image in self.platform_images:
            for layer in image.layers:
                blobs.setdefault(layer.digest, None)
            blobs.setdefault(image.config_digest, None)
        tag_refs=[f"{repository}:{tag}" for tag in push_tags]
        blob_results=[]
        acknowledged_manifests=[]
        verified_manifests=[]

        def publication_details():
            return (
                f"Blob results: {', '.join(blob_results) or '(none)'}. "
                f"Acknowledged manifest writes: "
                f"{', '.join(acknowledged_manifests) or '(none)'}. "
                f"GET-verified manifests: {', '.join(verified_manifests) or '(none)'}."
            )

        active_stage=subject
        try:
            for blob_digest in blobs:
                active_stage=f"blob {blob_digest}"
                uploaded=client.push_blob(
                    blob_digest, layers_dir/_digest_filename(blob_digest), check_exists=True
                )
                state="upload acknowledged" if uploaded else "already present"
                blob_results.append(f"{blob_digest} ({state})")
            if is_index:
                for image in self.platform_images:
                    active_stage=f"{repository}@{image.manifest_digest}"
                    manifest_data=_read_verified_blob(
                        layers_dir, image.manifest_digest, image.manifest_size,
                        "Platform manifest",
                    )
                    client.push_manifest(image.manifest_digest, manifest_data)
                    acknowledged_manifests.append(active_stage)
                    self._verify_published_manifest(
                        client, image.manifest_digest, image.manifest_digest,
                        image.manifest_size, OCI_MANIFEST_MEDIA_TYPE,
                    )
                    verified_manifests.append(active_stage)
                active_stage=subject
                client.push_index(digest, data)
                acknowledged_manifests.append(active_stage)
            else:
                active_stage=subject
                client.push_manifest(digest, data)
                acknowledged_manifests.append(active_stage)
            self._verify_published_manifest(client, digest, digest, size, media_type)
            verified_manifests.append(subject)
        except (RegistryRequestError, BlobIntegrityError, OSError) as error:
            raise RegistryRequestError(
                f"Preparing {subject}: unable to stage or verify {active_stage} "
                f"({type(error).__name__}). "
                f"{publication_details()} The failed operation's outcome may be unknown; "
                "uploaded content may remain. Digest-first publication is required. "
                f"Requested image tags not attempted: {', '.join(tag_refs)}."
            ) from None

        try:
            signer.sign(subject)
        except SigningError as error:
            raise SigningError(
                f"Signing {subject} failed: {error} {publication_details()} "
                "signature publication may be incomplete. Requested image tags "
                f"not attempted: {', '.join(tag_refs)}."
            ) from None

        try:
            signer.verify(subject)
        except SigningError as error:
            raise SigningError(
                f"Verifying the signature of {subject} failed: {error} "
                f"{publication_details()} Signature artifacts may remain. "
                f"Requested image tags not attempted: {', '.join(tag_refs)}."
            ) from None

        if attestor is not None:
            def publish_attestation(bundle: bytes) -> None:
                try:
                    if len(bundle) > slsa.MAX_VERIFY_OUTPUT_BYTES:
                        raise slsa.ProvenanceError("Attestation bundle exceeds the size limit.")
                    manifest, referrer_blobs=slsa.referrer_manifest(
                        bundle, {"mediaType": media_type, "size": size, "digest": digest}
                    )
                    bundle_digest=f"sha256:{hashlib.sha256(bundle).hexdigest()}"
                    with tempfile.TemporaryDirectory(prefix="pycontainer-referrer-") as workdir:
                        staged=[]
                        for blob_digest, blob in referrer_blobs.items():
                            blob_path=Path(workdir)/_digest_filename(blob_digest)
                            blob_path.write_bytes(blob)
                            if not _blob_matches(blob_path, blob_digest, len(blob)):
                                raise BlobIntegrityError("Staged attestation blob is corrupt.")
                            staged.append((blob_digest, len(blob), blob_path))
                        published=artifact.publish_artifact_manifest(client, manifest, staged)
                        actual, _, content_type=client.fetch_manifest_bytes(
                            published.descriptor.digest, artifact.OCI_MANIFEST_MEDIA_TYPE,
                            len(manifest), expected_digest=published.descriptor.digest,
                        )
                        if actual != manifest or content_type != artifact.OCI_MANIFEST_MEDIA_TYPE:
                            raise BlobIntegrityError("Attestation manifest readback did not match.")
                        downloaded=Path(workdir)/"verified-bundle"
                        client.pull_blob(bundle_digest, downloaded, len(bundle))
                        if downloaded.read_bytes() != bundle:
                            raise BlobIntegrityError("Attestation bundle readback did not match.")
                        artifact.require_referrer(client, digest, published.descriptor)
                except (
                    artifact.ArtifactPublicationError, artifact.InvalidArtifactError,
                    RegistryRequestError, BlobIntegrityError, OSError,
                ) as error:
                    stage=getattr(error, "stage", None) or type(error).__name__
                    raise slsa.ProvenanceError(
                        f"unable to publish or discover the attestation referrer ({stage})."
                    ) from None

            try:
                statement=self.provenance_statement
                if statement["subject"][0]["digest"]["sha256"] != digest.split(":",1)[1]:
                    raise slsa.ProvenanceError("Provenance subject does not match the pushed digest.")
                attestor.attest_and_verify(
                    subject, statement, publish_attestation,
                    require_complete_evidence=self.config.provenance_require_complete,
                )
            except slsa.ProvenanceError as error:
                raise slsa.ProvenanceError(
                    f"Attesting provenance for {subject} failed: {error} {publication_details()} "
                    "The signature and any attestation artifacts may remain. Requested image "
                    f"tags not attempted: {', '.join(tag_refs)}."
                ) from None
            self.attested_ref=subject
            if show_progress:
                print(f"✓ Attested and verified provenance for {subject}")

        try:
            self._verify_published_manifest(client, digest, digest, size, media_type)
        except (RegistryRequestError, BlobIntegrityError, OSError):
            raise RegistryRequestError(
                f"Signed subject {subject} could not be reverified. {publication_details()} "
                f"Signature artifacts may remain. Requested image tags not attempted: "
                f"{', '.join(tag_refs)}."
            ) from None

        self.signed_ref=subject
        if show_progress:
            self._print(f"✓ Signed {subject}")
        push_method=client.push_index if is_index else client.push_manifest
        for index, tag in enumerate(push_tags):
            ref=tag_refs[index]
            remaining=", ".join(tag_refs[index+1:]) or "(none)"
            try:
                self.config.validate_git_tag_reference(check_head=False)
            except GitTagError as error:
                confirmed=", ".join(self.pushed_refs) or "(none)"
                not_attempted=", ".join(tag_refs[index:])
                raise GitTagError(
                    f"Git tag validation failed before signed image tag publication. "
                    f"Signed subject: {subject}. Acknowledged tag writes: {confirmed}. "
                    f"Not attempted: {not_attempted}. No rollback was attempted. Cause: {error}"
                ) from error
            try:
                push_method(tag, data)
            except (RegistryRequestError, OSError):
                confirmed=", ".join(self.pushed_refs) or "(none)"
                raise RegistryRequestError(
                    f"Signed subject: {subject}. {publication_details()} "
                    f"Acknowledged tag writes: {confirmed}. "
                    f"Failed tag write (outcome unknown): {ref}. Not attempted: "
                    f"{remaining}. No rollback was attempted."
                ) from None
            self.pushed_refs.append(ref)
            try:
                self._verify_published_manifest(client, tag, digest, size, media_type)
            except (RegistryRequestError, BlobIntegrityError, OSError):
                raise RegistryRequestError(
                    f"Signed subject: {subject}. {publication_details()} Acknowledged tag writes: "
                    f"{', '.join(self.pushed_refs)}. Tag readback failed or mismatched: "
                    f"{ref}; its current outcome is unknown. Not attempted: {remaining}. "
                    "No rollback was attempted."
                ) from None
            if show_progress:
                self._print(f"✓ Pushed signed image tag {ref}")

    def _push_image_index(self, client, layers_dir: Path, push_tags: List[str], repository: str, show_progress: bool) -> None:
        """Push blobs, then platform manifests by digest, then the index; tags go last."""
        _verify_image_index(layers_dir, self.index_digest, self.index_size, self.platform_images)
        blobs={}
        for image in self.platform_images:
            for layer in image.layers: blobs.setdefault(layer.digest, None)
            blobs.setdefault(image.config_digest, None)
        for i, digest in enumerate(blobs, 1):
            if show_progress: self._print(f"  Pushing blob {i}/{len(blobs)} ({digest[:19]}...)")
            skipped=not client.push_blob(digest, layers_dir/_digest_filename(digest), check_exists=True)
            if show_progress and skipped: self._print(f"    Blob exists, skipped")
        for image in self.platform_images:
            target="/".join(image.platform[k] for k in ("os","architecture","variant") if k in image.platform)
            if show_progress: self._print(f"  Pushing {target} manifest ({image.manifest_digest[:19]}...)")
            manifest_data=(layers_dir/_digest_filename(image.manifest_digest)).read_bytes()
            client.push_manifest(image.manifest_digest, manifest_data)
        index_data=(layers_dir/_digest_filename(self.index_digest)).read_bytes()
        if show_progress: self._print(f"  Pushing image index ({self.index_digest[:19]}...)")
        client.push_index(self.index_digest, index_data)
        for i, push_tag in enumerate(push_tags):
            ref=f"{repository}:{push_tag}"
            try:
                self.config.validate_git_tag_reference(check_head=False)
            except GitTagError as error:
                confirmed=", ".join(self.pushed_refs) or "(none)"
                remaining=", ".join(f"{repository}:{tag}" for tag in push_tags[i:])
                raise GitTagError(
                    f"Git tag validation failed before image index tag publication. "
                    f"Confirmed pushed: {confirmed}. Not attempted: {remaining}. "
                    f"Previously pushed tags were not rolled back. Cause: {error}"
                ) from error
            try:
                client.push_index(push_tag, index_data)
            except (RegistryRequestError, OSError) as error:
                confirmed=", ".join(self.pushed_refs) or "(none)"
                remaining=", ".join(f"{repository}:{tag}" for tag in push_tags[i+1:]) or "(none)"
                raise RegistryRequestError(
                    f"Image index tag publication failed. Confirmed pushed: {confirmed}. "
                    f"Failed tag write (outcome unknown): {ref}. Not attempted: {remaining}. "
                    f"Previously pushed tags were not rolled back. Cause: {error}"
                ) from error
            self.pushed_refs.append(ref)
            if show_progress: self._print(f"✓ Pushed index tag {push_tag}")
    
    def _show_build_plan(self):
        """Display build plan for dry-run mode."""
        self._print(f"Build Plan for {self.config.tag}:")
        if len(self.config.all_tags())>1:
            self._print(f"  Tags: {', '.join(self.config.all_tags())}")
        self._print(f"  Base Image: {self.config.base_image}")
        if self.config.stages:
            self._print("  Stages:")
            for stage in self.config.stages:
                self._print(f"    - {stage.name}: {stage.base}")
            self._print("  Copy From:")
            for index, spec in enumerate(self.config.copy_from):
                detail = f" {spec.owner}" if spec.owner else ""
                mode = f" mode={spec.mode}" if spec.mode else ""
                self._print(
                    f"    {index}: {spec.stage}:{spec.src} -> {spec.dest}"
                    f"{detail}{mode}"
                )
        if self.config.registry_mirrors:
            mirrors="; ".join(f"{k} -> {', '.join(v)}" for k,v in self.config.registry_mirrors.items())
            self._print(f"  Base Image Mirrors: {mirrors}")
        platforms=self.config.target_platforms()
        if len(platforms)>1:
            self._print(f"  Platforms (image index): {', '.join(platforms)}")
        else:
            self._print(f"  Platform: {platforms[0]}")
        self._print(f"  Context: {self.config.context_dir}")
        self._print(f"  Working Dir: {self.config.workdir}")
        entrypoint = self._entrypoint()
        if entrypoint is None:
            entrypoint = "<inherited from base>"
        else:
            entrypoint = " ".join(entrypoint) or "<cleared>"
        self._print(f"  Entrypoint: {entrypoint}")
        cmd = self._resolved_cmd()
        if cmd is not None:
            self._print(f"  Command: {' '.join(cmd) or '<cleared>'}")
        if self.config.has_exposed_ports():
            ports = ", ".join(map(str, self.config.exposed_ports)) or "<cleared>"
            self._print(f"  Exposed Ports: {ports}")
        if self.config.env:
            self._print(f"  Environment: {', '.join(f'{k}={v}' for k,v in self.config.env.items())}")
        if self.config.labels:
            self._print(f"  Labels: {len(self.config.labels)} configured (values hidden)")
        for key, notes in self.release_notes_labels.items():
            self._print(f"  Release Notes: label {key}, {len(notes.encode('utf-8'))} bytes (contents hidden)")
        if self.config.manifest_annotations:
            self._print(f"  Manifest Annotations: {len(self.config.manifest_annotations)} configured (values hidden)")
        if self.config.index_annotations:
            self._print(f"  Index Annotations: {len(self.config.index_annotations)} configured (values hidden)")
        if self.config.stop_signal:
            self._print(f"  Stop Signal: {self.config.stop_signal}")
        if self.config.volumes:
            self._print(f"  Volumes (metadata, merged with base): {', '.join(self.config.volumes)}")
        if self.config.healthcheck is not None:
            hc = self.config.healthcheck
            detail = f" {json.dumps(hc['command'])}" if hc["mode"] == "exec" else ""
            timings = ", ".join(f"{k}={v}" for k, v in hc.items() if k not in ("mode", "command"))
            self._print(f"  Health Check (Docker metadata): {hc['mode']}{detail}"
                        + (f" ({timings})" if timings else ""))
        self._print(f"  Include Dependencies: {self.config.include_deps}")
        if self.config.squash:
            self._print("  Squash: builder-created layers flattened into one (base layers unchanged)")
        if self.config.analyze_layers:
            self._print("  Layer Analysis: layer-analysis.json in the output directory")
        if self.config.include_deps:
            self._print(f"  Dependency Layer Strategy: {self.config.dependency_layer_strategy}")
            if self.config.dependency_layer_strategy != "single":
                self._print(f"  Stable Dependencies: {', '.join(self.config.stable_dependencies) or '<none>'}")
                self._print(f"  Frequent Dependencies: {', '.join(self.config.frequent_dependencies) or '<none>'}")
                if self.config.dependency_layer_strategy == "history":
                    self._print(f"  Dependency History Ref: {self.config.dependency_history_ref or 'HEAD'}")
                self._grouped_dependency_source()
            try:
                kind, value = self._dependency_source()
            except FileNotFoundError as error:
                self._print(f"  Dependency Source: unresolved ({error})")
            else:
                if self.config.root_extras:
                    self._preflight_root_extras()
                elif kind == "lock":
                    assert isinstance(value, Path)
                    preflight_lockfile(
                        Path(self.config.context_dir), value,
                    )
                if kind == "lock" and self.config.dependency_layer_strategy == "history":
                    from .dependency_history import read_dependency_history

                    assert isinstance(value, Path)
                    snapshot, commits, _ = read_dependency_history(
                        Path(self.config.context_dir), value,
                        self.config.dependency_history_ref,
                        lock_kind={
                            "uv.lock": "uv", "poetry.lock": "poetry",
                            "Pipfile.lock": "pipenv", "pdm.lock": "pdm",
                        }[value.name],
                    )
                    self._print(
                        f"  Dependency history snapshot: {snapshot}; "
                        f"first-parent lock commits: {', '.join(commits)}"
                    )
                    self._print("  Target-specific history assignments: checked during build.")
                described = "virtualenv site-packages" if kind == "venv" else value.as_posix()
                self._print(f"  Dependency Source: {kind} ({described})")
                if self.config.root_extras:
                    self._print(
                        f"  Root Extras: {', '.join(self.config.root_extras)} "
                        "(target markers and wheels checked during build)"
                    )
                if kind == "lock":
                    self._print("  Lockfile target markers (including uv marker freshness) and wheels: checked during build.")
            if self.config.strip_type_stubs:
                self._print("  Strip Type Stubs: True")
        if self.config.system_packages:
            self._print(f"  System Packages (verified, not installed): {', '.join(self.config.system_packages)}")
        for name in render_security_fragments(self.config.security, self.config.context_dir):
            self._print(f"  Security Fragment (applied by your runtime, not the image): {SECURITY_DIR}/{name}")
        self._print(f"  Use Cache: {self.config.use_cache}")
        if self.config.cache_from:
            self._print(f"  Cache From: {self.config.cache_from}")
        if self.config.cache_to:
            self._print(f"  Cache To: {self.config.cache_to}")
        if self.config.file_rules:
            active=len(self.config._conditional_includes)+len(self.config._conditional_excludes)
            self._print(f"  Conditional File Patterns Active: {active}")
        self._print(f"  Application Files: {len(self.context_files)} selected")
        if self.verbose:
            for _, relative in self.context_files:
                self._print(f"    {relative.as_posix()}")

    def _uses_lockfile(self) -> bool:
        if self.config.lockfile:
            return True
        if self.config.requirements_file or not self.config.use_lockfile:
            return False
        return detect_lockfile(Path(self.config.context_dir)) is not None

    def _has_verified_base_image_tag(self) -> bool:
        # A local name or digest reference cannot establish registry tag provenance.
        return (
            parse_local_image_reference(self.config.base_image) is None
            and "@" not in self.config.base_image
            and getattr(self, "_base_image_tag_verified", False)
        )

    def _dependency_source(self):
        """Choose the dependency source: lock, requirements file, or virtualenv."""
        cached = getattr(self, "_dependency_source_cache", None)
        if cached is not None:
            return cached
        ctx = Path(self.config.context_dir)
        if self.config.lockfile:
            source = ("lock", relative_context_path(self.config.lockfile))
        elif self.config.requirements_file:
            source = ("requirements", relative_context_path(self.config.requirements_file))
        else:
            detected = detect_lockfile(ctx) if self.config.use_lockfile else None
            if detected:
                self._print(f"Using lockfile {detected} for dependencies (disable with --no-lockfile).")
                source = ("lock", Path(detected))
            else:
                deps_paths = find_dependencies(
                    ctx,
                    DEFAULT_REQUIREMENTS_FILE,
                    exclude_paths=self.dependency_excludes,
                    exclude_defaults=False,
                    prefer_requirements=self._check_conda_dependencies(),
                )
                if not deps_paths:
                    raise FileNotFoundError(
                        "Dependency staging was requested, but no supported lockfile, "
                        "virtualenv site-packages or requirements.txt was found."
                    )
                if any(relative == Path(DEFAULT_REQUIREMENTS_FILE) for _, relative in deps_paths):
                    source = ("requirements", Path(DEFAULT_REQUIREMENTS_FILE))
                else:
                    source = ("venv", deps_paths)
        if source[0] != "venv":
            self._dependency_source_cache = source
        return source

    def _preflight_root_extras(self):
        """Reject root extras for non-uv sources before any base-image pull."""
        kind, value = self._dependency_source()
        if kind != "lock":
            raise LockfileError(
                "Root extras require a uv.lock dependency source; "
                f"the selected source is {kind}. Remove --extra/root_extras or use uv.lock."
            )
        assert isinstance(value, Path)
        preflight_lockfile(
            Path(self.config.context_dir), value, root_extras=tuple(self.config.root_extras),
        )

    def _lock_selection(self, base_config, os_name, arch, *, variant=None, base_image_tag_verified=False):
        _, relative = self._dependency_source()
        environment = target_environment(
            os_name,
            arch,
            target_python_version(
                getattr(self, "_base_image_name", self.config.base_image), base_config,
                base_image_tag_verified=base_image_tag_verified,
            ),
            target_python_full_version(base_config),
            variant=variant,
        )
        key = tuple(sorted(environment.items()))
        cache = getattr(self, "_lock_selection_cache", None)
        if cache is None:
            cache = self._lock_selection_cache = {}
        if key not in cache:
            cache[key] = load_lockfile(
                Path(self.config.context_dir), relative, environment,
                root_extras=tuple(self.config.root_extras),
            )
        return cache[key]

    def _check_conda_dependencies(self):
        ctx = Path(self.config.context_dir)
        selected_lock = self.config.lockfile
        if not selected_lock and not self.config.requirements_file and self.config.use_lockfile:
            selected_lock = detect_lockfile(ctx)
        relative = relative_context_path(
            selected_lock or self.config.requirements_file or DEFAULT_REQUIREMENTS_FILE
        )
        signals = detect_conda_inputs(
            ctx, exclude_paths=self.dependency_excludes, exclude_defaults=False,
            selected_paths=self.context_include_paths,
        )
        selected = ctx / relative
        selected_exists = selected.is_file()
        conda_requirements = selected_exists and (
            relative.name in CONDA_FILES
            or selected.resolve().name in CONDA_FILES
        )
        selected_prefix = (
            conda_prefix(ctx, relative) if selected_exists else None
        )
        if conda_requirements or selected_prefix is not None:
            if relative not in signals:
                signals.append(relative)
        if not signals:
            return False
        if (
            conda_requirements
            or not selected_exists
            or selected_prefix is not None
        ):
            raise ValueError(
                f"Conda inputs detected ({', '.join(path.as_posix() for path in signals)}). "
                "Conda staging is unsupported. Export pip-compatible requirements "
                "with `python -m pip freeze > requirements.txt` in your Conda "
                "environment, then select that file with --requirements and "
                "--include-deps. Conda-only packages must be provided by the base "
                "image; host Conda environments are never copied."
            )
        if not selected.resolve().is_relative_to(ctx.resolve()):
            raise ValueError("Dependency file must stay inside the build context.")
        if not getattr(self, "_conda_warning_emitted", False):
            logger.warning(
                "Conda inputs ignored (%s); installing only %s from %s. "
                "Conda-only packages are not staged.",
                self.config.redact(", ".join(path.as_posix() for path in signals)),
                "locked dependencies" if selected_lock else "pip requirements",
                self.config.redact(relative.as_posix()),
            )
            self._conda_warning_emitted = True
        return True

    def _grouped_dependency_source(self):
        source_kind, source_value = self._dependency_source()
        if self.config.dependency_layer_strategy == "history" and source_kind != "lock":
            raise ValueError(
                "Dependency history requires a supported lockfile and its tracked manifest; "
                "requirements and virtualenvs support only explicit grouping."
            )
        return source_kind, source_value

    @overload
    def _create_deps_layer(
        self, layers_dir: Path, *, base_config: Optional[Dict] = None,
        os_name: Optional[str] = None, arch: Optional[str] = None,
        variant: Optional[str] = None, grouped: Literal[False] = False,
    ) -> Optional[OCILayer]: ...

    @overload
    def _create_deps_layer(
        self, layers_dir: Path, *, base_config: Optional[Dict] = None,
        os_name: Optional[str] = None, arch: Optional[str] = None,
        variant: Optional[str] = None, grouped: Literal[True],
    ) -> List[OCILayer]: ...

    def _create_deps_layer(
        self,
        layers_dir: Path,
        *,
        base_config: Optional[Dict] = None,
        os_name: Optional[str] = None,
        arch: Optional[str] = None,
        variant: Optional[str] = None,
        grouped: bool = False,
    ) -> Optional[OCILayer] | List[OCILayer]:
        """Create a target-compatible dependency layer from a lock, requirements, or venv."""
        ctx=Path(self.config.context_dir)
        self._check_conda_dependencies()
        source_kind, source_value = self._dependency_source()
        if source_kind == "venv":
            deps_paths = source_value
        elif source_kind == "requirements":
            requirements_relative = source_value
            if requirements_relative.is_absolute() or ".." in requirements_relative.parts:
                raise ValueError("Requirements path must be relative and stay inside the build context.")
            if not (ctx / requirements_relative).is_file():
                raise MissingRequirementsFileError(
                    self.config.redact(
                        f"Requirements file not found: {requirements_relative.as_posix()}"
                    )
                )
        if os_name is None or arch is None:
            os_name, arch = parse_platform(self.config.platform)
        if variant is None:
            variant = parse_platform_variant(self._requested_platform())
        validate_target_platform(os_name, arch, variant)
        if base_config and (
            base_config.get("os") != os_name
            or base_config.get("architecture") != arch
            or (variant is not None and base_config.get("variant") not in (None, variant))
        ):
            raise ValueError(
                "Pulled base image platform does not match the requested "
                f"target {os_name}/{arch}" + (f"/{variant}" if variant else "") + "."
            )
        base_image_name = getattr(self, "_base_image_name", self.config.base_image)
        # Local annotations/tags and any digest reference are identity claims, not
        # a resolved registry tag, so they cannot establish the Python ABI or libc.
        # Later platforms reuse the first pinned base snapshot; they inherit tag
        # provenance only when that snapshot was resolved from the initial tag pull.
        base_image_tag_verified = self._has_verified_base_image_tag()
        version = target_python_version(
            base_image_name, base_config,
            base_image_tag_verified=base_image_tag_verified,
        )
        target_wheel_platform(
            os_name, arch, base_image_name, base_config,
            base_image_tag_verified=base_image_tag_verified,
            variant=variant,
        )
        layers_dir=Path(layers_dir)
        cache_key = None
        verification_roots = None
        wheel_evidence = (
            [] if self.config.provenance and source_kind == "requirements" else None
        )
        if source_kind == "lock":
            self._mark_locked_evidence_incomplete()
        elif source_kind == "venv":
            self._mark_incomplete(
                f"dependencies:{self._evidence_platform}",
                "virtualenv staging copies installed files without wheel artifacts",
            )
        if self.cache and wheel_evidence is not None:
            # A cached layer carries no observation of the wheels installed for this build.
            self._print(
                "Dependency layer cache bypassed: provenance records the wheels "
                "installed by this build."
            )
        elif self.cache:
            try:
                cache_key, verification_roots = self._dependency_cache_key(
                    source_kind, source_value, base_config, os_name, arch, version,
                    base_image_name, base_image_tag_verified, variant=variant,
                )
            except DependencyCacheMiss as miss:
                self._print(f"Dependency layer cache miss: {miss}.")
            else:
                cached_layer = (
                    self._cached_dependency_layer(layers_dir, cache_key) if not grouped else None
                )
                if cached_layer:
                    if source_kind == "lock":
                        selection = self._lock_selection(
                            base_config, os_name, arch, variant=variant,
                            base_image_tag_verified=base_image_tag_verified,
                        )
                        _locked_verification_roots(
                            selection,
                            ctx,
                            target_environment(
                                os_name, arch, version, target_python_full_version(base_config),
                                variant=variant,
                            ),
                        )
                    elif source_kind == "requirements":
                        self._requirement_files = [
                            ctx / path for path in cache_key.source_files
                        ]
                    return cached_layer
                self._print("Dependency layer cache miss: no verified entry for these inputs.")
        with tempfile.TemporaryDirectory(prefix="pycontainer-deps-") as stage:
            stage_root = Path(stage)
            site_packages = stage_root / "site-packages"
            log_options = {"log_redact": self.config.redact}
            if source_kind == "lock":
                selection = self._lock_selection(
                    base_config, os_name, arch, variant=variant,
                    base_image_tag_verified=base_image_tag_verified,
                )
                self._print(
                    f"Staging {len(selection.packages)} locked packages from "
                    f"{selection.path.as_posix()}..."
                )
                if selection.static_urls:
                    install_locked_artifacts(
                        selection.packages,
                        site_packages,
                        ctx,
                        os_name,
                        arch,
                        version,
                        base_image_name,
                        base_config,
                        variant=variant,
                        base_image_tag_verified=base_image_tag_verified,
                        environment_snapshot=cache_key.environment if cache_key else None,
                    )
                else:
                    install_locked_requirements(
                        selection.requirement_sets(),
                        site_packages,
                        ctx,
                        os_name,
                        arch,
                        version,
                        base_image_name,
                        base_config,
                        variant=variant,
                        base_image_tag_verified=base_image_tag_verified,
                        environment_snapshot=cache_key.environment if cache_key else None,
                        **log_options,
                    )
                verify_locked_installation(
                    selection,
                    ctx,
                    site_packages,
                    target_environment(
                        os_name, arch, version, target_python_full_version(base_config),
                        variant=variant,
                    ),
                    verification_roots=verification_roots,
                )
            elif source_kind == "requirements":
                snapshot_dir = (
                    tempfile.TemporaryDirectory(prefix="pycontainer-inputs-")
                    if cache_key else nullcontext(None)
                )
                with snapshot_dir as temporary, ExitStack() as stack:
                    requirement_path = ctx / requirements_relative
                    snapshot_options = {}
                    if cache_key:
                        snapshot = cache_key.requirements_snapshot
                        if snapshot is None:
                            raise RuntimeError("Dependency cache key has no requirements snapshot.")
                        snapshot_root = Path(temporary)
                        try:
                            materialize_requirements_snapshot(snapshot, snapshot_root)
                        except DependencyCacheMiss as miss:
                            self._print(f"Dependency layer cache miss: {miss}.")
                            cache_key = None
                        else:
                            requirement_path = snapshot_root / requirements_relative
                            snapshot_options = {
                                "requirements_context": snapshot_root,
                                "environment_snapshot": snapshot.ambient.environment,
                                "pip_configuration": {
                                    "configuration": snapshot.ambient.configuration,
                                    "ordered": snapshot.ambient.ordered,
                                },
                            }
                    evidence_options = {}
                    if wheel_evidence is not None:
                        # Keep downloaded wheels outside the stage and its size limits.
                        evidence_root = Path(stack.enter_context(
                            tempfile.TemporaryDirectory(prefix="pycontainer-wheels-")
                        ))
                        evidence_options = {
                            "evidence_dir": evidence_root,
                            "wheel_evidence": wheel_evidence,
                        }
                    try:
                        self._requirement_files = install_requirements(
                            requirement_path,
                            site_packages,
                            ctx,
                            os_name,
                            arch,
                            version,
                            base_image_name,
                            base_config,
                            variant=variant,
                            base_image_tag_verified=base_image_tag_verified,
                            **snapshot_options,
                            **evidence_options,
                            **log_options,
                        )
                    except PipConfigurationSnapshotError as miss:
                        if not cache_key:
                            raise
                        self._print(f"Dependency layer cache miss: {miss}.")
                        cache_key = None
                        self._requirement_files = install_requirements(
                            ctx / requirements_relative,
                            site_packages,
                            ctx,
                            os_name,
                            arch,
                            version,
                            base_image_name,
                            base_config,
                            variant=variant,
                            base_image_tag_verified=base_image_tag_verified,
                        )
                    if cache_key:
                        self._requirement_files = [ctx / path for path in cache_key.source_files]
                if wheel_evidence:
                    self._wheel_evidence[self._evidence_platform] = wheel_evidence
                elif wheel_evidence is not None:
                    self._mark_incomplete(
                        f"dependencies:{self._evidence_platform}",
                        "installer did not report installed wheel hashes",
                    )
            else:
                stage_virtualenv(
                    deps_paths,
                    site_packages,
                    version,
                    os_name,
                    arch,
                    base_config,
                    ctx,
                    ctx / DEFAULT_REQUIREMENTS_FILE,
                    variant=variant,
                )
                reject_credentialed_direct_urls(site_packages)

            if grouped:
                from .dependencies import staged_selection

                selection_path = Path(".")
                if source_kind == "requirements":
                    assert isinstance(source_value, Path)
                    selection_path = source_value
                selection = staged_selection(
                    site_packages, source_kind, selection_path,
                )
                plan = plan_groups(
                    selection, self.config.dependency_layer_strategy,
                    self.config.stable_dependencies, self.config.frequent_dependencies,
                    ctx, self.config.dependency_history_ref, self._requested_platform(),
                    report=self._print,
                )
                return self._partition_dependency_layers(
                    layers_dir, stage_root, selection, plan, cache_key,
                    {group: cache_key.layer for group in GROUPS} if cache_key else {},
                )
            if self.config.strip_type_stubs:
                removed = self._strip_type_stubs(site_packages)
                if removed:
                    self._print(f"Removed type stub distributions: {', '.join(removed)}")
            create_console_entrypoints(site_packages, stage_root / "bin")
            self._staged_packages = staged_packages(
                site_packages,
                strict=bool(self.config.generate_sbom),
            )
            files = sorted(
                (
                    path
                    for directory in (site_packages, stage_root / "bin")
                    if directory.is_dir()
                    for path in directory.rglob("*")
                    if path.is_file()
                ),
                key=lambda path: path.relative_to(stage_root).as_posix(),
            )
            self._dependency_site_packages = bool(files)
            self._staged_jupyter_data = (site_packages / "share" / "jupyter").is_dir()
            self._staged_jupyter_config = (site_packages / "etc" / "jupyter").is_dir()
            self._staged_jupyter_lab = (
                site_packages / "share" / "jupyter" / "lab" / "static" / "index.html"
            ).is_file()
            if not files:
                return None

            self._print(f"Creating dependency layer ({len(files)} staged files)...")
            layer = self._write_dependency_layer(layers_dir, stage_root, files)
            if cache_key:
                self._store_dependency_layer(cache_key, layer.digest, Path(layer.tar_path), site_packages)
            return layer

    def _write_dependency_layer(self, layers_dir, stage_root, files):
        tmp=_create_temporary_file(layers_dir,"deps-layer")
        try:
            with tarfile.open(tmp, "w") as tar:
                for path in files:
                    relative = path.relative_to(stage_root)
                    arc = (
                        f"{self.config.workdir.rstrip('/')}/.python/"
                        f"{relative.as_posix()}"
                    )
                    if self.config.reproducible:
                        info = tar.gettarinfo(path, arcname=arc)
                        info.mtime = 0
                        info.uid = 0
                        info.gid = 0
                        info.uname = "root"
                        info.gname = "root"
                        info.mode = (
                            0o755
                            if relative.parts[0] == "bin"
                            or path.stat().st_mode & 0o111
                            else 0o644
                        )
                        with path.open("rb") as source:
                            tar.addfile(info, source)
                    else:
                        tar.add(path, arcname=arc)
            digest, size = _hash_file(tmp)
            final=layers_dir/digest.split(":",1)[1]
            _publish_content_addressed(tmp, final, digest, size)
            self._print(f"✓ Dependency layer created ({digest[:19]}...)")
            return OCILayer(
                "application/vnd.oci.image.layer.v1.tar", digest, size, str(final)
            )
        finally:
            tmp.unlink(missing_ok=True)

    def _create_grouped_deps_layers(self, layers_dir, *, base_config, os_name, arch, variant=None):
        source_kind, source_value = self._grouped_dependency_source()
        for _, relative in self.context_files:
            if relative.parts and relative.parts[0].casefold() == ".python":
                raise ValueError(
                    "Grouped dependencies reserve the .python directory; "
                    "application files cannot overwrite it."
                )
        if source_kind != "lock":
            return self._create_deps_layer(
                layers_dir, base_config=base_config, os_name=os_name, arch=arch,
                variant=variant, grouped=True,
            )
        self._mark_locked_evidence_incomplete()
        validate_target_platform(os_name, arch, variant)
        if base_config and (
            base_config.get("os") != os_name
            or base_config.get("architecture") != arch
            or (variant is not None and base_config.get("variant") not in (None, variant))
        ):
            raise ValueError(
                "Pulled base image platform does not match the requested "
                f"target {os_name}/{arch}" + (f"/{variant}" if variant else "") + "."
            )
        ctx = Path(self.config.context_dir)
        base_image_name = getattr(self, "_base_image_name", self.config.base_image)
        base_image_tag_verified = self._has_verified_base_image_tag()
        version = target_python_version(
            base_image_name, base_config,
            base_image_tag_verified=base_image_tag_verified,
        )
        target_wheel_platform(
            os_name, arch, base_image_name, base_config,
            base_image_tag_verified=base_image_tag_verified,
            variant=variant,
        )
        selection = self._lock_selection(
            base_config, os_name, arch, variant=variant,
            base_image_tag_verified=base_image_tag_verified,
        )
        environment = target_environment(
            os_name, arch, version, target_python_full_version(base_config),
            variant=variant,
        )
        plan = plan_groups(
            selection, self.config.dependency_layer_strategy,
            self.config.stable_dependencies, self.config.frequent_dependencies,
            ctx, self.config.dependency_history_ref, self._requested_platform(),
            environment=environment, report=self._print,
        )
        assignments = dict(plan.assignments)
        cache_key = None
        verification_roots = None
        scoped_keys = {}
        if self.cache:
            try:
                cache_key, verification_roots = self._dependency_cache_key(
                    source_kind, source_value, base_config, os_name, arch, version,
                    base_image_name, base_image_tag_verified,
                    variant=variant, selection_override=selection,
                )
                for group in GROUPS:
                    packages = tuple(
                        package for package in selection.packages
                        if assignments[package.name] == group
                    )
                    if not packages:
                        continue
                    subset = selection.subset(package.name for package in packages)
                    scoped, _ = self._dependency_cache_key(
                        source_kind, source_value, base_config, os_name, arch, version,
                        base_image_name, base_image_tag_verified,
                        variant=variant, selection_override=subset,
                        environment_snapshot=cache_key.environment,
                    )
                    scoped_keys[group] = scoped.layer
            except DependencyCacheMiss as miss:
                cache_key = None
                verification_roots = None
                self._print(f"Dependency group cache miss: {miss}.")
            else:
                cached = self._cached_group_bundle(
                    layers_dir, cache_key, plan, selection, scoped_keys
                )
                if cached is not None:
                    _locked_verification_roots(selection, ctx, environment)
                    return cached
                self._print("Dependency group cache miss: no complete verified bundle for these inputs.")

        with tempfile.TemporaryDirectory(prefix="pycontainer-deps-") as stage:
            stage_root = Path(stage)
            site_packages = stage_root / "site-packages"
            self._print(f"Staging {len(selection.packages)} locked packages from {selection.path.as_posix()}...")
            if selection.static_urls:
                install_locked_artifacts(
                    selection.packages,
                    site_packages,
                    ctx,
                    os_name,
                    arch,
                    version,
                    base_image_name,
                    base_config,
                    variant=variant,
                    base_image_tag_verified=base_image_tag_verified,
                    environment_snapshot=cache_key.environment if cache_key else None,
                )
            else:
                install_locked_requirements(
                    selection.requirement_sets(), site_packages, ctx,
                    os_name, arch, version, base_image_name, base_config,
                    variant=variant, base_image_tag_verified=base_image_tag_verified,
                    environment_snapshot=cache_key.environment if cache_key else None,
                )
            verify_locked_installation(
                selection, ctx, site_packages, environment,
                verification_roots=verification_roots,
            )
            return self._partition_dependency_layers(
                layers_dir, stage_root, selection, plan, cache_key, scoped_keys
            )

    def _partition_dependency_layers(
        self, layers_dir, stage_root, selection, plan, cache_key, scoped_keys
    ):
        site_packages = stage_root / "site-packages"
        source_files = (
            list(cache_key.source_files)
            if cache_key and self._records_cache_sources() else []
        )
        partition_selection = selection
        if self.config.strip_type_stubs:
            partition_staged_files(stage_root, selection, plan, {})
            removed = self._strip_type_stubs(site_packages)
            if removed:
                self._print(f"Removed type stub distributions: {', '.join(removed)}")
                partition_selection = selection.subset(
                    package.name for package in selection.packages if package.name not in removed
                )
        script_owners = {}
        create_console_entrypoints(site_packages, stage_root / "bin", owners=script_owners)
        self._staged_packages = staged_packages(site_packages, strict=True)
        groups = partition_staged_files(stage_root, partition_selection, plan, script_owners)
        self._dependency_site_packages = any(groups.values())
        self._staged_jupyter_data = (site_packages / "share" / "jupyter").is_dir()
        self._staged_jupyter_config = (site_packages / "etc" / "jupyter").is_dir()
        self._staged_jupyter_lab = (
            site_packages / "share" / "jupyter" / "lab" / "static" / "index.html"
        ).is_file()
        layers, bundle_layers = [], []
        for group in GROUPS:
            files = groups[group]
            if not files:
                continue
            key = None
            if cache_key:
                files_key = self.cache._compute_files_digest(
                    [(path, path.relative_to(stage_root)) for path in files],
                    workdir=f"{self.config.workdir.rstrip('/')}/.python",
                    reproducible=True,
                )
                key = group_layer_key(scoped_keys[group], plan, group, files_key)
                cached = self.cache.get_entry(
                    key, record_source_files=self._records_cache_sources()
                )
            else:
                cached = None
            if cached:
                try:
                    layer = self._publish_cached_layer(layers_dir, *cached, "deps-group-cache")
                except (FileNotFoundError, LayerIntegrityError):
                    self._print(
                        f"Dependency group cache miss: {group} blob was evicted "
                        "or changed during reuse."
                    )
                    cached = None
            if cached:
                self._print(f"✓ Dependency group cache hit ({group}, {layer.digest[:19]}...)")
            else:
                self._print(f"Creating {group} dependency layer ({len(files)} staged files)...")
                layer = self._write_dependency_layer(layers_dir, stage_root, files)
                if key:
                    self.cache.store_entry(
                        key, layer.digest, Path(layer.tar_path), source_files
                    )
            layers.append(layer)
            if key:
                bundle_layers.append(
                    {"group": group, "key": key, "digest": layer.digest, "files": files_key}
                )
        if cache_key and layers and selection.kind not in ("requirements", "venv"):
            self.cache.store_bytes(
                group_bundle_key(cache_key.layer, plan),
                encode_group_bundle(cache_key.layer, plan, bundle_layers, self._staged_packages),
                source_files,
            )
        return layers

    def _cached_group_bundle(self, layers_dir, cache_key, plan, selection, scoped_keys):
        content = self.cache.get_bytes(
            group_bundle_key(cache_key.layer, plan), MAX_INVENTORY_BYTES,
            record_source_files=self._records_cache_sources(),
        )
        if content is None:
            return None
        decoded = decode_group_bundle(
            content, cache_key.layer, plan, selection,
            scoped_keys=scoped_keys, strip_type_stubs=self.config.strip_type_stubs,
        )
        if decoded is None:
            self._print("Dependency group cache miss: bundle metadata is invalid.")
            return None
        records, packages = decoded
        cached_layers = []
        for record in records:
            cached = self.cache.get_entry(
                record["key"], record_source_files=self._records_cache_sources()
            )
            if not cached or cached[0] != record["digest"]:
                self._print(f"Dependency group cache miss: {record['group']} blob is missing or invalid.")
                return None
            cached_layers.append((record["group"], cached))
        try:
            layers = [
                self._publish_cached_layer(layers_dir, *cached, "deps-group-cache")
                for _, cached in cached_layers
            ]
            self._restore_cached_dependency_layout(layers)
        except (FileNotFoundError, LayerIntegrityError, tarfile.TarError):
            self._print("Dependency group cache miss: a blob was evicted or changed during reuse.")
            return None
        self._staged_packages = packages
        self._dependency_site_packages = bool(layers)
        for (group, _), layer in zip(cached_layers, layers):
            self._print(f"✓ Dependency group cache hit ({group}, {layer.digest[:19]}...)")
        return layers

    def _dependency_cache_key(
        self, source_kind, source_value, base_config, os_name, arch, version,
        base_image_name, base_image_tag_verified, *, variant=None, selection_override=None,
        environment_snapshot=None,
    ):
        """Return the cache key and the manifest roots it must verify."""
        ctx = Path(self.config.context_dir)
        common: Dict[str, Any] = dict(
            source_kind=source_kind,
            context_dir=ctx,
            os_name=os_name,
            arch=arch,
            python_version=version,
            python_full_version=target_python_full_version(base_config),
            base_image=base_image_name,
            base_config=base_config,
            base_image_tag_verified=base_image_tag_verified,
            variant=variant,
            workdir=self.config.workdir,
            reproducible=self.config.reproducible,
            strip_type_stubs=self.config.strip_type_stubs,
            environment_snapshot=environment_snapshot,
        )
        if source_kind == "lock":
            selection = selection_override or self._lock_selection(
                base_config, os_name, arch, variant=variant,
                base_image_tag_verified=base_image_tag_verified,
            )
            verification_roots = _locked_verification_roots(
                selection,
                ctx,
                target_environment(
                    os_name, arch, version, target_python_full_version(base_config),
                    variant=variant,
                ),
            )
            return dependency_cache_key(
                requirement_sets=selection.requirement_sets() if not selection.static_urls else (),
                lock_artifacts=[
                    {
                        "name": package.name, "version": package.version,
                        "hashes": package.hashes, "index": package.index,
                        "files": [
                            {"filename": item.filename, "url": item.url, "hash": item.hash}
                            for item in package.files
                        ],
                    }
                    for package in selection.packages
                ] if selection.static_urls else None,
                lock_name=selection.path.as_posix(),
                lock_kind=selection.kind,
                lock_roots=tuple(str(root) for root in verification_roots[0]),
                lock_verifier=_locked_verification_backend(),
                lock_extras=selection.root_extras,
                **common,
            ), verification_roots
        if source_kind == "requirements":
            return dependency_cache_key(requirements=ctx / source_value, **common), None
        return dependency_cache_key(**common), None

    def _cached_dependency_layer(self, layers_dir, cache_key):
        cached = self.cache.get_entry(
            cache_key.layer, record_source_files=self._records_cache_sources()
        )
        if not cached:
            return None
        content = self.cache.get_bytes(
            cache_key.inventory, MAX_INVENTORY_BYTES,
            record_source_files=self._records_cache_sources(),
        )
        packages = decode_inventory(content, cached[0]) if content is not None else None
        if packages is None:
            return None
        layer = self._publish_cached_layer(layers_dir, *cached, "deps-cache")
        try:
            self._restore_cached_dependency_layout([layer])
        except tarfile.TarError:
            return None
        self._staged_packages = packages
        self._dependency_site_packages = True
        self._print(f"✓ Dependency layer cache hit ({layer.digest[:19]}...)")
        return layer

    def _restore_cached_dependency_layout(self, layers):
        prefix = f"{self.config.workdir.rstrip('/')}/.python/site-packages/".lstrip("/")
        data = configuration = lab = False
        for layer in layers:
            with tarfile.open(layer.tar_path, "r:*") as archive:
                for member in archive:
                    if not member.isfile() or not member.name.startswith(prefix):
                        continue
                    relative = member.name[len(prefix):]
                    data = data or relative.startswith("share/jupyter/")
                    configuration = configuration or relative.startswith("etc/jupyter/")
                    lab = lab or relative == "share/jupyter/lab/static/index.html"
        self._staged_jupyter_data = data
        self._staged_jupyter_config = configuration
        self._staged_jupyter_lab = lab

    def _store_dependency_layer(self, cache_key, digest, layer_path, site_packages):
        try:
            packages = staged_packages(site_packages, strict=True)
        except (UnicodeDecodeError, ValueError):
            self._print("Dependency layer not cached: staged package metadata is not strictly readable.")
            return
        source_files = list(cache_key.source_files) if self._records_cache_sources() else []
        # The layer is indexed first; a hit requires the inventory, so interruption here is a miss.
        stored = [
            self.cache.store_entry(cache_key.layer, digest, layer_path, source_files),
            self.cache.store_bytes(
                cache_key.inventory,
                encode_inventory(digest, packages),
                source_files,
            ),
        ]
        self._generated_cache_files.extend(path for path in stored if path is not None)

    def _publish_cached_layer(self, layers_dir, digest, cache_path, label):
        final=layers_dir/digest.split(":",1)[1]
        tmp=_create_temporary_file(layers_dir,label)
        try:
            with cache_path.open("rb") as source, tmp.open("wb") as target:
                shutil.copyfileobj(source, target, _HASH_CHUNK_SIZE)
                target.flush()
                os.fsync(target.fileno())
            actual_digest, size = _hash_file(tmp)
            if actual_digest != digest:
                raise LayerIntegrityError(
                    f"Cached layer hashes to {actual_digest}, not {digest}."
                )
            _publish_content_addressed(tmp, final, digest, size)
            return OCILayer(
                "application/vnd.oci.image.layer.v1.tar",
                digest,
                size,
                str(final),
            )
        finally:
            tmp.unlink(missing_ok=True)

    def _stage_image_client(self, registry: str, repo: str, policy):
        if policy is None:
            return self._base_image_client(registry, repo)
        if canonical_repository(registry, repo) != policy["repository"]:
            raise TrustVerificationError(
                "Stage repository does not match the required trust policy."
            )
        if self.config.registry_mirrors.get(canonical_registry(registry), []):
            raise TrustVerificationError(
                "Required base-image trust cannot be combined with registry "
                "mirrors for the stage registry."
            )
        auth = get_registry_auth(registry, include_generic_environment=False)
        return self._registry_client(registry, repo, auth, policy)

    def _copy_cache_key(
        self,
        platform: str,
        stage_images: Dict[str, Any],
        platform_images: Dict[str, str],
        lower_parents: List[str],
    ) -> str:
        material = {
            "version": COPY_LAYER_CACHE_VERSION,
            "kind": "stage-copy-layer",
            "platform": platform,
            "stages": [
                {
                    "name": stage.name,
                    "digest": stage.digest,
                    "manifest": platform_images[stage.name],
                }
                for stage in stage_images.values()
            ],
            "copies": [asdict(spec) for spec in self.config.copy_from],
            # Parent directories already present below the copy layer are not
            # re-emitted, so the layer bytes depend on this lower view.
            "lower_parents": lower_parents,
            "reproducible": bool(self.config.reproducible),
            "compression": UNCOMPRESSED_LAYER_MEDIA_TYPE,
            "tar_format": tarfile.DEFAULT_FORMAT,
            "tar_encoding": tarfile.ENCODING,
        }
        encoded = json.dumps(
            material, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    def _merged_lower_filesystem(
        self, layers: List[OCILayer], diff_ids: List[str]
    ):
        from .layer_inspect import LayerReport, merge_layers

        if len(layers) != len(diff_ids):
            raise LayerIntegrityError(
                "Lower image layer count does not match its DiffID count."
            )
        reports = [
            LayerReport(index, layer.digest, layer.media_type, layer.size, diff_id)
            for index, (layer, diff_id) in enumerate(zip(layers, diff_ids), 1)
        ]
        sources = [(Path(layer.tar_path), layer.media_type) for layer in layers]
        return merge_layers(sources, reports=reports)

    @staticmethod
    def _existing_copy_parents(filesystem, entries) -> List[str]:
        parents = set()
        for entry in entries:
            parts = entry.destination.lstrip("/").split("/")
            for index in range(1, len(parts)):
                parent = "/".join(parts[:index])
                node = filesystem.lookup(parent)
                if node is not None and node.entry.kind == "dir":
                    parents.add(parent)
        return sorted(parents)

    def _check_copy_destinations(self, filesystem, entries) -> None:
        from .stages import DIRECTORY, SYMLINK, StageError

        for entry in entries:
            try:
                path = entry.destination.lstrip("/")
                parts = path.split("/")
                for index in range(1, len(parts)):
                    ancestor = "/".join(parts[:index])
                    node = filesystem.lookup(ancestor)
                    if node is None:
                        continue
                    if node.entry.kind == SYMLINK:
                        raise StageError(
                            f"copy_from[{entry.copy_index}] destination {entry.destination} "
                            f"is beneath symlink /{ancestor} in the base/dependency image."
                        )
                    if node.entry.kind != "dir":
                        raise StageError(
                            f"copy_from[{entry.copy_index}] destination {entry.destination} "
                            f"is beneath non-directory /{ancestor} in the base/dependency image."
                        )
                existing = filesystem.lookup(path)
                if existing is None:
                    continue
                incoming_dir = entry.kind == DIRECTORY
                existing_dir = existing.entry.kind == "dir"
                if incoming_dir != existing_dir:
                    raise StageError(
                        f"copy_from[{entry.copy_index}] destination {entry.destination} "
                        f"changes existing type from {existing.entry.kind} to {entry.kind}."
                    )
                if not incoming_dir and existing.entry.kind not in (
                    "file", "hardlink", "symlink"
                ):
                    raise StageError(
                        f"copy_from[{entry.copy_index}] destination {entry.destination} "
                        f"changes unsupported existing type {existing.entry.kind}."
                    )
            except StageError:
                if self.stage_diagnostics:
                    self.stage_diagnostics.copy_conflict(
                        self._target_platform, entry.copy_index
                    )
                raise

    def _copy_cached_layer(self, layers_dir: Path, key: str):
        cached = (
            self.cache.get_entry(
                key, record_source_files=self._records_cache_sources()
            )
            if self.cache else None
        )
        if cached:
            digest, source = cached
        elif self.remote_cache_from:
            fetched = self.remote_cache_from.fetch(key, layers_dir)
            if not fetched:
                return None
            digest, source, _ = fetched
        else:
            return None
        final = layers_dir / _digest_filename(digest)
        if final.is_symlink():
            raise LayerIntegrityError(
                f"Cached copy layer destination {final} is a symlink."
            )
        if final.is_file():
            actual, size = _hash_file(final)
            if actual == digest:
                return OCILayer(UNCOMPRESSED_LAYER_MEDIA_TYPE, digest, size, str(final))
        tmp = _create_temporary_file(layers_dir, "copy-cache")
        try:
            with source.open("rb") as origin, tmp.open("wb") as target:
                shutil.copyfileobj(origin, target, _HASH_CHUNK_SIZE)
                target.flush()
                os.fsync(target.fileno())
            actual, size = _hash_file(tmp)
            if actual != digest:
                raise LayerIntegrityError(
                    f"Cached copy layer hashes to {actual}, not {digest}."
                )
            _publish_content_addressed(tmp, final, digest, size)
            return OCILayer(
                UNCOMPRESSED_LAYER_MEDIA_TYPE, digest, size, str(final)
            )
        finally:
            tmp.unlink(missing_ok=True)

    def _write_copy_layer(
        self, layers_dir: Path, entries, cache_key: str, lower_filesystem
    ):
        from .stages import DIRECTORY, FILE, StageError

        tmp = _create_temporary_file(layers_dir, "copy-layer")
        specs = {index: spec for index, spec in enumerate(self.config.copy_from)}
        emitted: set[str] = set()
        try:
            with tarfile.open(tmp, "w") as archive:
                for entry in entries:
                    name = entry.destination.lstrip("/")
                    parent_paths = [
                        "/".join(name.split("/")[:index])
                        for index in range(1, len(name.split("/")))
                    ]
                    for parent in parent_paths:
                        if parent in emitted:
                            continue
                        existing = lower_filesystem.lookup(parent)
                        if existing is not None and existing.entry.kind == "dir":
                            emitted.add(parent)
                            continue
                        info = tarfile.TarInfo(parent)
                        info.type = tarfile.DIRTYPE
                        info.mode = 0o755
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        info.mtime = 0
                        archive.addfile(info)
                        emitted.add(parent)

                    info = tarfile.TarInfo(name)
                    spec = specs[entry.copy_index]
                    if entry.kind == FILE:
                        info.type = tarfile.REGTYPE
                        info.size = entry.content.size
                    elif entry.kind == DIRECTORY:
                        info.type = tarfile.DIRTYPE
                    else:
                        info.type = tarfile.SYMTYPE
                        info.linkname = entry.link_target or ""
                    info.mode = entry.mode
                    info.uid, info.gid = entry.uid, entry.gid
                    info.uname, info.gname = entry.uname, entry.gname
                    info.mtime = entry.mtime
                    if spec.owner is not None:
                        info.uid, info.gid = (
                            int(value) for value in spec.owner.split(":", 1)
                        )
                        info.uname = info.gname = ""
                    if self.config.reproducible:
                        info.mtime = 0
                        info.uname = info.gname = ""
                    if info.type != tarfile.REGTYPE or entry.content is None:
                        if info.type == tarfile.REGTYPE:
                            raise StageError(
                                f"copy_from[{entry.copy_index}] {entry.source} "
                                "has no spooled regular-file content."
                            )
                        archive.addfile(info)
                    else:
                        with entry.content.open() as source:
                            archive.addfile(info, source)
                    emitted.add(name)
            digest, size = _hash_file(tmp)
            final = layers_dir / _digest_filename(digest)
            _publish_content_addressed(tmp, final, digest, size)
            layer = OCILayer(
                UNCOMPRESSED_LAYER_MEDIA_TYPE, digest, size, str(final)
            )
            if self.cache:
                self.cache.store_entry(cache_key, digest, final, [])
            return layer
        finally:
            tmp.unlink(missing_ok=True)

    def _create_copy_layer(
        self,
        layers_dir: Path,
        platform: str,
        lower_layers: List[OCILayer],
        lower_diff_ids: List[str],
    ):
        from .stages import (
            DestinationConflictError, check_destination_conflicts, read_entries,
            resolve_stage,
        )

        stage_images = {}
        platform_images = {}
        copies_by_stage = {}
        for index, spec in enumerate(self.config.copy_from):
            copies_by_stage.setdefault(spec.stage, []).append((index, spec))
        with ExitStack() as stack:
            all_entries = []
            for stage in self.config.stages:
                if stage.name not in copies_by_stage:
                    continue
                if self.stage_diagnostics:
                    self.stage_diagnostics.stage_started(platform, stage)
                policy = self.config.base_image_trust
                registry, repository, _ = parse_image_reference(stage.base)
                if policy is not None and canonical_repository(
                    registry, repository
                ) != policy["repository"]:
                    raise TrustVerificationError(
                        f"Stage {stage.name!r} repository does not match the required "
                        "trust policy; base_image_trust covers one repository, so "
                        "stages must use that repository while trust is required."
                    )
                image = resolve_stage(
                    stage,
                    platform,
                    layers_dir,
                    lambda source_registry, source_repo, trust: self._stage_image_client(
                        source_registry, source_repo, trust
                    ),
                    trust_policy=policy,
                )
                stage_images[stage.name] = image
                platform_images[stage.name] = image.manifest_digest
                if self.stage_diagnostics:
                    self.stage_diagnostics.stage_resolved(platform, image)
                view_observer: Optional[Callable[[Any], None]] = None
                copy_observer: Optional[Callable[[int, str], None]] = None
                diagnostics = self.stage_diagnostics
                if diagnostics is not None:
                    observe_stage_view = diagnostics.stage_view
                    observe_copy = diagnostics.copy_outcome

                    def _observe_view(
                        view, stage_name=stage.name,
                        observer=observe_stage_view, target_platform=platform,
                    ):
                        observer(target_platform, stage_name, view)

                    def _observe_copy(
                        copy_index, status, stage_name=stage.name,
                        observer=observe_copy, target_platform=platform,
                    ):
                        observer(
                            target_platform, stage_name, copy_index, status
                        )

                    view_observer = _observe_view
                    copy_observer = _observe_copy
                copied = stack.enter_context(
                    read_entries(
                        image,
                        copies_by_stage[stage.name],
                        spool_dir=layers_dir,
                        view_observer=view_observer,
                        copy_observer=copy_observer,
                    )
                )
                all_entries.extend(copied.entries)
            all_entries.sort(key=lambda entry: entry.copy_index)
            try:
                check_destination_conflicts(all_entries)
            except DestinationConflictError as error:
                if self.stage_diagnostics:
                    for copy_index in error.copy_indices:
                        self.stage_diagnostics.copy_conflict(platform, copy_index)
                raise
            lower_filesystem = self._merged_lower_filesystem(
                lower_layers, lower_diff_ids
            )
            self._check_copy_destinations(lower_filesystem, all_entries)
            cache_key = self._copy_cache_key(
                platform,
                stage_images,
                platform_images,
                self._existing_copy_parents(lower_filesystem, all_entries),
            )
            layer = self._copy_cached_layer(layers_dir, cache_key)
            if layer is None:
                layer = self._write_copy_layer(
                    layers_dir, all_entries, cache_key, lower_filesystem
                )
            if self.remote_cache_to:
                self.remote_cache_to.store(
                    cache_key, layer.digest, Path(layer.tar_path), layer.size
                )
            copy_sources = [
                f"{spec.stage}@{stage_images[spec.stage].digest} "
                f"{spec.src} -> {spec.dest}"
                for spec in self.config.copy_from
            ]
            created_by = "pycontainer copy_from " + "; ".join(copy_sources)
            return layer, {
                "created_by": created_by,
                "empty_layer": False,
            }, copy_sources

    def _create_app_layer(self, layers_dir, include_paths=None):
        ctx=Path(self.config.context_dir)
        if include_paths is None:
            include_paths=tuple(self.context_include_paths)
            files=list(self.context_files)
        else:
            include_paths=tuple(include_paths)
            files=select_context_files(
                ctx,
                include_paths,
                self.context_excludes,
                self.config._conditional_includes,
            )
        configured_requirements = ctx / (self.config.requirements_file or DEFAULT_REQUIREMENTS_FILE)
        reject_shipped_credentials(
            files,
            ctx,
            [
                *getattr(self, "_requirement_files", ()),
                configured_requirements,
            ],
        )

        identity=None
        if self.cache or self.remote_cache_from or self.remote_cache_to:
            identity=(self.cache or LayerCache()).files_identity(
                files, self.config.workdir, self.config.reproducible,
                namespace=self.config.cache_identity(),
            )

        layer=None
        if self.cache:
            layer=self._app_layer_from_local_cache(layers_dir, files, identity)
        if layer is None and self.remote_cache_from:
            layer=self._app_layer_from_remote_cache(layers_dir, files, identity)
        if layer is None:
            layer=self._write_app_layer(layers_dir, files, identity, include_paths)
        if self.remote_cache_from or self.remote_cache_to:
            self._verify_app_identity(files, identity, include_paths)
        if self.remote_cache_to:
            self._export_app_layer(layer, identity)
        return layer

    def _app_layer_from_local_cache(self, layers_dir, files, identity):
        cached=self.cache.get_layer(
            files,
            workdir=self.config.workdir,
            reproducible=self.config.reproducible,
            identity=identity,
            record_source_files=self._records_cache_sources(),
        )
        if not cached:
            return None
        digest, cache_path=cached
        final=layers_dir/digest.split(":",1)[1]
        tmp=_create_temporary_file(layers_dir,"app-cache")
        try:
            with cache_path.open("rb") as source, tmp.open("wb") as target:
                shutil.copyfileobj(source, target, _HASH_CHUNK_SIZE)
                target.flush()
                os.fsync(target.fileno())
            actual_digest, size = _hash_file(tmp)
            if actual_digest != digest:
                raise LayerIntegrityError(
                    f"Cached layer hashes to {actual_digest}, not {digest}."
                )
            if (
                (self.remote_cache_from or self.remote_cache_to)
                and not self._cached_app_layer_matches(tmp, files, identity)
            ):
                return None
            _publish_content_addressed(tmp, final, digest, size)
            return OCILayer(
                "application/vnd.oci.image.layer.v1.tar",
                digest,
                size,
                str(final),
            )
        finally:
            tmp.unlink(missing_ok=True)

    def _app_layer_from_remote_cache(self, layers_dir, files, identity):
        fetched=self.remote_cache_from.fetch(app_layer_cache_key(identity), layers_dir)
        if not fetched:
            return None
        digest, path, size=fetched
        if not self._cached_app_layer_matches(path, files, identity):
            return None
        if self.cache:
            self.cache.store_layer(
                files,
                digest,
                path,
                workdir=self.config.workdir,
                reproducible=self.config.reproducible,
                identity=identity,
                record_source_files=self._records_cache_sources(),
            )
        return OCILayer("application/vnd.oci.image.layer.v1.tar", digest, size, str(path))

    def _verify_app_identity(self, files, identity, include_paths, *, hardlinks=None):
        failure=None
        try:
            current_files=select_context_files(
                Path(self.config.context_dir), include_paths, self.context_excludes,
                self.config._conditional_includes,
            )
        except (OSError, ValueError) as error:
            if not self.config._needs_build_argument_redaction():
                raise
            failure=self.config.redact(f"Could not recheck application sources: {error}")
        if failure is not None:
            raise RemoteCacheError(failure)
        expected_names=sorted(Path(relative).as_posix() for _, relative in files)
        current_names=sorted(Path(relative).as_posix() for _, relative in current_files)
        if current_names!=expected_names:
            raise RemoteCacheError(
                "Application sources changed during the build; refusing to use "
                "a layer that may not match its cache key."
            )
        current=LayerCache().files_identity(
            current_files,
            self.config.workdir,
            self.config.reproducible,
            hardlinks=hardlinks,
            namespace=self.config.cache_identity(),
        )
        if current!=identity:
            raise RemoteCacheError(
                "Application sources changed during the build; refusing to use "
                "a layer that may not match its cache key."
            )

    def _verify_app_layer_identity(self, path, files, identity):
        message=None
        try:
            actual=LayerCache().app_layer_identity(
                files, path, self.config.workdir, namespace=self.config.cache_identity()
            )
        except (
            tarfile.TarError, OSError, ValueError, EOFError, OverflowError, RecursionError
        ) as error:
            message=self.config.redact(
                f"Could not verify the application layer against its input identity: {error}"
            )
            if not self.config._needs_build_argument_redaction():
                raise RemoteCacheError(message) from error
        if message is not None:
            # Do not retain an unredacted exception in a build-argument traceback.
            raise RemoteCacheError(message)
        if actual!=identity:
            raise RemoteCacheError(
                "Application sources changed during the build or the application "
                "layer does not match them; refusing to use an inconsistent layer."
            )

    def _cached_app_layer_matches(self, path, files, identity):
        try:
            self._verify_app_layer_identity(path, files, identity)
        except RemoteCacheError as error:
            logger.warning("%s", self.config.redact(f"Ignoring cached application layer: {error}"))
            return False
        return True

    def _export_app_layer(self, layer, identity):
        self.remote_cache_to.store(
            app_layer_cache_key(identity), layer.digest, Path(layer.tar_path), layer.size
        )

    def _write_app_layer(self, layers_dir, files, identity, include_paths):
        tmp=_create_temporary_file(layers_dir,"app-layer")
        uses_remote_cache=self.remote_cache_from or self.remote_cache_to
        try:
            with tarfile.open(tmp,'w') as tar:
                written=write_app_files(tar, files, self.config.workdir, self.config.reproducible)
                hardlinks=emitted_hardlinks(written, tar.getmembers())
            if uses_remote_cache:
                self._verify_app_identity(
                    files, identity, include_paths, hardlinks=hardlinks
                )
                self._verify_app_layer_identity(tmp, files, identity)
            digest, size = _hash_file(tmp)
            final=layers_dir/digest.split(":",1)[1]
            _publish_content_addressed(tmp, final, digest, size)

            if self.cache:
                self.cache.store_layer(
                    files,
                    digest,
                    final,
                    workdir=self.config.workdir,
                    reproducible=self.config.reproducible,
                    identity=identity if uses_remote_cache else None,
                    namespace=None if uses_remote_cache else self.config.cache_identity(),
                    record_source_files=self._records_cache_sources(),
                    hardlinks=None if uses_remote_cache else hardlinks,
                )

            return OCILayer(
                "application/vnd.oci.image.layer.v1.tar", digest, size, str(final)
            )
        finally:
            tmp.unlink(missing_ok=True)
