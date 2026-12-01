"""Windows image build targets are rejected before any build side effect (#247)."""
import json
import socket
import sys

import pytest

from pycontainer import builder, cli
from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig
from pycontainer.effective_config import resolve_settings

WINDOWS_ERROR = "Windows image build targets are not supported"
WINDOWS_TARGETS = [
    "windows/amd64",
    "Windows/amd64",
    "WINDOWS/arm64",
    "windows/arm64/v8",
    "linux/amd64,windows/amd64",
    "windows/amd64,linux/arm64",
]


def _forbidden(*args, **kwargs):
    pytest.fail("a rejected Windows target must not reach cache, history, network or output")


@pytest.fixture
def sentinels(tmp_path, monkeypatch):
    """Fail on any cache, history, base pull, output lock, registry or network use."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(builder, "LayerCache", _forbidden)
    monkeypatch.setattr(builder, "BuildHistory", _forbidden)
    monkeypatch.setattr(builder, "output_directory_lock", _forbidden)
    monkeypatch.setattr(ImageBuilder, "_pull_base_image", _forbidden)
    monkeypatch.setattr(ImageBuilder, "_push_image", _forbidden)
    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    monkeypatch.setattr(socket, "create_connection", _forbidden)
    context = tmp_path / "app"
    context.mkdir()
    (context / "main.py").write_text("print('hi')\n")
    (context / "requirements.txt").write_text("")
    return context


def _config(context, **overrides):
    settings = dict(
        context_dir=str(context),
        output_dir=str(context.parent / "out"),
        cache_dir=str(context.parent / "cache"),
        history_dir=str(context.parent / "history"),
        record_history=True,
        include_paths=["main.py"],
        entrypoint=["python", "main.py"],
    )
    settings.update(overrides)
    return BuildConfig(**settings)


def _no_side_effects(context):
    for name in ("out", "cache", "history"):
        assert not (context.parent / name).exists()


@pytest.mark.parametrize("platform", WINDOWS_TARGETS)
def test_build_config_rejects_windows_targets(platform):
    with pytest.raises(ValueError, match=WINDOWS_ERROR):
        BuildConfig(platform=platform)


def test_mixed_platform_build_names_windows_target():
    with pytest.raises(ValueError) as error:
        BuildConfig(platform="linux/amd64,windows/amd64,linux/arm64")
    message = str(error.value)
    assert WINDOWS_ERROR in message
    assert "windows/amd64" in message
    assert "linux/amd64" not in message


def test_build_argument_platform_is_rejected_and_redacted():
    with pytest.raises(ValueError, match=WINDOWS_ERROR) as error:
        BuildConfig(platform="${PLATFORM}", build_args={"PLATFORM": "windows/amd64"})
    assert "windows/amd64" not in str(error.value)
    assert "<redacted>" in str(error.value)


@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64", "linux/arm/v7", "darwin/arm64", "freebsd/amd64"])
def test_non_windows_targets_are_not_rejected_by_this_policy(platform, monkeypatch):
    # Linux builds must keep working on Windows hosts; other OS policies are out of scope.
    monkeypatch.setattr(sys, "platform", "win32")
    assert BuildConfig(platform=platform).target_platforms() == [platform]


@pytest.mark.parametrize("include_deps", [False, True])
def test_mutated_config_is_rejected_before_constructor_side_effects(sentinels, include_deps):
    config = _config(sentinels, include_deps=include_deps)
    config.platform = "Windows/amd64"
    with pytest.raises(ValueError, match=WINDOWS_ERROR):
        ImageBuilder(config)
    _no_side_effects(sentinels)


@pytest.mark.parametrize("include_deps", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_mutation_after_construction_is_rejected_before_build(sentinels, monkeypatch, include_deps, dry_run):
    config = _config(sentinels, include_deps=include_deps, dry_run=dry_run, use_cache=False, record_history=False)
    image_builder = ImageBuilder(config)
    monkeypatch.setattr(ImageBuilder, "_show_build_plan", _forbidden)
    image_builder.config.platform = "linux/amd64,windows/amd64"
    with pytest.raises(ValueError, match=WINDOWS_ERROR):
        image_builder.build()
    _no_side_effects(sentinels)


@pytest.mark.parametrize("sign", [False, True])
def test_mutation_before_push_is_rejected(sentinels, monkeypatch, sign):
    signing = (
        {"sign_provider": "cosign", "sign_key": "key", "sign_verify_key": "public-key"}
        if sign else {}
    )
    config = _config(sentinels, use_cache=False, record_history=False, sign=sign, **signing)
    image_builder = ImageBuilder(config)
    image_builder.manifest_digest = "sha256:" + "0" * 64
    image_builder.config.platform = "windows/amd64"
    monkeypatch.setattr(builder, "create_signer", _forbidden)
    with pytest.raises(ValueError, match=WINDOWS_ERROR):
        image_builder.push("registry.example/app:1")
    _no_side_effects(sentinels)


def test_unbuilt_push_reports_windows_target_first(sentinels):
    image_builder = ImageBuilder(_config(sentinels, use_cache=False, record_history=False))
    image_builder.config.platform = "windows/amd64"
    with pytest.raises(ValueError, match=WINDOWS_ERROR):
        image_builder.push("registry.example/app:1")
    _no_side_effects(sentinels)


def _run(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["pycontainer", *argv])
    try:
        cli.main()
    except SystemExit as exit_:
        return exit_.code
    return 0


@pytest.mark.parametrize("extra", [[], ["--dry-run"], ["--include-deps"]])
def test_cli_build_rejects_windows_platform(sentinels, monkeypatch, capsys, extra):
    monkeypatch.setattr(cli, "ImageBuilder", _forbidden)
    argv = ["build", "--context", str(sentinels), "--platform", "windows/amd64", *extra]
    assert _run(monkeypatch, argv) == 2
    assert WINDOWS_ERROR in capsys.readouterr().err
    _no_side_effects(sentinels)


def test_toml_platform_is_rejected_by_build_and_validate_config(sentinels, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ImageBuilder", _forbidden)
    path = sentinels / "pycontainer.toml"
    path.write_text('[build]\nplatform = "windows/amd64"\n')
    assert _run(monkeypatch, ["build", "--config", str(path), "--context", str(sentinels)]) == 2
    assert WINDOWS_ERROR in capsys.readouterr().err
    assert _run(monkeypatch, ["validate", "config", str(path), "--context", str(sentinels)]) == 2
    err = capsys.readouterr().err
    assert "platform:" in err and WINDOWS_ERROR in err


def test_validate_config_attributes_cli_platform(sentinels):
    with pytest.raises(ValueError) as error:
        resolve_settings({}, {"platform": "linux/arm64,WINDOWS/amd64", "context_dir": str(sentinels)}, None)
    assert f"CLI option --platform: {WINDOWS_ERROR}" in str(error.value)


@pytest.mark.parametrize("command", ["skaffold-build", "tilt-build"])
def test_devloop_commands_reject_windows_platform(sentinels, monkeypatch, capsys, command):
    monkeypatch.setattr(cli, "ImageBuilder", _forbidden)
    if command == "skaffold-build":
        monkeypatch.setenv("IMAGE", "localhost:5000/a:1")
        monkeypatch.setenv("BUILD_CONTEXT", str(sentinels))
        monkeypatch.setenv("PUSH_IMAGE", "true")
        monkeypatch.setenv("PLATFORMS", "windows/amd64")
        extra = []
    else:
        monkeypatch.setenv("EXPECTED_REF", "localhost:5000/a:1")
        extra = ["--context", str(sentinels), "--platform", "windows/amd64"]
    assert _run(monkeypatch, [command, "--no-progress", *extra]) == 2
    assert WINDOWS_ERROR in capsys.readouterr().err


def test_existing_windows_layout_can_still_be_inspected(tmp_path, monkeypatch, capsys):
    import hashlib

    layout = tmp_path / "layout"
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    def blob(data, media_type):
        if isinstance(data, dict):
            data = json.dumps(data, sort_keys=True).encode()
        digest = hashlib.sha256(data).hexdigest()
        (blobs / digest).write_bytes(data)
        return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(data)}

    layer = blob(b"synthetic layer", "application/vnd.oci.image.layer.v1.tar")
    config = blob(
        {
            "architecture": "amd64", "os": "windows",
            "config": {"User": "ContainerUser", "Entrypoint": ["python"]},
            "rootfs": {"type": "layers", "diff_ids": [layer["digest"]]},
        },
        "application/vnd.oci.image.config.v1+json",
    )
    manifest = blob(
        {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
         "config": config, "layers": [layer]},
        "application/vnd.oci.image.manifest.v1+json",
    )
    manifest["platform"] = {"os": "windows", "architecture": "amd64"}
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    (layout / "index.json").write_text(json.dumps(
        {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [manifest]}
    ))
    toml = tmp_path / "pycontainer.toml"
    toml.write_text('[build]\nplatform = "windows/amd64"\n')
    monkeypatch.setattr(socket.socket, "connect", _forbidden)

    code = _run(monkeypatch, [
        "validate", "image", "--output", str(layout), "--platform", "windows/amd64",
        "--config", str(toml), "--format", "json", "--fail-on", "error",
    ])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert WINDOWS_ERROR not in captured.err
    assert json.loads(captured.out)["image"]["digest"] == manifest["digest"]
