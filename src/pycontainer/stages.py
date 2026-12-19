"""Resolve copy-only stage images and read selected paths from their layers.

A stage is a digest-pinned image that contributes files to the final image via
``copy_from``. Nothing here executes stage content or writes it to the host
filesystem outside a private spool directory. Layers are streamed twice from
the verified blob store: the first pass builds the merged metadata view of the
stage filesystem (OCI whiteouts applied, last writer wins), the second spools
only the regular-file content that the selected copies need.

The resolver is deliberately independent of ``ImageBuilder`` base-image state;
it shares only pure helpers such as platform matching and reference parsing.
"""
from __future__ import annotations

import fnmatch
import gzip
import hashlib
import importlib
import json
import posixpath
import re
import shutil
import tarfile
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    IO, Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Type, cast,
)

from .base_trust import (
    TrustVerificationError,
    canonical_repository,
    validate_trust_policy,
    verify_base_image,
)
from .blob_store import HASH_CHUNK_SIZE, digest_filename
from .config import CopyFromConfig, StageConfig
from .local_image import (
    GZIP_LAYER_MEDIA_TYPES,
    MAX_EXTENDED_HEADER_BYTES,
    TAR_LAYER_MEDIA_TYPES,
    ZSTD_LAYER_MEDIA_TYPES,
    LocalImageError,
    _BoundedTarInfo,
)
from .oci import OCILayer, parse_platform
from .registry_client import parse_image_reference
from .registry_mirrors import MirroredPullClient

MAX_STAGE_MEMBERS = 100_000
MAX_STAGE_COPY_BYTES = 2 * 1024 * 1024 * 1024
MAX_STAGE_LAYER_BYTES = 64 * 1024 * 1024 * 1024
MAX_SYMLINK_HOPS = 40
MAX_CHAINED_EXTENDED_HEADERS = 100

WHITEOUT_PREFIX = ".wh."
OPAQUE_WHITEOUT = ".wh..wh..opq"
_WHITEOUT_META_PREFIX = ".wh..wh."

FILE = "file"
DIRECTORY = "dir"
SYMLINK = "symlink"
_HARDLINK = "hardlink"
_SPECIAL = "special"

_SETID_BITS = 0o6000
_IMPLICIT_DIRECTORY_MODE = 0o755

ClientFactory = Callable[[str, str, Optional[Dict[str, str]]], Any]


class StageError(ValueError):
    """Raised when a stage image cannot be resolved or read safely."""


class DestinationConflictError(StageError):
    """A stage copy collision involving known copy_from entries."""

    def __init__(self, message: str, copy_indices: Tuple[int, ...]):
        super().__init__(message)
        self.copy_indices = copy_indices


@dataclass(frozen=True)
class StageImage:
    """One platform image of a stage, resolved from its pinned digest."""

    name: str
    reference: str
    digest: str
    manifest_digest: str
    platform: Dict[str, str]
    config: Dict[str, Any]
    layers: Tuple[OCILayer, ...]
    trust_verified: bool

    @property
    def label(self) -> str:
        return _stage_label(self.name, self.reference)


@dataclass(frozen=True)
class SpooledContent:
    """Regular-file content copied out of a stage layer into the spool."""

    path: Path
    size: int
    digest: str

    def open(self) -> IO[bytes]:
        return self.path.open("rb")


@dataclass(frozen=True)
class CopyEntry:
    """One resolved filesystem entry for the copy layer, in emission order.

    ``mode`` already reflects the ``copy_from.mode`` override for regular files.
    Ownership is the stage's; applying ``copy_from.owner`` and reproducible name
    clearing is left to the layer writer. ``link_target`` is rewritten relative to
    the destination so links stay valid wherever the copied tree lands.
    """

    copy_index: int
    stage: str
    source: str
    destination: str
    kind: str
    mode: int
    uid: int
    gid: int
    uname: str
    gname: str
    mtime: int
    link_target: Optional[str] = None
    content: Optional[SpooledContent] = None


class StageCopy:
    """Ordered copy entries plus the spool directory that backs their content."""

    def __init__(self, entries: List[CopyEntry], spool_dir: Path):
        self.entries = entries
        self.spool_dir = spool_dir

    def close(self) -> None:
        shutil.rmtree(self.spool_dir, ignore_errors=True)

    def __enter__(self) -> "StageCopy":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


@dataclass(frozen=True)
class StageEntry:
    """Metadata-only entry exposed from an already scanned stage view."""

    path: str
    kind: str
    mode: int
    uid: int
    gid: int
    mtime: int
    size: int
    link: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "type": self.kind,
            "mode": f"{self.mode:04o}",
            "uid": self.uid,
            "gid": self.gid,
            "mtime": self.mtime,
            "size": self.size,
            **({"linkTarget": self.link} if self.link else {}),
        }


def _stage_label(name: str, reference: str) -> str:
    return f"Stage {name!r} ({reference})"


def _platform_text(os_name: Any, arch: Any, variant: Any = None) -> str:
    return f"{os_name}/{arch}" + (f"/{variant}" if variant else "")


def resolve_stage(
    stage: StageConfig,
    platform: str,
    layers_dir: Path,
    open_client: ClientFactory,
    trust_policy: Optional[Dict[str, str]] = None,
) -> StageImage:
    """Pull a stage's pinned manifest, config and layers for one platform.

    ``open_client(registry, repository, policy)`` must return a pull client that
    applies the build's registry auth, mirror and CA settings, such as the ones
    ``ImageBuilder`` creates for base images. With a trust policy it must be a
    strict-auth upstream client. Blobs land in the shared, content-addressed
    ``layers_dir`` and are digest-verified as they are pulled.
    """
    from .builder import (
        IMAGE_CONFIG_MEDIA_TYPES,
        IMAGE_MANIFEST_MEDIA_TYPES,
        OCI_INDEX_MEDIA_TYPES,
        UnsupportedPlatformError,
        _select_index_descriptor,
        _validate_registry_descriptor,
        parse_platform_variant,
    )

    registry, repository, digest = parse_image_reference(stage.base)
    if not digest.startswith("sha256:"):
        raise StageError(f"Stage {stage.name!r} base {stage.base!r} is not pinned by digest.")
    reference = f"{registry}/{repository}@{digest}"
    label = _stage_label(stage.name, reference)
    os_name, arch = parse_platform(platform)
    variant = parse_platform_variant(platform)
    target = _platform_text(os_name, arch, variant)

    if trust_policy is not None:
        validate_trust_policy(trust_policy)
    client = open_client(registry, repository, trust_policy)
    if trust_policy is not None:
        if isinstance(client, MirroredPullClient):
            raise TrustVerificationError(
                f"{label}: required base-image trust cannot be combined with registry mirrors."
            )
        manifest, resolved, manifest_bytes = client.pull_manifest_bytes(
            digest, expected_digest=digest
        )
        try:
            verify_base_image(
                trust_policy,
                canonical_repository(client.registry, client.repository),
                resolved,
                manifest,
                manifest_bytes,
                client,
            )
        except TrustVerificationError as error:
            raise TrustVerificationError(f"{label}: {error}") from error
    else:
        manifest, resolved = client.pull_manifest(digest, expected_digest=digest)
    if resolved != digest:
        raise StageError(f"{label} resolved to {resolved}, not its pinned digest.")
    if not isinstance(manifest, dict):
        raise StageError(f"{label} manifest is not a JSON object.")

    selected_variant: Optional[str] = None
    from_index = manifest.get("mediaType") in OCI_INDEX_MEDIA_TYPES
    if from_index:
        descriptor, selected_variant = _select_index_descriptor(
            manifest, os_name, arch, variant, subject=label
        )
        manifest_digest, manifest_size, descriptor_type = _validate_registry_descriptor(
            descriptor, f"{label} manifest descriptor for {target}"
        )
        if descriptor_type not in IMAGE_MANIFEST_MEDIA_TYPES:
            raise StageError(f"{label} descriptor for {target} is not an image manifest.")
        if trust_policy is not None:
            manifest, _, _ = client.pull_manifest_bytes(
                manifest_digest, expected_digest=manifest_digest, expected_size=manifest_size
            )
        else:
            manifest, _ = client.pull_manifest(
                manifest_digest, expected_digest=manifest_digest, expected_size=manifest_size
            )
        if not isinstance(manifest, dict) or manifest.get("mediaType") != descriptor_type:
            raise StageError(
                f"{label} manifest for {target} does not match its index descriptor."
            )
    elif manifest.get("mediaType") in IMAGE_MANIFEST_MEDIA_TYPES:
        manifest_digest = resolved
    else:
        raise StageError(
            f"{label} has unsupported manifest media type {manifest.get('mediaType')!r}."
        )
    if manifest.get("schemaVersion") != 2:
        raise StageError(f"{label} manifest has an unsupported schema version.")

    config_digest, config_size, config_type = _validate_registry_descriptor(
        manifest.get("config") or {}, f"{label} config descriptor"
    )
    if config_type not in IMAGE_CONFIG_MEDIA_TYPES:
        raise StageError(f"{label} config has unsupported media type {config_type!r}.")
    layer_descriptors = manifest.get("layers")
    if not isinstance(layer_descriptors, list):
        raise StageError(f"{label} manifest does not contain a layer list.")
    validated = [
        _validate_registry_descriptor(item, f"{label} layer {index}")
        for index, item in enumerate(layer_descriptors, 1)
    ]

    config_path = Path(layers_dir) / digest_filename(config_digest)
    client.pull_blob(config_digest, config_path, config_size)
    try:
        config = json.loads(config_path.read_bytes())
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise StageError(f"{label} config is not valid JSON.") from error
    if not isinstance(config, dict):
        raise StageError(f"{label} config is not a JSON object.")

    config_variant = config.get("variant")
    if config_variant is not None and (not isinstance(config_variant, str) or not config_variant):
        raise StageError(f"{label} config has an invalid platform variant.")
    resolved_variant = selected_variant if from_index else config_variant
    config_platform = _platform_text(config.get("os"), config.get("architecture"), config_variant)
    if (
        config.get("os") != os_name
        or config.get("architecture") != arch
        or (from_index and config_variant is not None and config_variant != selected_variant)
        or (variant is not None and resolved_variant != variant)
    ):
        raise UnsupportedPlatformError(
            f"{label} has no image for {target}. Available platforms: {config_platform}."
        )

    rootfs = config.get("rootfs")
    diff_ids = rootfs.get("diff_ids") if isinstance(rootfs, dict) else None
    if (
        not isinstance(diff_ids, list)
        or len(diff_ids) != len(validated)
        or not all(isinstance(item, str) for item in diff_ids)
    ):
        raise StageError(f"{label} config rootfs.diff_ids does not match its layers.")

    layers = []
    for layer_digest, layer_size, media_type in validated:
        layer_path = Path(layers_dir) / digest_filename(layer_digest)
        client.pull_blob(layer_digest, layer_path, layer_size)
        layers.append(OCILayer(media_type, layer_digest, layer_size, str(layer_path)))

    resolved_platform = {"os": os_name, "architecture": arch}
    if resolved_variant:
        resolved_platform["variant"] = resolved_variant
    return StageImage(
        name=stage.name,
        reference=reference,
        digest=digest,
        manifest_digest=manifest_digest,
        platform=resolved_platform,
        config=config,
        layers=tuple(layers),
        trust_verified=trust_policy is not None,
    )


# ---------------------------------------------------------------------------
# Tar parsing


class _StageTarInfo(_BoundedTarInfo):
    """Bound extended headers and ignore global PAX headers entirely."""

    def _proc_member(self, tarfile_obj):
        extended = self.type in (
            tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
            tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK,
        )
        if extended:
            count = getattr(tarfile_obj, "_stage_extended_headers", 0) + 1
            if count > MAX_CHAINED_EXTENDED_HEADERS:
                raise StageError(
                    f"more than {MAX_CHAINED_EXTENDED_HEADERS} chained extended headers"
                )
            tarfile_obj._stage_extended_headers = count
        else:
            tarfile_obj._stage_extended_headers = 0
        if self.type == tarfile.XGLTYPE:
            if self.size > MAX_EXTENDED_HEADER_BYTES:
                raise StageError(f"global header exceeds {MAX_EXTENDED_HEADER_BYTES} bytes")
            # Global headers would otherwise leak path/owner overrides into later
            # members through tarfile's shared pax_headers dictionary.
            blocks = -(-self.size // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
            tarfile_obj.fileobj.read(blocks)
            return self.fromtarfile(tarfile_obj)
        return super()._proc_member(tarfile_obj)


class _HashingReader:
    def __init__(self, raw: IO[bytes]):
        self.raw = raw
        self.hasher = hashlib.sha256()
        self.total = 0

    def read(self, size: int = -1) -> bytes:
        data = self.raw.read(size)
        self.total += len(data)
        if self.total > MAX_STAGE_LAYER_BYTES:
            raise StageError(f"layer exceeds {MAX_STAGE_LAYER_BYTES} uncompressed bytes.")
        self.hasher.update(data)
        return data

    def drain(self) -> None:
        while self.read(HASH_CHUNK_SIZE):
            pass


def _load_zstd() -> Any:
    """Return the stdlib zstd module (Python 3.14+) or None."""
    try:
        return importlib.import_module("compression.zstd")
    except ImportError:
        return None


def _open_layer(layer: OCILayer) -> IO[bytes]:
    path = Path(layer.tar_path)
    if layer.media_type in TAR_LAYER_MEDIA_TYPES:
        return path.open("rb")
    if layer.media_type in GZIP_LAYER_MEDIA_TYPES:
        return cast(IO[bytes], gzip.open(path, "rb"))
    if layer.media_type in ZSTD_LAYER_MEDIA_TYPES:
        zstd = _load_zstd()
        if zstd is None:
            raise StageError("zstd-compressed stage layers require Python 3.14 or newer.")
        return zstd.open(path, "rb")
    raise StageError(f"unsupported layer media type {layer.media_type!r}")


def _corruption_errors() -> Tuple[Type[BaseException], ...]:
    errors: List[Type[BaseException]] = [
        tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile, UnicodeError,
        LocalImageError, RecursionError,
    ]
    zstd = _load_zstd()
    if zstd is not None:
        errors.append(zstd.ZstdError)
    return tuple(errors)


def _has_control(text: str) -> bool:
    return any(ord(character) < 0x20 or ord(character) == 0x7F for character in text)


def _canonical_name(raw: str, what: str) -> str:
    """Return a member name in canonical relative POSIX form, or raise."""
    if _has_control(raw):
        raise StageError(f"{what} {raw!r} contains NUL or control characters.")
    if raw.startswith("/"):
        raise StageError(f"{what} {raw!r} is an absolute path.")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise StageError(f"{what} {raw!r} contains a '..' component.")
    return "/".join(parts)


def _join(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


def _is_sparse(member: tarfile.TarInfo) -> bool:
    return (
        member.type == tarfile.GNUTYPE_SPARSE
        or getattr(member, "sparse", None) is not None
        or any(key.startswith("GNU.sparse.") for key in member.pax_headers)
    )


# ---------------------------------------------------------------------------
# Merged filesystem view


@dataclass
class _Node:
    kind: str
    mode: int = _IMPLICIT_DIRECTORY_MODE
    uid: int = 0
    gid: int = 0
    uname: str = ""
    gname: str = ""
    mtime: int = 0
    size: int = 0
    content: Optional[Tuple[int, int]] = None
    link: str = ""
    problem: str = ""


@dataclass
class _View:
    nodes: Dict[str, _Node] = field(default_factory=dict)
    children: Dict[str, Set[str]] = field(default_factory=dict)

    def put(self, path: str, node: _Node) -> None:
        self.nodes[path] = node
        parent, _, name = path.rpartition("/")
        self.children.setdefault(parent, set()).add(name)

    def remove(self, path: str) -> None:
        if path not in self.nodes:
            return
        self.clear_children(path)
        self.children.pop(path, None)
        del self.nodes[path]
        parent, _, name = path.rpartition("/")
        self.children.get(parent, set()).discard(name)

    def clear_children(self, path: str) -> None:
        for name in list(self.children.get(path, ())):
            self.remove(_join(path, name))

    def descendants(self, path: str) -> Iterator[str]:
        for name in sorted(self.children.get(path, ())):
            child = _join(path, name)
            yield child
            yield from self.descendants(child)

    def is_directory(self, path: str) -> bool:
        return path == "" or (path in self.nodes and self.nodes[path].kind == DIRECTORY)

    def resolve(self, path: str, follow_last: bool, what: str) -> str:
        """Resolve symlinks within the stage root, like a container runtime would."""
        pending = list(reversed(path.split("/")))
        resolved: List[str] = []
        hops = 0
        while pending:
            part = pending.pop()
            if part in ("", "."):
                continue
            if part == "..":
                if resolved:
                    resolved.pop()
                continue
            candidate = _join("/".join(resolved), part)
            node = self.nodes.get(candidate)
            if node is not None and node.kind == SYMLINK and (
                follow_last or any(item not in ("", ".") for item in pending)
            ):
                hops += 1
                if hops > MAX_SYMLINK_HOPS:
                    raise StageError(
                        f"{what}: symlinks at /{candidate} loop or exceed {MAX_SYMLINK_HOPS} hops."
                    )
                if node.link.startswith("/"):
                    resolved = []
                pending.extend(reversed(node.link.split("/")))
                continue
            resolved.append(part)
        return "/".join(resolved)

    def ensure_parents(self, path: str, what: str) -> None:
        parts = path.split("/")[:-1]
        current = ""
        for part in parts:
            current = _join(current, part)
            node = self.nodes.get(current)
            if node is None:
                self.put(current, _Node(DIRECTORY))
            elif node.kind != DIRECTORY:
                raise StageError(f"{what}: parent /{current} is not a directory.")


class StageView:
    """Read-only metadata accessor for the exact stage view used by copy_from."""

    def __init__(self, view: _View):
        self._view = view

    @staticmethod
    def _normalize(path: str) -> str:
        path = path.strip("/")
        if not path:
            return ""
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise StageError(f"Stage path {path!r} is not normalized.")
        return "/".join(parts)

    def _entry(self, path: str, node: _Node) -> StageEntry:
        return StageEntry(
            path="/" + path if path else "/",
            kind=node.kind,
            mode=node.mode,
            uid=node.uid,
            gid=node.gid,
            mtime=node.mtime,
            size=node.size,
            link=node.link,
        )

    def stat(self, path: str) -> Optional[StageEntry]:
        normalized = self._normalize(path)
        if not normalized:
            return StageEntry("/", DIRECTORY, _IMPLICIT_DIRECTORY_MODE, 0, 0, 0, 0)
        node = self._view.nodes.get(normalized)
        return self._entry(normalized, node) if node is not None else None

    def list(self, path: str = "/") -> List[StageEntry]:
        normalized = self._normalize(path)
        if normalized and not self._view.is_directory(normalized):
            raise StageError(f"Stage path /{normalized} is not a directory.")
        return [
            self._entry(_join(normalized, name), self._view.nodes[_join(normalized, name)])
            for name in sorted(self._view.children.get(normalized, ()))
        ]

    def glob(self, pattern: str) -> List[StageEntry]:
        normalized = pattern.strip("/")
        return [
            self._entry(path, node)
            for path, node in sorted(self._view.nodes.items())
            if fnmatch.fnmatchcase(path, normalized)
        ]

    def nearest(self, source: str, limit: int = 10) -> List[str]:
        stripped = source.strip("/")
        parent, _, basename = stripped.rpartition("/")
        literal = re.sub(r"[\*\?\[].*$", "", basename)

        def score(path: str) -> Tuple[int, int, int]:
            candidate_parent, _, candidate_base = path.rpartition("/")
            return (
                int(candidate_base == basename),
                int(
                    bool(parent)
                    and (path == parent or candidate_parent.startswith(parent))
                ),
                len(posixpath.commonprefix([basename, candidate_base]))
                + len(posixpath.commonprefix([literal, candidate_base])),
            )

        ranked = sorted(
            self._view.nodes,
            key=lambda path: (*score(path), -len(path)),
            reverse=True,
        )
        selected = [path for path in ranked if any(score(path))]
        return ["/" + path for path in selected[:limit]]


def _member_node(
    member: tarfile.TarInfo, layer_index: int, ordinal: int, view: _View, what: str
) -> _Node:
    node = _Node(
        kind=FILE,
        mode=member.mode & 0o7777,
        uid=int(member.uid),
        gid=int(member.gid),
        uname=member.uname or "",
        gname=member.gname or "",
        mtime=int(member.mtime),
    )
    if member.isreg():
        node.size = member.size
        node.content = (layer_index, ordinal)
    elif member.isdir():
        node.kind = DIRECTORY
    elif member.issym():
        if not member.linkname or _has_control(member.linkname):
            raise StageError(f"{what} has an empty or control-character symlink target.")
        node.kind = SYMLINK
        node.link = member.linkname
    elif member.islnk():
        target = _canonical_name(member.linkname, f"{what} hardlink target")
        parent, _, name = target.rpartition("/")
        resolved_parent = view.resolve(parent, True, what) if parent else ""
        target = _join(resolved_parent, name)
        node.kind = _HARDLINK
        node.link = target
        linked = view.nodes.get(target)
        if linked is not None and linked.kind in (FILE, _HARDLINK) and linked.content:
            node.mode, node.uid, node.gid = linked.mode, linked.uid, linked.gid
            node.uname, node.gname, node.mtime = linked.uname, linked.gname, linked.mtime
            node.size, node.content = linked.size, linked.content
        else:
            node.problem = f"hardlink to /{target}, which is not a regular file"
    else:
        node.kind = _SPECIAL
        node.problem = (
            "character device" if member.ischr()
            else "block device" if member.isblk()
            else "FIFO" if member.isfifo()
            else f"unsupported tar member type {member.type!r}"
        )
    return node


def _apply_whiteout(view: _View, name: str, what: str) -> None:
    parent, _, base = name.rpartition("/")
    resolved_parent = view.resolve(parent, True, what) if parent else ""
    if base == OPAQUE_WHITEOUT:
        view.clear_children(resolved_parent)
        return
    if base.startswith(_WHITEOUT_META_PREFIX):
        return
    hidden = base[len(WHITEOUT_PREFIX):]
    if hidden in ("", ".", ".."):
        raise StageError(f"{what} is an invalid whiteout.")
    view.remove(_join(resolved_parent, hidden))


def _apply_member(view: _View, name: str, node: _Node, what: str) -> None:
    parent, _, base = name.rpartition("/")
    resolved_parent = view.resolve(parent, True, what) if parent else ""
    path = _join(resolved_parent, base)
    if path == "":
        return
    view.ensure_parents(path, what)
    existing = view.nodes.get(path)
    if existing is not None and not (existing.kind == DIRECTORY and node.kind == DIRECTORY):
        view.remove(path)
    view.put(path, node)


def _iterate_layer(
    image: StageImage, layer_index: int
) -> Iterator[Tuple[int, tarfile.TarInfo, tarfile.TarFile, _HashingReader]]:
    """Yield members of one layer with their ordinal; drains and checks the DiffID."""
    layer = image.layers[layer_index]
    what = f"{image.label} layer {layer_index + 1}"
    errors = _corruption_errors()
    expected = image.config["rootfs"]["diff_ids"][layer_index]
    try:
        with _open_layer(layer) as raw:
            reader = _HashingReader(raw)
            with tarfile.open(fileobj=cast(IO[bytes], reader), mode="r|", tarinfo=_StageTarInfo) as archive:
                for ordinal, member in enumerate(archive):
                    yield ordinal, member, archive, reader
            reader.drain()
            actual = f"sha256:{reader.hasher.hexdigest()}"
    except StageError as error:
        if str(error).startswith(image.label):
            raise
        raise StageError(f"{what}: {error}") from error
    except errors as error:
        raise StageError(f"{what} is not a valid layer: {error}") from error
    if actual != expected:
        raise StageError(f"{what} DiffID is {actual}, but the config declares {expected}.")


def _scan(image: StageImage) -> Tuple[_View, Dict[Tuple[int, int], str]]:
    """Build the merged metadata view of every layer, applying whiteouts."""
    view = _View()
    names: Dict[Tuple[int, int], str] = {}
    members = 0
    for layer_index in range(len(image.layers)):
        what = f"{image.label} layer {layer_index + 1}"
        seen: Set[str] = set()
        whiteouts: List[str] = []
        entries: List[Tuple[int, str, tarfile.TarInfo]] = []
        for ordinal, member, _archive, _reader in _iterate_layer(image, layer_index):
            members += 1
            if members > MAX_STAGE_MEMBERS:
                raise StageError(f"{image.label} has more than {MAX_STAGE_MEMBERS} tar members.")
            name = _canonical_name(member.name, f"{what} member")
            if _is_sparse(member):
                raise StageError(f"{what} member {member.name!r} is a sparse file.")
            if name in seen:
                raise StageError(f"{what} contains duplicate member /{name}.")
            seen.add(name)
            if posixpath.basename(name).startswith(WHITEOUT_PREFIX):
                whiteouts.append(name)
            else:
                entries.append((ordinal, name, member))
        # Whiteouts only hide lower layers, so apply them before this layer's entries.
        for name in whiteouts:
            _apply_whiteout(view, name, f"{what} member /{name}")
        for ordinal, name, member in entries:
            member_what = f"{what} member /{name}"
            node = _member_node(member, layer_index, ordinal, view, member_what)
            _apply_member(view, name, node, member_what)
            if node.kind == FILE:
                names[(layer_index, ordinal)] = name
    return view, names


# ---------------------------------------------------------------------------
# Selection


@dataclass
class _Selection:
    copy_index: int
    spec: CopyFromConfig
    allowed: Set[str]
    destinations: Dict[str, str]
    order: List[str]


def _has_glob(segment: str) -> bool:
    return any(character in segment for character in "*?[")


def _select(view: _View, copy_index: int, spec: CopyFromConfig, label: str) -> _Selection:
    what = f"{label} copy_from[{copy_index}] src {spec.src!r}"
    contents = spec.src.endswith("/")
    stripped = spec.src.strip("/")
    parent_raw, _, last = stripped.rpartition("/")
    parent = view.resolve(parent_raw, True, what) if parent_raw else ""
    if not view.is_directory(parent):
        raise StageError(f"{what} matched nothing: /{parent} is not a directory.")

    if not stripped:
        roots = [("", "")]
        contents = True
    elif _has_glob(last):
        names = sorted(
            name for name in view.children.get(parent, ()) if fnmatch.fnmatchcase(name, last)
        )
        roots = [(_join(parent, name), name) for name in names]
    else:
        path = _join(parent, last)
        roots = [(path, last)] if path in view.nodes else []
    if not roots:
        raise StageError(f"{what} matched nothing in the stage filesystem.")

    selection = _Selection(copy_index, spec, set(), {}, [])
    for source, name in roots:
        is_dir = view.is_directory(source)
        if contents and not is_dir:
            raise StageError(f"{what} ends with '/' but /{source} is not a directory.")
        if is_dir and not spec.dest.endswith("/"):
            raise StageError(f"{what} is a directory, so dest {spec.dest!r} must end with '/'.")
        if is_dir:
            root_dest = spec.dest.rstrip("/") if contents else spec.dest + name
            selection.allowed.add(source)
            selection.destinations[source] = root_dest or "/"
            if not contents:
                selection.order.append(source)
            descendants = list(view.descendants(source))
            if contents and not descendants and root_dest:
                # An empty contents copy still creates its destination directory.
                selection.order.append(source)
            for descendant in descendants:
                relative = descendant[len(source) + 1:] if source else descendant
                selection.allowed.add(descendant)
                selection.destinations[descendant] = f"{root_dest}/{relative}"
                selection.order.append(descendant)
        else:
            destination = spec.dest + name if spec.dest.endswith("/") else spec.dest
            selection.allowed.add(source)
            selection.destinations[source] = destination
            selection.order.append(source)
    return selection


def _resolve_link(view: _View, link_path: str, allowed: Set[str], what: str) -> str:
    """Follow a symlink chain inside the copied set and return its final path."""
    resolved = link_path.split("/")[:-1]
    target = view.nodes[link_path].link
    if target.startswith("/"):
        resolved = []
    pending = list(reversed(target.split("/")))
    hops = 1
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if resolved:
                resolved.pop()
        else:
            resolved.append(part)
        current = "/".join(resolved)
        node = view.nodes.get(current)
        if current not in allowed:
            # Plain directories outside the copied set may be traversed; only the
            # final target and any followed symlink must stay inside it.
            more = any(item not in ("", ".") for item in pending)
            if more and view.is_directory(current):
                continue
            if node is not None or view.is_directory(current):
                raise StageError(f"{what} -> {target!r} escapes the copied source.")
            raise StageError(f"{what} -> {target!r} is dangling.")
        if node is not None and node.kind == SYMLINK:
            hops += 1
            if hops > MAX_SYMLINK_HOPS:
                raise StageError(
                    f"{what} -> {target!r} loops or exceeds {MAX_SYMLINK_HOPS} hops."
                )
            resolved.pop()
            if node.link.startswith("/"):
                resolved = []
            pending.extend(reversed(node.link.split("/")))
    final = "/".join(resolved)
    if final not in allowed:
        raise StageError(f"{what} -> {target!r} escapes the copied source.")
    return final


def _plan_entry(
    view: _View, selection: _Selection, source: str, label: str
) -> Tuple[_Node, str, Optional[str], int]:
    """Validate one selected source; return (node, kind, link_target, mode)."""
    spec = selection.spec
    node = view.nodes.get(source) or _Node(DIRECTORY)
    what = f"{label} copy_from[{selection.copy_index}] /{source}"
    destination = selection.destinations[source]
    if node.kind == _SPECIAL:
        raise StageError(f"{what} is a {node.problem}, which cannot be copied.")
    if node.kind == _HARDLINK:
        if node.content is None:
            raise StageError(f"{what} is a {node.problem}.")
        if node.link not in selection.allowed:
            raise StageError(
                f"{what} is a hardlink to /{node.link}, outside the copied source."
            )
    if node.kind == SYMLINK:
        final = _resolve_link(view, source, selection.allowed, what)
        link_target = posixpath.relpath(
            selection.destinations[final], posixpath.dirname(destination)
        )
        return node, SYMLINK, link_target, node.mode
    kind = DIRECTORY if node.kind == DIRECTORY else FILE
    if node.mode & _SETID_BITS and (kind == DIRECTORY or spec.mode is None):
        raise StageError(
            f"{what} has a setuid or setgid bit; set copy_from mode to override it."
        )
    mode = int(spec.mode, 8) if kind == FILE and spec.mode is not None else node.mode
    return node, kind, None, mode


def check_destination_conflicts(entries: Sequence[CopyEntry]) -> None:
    """Reject two entries with one destination, or a non-directory over another path.

    Exposed so build integration can rerun it across stages.
    """
    by_destination: Dict[str, CopyEntry] = {}
    for entry in entries:
        previous = by_destination.get(entry.destination)
        if previous is not None:
            raise DestinationConflictError(
                f"copy_from[{previous.copy_index}] ({previous.stage}:{previous.source}) and "
                f"copy_from[{entry.copy_index}] ({entry.stage}:{entry.source}) both write "
                f"{entry.destination}.",
                (previous.copy_index, entry.copy_index),
            )
        by_destination[entry.destination] = entry
    for entry in entries:
        ancestor = posixpath.dirname(entry.destination)
        while ancestor not in ("/", ""):
            blocker = by_destination.get(ancestor)
            if blocker is not None and blocker.kind != DIRECTORY:
                raise DestinationConflictError(
                    f"copy_from[{blocker.copy_index}] writes non-directory {ancestor}, "
                    f"but copy_from[{entry.copy_index}] writes {entry.destination} beneath it.",
                    (blocker.copy_index, entry.copy_index),
                )
            ancestor = posixpath.dirname(ancestor)


def _spool(
    image: StageImage,
    wanted: Dict[Tuple[int, int], Tuple[str, int]],
    spool_dir: Path,
) -> Dict[Tuple[int, int], SpooledContent]:
    spooled: Dict[Tuple[int, int], SpooledContent] = {}
    total = 0
    for layer_index in sorted({key[0] for key in wanted}):
        remaining = {key for key in wanted if key[0] == layer_index}
        for ordinal, member, archive, _reader in _iterate_layer(image, layer_index):
            key = (layer_index, ordinal)
            if key not in remaining:
                continue
            name, size = wanted[key]
            if _canonical_name(member.name, "member") != name or member.size != size:
                raise StageError(f"{image.label} layer {layer_index + 1} changed while reading.")
            source = archive.extractfile(member)
            if source is None:
                raise StageError(f"{image.label} /{name} has no readable content.")
            path = spool_dir / f"{layer_index}-{ordinal}"
            hasher = hashlib.sha256()
            written = 0
            with source, path.open("wb") as target:
                while chunk := source.read(HASH_CHUNK_SIZE):
                    written += len(chunk)
                    total += len(chunk)
                    if total > MAX_STAGE_COPY_BYTES:
                        raise StageError(
                            f"{image.label} copied content exceeds {MAX_STAGE_COPY_BYTES} bytes."
                        )
                    hasher.update(chunk)
                    target.write(chunk)
            if written != size:
                raise StageError(f"{image.label} /{name} is truncated.")
            spooled[key] = SpooledContent(path, size, f"sha256:{hasher.hexdigest()}")
            remaining.discard(key)
        # No early exit: _iterate_layer must reach EOF to verify this pass's DiffID.
        if remaining:
            raise StageError(f"{image.label} layer {layer_index + 1} changed while reading.")
    return spooled


def read_entries(
    image: StageImage,
    copies: Sequence[Tuple[int, CopyFromConfig]],
    spool_dir: Optional[Path] = None,
    *,
    view_observer: Optional[Callable[[StageView], None]] = None,
    copy_observer: Optional[Callable[[int, str], None]] = None,
) -> StageCopy:
    """Select, validate and spool the ``copy_from`` entries that read ``image``.

    ``copies`` pairs each spec with its index in the build's ``copy_from`` list so
    diagnostics and ordering match the configuration. Entries come back in copy
    order and, within one copy, sorted by source path, with destination
    conflicts already rejected. Call ``close()`` (or use ``with``) to remove the
    spool once the copy layer is written.
    """
    for copy_index, spec in copies:
        if spec.stage != image.name:
            raise ValueError(f"copy_from[{copy_index}] reads stage {spec.stage!r}, not {image.name!r}.")
    view, member_names = _scan(image)
    if view_observer is not None:
        view_observer(StageView(view))
    plans = []
    total = 0
    for copy_index, spec in copies:
        try:
            selection = _select(view, copy_index, spec, image.label)
            for source in selection.order:
                node, kind, link_target, mode = _plan_entry(view, selection, source, image.label)
                if kind == FILE:
                    total += node.size
                    if total > MAX_STAGE_COPY_BYTES:
                        raise StageError(
                            f"{image.label} copied content exceeds {MAX_STAGE_COPY_BYTES} bytes."
                        )
                plans.append((selection, source, node, kind, link_target, mode))
        except StageError as error:
            if copy_observer is not None:
                copy_observer(
                    copy_index, "no-match" if "matched nothing" in str(error) else "error"
                )
            raise
    wanted = {}
    for _selection, _source, node, kind, _link, _mode in plans:
        if kind == FILE and node.content is not None:
            wanted[node.content] = (member_names[node.content], node.size)
    spool = Path(tempfile.mkdtemp(prefix="pycontainer-stage-", dir=spool_dir))
    try:
        spooled = _spool(image, wanted, spool)
        entries = [
            CopyEntry(
                copy_index=selection.copy_index,
                stage=image.name,
                source="/" + source,
                destination=selection.destinations[source],
                kind=kind,
                mode=mode,
                uid=node.uid,
                gid=node.gid,
                uname=node.uname,
                gname=node.gname,
                mtime=node.mtime,
                link_target=link_target,
                content=spooled[node.content] if kind == FILE and node.content else None,
            )
            for selection, source, node, kind, link_target, mode in plans
        ]
        check_destination_conflicts(entries)
    except DestinationConflictError as error:
        shutil.rmtree(spool, ignore_errors=True)
        if copy_observer is not None:
            for copy_index in error.copy_indices:
                copy_observer(copy_index, "conflict")
        raise
    except BaseException:
        shutil.rmtree(spool, ignore_errors=True)
        raise
    if copy_observer is not None:
        for copy_index, _spec in copies:
            copy_observer(copy_index, "copied")
    return StageCopy(entries, spool)
