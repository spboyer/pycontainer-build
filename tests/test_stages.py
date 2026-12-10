"""Tests for the copy-only stage filesystem reader (pycontainer.stages)."""
import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from pycontainer import stages
from pycontainer.base_trust import TrustVerificationError
from pycontainer.builder import ImageBuilder, UnsupportedPlatformError
from pycontainer.config import BuildConfig, CopyFromConfig, StageConfig
from pycontainer.oci import OCILayer
from pycontainer.stages import StageError, StageImage, read_entries, resolve_stage

GZIP_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
INDEX_TYPE = "application/vnd.oci.image.index.v1+json"
CONFIG_TYPE = "application/vnd.oci.image.config.v1+json"


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def m(name, data=b"", kind=tarfile.REGTYPE, mode=0o644, link="", pax=None):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.linkname = link
    info.uid, info.gid, info.uname, info.gname = 1000, 1000, "app", "app"
    info.mtime = 1
    if pax:
        info.pax_headers = dict(pax)
    if kind == tarfile.REGTYPE:
        info.size = len(data)
    return info, data


def d(name, mode=0o755):
    return m(name, kind=tarfile.DIRTYPE, mode=mode)


def sym(name, target):
    return m(name, kind=tarfile.SYMTYPE, mode=0o777, link=target)


def tar_bytes(*members, global_pax=None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(
        fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT, pax_headers=global_pax or {}
    ) as archive:
        for info, data in members:
            archive.addfile(info, io.BytesIO(data) if info.isreg() else None)
    return buffer.getvalue()


def make_image(tmp_path: Path, *layers: bytes, name="build") -> StageImage:
    oci_layers = []
    for index, raw in enumerate(layers):
        blob = gzip.compress(raw, mtime=0)
        path = tmp_path / f"layer{index}.tar.gz"
        path.write_bytes(blob)
        oci_layers.append(OCILayer(GZIP_LAYER, sha(blob), len(blob), str(path)))
    config = {"rootfs": {"type": "layers", "diff_ids": [sha(raw) for raw in layers]}}
    return StageImage(
        name=name,
        reference="ghcr.io/acme/builder@sha256:" + "a" * 64,
        digest="sha256:" + "a" * 64,
        manifest_digest="sha256:" + "a" * 64,
        platform={"os": "linux", "architecture": "amd64"},
        config=config,
        layers=tuple(oci_layers),
        trust_verified=False,
    )


def copy(src, dest, mode=None, stage="build"):
    return CopyFromConfig(stage=stage, src=src, dest=dest, mode=mode)


def read(image, *specs, tmp_path=None):
    return read_entries(image, list(enumerate(specs)), spool_dir=tmp_path)


def summary(result):
    return {entry.destination: entry for entry in result.entries}


def content(entry):
    with entry.content.open() as handle:
        return handle.read()


def test_empty_directory_contents_copy_creates_destination(tmp_path):
    image = make_image(tmp_path, tar_bytes(d("empty", mode=0o750)))
    with read(image, copy("/empty/", "/opt/data/")) as result:
        entries = summary(result)
        assert list(entries) == ["/opt/data"]
        assert entries["/opt/data"].kind == stages.DIRECTORY
        assert entries["/opt/data"].mode == 0o750


# ---------------------------------------------------------------------------
# Merged view, whiteouts and destination mapping


def test_last_writer_wins_and_whiteouts(tmp_path):
    image = make_image(
        tmp_path,
        tar_bytes(d("app"), m("app/f", b"old"), m("app/gone", b"x"), d("app/sub"), m("app/sub/a", b"a")),
        tar_bytes(m("app/f", b"new"), m("app/.wh.gone"), m("app/sub/.wh..wh..opq"), m("app/sub/b", b"b")),
    )
    with read(image, copy("/app/", "/opt/"), tmp_path=tmp_path) as result:
        entries = summary(result)
        assert sorted(entries) == ["/opt/f", "/opt/sub", "/opt/sub/b"]
        assert content(entries["/opt/f"]) == b"new"
        assert entries["/opt/f"].content.path.parent == result.spool_dir
        assert entries["/opt/sub"].kind == stages.DIRECTORY
    assert not result.spool_dir.exists()


def test_destination_mapping_rules(tmp_path):
    image = make_image(
        tmp_path,
        tar_bytes(
            d("app"), m("app/a.txt", b"a"), m("app/b.txt", b"b"), m("app/c.bin", b"c"),
            m("bin/tool", b"t", mode=0o755),
        ),
    )
    specs = [
        copy("/bin/tool", "/usr/bin/"),
        copy("/bin/tool", "/usr/local/bin/renamed"),
        copy("/app", "/srv/"),
        copy("/app/*.txt", "/docs/"),
    ]
    with read(image, *specs) as result:
        assert [(e.copy_index, e.destination) for e in result.entries] == [
            (0, "/usr/bin/tool"),
            (1, "/usr/local/bin/renamed"),
            (2, "/srv/app"),
            (2, "/srv/app/a.txt"),
            (2, "/srv/app/b.txt"),
            (2, "/srv/app/c.bin"),
            (3, "/docs/a.txt"),
            (3, "/docs/b.txt"),
        ]
        entry = result.entries[0]
        assert (entry.mode, entry.uid, entry.gname, entry.source) == (0o755, 1000, "app", "/bin/tool")


def test_src_matching_nothing_and_dir_requires_slash_dest(tmp_path):
    image = make_image(tmp_path, tar_bytes(m("app/f", b"x")))
    with pytest.raises(StageError, match="matched nothing"):
        read(image, copy("/missing", "/x/"))
    with pytest.raises(StageError, match="matched nothing"):
        read(image, copy("/app/*.py", "/x/"))
    with pytest.raises(StageError, match="must end with '/'"):
        read(image, copy("/app", "/x"))


def test_duplicate_destinations_rejected(tmp_path):
    image = make_image(tmp_path, tar_bytes(m("a/f", b"1"), m("b/f", b"2")))
    with pytest.raises(StageError, match="both write /out/f"):
        read(image, copy("/a/", "/out/"), copy("/b/", "/out/"))


# ---------------------------------------------------------------------------
# Symlinks and hardlinks


def test_symlinks_inside_source_are_rewritten(tmp_path):
    image = make_image(
        tmp_path,
        tar_bytes(
            d("app"), m("app/f", b"x"), sym("app/rel", "f"), sym("app/abs", "/app/f"),
            sym("app/chain", "rel"), d("app/lib"), sym("app/lib/up", "../f"),
        ),
    )
    with read(image, copy("/app/", "/opt/")) as result:
        entries = summary(result)
        assert entries["/opt/rel"].link_target == "f"
        assert entries["/opt/abs"].link_target == "f"
        assert entries["/opt/chain"].link_target == "f"
        assert entries["/opt/lib/up"].link_target == "../f"
        assert entries["/opt/rel"].content is None


@pytest.mark.parametrize(
    "target, message",
    [
        ("../etc/passwd", "escapes"),
        ("/etc/passwd", "escapes"),
        ("missing", "dangling"),
    ],
)
def test_symlinks_escaping_or_dangling_rejected(tmp_path, target, message):
    image = make_image(tmp_path, tar_bytes(m("etc/passwd", b"root"), d("app"), sym("app/l", target)))
    with pytest.raises(StageError, match=message):
        read(image, copy("/app/", "/opt/"))


def test_symlink_may_traverse_outside_and_back_into_copied_set(tmp_path):
    image = make_image(tmp_path, tar_bytes(d("app"), m("app/f", b"x"), sym("app/l", "../app/f")))
    with read(image, copy("/app/", "/opt/")) as result:
        assert summary(result)["/opt/l"].link_target == "f"


def test_symlink_through_outside_symlink_is_rejected(tmp_path):
    image = make_image(
        tmp_path,
        tar_bytes(d("app"), m("app/f", b"x"), sym("hop", "app"), sym("app/l", "../hop/f")),
    )
    with pytest.raises(StageError, match="escapes"):
        read(image, copy("/app/", "/opt/"))


def test_symlink_cycle_rejected(tmp_path):
    image = make_image(tmp_path, tar_bytes(d("app"), sym("app/a", "b"), sym("app/b", "a")))
    with pytest.raises(StageError, match="loops"):
        read(image, copy("/app/", "/opt/"))


def test_symlink_chain_hop_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(stages, "MAX_SYMLINK_HOPS", 2)
    image = make_image(
        tmp_path,
        tar_bytes(d("app"), m("app/f", b"x"), sym("app/a", "b"), sym("app/b", "c"), sym("app/c", "f")),
    )
    with pytest.raises(StageError, match="exceeds 2 hops"):
        read(image, copy("/app/", "/opt/"))


def test_ancestor_symlink_cannot_redirect_descendants(tmp_path):
    image = make_image(
        tmp_path,
        tar_bytes(d("app"), m("secret/key", b"k"), sym("app/data", "../secret")),
        tar_bytes(m("app/data/planted", b"p")),
    )
    # The later member lands at the symlink's real target, not under /app.
    with read(image, copy("/secret/", "/s/")) as result:
        assert sorted(summary(result)) == ["/s/key", "/s/planted"]
    with pytest.raises(StageError, match="not a directory"):
        read(image, copy("/app/data/", "/x/"))
    # Ancestors of src resolve within the stage root before matching.
    with read(image, copy("/app/data/key", "/x/")) as result:
        assert [(e.source, e.destination) for e in result.entries] == [("/secret/key", "/x/key")]
    with pytest.raises(StageError, match="escapes"):
        read(image, copy("/app/", "/x/"))


def test_hardlinks_inside_copied_set_become_files(tmp_path):
    image = make_image(
        tmp_path,
        tar_bytes(d("app"), m("app/f", b"data", mode=0o640), m("app/h", kind=tarfile.LNKTYPE, link="app/f")),
    )
    with read(image, copy("/app/", "/opt/")) as result:
        entry = summary(result)["/opt/h"]
        assert entry.kind == stages.FILE
        assert entry.mode == 0o640
        assert content(entry) == b"data"


def test_hardlinks_outside_copied_set_rejected(tmp_path):
    image = make_image(
        tmp_path,
        tar_bytes(m("etc/shadow", b"s"), m("app/h", kind=tarfile.LNKTYPE, link="etc/shadow")),
    )
    with pytest.raises(StageError, match="outside the copied source"):
        read(image, copy("/app/", "/opt/"))
    with pytest.raises(StageError, match="outside the copied source"):
        read(image, copy("/app/h", "/opt/"))


# ---------------------------------------------------------------------------
# Rejected entry types and modes


@pytest.mark.parametrize(
    "kind, label",
    [(tarfile.CHRTYPE, "character device"), (tarfile.BLKTYPE, "block device"), (tarfile.FIFOTYPE, "FIFO")],
)
def test_special_files_rejected(tmp_path, kind, label):
    image = make_image(tmp_path, tar_bytes(m("app/f", b"x"), m("app/dev", kind=kind)))
    with pytest.raises(StageError, match=label):
        read(image, copy("/app/", "/opt/"))
    # Special files outside the selected source do not block unrelated copies.
    with read(image, copy("/app/f", "/opt/")) as result:
        assert [e.destination for e in result.entries] == ["/opt/f"]


@pytest.mark.parametrize(
    "name, message",
    [
        ("/etc/passwd", "absolute path"),
        ("app/../../escape", r"'\.\.' component"),
        ("app/bad\x01name", "control characters"),
    ],
)
def test_unsafe_member_names_rejected(tmp_path, name, message):
    image = make_image(tmp_path, tar_bytes(m("app/f", b"x"), m(name, b"y")))
    with pytest.raises(StageError, match=message):
        read(image, copy("/app/f", "/opt/"))


def test_setuid_requires_mode_override(tmp_path):
    image = make_image(tmp_path, tar_bytes(m("bin/su", b"x", mode=0o4755)))
    with pytest.raises(StageError, match="setuid or setgid"):
        read(image, copy("/bin/su", "/usr/bin/"))
    with read(image, copy("/bin/su", "/usr/bin/", mode="0755")) as result:
        assert result.entries[0].mode == 0o755


# ---------------------------------------------------------------------------
# Tar hardening and bounds


def test_duplicate_member_in_one_layer_rejected(tmp_path):
    image = make_image(tmp_path, tar_bytes(m("app/f", b"1"), m("./app//f", b"2")))
    with pytest.raises(StageError, match="duplicate member /app/f"):
        read(image, copy("/app/", "/opt/"))


def test_sparse_member_rejected(tmp_path):
    image = make_image(tmp_path, tar_bytes(m("app/f", b"x", pax={"GNU.sparse.realsize": "1"})))
    with pytest.raises(StageError, match="sparse"):
        read(image, copy("/app/", "/opt/"))


def test_pax_path_and_linkpath_overrides_are_validated(tmp_path):
    image = make_image(tmp_path, tar_bytes(m("app/ok", b"x", pax={"path": "../evil"})))
    with pytest.raises(StageError, match=r"'\.\.' component"):
        read(image, copy("/app/", "/opt/"))
    image = make_image(
        tmp_path,
        tar_bytes(m("etc/passwd", b"r"), d("app"), m("app/l", kind=tarfile.SYMTYPE, link="ok", pax={"linkpath": "/etc/passwd"})),
    )
    with pytest.raises(StageError, match="escapes"):
        read(image, copy("/app/", "/opt/"))


def test_global_pax_headers_are_ignored(tmp_path):
    image = make_image(
        tmp_path,
        tar_bytes(
            m("app/f", b"x", pax={"comment": "local"}),
            global_pax={"path": "../escape", "uname": "root"},
        ),
    )
    with read(image, copy("/app/f", "/opt/")) as result:
        assert result.entries[0].uname == "app"


def test_member_count_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(stages, "MAX_STAGE_MEMBERS", 3)
    image = make_image(tmp_path, tar_bytes(m("a", b""), m("b", b""), m("c", b""), m("d", b"")))
    with pytest.raises(StageError, match="more than 3 tar members"):
        read(image, copy("/a", "/x"))


def test_copied_byte_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(stages, "MAX_STAGE_COPY_BYTES", 10)
    image = make_image(tmp_path, tar_bytes(m("app/a", b"123456"), m("app/b", b"123456")))
    with read(image, copy("/app/a", "/x/")) as result:
        assert content(result.entries[0]) == b"123456"
    with pytest.raises(StageError, match="exceeds 10 bytes"):
        read(image, copy("/app/", "/x/"))


def test_uncompressed_layer_byte_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(stages, "MAX_STAGE_LAYER_BYTES", 1024)
    image = make_image(tmp_path, tar_bytes(m("app/f", b"\0" * 4096)))
    with pytest.raises(StageError, match="layer 1: layer exceeds 1024 uncompressed bytes"):
        read(image, copy("/app/f", "/x/"))


def test_diff_id_mismatch_rejected(tmp_path):
    image = make_image(tmp_path, tar_bytes(m("app/f", b"x")))
    image.config["rootfs"]["diff_ids"][0] = "sha256:" + "0" * 64
    with pytest.raises(StageError, match="DiffID"):
        read(image, copy("/app/f", "/opt/"))


def test_spool_pass_verifies_diff_id(tmp_path, monkeypatch):
    image = make_image(tmp_path, tar_bytes(m("app/f", b"good"), m("app/g", b"tail")))
    tampered = tar_bytes(m("app/f", b"evil"), m("app/g", b"tail"))
    real_open = stages._open_layer
    calls = []

    def open_layer(layer):
        calls.append(layer)
        return real_open(layer) if len(calls) == 1 else io.BytesIO(tampered)

    monkeypatch.setattr(stages, "_open_layer", open_layer)
    with pytest.raises(StageError, match="DiffID"):
        read(image, copy("/app/f", "/opt/"))
    assert len(calls) == 2


class FakeClient:
    def __init__(self, registry, repository, manifests, blobs):
        self.registry, self.repository = registry, repository
        self.manifests, self.blobs = manifests, blobs
        self.pulled = []

    def pull_manifest(self, reference, expected_digest=None, expected_size=None):
        manifest, digest, _ = self._manifest(reference)
        return manifest, digest

    def pull_manifest_bytes(self, reference, expected_digest=None, expected_size=None):
        return self._manifest(reference)

    def _manifest(self, reference):
        raw = self.manifests[reference]
        return json.loads(raw), sha(raw), raw

    def pull_blob(self, digest, dest_path, expected_size):
        data = self.blobs[digest]
        assert len(data) == expected_size
        Path(dest_path).write_bytes(data)
        self.pulled.append(digest)
        return True


def image_manifest(blobs, arch, variant=None, files=b"x"):
    raw = tar_bytes(m("app/f", files))
    layer = gzip.compress(raw, mtime=0)
    config = {"os": "linux", "architecture": arch, "rootfs": {"type": "layers", "diff_ids": [sha(raw)]}}
    if variant:
        config["variant"] = variant
    config_raw = json.dumps(config).encode()
    blobs[sha(layer)] = layer
    blobs[sha(config_raw)] = config_raw
    return json.dumps({
        "schemaVersion": 2,
        "mediaType": MANIFEST_TYPE,
        "config": {"mediaType": CONFIG_TYPE, "digest": sha(config_raw), "size": len(config_raw)},
        "layers": [{"mediaType": GZIP_LAYER, "digest": sha(layer), "size": len(layer)}],
    }).encode()


def registry(platforms):
    blobs, manifests, descriptors = {}, {}, []
    for arch, variant in platforms:
        raw = image_manifest(blobs, arch, variant, files=arch.encode())
        manifests[sha(raw)] = raw
        platform = {"os": "linux", "architecture": arch}
        if variant:
            platform["variant"] = variant
        descriptors.append({"mediaType": MANIFEST_TYPE, "digest": sha(raw), "size": len(raw), "platform": platform})
    index = json.dumps({"schemaVersion": 2, "mediaType": INDEX_TYPE, "manifests": descriptors}).encode()
    manifests[sha(index)] = index
    return sha(index), manifests, blobs


def factory(manifests, blobs, clients):
    def open_client(registry_name, repository, policy):
        client = FakeClient(registry_name, repository, manifests, blobs)
        clients.append((client, policy))
        return client
    return open_client


def test_resolve_stage_selects_platform_from_index(tmp_path):
    digest, manifests, blobs = registry([("amd64", None), ("arm64", "v8")])
    clients = []
    stage = StageConfig("build", f"ghcr.io/acme/builder@{digest}")
    image = resolve_stage(stage, "linux/arm64/v8", tmp_path, factory(manifests, blobs, clients))
    assert image.platform == {"os": "linux", "architecture": "arm64", "variant": "v8"}
    assert image.reference == f"ghcr.io/acme/builder@{digest}"
    assert clients[0][0].repository == "acme/builder" and not image.trust_verified
    with read_entries(image, [(0, copy("/app/f", "/x/"))]) as result:
        assert content(result.entries[0]) == b"arm64"


def test_resolve_stage_missing_platform_names_stage_digest_and_platforms(tmp_path):
    digest, manifests, blobs = registry([("amd64", None), ("arm64", "v8")])
    stage = StageConfig("build", f"ghcr.io/acme/builder@{digest}")
    with pytest.raises(UnsupportedPlatformError) as caught:
        resolve_stage(stage, "linux/s390x", tmp_path, factory(manifests, blobs, []))
    text = str(caught.value)
    assert "'build'" in text and digest in text
    assert "linux/amd64" in text and "linux/arm64/v8" in text


def test_resolve_stage_single_manifest_platform_mismatch(tmp_path):
    blobs = {}
    raw = image_manifest(blobs, "amd64")
    stage = StageConfig("build", f"ghcr.io/acme/builder@{sha(raw)}")
    with pytest.raises(UnsupportedPlatformError, match="Available platforms: linux/amd64"):
        resolve_stage(stage, "linux/arm64", tmp_path, factory({sha(raw): raw}, blobs, []))


TRUST = {"provider": "cosign", "repository": "ghcr.io/acme/builder", "key": "cosign.pub"}


def test_resolve_stage_runs_base_trust_on_pinned_digest(tmp_path, monkeypatch):
    digest, manifests, blobs = registry([("amd64", None)])
    calls = []
    monkeypatch.setattr(stages, "verify_base_image", lambda *args: calls.append(args))
    clients = []
    stage = StageConfig("build", f"ghcr.io/acme/builder@{digest}")
    image = resolve_stage(stage, "linux/amd64", tmp_path, factory(manifests, blobs, clients), TRUST)
    assert image.trust_verified
    assert clients[0][1] == TRUST
    assert [(call[1], call[2]) for call in calls] == [("ghcr.io/acme/builder", digest)]


def test_resolve_stage_trust_failure_fails(tmp_path, monkeypatch):
    digest, manifests, blobs = registry([("amd64", None)])

    def reject(*_args):
        raise TrustVerificationError("signature missing")

    monkeypatch.setattr(stages, "verify_base_image", reject)
    stage = StageConfig("build", f"ghcr.io/acme/builder@{digest}")
    clients = []
    with pytest.raises(TrustVerificationError, match="Stage 'build'.*signature missing"):
        resolve_stage(stage, "linux/amd64", tmp_path, factory(manifests, blobs, clients), TRUST)
    assert clients[0][0].pulled == []


def test_resolve_stage_leaves_builder_base_image_state_untouched(tmp_path, monkeypatch):
    builder = ImageBuilder(BuildConfig(
        tag="example:latest",
        base_image="python:3.11-slim",
        context_dir=str(tmp_path),
        output_dir=str(tmp_path / "out"),
        use_cache=False,
    ))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("resolve_stage must not read the builder base image")

    monkeypatch.setattr(builder, "_read_base_image", forbidden)
    digest, manifests, blobs = registry([("amd64", None)])
    stage = StageConfig("build", f"ghcr.io/acme/builder@{digest}")
    resolve_stage(stage, "linux/amd64", tmp_path, factory(manifests, blobs, []))
    assert getattr(builder, "_registry_base_snapshot", None) is None
    assert builder._base_config_blobs == set()
    assert getattr(builder, "_last_base_evidence", None) is None
