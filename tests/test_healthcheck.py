"""Docker-compatible image health-check metadata ([build.healthcheck], #163)."""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig
from pycontainer.config_loader import config_from_file
from pycontainer.effective_config import ConfigValidationError, resolve_build_config
from pycontainer.healthcheck import (
    MAX_DURATION_MS,
    MAX_RETRIES,
    docker_healthcheck,
    validate_healthcheck,
)
from pycontainer.oci import build_config_json

NS_PER_MS = 1_000_000
BASE_HEALTHCHECK = {
    "Test": ["CMD-SHELL", "curl -f http://localhost/"],
    "Interval": 30 * 10**9,
    "Retries": 7,
    "X-Vendor": "kept verbatim",
}
BASE = {
    "architecture": "amd64",
    "os": "linux",
    "config": {"Env": [], "WorkingDir": "/", "Healthcheck": BASE_HEALTHCHECK},
    "rootfs": {"type": "layers", "diff_ids": []},
}
EXEC = {"mode": "exec", "command": ["python", "-c", "print(1)"]}


def _cfg(**kwargs):
    return build_config_json("amd64", "linux", {}, "/app", ["python"], [], **kwargs)


def test_absent_setting_preserves_nonstandard_base_object_and_adds_nothing():
    assert _cfg(base_config=BASE)["config"]["Healthcheck"] == BASE_HEALTHCHECK
    no_base_key = deepcopy(BASE)
    del no_base_key["config"]["Healthcheck"]
    assert "Healthcheck" not in _cfg(base_config=no_base_key)["config"]
    assert "Healthcheck" not in _cfg()["config"]


def test_absent_setting_leaves_config_bytes_unchanged():
    before = json.dumps(_cfg(base_config=BASE, stop_signal="SIGTERM"))
    after = json.dumps(_cfg(base_config=BASE, stop_signal="SIGTERM", healthcheck=None))
    assert before == after


def test_none_mode_replaces_base_with_exact_disabled_object():
    result = _cfg(base_config=BASE, healthcheck={"mode": "none"})
    assert result["config"]["Healthcheck"] == {"Test": ["NONE"]}
    assert BASE["config"]["Healthcheck"] == BASE_HEALTHCHECK


def test_exec_replaces_whole_base_object_without_inheriting_timing():
    result = _cfg(base_config=BASE, healthcheck=EXEC)
    assert result["config"]["Healthcheck"] == {"Test": ["CMD", "python", "-c", "print(1)"]}


def test_exec_serializes_explicit_fields_in_nanoseconds_in_fixed_order():
    settings = validate_healthcheck({
        "retries": 3, "start-period-ms": 500, "timeout-ms": 2000,
        "interval-ms": 1000, "command": ["/bin/check", ""], "mode": "exec",
    })
    result = _cfg(healthcheck=settings)["config"]["Healthcheck"]
    assert json.dumps(result) == json.dumps({
        "Test": ["CMD", "/bin/check", ""],
        "Interval": 1000 * NS_PER_MS,
        "Timeout": 2000 * NS_PER_MS,
        "StartPeriod": 500 * NS_PER_MS,
        "Retries": 3,
    })


def test_equivalent_reordered_inputs_normalize_identically():
    first = validate_healthcheck({"mode": "exec", "command": ["c"], "interval_ms": 5, "retries": 2})
    second = validate_healthcheck({"retries": 2, "interval-ms": 5, "command": ["c"], "mode": "exec"})
    assert first == second
    assert json.dumps(docker_healthcheck(first)) == json.dumps(docker_healthcheck(second))


def test_boundaries_are_accepted():
    settings = validate_healthcheck({
        "mode": "exec", "command": ["c"], "interval-ms": MAX_DURATION_MS,
        "timeout-ms": 1, "start-period-ms": MAX_DURATION_MS, "retries": MAX_RETRIES,
    })
    hc = docker_healthcheck(settings)
    assert hc["Interval"] == MAX_DURATION_MS * NS_PER_MS <= 2**63 - 1
    assert hc["Retries"] == 2**31 - 1


@pytest.mark.parametrize(
    "value, message",
    [
        ("exec", "table"),
        ({}, "mode"),
        ({"mode": "shell", "command": ["c"]}, "mode"),
        ({"mode": True}, "mode"),
        ({"mode": "none", "command": ["c"]}, "none"),
        ({"mode": "none", "retries": 1}, "none"),
        ({"mode": "exec"}, "command"),
        ({"mode": "exec", "command": []}, "command"),
        ({"mode": "exec", "command": "curl -f"}, "command"),
        ({"mode": "exec", "command": ["", "x"]}, "command"),
        ({"mode": "exec", "command": ["c", 1]}, "command"),
        ({"mode": "exec", "command": ["c\x00"]}, "NUL"),
        ({"mode": "exec", "command": ["c", "a\x00b"]}, "NUL"),
        ({"mode": "exec", "command": ["c"], "interval-ms": 0}, "interval-ms"),
        ({"mode": "exec", "command": ["c"], "timeout-ms": -1}, "timeout-ms"),
        ({"mode": "exec", "command": ["c"], "timeout-ms": 1.5}, "timeout-ms"),
        ({"mode": "exec", "command": ["c"], "start-period-ms": True}, "start-period-ms"),
        ({"mode": "exec", "command": ["c"], "interval-ms": MAX_DURATION_MS + 1}, "interval-ms"),
        ({"mode": "exec", "command": ["c"], "retries": 0}, "retries"),
        ({"mode": "exec", "command": ["c"], "retries": MAX_RETRIES + 1}, "retries"),
        ({"mode": "exec", "command": ["c"], "retries": False}, "retries"),
        ({"mode": "exec", "command": ["c"], "interval": 5}, "Unknown"),
        ({"mode": "exec", "command": ["c"], "start-interval-ms": 5}, "Unknown"),
        ({"mode": "exec", "command": ["c"], "retries": 1, 3: 1}, "keys"),
        ({"mode": "exec", "command": ["c"], "interval-ms": 1, "interval_ms": 1}, "same setting"),
    ],
)
def test_invalid_settings_are_rejected(value, message):
    with pytest.raises(ValueError, match=message):
        validate_healthcheck(value)
    with pytest.raises(ValueError, match="healthcheck"):
        BuildConfig(healthcheck=value)


def test_direct_api_stores_normalized_settings():
    cfg = BuildConfig(healthcheck={"interval-ms": 10, "command": ["c"], "mode": "exec"})
    assert cfg.healthcheck == {"mode": "exec", "command": ["c"], "interval_ms": 10}
    assert BuildConfig().healthcheck is None


@pytest.mark.parametrize(
    "path_name, header",
    [("pycontainer.toml", "[build.healthcheck]"), ("pyproject.toml", "[tool.pycontainer.healthcheck]")],
)
def test_both_toml_paths_and_whole_table_override(tmp_path, path_name, header):
    path = tmp_path / path_name
    path.write_text(
        f'{header}\nmode = "exec"\ncommand = ["python", "-c", "0"]\n'
        "interval-ms = 1000\nretries = 2\n"
    )
    cfg = config_from_file(path)
    assert cfg.healthcheck == {
        "mode": "exec", "command": ["python", "-c", "0"], "interval_ms": 1000, "retries": 2,
    }
    resolved, _ = resolve_build_config(path, {})
    assert resolved.healthcheck == cfg.healthcheck
    # A nested override replaces the whole table; no file fields leak through.
    assert config_from_file(path, {"healthcheck": {"mode": "none"}}).healthcheck == {"mode": "none"}
    replaced = config_from_file(path, {"healthcheck": {"mode": "exec", "command": ["true"]}})
    assert replaced.healthcheck == {"mode": "exec", "command": ["true"]}


@pytest.mark.parametrize(
    "path_name, header, table",
    [
        ("pycontainer.toml", "[build.healthcheck]", "[build].healthcheck"),
        ("pyproject.toml", "[tool.pycontainer.healthcheck]", "[tool.pycontainer].healthcheck"),
    ],
)
def test_invalid_toml_settings_name_their_source(tmp_path, path_name, header, table):
    path = tmp_path / path_name
    path.write_text(f'{header}\nmode = "none"\ninterval-ms = 5\n')
    with pytest.raises(ConfigValidationError) as exc:
        resolve_build_config(path, {})
    assert str(exc.value).startswith(f"{table}: ")
    with pytest.raises(ValueError, match="healthcheck"):
        config_from_file(path)


def test_healthcheck_command_is_not_interpolated(tmp_path):
    path = tmp_path / "pycontainer.toml"
    path.write_text(
        '[build]\nbuild-args = { NAME = "value" }\n'
        '[build.healthcheck]\nmode = "exec"\ncommand = ["echo", "${NAME}"]\n'
    )
    assert config_from_file(path).healthcheck["command"] == ["echo", "${NAME}"]


def _context(tmp_path):
    context = tmp_path / "context"
    context.mkdir()
    (context / "app.py").write_text("print('hi')\n")
    return context


def _forbid_pull(*args, **kwargs):
    raise AssertionError("base image must not be pulled after invalid settings")


def test_mutated_invalid_settings_fail_before_constructor_side_effects(tmp_path, monkeypatch):
    context = _context(tmp_path)
    cfg = BuildConfig(
        context_dir=str(context), output_dir=str(tmp_path / "out"),
        cache_dir=str(tmp_path / "cache"), record_history=True,
        history_dir=str(tmp_path / "history"), healthcheck=EXEC,
    )
    cfg.healthcheck = {"mode": "exec", "command": ["c"], "retries": 0}
    with pytest.raises(ValueError, match="retries"):
        ImageBuilder(cfg)
    assert not (tmp_path / "cache").exists()
    assert not (tmp_path / "history").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_mutated_invalid_settings_fail_before_pull_lock_or_output(tmp_path, monkeypatch, dry_run):
    context = _context(tmp_path)
    monkeypatch.setattr(ImageBuilder, "_pull_base_image", _forbid_pull)
    output = tmp_path / "out"
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(output), include_paths=["app.py"],
        use_cache=False, dry_run=dry_run,
    ))
    builder.config.healthcheck = {"mode": "none", "command": ["c"]}
    with pytest.raises(ValueError, match="none"):
        builder.build()
    assert not output.exists()


def _build(tmp_path, monkeypatch, name, **kwargs):
    context = _context(tmp_path) if not (tmp_path / "context").exists() else tmp_path / "context"
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda self, layers_dir, os_name, arch: ([], {**deepcopy(BASE), "os": os_name, "architecture": arch}),
    )
    output = tmp_path / name
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(output), include_paths=["app.py"],
        use_cache=False, **kwargs,
    ))
    builder.build()
    return output, builder


def _image_configs(output: Path):
    blobs = output / "blobs" / "sha256"
    load = lambda digest: json.loads((blobs / digest.split(":", 1)[1]).read_bytes())
    pending = list(json.loads((output / "index.json").read_bytes())["manifests"])
    configs = {}
    while pending:
        descriptor = pending.pop()
        document = load(descriptor["digest"])
        if "manifests" in document:
            pending.extend(document["manifests"])
        else:
            config = load(document["config"]["digest"])
            configs[descriptor["digest"]] = config
    return list(configs.values())


def test_built_layout_writes_replacement_and_rebuilds_deterministically(tmp_path, monkeypatch):
    settings = {"mode": "exec", "command": ["c"], "retries": 2, "interval-ms": 1000}
    output, builder = _build(tmp_path, monkeypatch, "a", healthcheck=settings)
    first_digest = builder.config_digest
    (config,) = _image_configs(output)
    assert config["config"]["Healthcheck"] == {
        "Test": ["CMD", "c"], "Interval": 1000 * NS_PER_MS, "Retries": 2,
    }
    reordered = {"interval_ms": 1000, "retries": 2, "command": ["c"], "mode": "exec"}
    _, again = _build(tmp_path, monkeypatch, "b", healthcheck=reordered)
    assert again.config_digest == first_digest


def test_built_layout_without_setting_keeps_base_healthcheck(tmp_path, monkeypatch):
    output, _ = _build(tmp_path, monkeypatch, "plain")
    (config,) = _image_configs(output)
    assert config["config"]["Healthcheck"] == BASE_HEALTHCHECK


def test_multi_platform_index_writes_metadata_for_every_platform(tmp_path, monkeypatch):
    output, _ = _build(
        tmp_path, monkeypatch, "index", platform="linux/amd64,linux/arm64",
        healthcheck={"mode": "none"},
    )
    configs = _image_configs(output)
    assert len(configs) == 2
    assert all(c["config"]["Healthcheck"] == {"Test": ["NONE"]} for c in configs)


def test_dry_run_plan_reports_healthcheck(tmp_path, monkeypatch, capsys):
    _build(tmp_path, monkeypatch, "dry", dry_run=True, healthcheck=EXEC)
    out = capsys.readouterr().out
    assert "Health Check (Docker metadata): exec" in out
    assert not (tmp_path / "dry").exists()
