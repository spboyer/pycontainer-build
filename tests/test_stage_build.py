import gzip
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

from pycontainer import stages
from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig, CopyFromConfig, StageConfig
from pycontainer.oci import OCILayer
from pycontainer.preview import preview_image
from pycontainer.stages import StageError, StageImage


INDEX_DIGEST = "sha256:" + "a" * 64
UNCOMPRESSED = "application/vnd.oci.image.layer.v1.tar"
GZIP = "application/vnd.oci.image.layer.v1.tar+gzip"


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def archive(*members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as output:
        for name, kind, content, mode, owner, *pax in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.mode = mode
            info.uid, info.gid = owner
            info.uname, info.gname = "source", "source"
            info.mtime = 17
            if pax:
                info.pax_headers = pax[0]
            if kind == tarfile.REGTYPE:
                info.size = len(content)
                output.addfile(info, io.BytesIO(content))
            else:
                info.linkname = content if kind == tarfile.SYMTYPE else ""
                output.addfile(info)
    return buffer.getvalue()


def stage_image(tmp_path, raw, arch="amd64", digest=None, base_type=None):
    compressed = gzip.compress(raw, mtime=0)
    path = tmp_path / f"stage-{arch}-{hashlib.sha256(compressed).hexdigest()}.tar.gz"
    path.write_bytes(compressed)
    digest = digest or INDEX_DIGEST
    return StageImage(
        name="tools",
        reference=f"ghcr.io/acme/tools@{digest}",
        digest=digest,
        manifest_digest=f"sha256:{hashlib.sha256((arch + digest).encode()).hexdigest()}",
        platform={"os": "linux", "architecture": arch},
        config={"rootfs": {"type": "layers", "diff_ids": [sha(raw)]}},
        layers=(OCILayer(GZIP, sha(compressed), len(compressed), str(path)),),
        trust_verified=False,
    )


def install_images(monkeypatch, tmp_path, resolver, base_members=None):
    base_raw = archive(
        *(base_members or (
            ("usr", tarfile.DIRTYPE, "", 0o755, (0, 0)),
            ("usr/local", tarfile.DIRTYPE, "", 0o755, (0, 0)),
        ))
    )
    base_blob = gzip.compress(base_raw, mtime=0)
    base_digest = sha(base_blob)
    base_diff_id = sha(base_raw)

    def pull(self, layers_dir, os_name, arch):
        path = layers_dir / base_digest.removeprefix("sha256:")
        path.write_bytes(base_blob)
        return [
            OCILayer(GZIP, base_digest, len(base_blob), str(path))
        ], {
            "architecture": arch,
            "os": os_name,
            "config": {"Env": [], "WorkingDir": "/"},
            "rootfs": {"type": "layers", "diff_ids": [base_diff_id]},
            "history": [
                {"created_by": "base", "empty_layer": False},
            ],
        }

    monkeypatch.setattr(ImageBuilder, "_pull_base_image", pull)
    monkeypatch.setattr(stages, "resolve_stage", resolver)


def config(tmp_path, **overrides):
    context = tmp_path / "context"
    context.mkdir(exist_ok=True)
    (context / "app.py").write_text("print('app')\n")
    values = {
        "tag": "example/test:latest",
        "base_image": "python:3.11-slim",
        "context_dir": str(context),
        "output_dir": str(tmp_path / "output"),
        "use_cache": False,
        "target": "final",
        "stages": [
            StageConfig(
                "tools", f"ghcr.io/acme/tools@{INDEX_DIGEST}"
            )
        ],
        "copy_from": [
            CopyFromConfig("tools", "/bin/uv", "/usr/local/bin/", owner="12:34", mode="0755")
        ],
    }
    values.update(overrides)
    return BuildConfig(**values)


def read_tar(layer):
    with tarfile.open(layer.tar_path, "r:") as source:
        return [(item.name, item) for item in source]


def test_copy_layer_order_history_diffid_owner_and_mode(tmp_path, monkeypatch):
    raw = archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o700, (1000, 1001)))
    image = stage_image(tmp_path, raw)
    install_images(monkeypatch, tmp_path, lambda *args, **kwargs: image)

    cfg = config(tmp_path, include_deps=True)

    def dependency(self, layers_dir, **kwargs):
        content = archive(("app/dependency.py", tarfile.REGTYPE, b"x", 0o644, (0, 0)))
        digest = sha(content)
        path = layers_dir / digest.removeprefix("sha256:")
        path.write_bytes(content)
        return OCILayer(UNCOMPRESSED, digest, len(content), str(path))

    monkeypatch.setattr(ImageBuilder, "_create_deps_layer", dependency)
    builder = ImageBuilder(cfg)
    builder.build()

    assert len(builder.layers) == 4
    copy_layer = builder.layers[-2]
    members = dict(read_tar(copy_layer))
    assert "usr/local/bin/uv" in members
    assert members["usr/local/bin/uv"].mode == 0o755
    assert (members["usr/local/bin/uv"].uid, members["usr/local/bin/uv"].gid) == (12, 34)
    assert members["usr/local/bin/uv"].uname == members["usr/local/bin/uv"].gname == ""

    image_config = json.loads(
        (Path(cfg.output_dir) / "blobs" / "sha256"
         / builder.config_digest.removeprefix("sha256:")).read_text()
    )
    assert image_config["rootfs"]["diff_ids"][1:] == [
        layer.digest for layer in builder.layers[1:]
    ]
    assert sha(Path(copy_layer.tar_path).read_bytes()) == copy_layer.digest
    copy_history = [
        entry for entry in image_config["history"]
        if entry.get("created_by", "").startswith("pycontainer copy_from ")
    ]
    assert len(copy_history) == 1
    assert len([
        entry for entry in image_config["history"]
        if not entry.get("empty_layer")
    ]) == len(builder.layers)


def test_all_copy_mappings_flow_through_builder(tmp_path, monkeypatch):
    raw = archive(
        ("bin/tool", tarfile.REGTYPE, b"tool", 0o755, (7, 8)),
        ("app", tarfile.DIRTYPE, "", 0o750, (9, 10)),
        ("app/a.txt", tarfile.REGTYPE, b"a", 0o600, (9, 10)),
        ("app/b.bin", tarfile.REGTYPE, b"b", 0o640, (9, 10)),
        ("app/link", tarfile.SYMTYPE, "a.txt", 0o777, (9, 10)),
    )
    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(tmp_path, raw),
    )
    cfg = config(
        tmp_path,
        copy_from=[
            CopyFromConfig("tools", "/bin/tool", "/usr/bin/"),
            CopyFromConfig("tools", "/bin/tool", "/usr/local/bin/renamed"),
            CopyFromConfig("tools", "/app", "/srv/"),
            CopyFromConfig("tools", "/app/", "/opt/"),
            CopyFromConfig("tools", "/app/*.txt", "/docs/"),
        ],
    )
    builder = ImageBuilder(cfg)
    builder.build()
    names = [name for name, _ in read_tar(builder.layers[-2])]
    assert names == [
        "usr/bin",
        "usr/bin/tool",
        "usr/local/bin",
        "usr/local/bin/renamed",
        "srv",
        "srv/app",
        "srv/app/a.txt",
        "srv/app/b.bin",
        "srv/app/link",
        "opt",
        "opt/a.txt",
        "opt/b.bin",
        "opt/link",
        "docs",
        "docs/a.txt",
    ]


def test_required_trust_rejects_stage_from_other_repository(tmp_path, monkeypatch):
    from pycontainer.base_trust import TrustVerificationError

    def resolve(stage, platform, layers_dir, client, trust_policy=None):
        pytest.fail("stage must not resolve without trust verification")

    install_images(monkeypatch, tmp_path, resolve)
    policy = {
        "provider": "cosign",
        "repository": "docker.io/library/python",
        "identity": "builder@example.com",
        "issuer": "https://issuer.example",
    }
    with pytest.raises(TrustVerificationError, match="'tools' repository does not match"):
        ImageBuilder(config(tmp_path, base_image_trust=policy)).build()


def test_copy_cache_key_tracks_lower_parent_directories(tmp_path, monkeypatch):
    raw = archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))

    def resolve(stage, platform, layers_dir, client, trust_policy=None):
        return stage_image(layers_dir, raw)

    common = dict(use_cache=True, cache_dir=str(tmp_path / "cache"))
    install_images(monkeypatch, tmp_path, resolve)
    first = ImageBuilder(config(tmp_path, **common))
    first.build()
    assert [name for name, _ in read_tar(first.layers[-2])] == [
        "usr/local/bin", "usr/local/bin/uv"
    ]

    install_images(
        monkeypatch, tmp_path, resolve,
        base_members=(("usr", tarfile.DIRTYPE, "", 0o755, (0, 0)),),
    )
    second = ImageBuilder(config(tmp_path, output_dir=str(tmp_path / "output-2"), **common))
    second.build()
    assert [name for name, _ in read_tar(second.layers[-2])] == [
        "usr/local", "usr/local/bin", "usr/local/bin/uv"
    ]


def test_copy_layer_is_deterministic_and_cache_is_stage_manifest_sensitive(
    tmp_path, monkeypatch
):
    raw = archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (1, 2)))
    selected = {"digest": INDEX_DIGEST}

    def resolve(stage, platform, layers_dir, client, trust_policy=None):
        return stage_image(
            layers_dir, raw, digest=selected["digest"]
        )

    install_images(monkeypatch, tmp_path, resolve)
    common = dict(use_cache=True, cache_dir=str(tmp_path / "cache"))
    first = ImageBuilder(config(tmp_path, **common))
    first.build()
    digest = first.layers[-2].digest

    second_cfg = config(
        tmp_path, output_dir=str(tmp_path / "output-2"), **common
    )
    second = ImageBuilder(second_cfg)
    second.build()
    assert second.layers[-2].digest == digest

    selected["digest"] = "sha256:" + "b" * 64
    third_cfg = config(
        tmp_path, output_dir=str(tmp_path / "output-3"), **common
    )
    third = ImageBuilder(third_cfg)
    third.build()
    assert third.layers[-2].digest == digest

    cache_entries = json.loads((tmp_path / "cache" / "index.json").read_text())
    assert len(cache_entries) >= 3


def test_multi_platform_copy_cache_keys_include_resolved_manifest(
    tmp_path, monkeypatch
):
    calls = []
    raw = archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))

    def resolve(stage, platform, layers_dir, client, trust_policy=None):
        arch = platform.rsplit("/", 1)[-1]
        calls.append((platform, arch))
        return stage_image(layers_dir, raw, arch=arch)

    install_images(monkeypatch, tmp_path, resolve)
    writes = []
    original = ImageBuilder._write_copy_layer

    def write(self, *args, **kwargs):
        writes.append(self._target_platform)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ImageBuilder, "_write_copy_layer", write)
    cfg = config(
        tmp_path,
        platform="linux/amd64,linux/arm64",
        use_cache=True,
        cache_dir=str(tmp_path / "cache"),
    )
    first = ImageBuilder(cfg)
    first.build()
    assert calls == [("linux/amd64", "amd64"), ("linux/arm64", "arm64")]
    assert writes == ["linux/amd64", "linux/arm64"]
    assert len(first.platform_images) == 2

    calls.clear()
    second = ImageBuilder(
        config(
            tmp_path,
            platform="linux/amd64,linux/arm64",
            output_dir=str(tmp_path / "second"),
            use_cache=True,
            cache_dir=str(tmp_path / "cache"),
        )
    )
    second.build()
    assert calls == [("linux/amd64", "amd64"), ("linux/arm64", "arm64")]
    assert writes == ["linux/amd64", "linux/arm64"]


@pytest.mark.parametrize(
    ("base_name", "base_kind", "target", "message"),
    [
        ("opt/tool", tarfile.SYMTYPE, "/opt/tool/uv", "beneath symlink"),
        ("usr/local/bin", tarfile.REGTYPE, "/usr/local/bin/uv", "non-directory"),
        ("usr/local/bin/uv", tarfile.DIRTYPE, "/usr/local/bin/uv", "changes existing type"),
    ],
)
def test_copy_rejects_unsafe_or_conflicting_destinations(
    tmp_path, monkeypatch, base_name, base_kind, target, message
):
    base_raw = archive(
        (base_name, base_kind, "target" if base_kind == tarfile.SYMTYPE else b"x", 0o755, (0, 0))
    )
    base_blob = gzip.compress(base_raw, mtime=0)

    def pull(self, layers_dir, os_name, arch):
        path = layers_dir / sha(base_blob).removeprefix("sha256:")
        path.write_bytes(base_blob)
        return [OCILayer(GZIP, sha(base_blob), len(base_blob), str(path))], {
            "os": os_name,
            "architecture": arch,
            "rootfs": {"diff_ids": [sha(base_raw)]},
            "config": {"Env": []},
            "history": [],
        }

    monkeypatch.setattr(ImageBuilder, "_pull_base_image", pull)
    monkeypatch.setattr(
        stages,
        "resolve_stage",
        lambda *args, **kwargs: stage_image(
            tmp_path, archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))
        ),
    )
    cfg = config(
        tmp_path,
        copy_from=[CopyFromConfig("tools", "/bin/uv", target)],
    )
    with pytest.raises(StageError, match=message):
        ImageBuilder(cfg).build()


def test_squash_includes_copy_layer_and_replaces_builder_history(tmp_path, monkeypatch):
    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(
            tmp_path, archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))
        ),
    )
    cfg = config(tmp_path, squash=True)
    builder = ImageBuilder(cfg)
    builder.build()
    assert len(builder.layers) == 2
    image_config = json.loads(
        (Path(cfg.output_dir) / "blobs" / "sha256"
         / builder.config_digest.removeprefix("sha256:")).read_text()
    )
    non_empty = [item for item in image_config["history"] if not item.get("empty_layer")]
    assert len(non_empty) == len(builder.layers)
    assert non_empty[-1]["created_by"] == "pycontainer-build --squash"
    assert "Copy sources:" in non_empty[-1]["comment"]
    assert image_config["rootfs"]["diff_ids"] == [
        sha(gzip.decompress(Path(builder.layers[0].tar_path).read_bytes())),
        builder.layers[1].digest,
    ]


def test_preview_lists_stage_plan_without_resolving_stage(tmp_path, monkeypatch):
    cfg = config(tmp_path, use_cache=False)
    layout = tmp_path / "baseline"
    raw = archive(("app/app.py", tarfile.REGTYPE, b"old", 0o644, (0, 0)))
    from test_layer_inspect import Image

    Image(layout).image([raw])
    monkeypatch.setattr(
        stages, "resolve_stage",
        lambda *_args, **_kwargs: pytest.fail("preview pulled a stage"),
    )
    result = preview_image(cfg, f"oci:{layout}")
    assert result["plan"]["stages"] == [
        {"name": "tools", "digest": INDEX_DIGEST}
    ]
    assert result["plan"]["copyFrom"][0]["src"] == "/bin/uv"
    assert result["components"]["stage copy"] == {
        "status": "unknown",
        "reason": "stage copy (not previewed)",
    }


def test_preview_identifies_application_layer_after_stage_copy(tmp_path, monkeypatch):
    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(
            tmp_path, archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))
        ),
    )
    cfg = config(tmp_path)
    builder = ImageBuilder(cfg)
    builder.build()

    result = preview_image(cfg, f"oci:{cfg.output_dir}")

    assert result["provenance"]["level"] == "exact"
    assert result["baseline"]["appLayerIndex"] == len(builder.layers)
    assert result["baseline"]["appLayerDiffId"] == builder.layers[-1].digest


def test_dry_run_lists_stage_copies_without_registry_cache_or_output_mutation(
    tmp_path, monkeypatch, capsys
):
    output = tmp_path / "output"
    output.mkdir()
    sentinel = output / "sentinel"
    sentinel.write_text("unchanged")
    monkeypatch.setattr(
        stages, "resolve_stage",
        lambda *_args, **_kwargs: pytest.fail("dry-run resolved a stage"),
    )
    cfg = config(tmp_path, dry_run=True, output_dir=str(output), use_cache=True)
    monkeypatch.setattr(
        ImageBuilder,
        "_registry_client",
        lambda *_args, **_kwargs: pytest.fail("dry-run opened a registry client"),
    )

    ImageBuilder(cfg).build()

    plan = capsys.readouterr().out
    assert "Stages:" in plan
    assert INDEX_DIGEST in plan
    assert "/bin/uv -> /usr/local/bin/" in plan
    assert sentinel.read_text() == "unchanged"


def test_stage_diagnostics_report_no_match_and_nearest_paths(
    tmp_path, monkeypatch
):
    raw = archive(
        ("bin", tarfile.DIRTYPE, "", 0o755, (0, 0)),
        ("bin/uv-python", tarfile.REGTYPE, b"uv", 0o755, (0, 0)),
        ("bin/other", tarfile.REGTYPE, b"other", 0o755, (0, 0)),
    )
    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(tmp_path, raw),
    )
    builder = ImageBuilder(
        config(
            tmp_path,
            copy_from=[CopyFromConfig("tools", "/bin/uv", "/usr/local/bin/")],
        ),
        stage_diagnostics_mode="on-failure",
    )

    with pytest.raises(StageError):
        try:
            builder.build()
        except BaseException as error:
            builder.stage_diagnostics.fail(error)
            raise

    report = builder.stage_diagnostics.to_dict()
    stage = report["stages"][0]
    assert stage["status"] == "resolved"
    assert stage["view"] == "available"
    assert stage["copyFrom"] == [{
        "index": 0,
        "src": "/bin/uv",
        "dest": "/usr/local/bin/",
        "status": "no-match",
        "nearestPaths": ["/bin/uv-python", "/bin", "/bin/other"],
    }]
    assert report["finalImage"]["status"] == "not reached"
    assert not list((tmp_path / "output").rglob("pycontainer-stage-*"))


def test_stage_diagnostics_ctrl_c_prompt_cleans_spool(
    tmp_path, monkeypatch, capsys
):
    from pycontainer import cli

    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(
            tmp_path,
            archive(("bin/other", tarfile.REGTYPE, b"other", 0o755, (0, 0))),
        ),
    )
    builder = ImageBuilder(
        config(tmp_path),
        stage_diagnostics_mode="on-failure",
    )
    with pytest.raises(StageError):
        try:
            builder.build()
        except BaseException as error:
            builder.stage_diagnostics.fail(error)
            raise

    class InterruptedInput:
        @staticmethod
        def isatty():
            return True

        @staticmethod
        def readline():
            raise KeyboardInterrupt

    monkeypatch.setattr(sys, "stdin", InterruptedInput())
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    with pytest.raises(SystemExit) as raised:
        cli._render_stage_diagnostics(builder, None)

    assert raised.value.code == 130
    assert not list((tmp_path / "output").rglob("pycontainer-stage-*"))
    assert "Stage diagnostics: build failed" in capsys.readouterr().err


def test_stage_diagnostics_always_reports_successful_final_filesystem(
    tmp_path, monkeypatch
):
    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(
            tmp_path, archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))
        ),
    )
    builder = ImageBuilder(
        config(tmp_path),
        stage_diagnostics_mode="always",
    )

    builder.build()
    builder.stage_diagnostics.succeed()

    report = builder.stage_diagnostics.to_dict()
    assert report["status"] == "succeeded"
    assert report["stages"][0]["copyFrom"][0]["status"] == "copied"
    assert report["finalImage"]["status"] == "written"
    assert report["finalImage"]["platforms"][0]["status"] == "available"
    assert "content" not in json.dumps(report).lower()
    assert builder.stage_diagnostics.final_views()["linux/amd64"].lookup(
        "usr/local/bin/uv"
    )


def test_stage_diagnostics_marks_lower_destination_conflict(
    tmp_path, monkeypatch
):
    raw = archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))
    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(tmp_path, raw),
        base_members=(("usr/local/bin", tarfile.REGTYPE, b"not-a-dir", 0o644, (0, 0)),),
    )
    builder = ImageBuilder(
        config(tmp_path),
        stage_diagnostics_mode="on-failure",
    )

    with pytest.raises(StageError):
        builder.build()

    assert builder.stage_diagnostics.to_dict()["stages"][0]["copyFrom"][0][
        "status"
    ] == "conflict"


def test_stage_diagnostics_marks_trust_mismatch_as_failed_resolution(
    tmp_path, monkeypatch
):
    install_images(
        monkeypatch,
        tmp_path,
        lambda *_args, **_kwargs: pytest.fail("resolution must not run"),
    )
    policy = {
        "provider": "cosign",
        "repository": "docker.io/library/python",
        "identity": "builder@example.com",
        "issuer": "https://issuer.example",
    }
    builder = ImageBuilder(
        config(tmp_path, base_image_trust=policy),
        stage_diagnostics_mode="on-failure",
    )

    with pytest.raises(Exception, match="repository does not match"):
        try:
            builder.build()
        except BaseException as error:
            builder.stage_diagnostics.fail(error)
            raise

    assert builder.stage_diagnostics.to_dict()["stages"][0]["status"] == "failed"


def test_stage_diagnostics_marks_layout_write_failure(tmp_path, monkeypatch):
    from pycontainer import builder as builder_module

    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(
            tmp_path, archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))
        ),
    )
    builder = ImageBuilder(
        config(tmp_path),
        stage_diagnostics_mode="on-failure",
    )
    original = builder_module._atomic_write_bytes

    def fail_layout(path, data):
        if Path(path).name == "index.json":
            raise OSError("layout write failed")
        return original(path, data)

    monkeypatch.setattr(builder_module, "_atomic_write_bytes", fail_layout)
    with pytest.raises(OSError, match="layout write failed"):
        try:
            builder.build()
        except BaseException as error:
            builder.stage_diagnostics.fail(error)
            raise

    assert builder.stage_diagnostics.to_dict()["finalImage"]["status"] == "failed"


class _ScriptedTTY(io.StringIO):
    def isatty(self):
        return True


def _browse(monkeypatch, builder, script, debug_dir=None):
    from pycontainer import cli

    monkeypatch.setattr(sys, "stdin", _ScriptedTTY(script))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    cli._render_stage_diagnostics(builder, debug_dir)


def test_stage_diagnostics_scope_each_matrix_child(tmp_path, monkeypatch, capsys):
    from pycontainer import python_matrix

    images = iter([
        archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0))),
        archive(("bin/other", tarfile.REGTYPE, b"other", 0o755, (0, 0))),
    ])
    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(tmp_path, next(images)),
    )
    monkeypatch.setattr(python_matrix, "verify_python_version", lambda *args: None)
    builder = ImageBuilder(
        config(tmp_path, python_versions=["3.11", "3.12"]),
        stage_diagnostics_mode="on-failure",
    )

    with pytest.raises(StageError, match="matched nothing"):
        try:
            builder.build()
        except BaseException as error:
            builder.stage_diagnostics.fail(error)
            raise

    report = builder.stage_diagnostics.to_dict()
    assert report["status"] == "failed"
    assert "stages" not in report and "finalImage" not in report
    first, second = report["variants"]
    assert (first["python"], first["status"], first["failure"]) == (
        "3.11", "succeeded", None
    )
    assert first["stages"][0]["copyFrom"][0]["status"] == "copied"
    assert first["finalImage"]["status"] == "written"
    assert (second["python"], second["status"]) == ("3.12", "failed")
    assert "matched nothing" in second["failure"]["message"]
    assert second["stages"][0]["copyFrom"][0]["status"] == "no-match"
    assert second["finalImage"]["status"] == "not reached"

    commands = [
        "stages", "use tools", "use py3.11/tools", "ls /bin", "use py3.12/tools",
        "ls /bin", "use py3.12/final", "use py3.11/final", "stat /usr/local/bin/uv",
    ]
    _browse(monkeypatch, builder, "\n".join([*commands, "exit"]) + "\n")
    captured = capsys.readouterr()
    assert "  python 3.11: succeeded" in captured.err
    assert "  python 3.12: failed" in captured.err
    responses = captured.out.split("stage> ")[1:]
    stages_listing, unknown, _, first_ls, _, second_ls, unreached, final, stat = responses[:9]
    assert "py3.11/tools linux/amd64" in stages_listing
    assert "py3.11/final\n" in stages_listing
    assert "py3.12/final (not reached)" in stages_listing
    assert unknown == "unknown stage 'tools'\n"
    assert first_ls == "/bin/uv\n"
    assert second_ls == "/bin/other\n"
    assert unreached == "py3.12/final is not reached\n"
    assert final == "selected py3.11/final\n"
    assert json.loads(stat)["path"] == "/usr/local/bin/uv"


def test_stage_diagnostics_never_expose_xattr_values(tmp_path, monkeypatch, capsys):
    secret = "xattr-secret-value"
    install_images(
        monkeypatch,
        tmp_path,
        lambda *args, **kwargs: stage_image(
            tmp_path, archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))
        ),
        base_members=(
            ("usr", tarfile.DIRTYPE, "", 0o755, (0, 0)),
            ("usr/local", tarfile.DIRTYPE, "", 0o755, (0, 0)),
            ("etc", tarfile.DIRTYPE, "", 0o755, (0, 0)),
            ("etc/creds", tarfile.REGTYPE, b"c", 0o600, (0, 0),
             {"SCHILY.xattr.user.token": secret}),
        ),
    )
    builder = ImageBuilder(config(tmp_path), stage_diagnostics_mode="always")
    builder.build()
    builder.stage_diagnostics.succeed()

    _browse(
        monkeypatch, builder,
        "use final\nstat /etc/creds\nuse tools\nstat /bin/uv\nexit\n",
        debug_dir=tmp_path / "debug",
    )

    captured = capsys.readouterr()
    report = (tmp_path / "debug" / "stage-report.json").read_text(encoding="utf-8")
    assert secret not in captured.out + captured.err + report
    final_stat, stage_stat = [
        json.loads(line.removeprefix("stage> "))
        for line in captured.out.splitlines()
        if line.removeprefix("stage> ").startswith("{")
    ]
    assert final_stat == {
        "path": "/etc/creds", "type": "file", "mode": "0600", "uid": 0, "gid": 0,
        "size": 1, "layer": 1, "xattrNames": ["user.token"],
    }
    assert set(stage_stat) == {"path", "type", "mode", "uid", "gid", "size"}


def _exit_scenario(name, tmp_path, monkeypatch):
    from pycontainer import builder as builder_module

    uv = archive(("bin/uv", tarfile.REGTYPE, b"uv", 0o755, (0, 0)))
    def resolver(*args, **kwargs):
        return stage_image(tmp_path, uv)

    base_members = None
    overrides = {}
    if name == "stage-resolution":
        def resolver(*args, **kwargs):
            raise StageError("stage resolution failed")
    elif name == "trust-mismatch":
        overrides["base_image_trust"] = {
            "provider": "cosign",
            "repository": "docker.io/library/python",
            "identity": "builder@example.com",
            "issuer": "https://issuer.example",
        }
    elif name == "no-match":
        other = archive(("bin/other", tarfile.REGTYPE, b"o", 0o755, (0, 0)))

        def resolver(*args, **kwargs):
            return stage_image(tmp_path, other)
    elif name == "conflict":
        base_members = (("usr/local/bin", tarfile.REGTYPE, b"x", 0o644, (0, 0)),)
    elif name == "layout-write":
        original = builder_module._atomic_write_bytes

        def fail_layout(path, data):
            if Path(path).name == "index.json":
                raise OSError("layout write failed")
            return original(path, data)

        monkeypatch.setattr(builder_module, "_atomic_write_bytes", fail_layout)
    install_images(monkeypatch, tmp_path, resolver, base_members=base_members)
    return overrides


@pytest.mark.parametrize("scenario", [
    "success", "stage-resolution", "trust-mismatch", "no-match", "conflict",
    "layout-write",
])
def test_debug_stages_preserve_build_exit_status(
    scenario, tmp_path, monkeypatch, capsys
):
    from pycontainer import cli

    overrides = _exit_scenario(scenario, tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli, "ImageBuilder",
        lambda _cfg, **options: ImageBuilder(
            config(tmp_path, **overrides),
            stage_diagnostics_mode=options.get("stage_diagnostics_mode"),
        ),
    )

    def exit_status(*extra):
        monkeypatch.setattr(sys, "argv", ["pycontainer", "build", "--tag", "demo:local", *extra])
        try:
            cli.main()
        except SystemExit as exit:
            return exit.code
        except (OSError, RuntimeError, ValueError) as error:
            return type(error), str(error)
        return 0

    plain = exit_status()
    assert "Stage diagnostics" not in capsys.readouterr().err
    debug = exit_status("--debug-stages")
    debug_err = capsys.readouterr().err

    assert plain == debug
    assert (plain == 0) == (scenario == "success")
    assert ("Stage diagnostics: build failed" in debug_err) == (scenario != "success")
