import io
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pycontainer import cli, effective_config
from pycontainer.builder import ImageBuilder
from pycontainer.builder import StageDiagnostics
from pycontainer.security import KUBERNETES_FRAGMENT, render_security_fragments


def _run_cli(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["pycontainer", *argv])
    cli.main()


def _capture_config(monkeypatch, argv):
    configs = []

    class FakeImageBuilder:
        def __init__(self, config):
            configs.append(config)

        def build(self):
            return "layout"

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)
    _run_cli(monkeypatch, argv)
    return configs[0]


def test_cli_preserves_config_values_when_options_are_omitted(tmp_path, monkeypatch):
    context = tmp_path / "configured-context"
    context.mkdir()
    context_value = context.as_posix()
    config_path = tmp_path / "pycontainer.toml"
    logging_levels = []
    monkeypatch.setattr(
        cli.logging,
        "basicConfig",
        lambda **kwargs: logging_levels.append(kwargs["level"]),
    )
    config_path.write_text(
        f"""
[build]
context-dir = "{context_value}"
platform = "linux/arm64"
include-deps = true
requirements-file = "requirements-prod.txt"
verbose = true
dry-run = true
generate-sbom = true
"""
    )

    config = _capture_config(
        monkeypatch, ["build", "--config", str(config_path)]
    )

    assert config.context_dir == context_value
    assert config.platform == "linux/arm64"
    assert config.include_deps is True
    assert config.requirements_file == "requirements-prod.txt"
    assert config.verbose is True
    assert config.dry_run is True
    assert config.generate_sbom is True
    assert logging_levels == [logging.DEBUG]


def test_cli_matrix_overrides_toml_and_does_not_detect_host_python(tmp_path, monkeypatch):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text("""
[build]
python_versions = ["3.11"]
output_dir = "from-file"
""")
    config = _capture_config(monkeypatch, [
        "build", "--config", str(config_path), "--python-version", "3.11,3.12",
        "--default-python-version", "3.12", "--output", "matrix-out",
    ])
    assert config.python_versions == ["3.11", "3.12"]
    assert config.default_python_version == "3.12"
    assert config.output_dir == "matrix-out"
    monkeypatch.setattr(effective_config, "detect_python_version", lambda *a: pytest.fail("host inference"))
    config = _capture_config(monkeypatch, ["build", "--python-version", "3.11,3.12"])
    assert config.base_image == "python:3.11-slim"


def test_cli_matrix_validation_fails_before_build(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _capture_config(monkeypatch, ["build", "--python-version", "3.11,3.12", "--validate"])
    assert "--validate is not supported for Python version matrices" in capsys.readouterr().err


@pytest.mark.parametrize("matrix", [False, True], ids=["single", "matrix"])
@pytest.mark.parametrize("dry_run_source", ["cli", "config"])
def test_dry_run_push_is_no_mutation_preview_without_auth(
    tmp_path, monkeypatch, capsys, matrix, dry_run_source
):
    context = tmp_path / "context"
    context.mkdir()
    (context / "app.py").write_text("def main():\n    return 0\n")
    (context / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[project.scripts]\ndemo = "app:main"\n'
    )
    output = tmp_path / "output"
    output.mkdir()
    sentinel = output / "sentinel.txt"
    sentinel.write_text("keep me")
    cache = tmp_path / "cache"
    history = tmp_path / "history"
    config = tmp_path / "pycontainer.toml"
    matrix_settings = (
        'python_versions = ["3.11", "3.12"]\ndefault_python_version = "3.12"\n'
        if matrix else ""
    )
    dry_setting = "dry_run = true\n" if dry_run_source == "config" else ""
    config.write_text(
        "[build]\n"
        'tag = "registry.example/team/app:${RELEASE}"\n'
        'tags = ["stable"]\n'
        f"record_history = true\nhistory_dir = \"{history.as_posix()}\"\n"
        f"use_cache = true\ncache_dir = \"{cache.as_posix()}\"\n"
        f"{matrix_settings}{dry_setting}"
        '[build.build_args]\nRELEASE = "required"\n'
    )
    monkeypatch.setattr(
        ImageBuilder, "push",
        lambda *_args, **_kwargs: pytest.fail("dry run called push"),
    )
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda *_args, **_kwargs: pytest.fail("dry run pulled a base image"),
    )
    monkeypatch.setattr(
        ImageBuilder, "_registry_client",
        lambda *_args, **_kwargs: pytest.fail("dry run created a registry client"),
    )
    argv = [
        "build", "--config", str(config), "--context", str(context),
        "--output", str(output), "--build-arg", "RELEASE=private-release",
        "--push", "--username", "preview-user",
    ]
    if dry_run_source == "cli":
        argv.append("--dry-run")

    _run_cli(monkeypatch, argv)

    captured = capsys.readouterr()
    output_text = captured.out + captured.err
    assert "Built:" not in output_text
    assert "Traceback" not in output_text
    assert "private-release" not in output_text
    assert "DRY RUN: Would push" in output_text
    assert "registry.example/team/app:<redacted>" in output_text
    assert sentinel.read_text() == "keep me"
    assert list(output.iterdir()) == [sentinel]
    assert not cache.exists()
    assert not history.exists()


def test_normal_build_keeps_built_output(monkeypatch, capsys):
    class FakeImageBuilder:
        def __init__(self, config):
            self.config = config

        def build(self):
            return "registry.example/team/app:v1"

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)

    _run_cli(monkeypatch, ["build", "--tag", "registry.example/team/app:v1"])

    assert capsys.readouterr().out == "Built: registry.example/team/app:v1\n"


class _ScriptedInput(io.StringIO):
    def __init__(self, value="", interrupt=False):
        super().__init__(value)
        self.interrupt = interrupt

    def isatty(self):
        return True

    def readline(self, *args, **kwargs):
        if self.interrupt:
            raise KeyboardInterrupt
        return super().readline(*args, **kwargs)


def _debug_builder(monkeypatch, *, error=None):
    class FakeImageBuilder:
        def __init__(self, config, **options):
            self.config = config
            mode = options.get("stage_diagnostics_mode")
            self.stage_diagnostics = (
                StageDiagnostics(config, mode) if mode is not None else None
            )

        def build(self):
            if error:
                raise error
            return "registry.example/team/app:v1"

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)


def test_debug_stages_absent_preserves_output_and_creates_no_report(
    tmp_path, monkeypatch, capsys
):
    _debug_builder(monkeypatch)

    _run_cli(monkeypatch, ["build", "--tag", "demo:local"])

    captured = capsys.readouterr()
    assert captured.out == "Built: registry.example/team/app:v1\n"
    assert captured.err == ""
    assert not (tmp_path / "debug").exists()


def test_debug_stages_non_tty_writes_json_and_preserves_failure(
    tmp_path, monkeypatch, capsys
):
    failure = SystemExit(7)
    _debug_builder(monkeypatch, error=failure)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)

    with pytest.raises(SystemExit) as raised:
        _run_cli(monkeypatch, [
            "build",
            "--tag", "demo:local",
            "--debug-stages=on-failure",
            "--debug-dir", str(tmp_path / "debug"),
        ])

    assert raised.value.code == 7
    report = json.loads(
        (tmp_path / "debug" / "stage-report.json").read_text(encoding="utf-8")
    )
    assert report["schemaVersion"] == 1
    assert report["status"] == "failed"
    assert report["failure"] == {"type": "SystemExit", "message": "7"}
    assert report["stages"] == []
    assert report["finalImage"] == {"status": "not reached", "platforms": []}
    assert "Stage browser" not in capsys.readouterr().out


def test_debug_stages_always_reports_success_without_failure(
    tmp_path, monkeypatch, capsys
):
    _debug_builder(monkeypatch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)

    _run_cli(monkeypatch, [
        "build",
        "--tag", "demo:local",
        "--debug-stages=always",
        "--debug-dir", str(tmp_path / "debug"),
    ])

    report = json.loads(
        (tmp_path / "debug" / "stage-report.json").read_text(encoding="utf-8")
    )
    assert report["status"] == "succeeded"
    assert report["failure"] is None
    assert "Stage diagnostics: build succeeded" in capsys.readouterr().err


def test_debug_report_replaces_symlink_without_following(tmp_path, monkeypatch):
    _debug_builder(monkeypatch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    debug = tmp_path / "debug"
    debug.mkdir()
    target = tmp_path / "victim.txt"
    target.write_text("untouched", encoding="utf-8")
    report_path = debug / "stage-report.json"
    try:
        report_path.symlink_to(target)
    except OSError:
        pytest.skip("symlink creation is not permitted")

    _run_cli(monkeypatch, [
        "build", "--tag", "demo:local", "--debug-stages=always",
        "--debug-dir", str(debug),
    ])

    assert target.read_text(encoding="utf-8") == "untouched"
    assert not report_path.is_symlink()
    assert json.loads(report_path.read_text(encoding="utf-8"))["status"] == "succeeded"
    assert list(debug.iterdir()) == [report_path]


@pytest.mark.parametrize("error, code", [(None, None), (SystemExit(7), 7)])
def test_debug_report_write_failure_keeps_build_exit_status(
    error, code, tmp_path, monkeypatch, capsys
):
    _debug_builder(monkeypatch, error=error)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    debug = tmp_path / "debug"
    (debug / "stage-report.json").mkdir(parents=True)
    argv = [
        "build", "--tag", "demo:local", "--debug-stages=always",
        "--debug-dir", str(debug),
    ]

    if code is None:
        _run_cli(monkeypatch, argv)
    else:
        with pytest.raises(SystemExit) as raised:
            _run_cli(monkeypatch, argv)
        assert raised.value.code == code

    err = capsys.readouterr().err
    assert "warning: could not write stage diagnostics report" in err
    assert "is not a regular file or symlink" in err
    assert list(debug.iterdir()) == [debug / "stage-report.json"]


def test_debug_stages_bare_flag_means_on_failure(tmp_path, monkeypatch, capsys):
    _debug_builder(monkeypatch)

    _run_cli(monkeypatch, [
        "build", "--tag", "demo:local", "--debug-stages",
        "--debug-dir", str(tmp_path / "debug"),
    ])

    assert not (tmp_path / "debug").exists()
    assert "Stage diagnostics:" not in capsys.readouterr().err


def test_debug_stages_tty_offers_read_only_browser(monkeypatch, capsys):
    _debug_builder(monkeypatch)
    monkeypatch.setattr(sys, "stdin", _ScriptedInput("stages\nhelp\nexit\n"))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    _run_cli(monkeypatch, [
        "build", "--tag", "demo:local", "--debug-stages=always",
    ])

    output = capsys.readouterr().out
    assert "Stage browser (metadata only)" in output
    assert "File contents are unavailable" in output
    assert "final (not reached)" in output


def test_debug_stages_ctrl_c_at_prompt_exits_130(monkeypatch, capsys):
    _debug_builder(monkeypatch)
    monkeypatch.setattr(sys, "stdin", _ScriptedInput(interrupt=True))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    with pytest.raises(SystemExit) as raised:
        _run_cli(monkeypatch, [
            "build", "--tag", "demo:local", "--debug-stages=always",
        ])

    assert raised.value.code == 130
    assert "Stage browser" in capsys.readouterr().out


def test_debug_stages_ctrl_c_while_rendering_exits_130(monkeypatch):
    _debug_builder(monkeypatch)
    monkeypatch.setattr(
        cli, "_render_stage_diagnostics",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    with pytest.raises(SystemExit) as raised:
        _run_cli(monkeypatch, [
            "build", "--tag", "demo:local", "--debug-stages=always",
        ])

    assert raised.value.code == 130


def test_debug_stage_failure_redacts_messages_and_auth_headers(
    tmp_path, monkeypatch
):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(
        '[build]\n'
        '[build.build_args]\nTOKEN = "build-secret"\n'
    )
    _debug_builder(
        monkeypatch,
        error=RuntimeError(
            "Authorization: Bearer auth-secret token=build-secret "
            "https://user:registry-secret@example.test/v2"
        ),
    )

    with pytest.raises(SystemExit) as raised:
        _run_cli(monkeypatch, [
            "build", "--config", str(config_path),
            "--build-arg", "TOKEN=build-secret",
            "--debug-stages",
            "--debug-dir", str(tmp_path / "debug"),
        ])
    assert raised.value.code == 2

    report = json.loads(
        (tmp_path / "debug" / "stage-report.json").read_text(encoding="utf-8")
    )
    message = report["failure"]["message"]
    assert "build-secret" not in message
    assert "auth-secret" not in message
    assert "registry-secret" not in message
    assert "<redacted>" in message


def test_dry_run_rejects_invalid_push_target_without_mutation(
    tmp_path, monkeypatch, capsys
):
    output = tmp_path / "output"
    output.mkdir()
    sentinel = output / "sentinel.txt"
    sentinel.write_text("keep me")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as error:
        _run_cli(monkeypatch, [
            "build", "--tag", "demo:local", "--output", str(output),
            "--push", "--registry", "invalid target", "--dry-run",
        ])

    assert error.value.code == 2
    captured = capsys.readouterr()
    assert "Built:" not in captured.out
    assert "Traceback" not in captured.err
    assert "Image references must not include" in captured.err
    assert list(output.iterdir()) == [sentinel]
    assert sentinel.read_text() == "keep me"


def test_cli_preserves_required_base_image_trust(tmp_path, monkeypatch):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(
        '[build]\nbase_image = "registry.example/team/base:v1"\n'
        '[build.base_image_trust]\nprovider = "cosign"\n'
        'repository = "registry.example/team/base"\n'
        'identity = "builder@example.com"\nissuer = "https://issuer.example"\n'
    )

    config = _capture_config(monkeypatch, ["build", "--config", str(config_path)])

    assert config.base_image_trust == {
        "provider": "cosign",
        "repository": "registry.example/team/base",
        "identity": "builder@example.com",
        "issuer": "https://issuer.example",
    }


def test_cli_accepts_base_image_trust_with_other_build_options(tmp_path, monkeypatch):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(
        '[build]\nbase_image = "registry.example/team/base:v1"\n'
        'record_history = true\nhistory_dir = "history"\n'
        'scan = true\nscan_threshold = "critical"\n'
        '[build.base_image_trust]\nprovider = "cosign"\n'
        'repository = "registry.example/team/base"\n'
        'identity = "builder@example.com"\nissuer = "https://issuer.example"\n'
        '[build.security.kubernetes]\nread-only-root-filesystem = true\n'
        '[build.manifest_annotations]\nsource = "manifest"\n'
        '[build.index_annotations]\nsource = "index"\n'
    )

    config = _capture_config(monkeypatch, ["build", "--config", str(config_path)])

    assert config.base_image_trust["repository"] == "registry.example/team/base"
    assert config.record_history is True
    assert config.history_dir == "history"
    assert config.scan is True
    assert config.scan_threshold == "critical"
    assert config.manifest_annotations == {"source": "manifest"}
    assert config.index_annotations == {"source": "index"}
    assert render_security_fragments(config.security, str(tmp_path)) == {
        KUBERNETES_FRAGMENT: {"readOnlyRootFilesystem": True}
    }


def test_scan_config_preserved_and_cli_policy_override(tmp_path, monkeypatch):
    path = tmp_path / "scan.toml"
    path.write_text("""
[build]
scan = true
scan-threshold = "critical"
scan-unknown = "ignore"
scan-report-format = "sarif"
scan-offline = true
scan-db-max-age-hours = 24
""")
    config = _capture_config(monkeypatch, ["build", "--config", str(path)])
    assert config.scan and config.scan_offline
    assert config.scan_threshold == "critical"
    assert config.scan_report_format == "sarif"
    assert config.scan_db_max_age_hours == 24
    config = _capture_config(monkeypatch, [
        "build", "--config", str(path), "--scan-threshold", "low", "--scan-unknown", "fail",
    ])
    assert config.scan_threshold == "low"
    assert config.scan_unknown == "fail"


@pytest.mark.parametrize("category,exit_code", [("findings", 3), ("scanner", 4), ("database", 4)])
def test_cli_scan_failure_blocks_push_and_has_distinct_exit(monkeypatch, category, exit_code):
    from pycontainer.scanning import ScanError

    class FailingBuilder:
        def __init__(self, config):
            pass

        def build(self):
            raise ScanError(category, "fixture failure")

        def push(self, **kwargs):
            pytest.fail("push after scan failure")

    monkeypatch.setattr(cli, "ImageBuilder", FailingBuilder)
    with pytest.raises(SystemExit) as error:
        _run_cli(monkeypatch, ["build", "--scan", "--push"])
    assert error.value.code == exit_code


def test_cli_options_override_config_values(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "from-cli").mkdir()
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(
        """
[build]
context-dir = "from-file"
platform = "linux/arm64"
include-deps = false
requirements-file = "requirements-file.txt"
verbose = false
dry-run = false
generate-sbom = false
use-cache = true
reproducible = true
"""
    )

    config = _capture_config(
        monkeypatch,
        [
            "build",
            "--config",
            str(config_path),
            "--context",
            "from-cli",
            "--platform",
            "linux/amd64",
            "--include-deps",
            "--requirements",
            "requirements-cli.txt",
            "--verbose",
            "--dry-run",
            "--sbom",
            "--no-cache",
            "--no-reproducible",
        ],
    )

    assert config.context_dir == "from-cli"
    assert config.platform == "linux/amd64"
    assert config.include_deps is True
    assert config.requirements_file == "requirements-cli.txt"
    assert config.verbose is True
    assert config.dry_run is True
    assert config.generate_sbom == "spdx"
    assert config.use_cache is False
    assert config.reproducible is False


@pytest.mark.parametrize("table", ["build", "tool.pycontainer"])
def test_cli_overrides_invalid_file_values_before_validation(tmp_path, monkeypatch, table):
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'[{table}]\nplatform = 123\ninclude-deps = "invalid"\n')

    config = _capture_config(
        monkeypatch,
        ["build", "--config", str(config_path), "--platform", "linux/arm64", "--include-deps"],
    )

    assert config.platform == "linux/arm64"
    assert config.include_deps is True


@pytest.mark.parametrize("table", ["build", "tool.pycontainer"])
def test_cli_platform_override_is_used_for_security_validation(tmp_path, monkeypatch, capsys, table):
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"[{table}]\nplatform = 123\n"
        f"[{table}.security.kubernetes]\nread-only-root-filesystem = true\n"
    )

    config = _capture_config(
        monkeypatch, ["build", "--config", str(config_path), "--platform", "linux/arm64"]
    )
    assert config.platform == "linux/arm64"
    assert render_security_fragments(config.security, str(tmp_path)) == {
        KUBERNETES_FRAGMENT: {"readOnlyRootFilesystem": True}
    }

    with pytest.raises(SystemExit) as error:
        _capture_config(
            monkeypatch, ["build", "--config", str(config_path), "--platform", "windows/amd64"]
        )
    assert error.value.code == 2
    assert "Linux targets only" in capsys.readouterr().err


def test_cli_preserves_or_overrides_provenance_with_security_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "[build]\nprovenance = true\n"
        "[build.security.kubernetes]\nread-only-root-filesystem = true\n"
    )
    config = _capture_config(monkeypatch, ["build", "--config", str(config_path)])
    assert config.provenance is True
    assert render_security_fragments(config.security, str(tmp_path)) == {
        KUBERNETES_FRAGMENT: {"readOnlyRootFilesystem": True}
    }

    config = _capture_config(
        monkeypatch, ["build", "--config", str(config_path), "--no-provenance"]
    )
    assert config.provenance is False


def test_cli_build_config_ignores_unrelated_scalar_tool_key(tmp_path, monkeypatch):
    config_path = tmp_path / "config.toml"
    config_path.write_text('tool = "standalone"\n[build]\nbase_image = "python:3.12"\n')

    config = _capture_config(monkeypatch, ["build", "--config", str(config_path)])

    assert config.base_image == "python:3.12"


def test_cli_context_include_and_exclude_options_override_config(tmp_path, monkeypatch):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(
        """
[build]
include-paths = ["from-file"]
exclude-paths = ["generated"]
exclude-defaults = true
"""
    )

    config = _capture_config(
        monkeypatch,
        [
            "build",
            "--config",
            str(config_path),
            "--include",
            "app.py",
            "--include",
            "pyproject.toml",
            "--exclude",
            "artifacts/**",
            "--no-default-excludes",
        ],
    )

    assert config.include_paths == ["app.py", "pyproject.toml"]
    assert config.exclude_paths == ["artifacts/**"]
    assert config.exclude_defaults is False


def test_cli_dependency_group_options_preserve_and_override_config(tmp_path, monkeypatch):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(
        """
[build]
include-deps = true
dependency-layer-strategy = "explicit"
stable-dependencies = ["stable-from-file"]
frequent-dependencies = ["frequent-from-file"]
"""
    )

    config = _capture_config(monkeypatch, ["build", "--config", str(config_path)])
    assert config.dependency_layer_strategy == "explicit"
    assert config.stable_dependencies == ["stable-from-file"]
    assert config.frequent_dependencies == ["frequent-from-file"]

    config = _capture_config(
        monkeypatch,
        [
            "build",
            "--config",
            str(config_path),
            "--dependency-layer-strategy",
            "history",
            "--dependency-history-ref",
            "release-tag",
            "--stable-dependency",
            "stable-a",
            "--stable-dependency",
            "stable-b",
            "--frequent-dependency",
            "frequent-cli",
        ],
    )
    assert config.dependency_layer_strategy == "history"
    assert config.dependency_history_ref == "release-tag"
    assert config.stable_dependencies == ["stable-a", "stable-b"]
    assert config.frequent_dependencies == ["frequent-cli"]


@pytest.mark.parametrize("table", ["build", "tool.pycontainer"])
@pytest.mark.parametrize("key", ["allow-pdm-filename-only", "allow_pdm_filename_only", "allow-pdm_filename-only"])
@pytest.mark.parametrize("value", ["true", "false"])
def test_pdm_filename_only_config_is_rejected(tmp_path, table, key, value):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(f"[{table}]\n{key} = {value}\n")
    with pytest.raises(ValueError, match="removed.*pdm lock -S static_urls"):
        effective_config.resolve_build_config(config_path, {})


@pytest.mark.parametrize("command", [["build"], ["validate", "config"], ["preview", "--baseline", "x"]])
@pytest.mark.parametrize("option", ["--allow-pdm-filename-only", "--allow-pdm-filename-only=false", "--allow-pdm", "--allow-p=true"])
def test_removed_pdm_cli_option_has_migration_guidance(monkeypatch, capsys, command, option):
    with pytest.raises(SystemExit) as exc:
        _run_cli(monkeypatch, [*command, option])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "removed" in error
    assert "pdm lock -S static_urls" in error


def test_removed_pdm_cli_option_not_in_help(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _run_cli(monkeypatch, ["build", "--help"])
    assert exc.value.code == 0
    assert "--allow-pdm-filename-only" not in capsys.readouterr().out


def test_cli_uses_build_config_defaults_without_a_config_file(monkeypatch):
    monkeypatch.setattr(effective_config, "detect_python_version", lambda context: "3.12")

    config = _capture_config(monkeypatch, ["build"])

    assert config.context_dir == "."
    assert config.base_image == "python:3.12-slim"
    assert config.platform == "linux/amd64"
    assert config.include_deps is False
    assert config.requirements_file is None
    assert config.verbose is False
    assert config.dry_run is False
    assert config.generate_sbom is False


@pytest.mark.parametrize(
    ("arguments", "expected_format"),
    [
        (["--sbom"], "spdx"),
        (["--sbom", "spdx"], "spdx"),
        (["--sbom", "cyclonedx"], "cyclonedx"),
    ],
)
def test_cli_sbom_format_options(monkeypatch, arguments, expected_format):
    config = _capture_config(monkeypatch, ["build", *arguments])

    assert config.generate_sbom == expected_format


def test_cli_accepts_sbom_format_from_config_and_cli_overrides_it(
    tmp_path, monkeypatch
):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text('[build]\ngenerate-sbom = "cyclonedx"\n')

    config = _capture_config(monkeypatch, ["build", "--config", str(config_path)])
    assert config.generate_sbom == "cyclonedx"

    config = _capture_config(
        monkeypatch, ["build", "--config", str(config_path), "--sbom", "spdx"]
    )
    assert config.generate_sbom == "spdx"


def test_cli_forwards_basic_credentials_without_logging_them(monkeypatch, capsys):
    pushed = []

    class FakeImageBuilder:
        def __init__(self, config):
            pass

        def build(self):
            return "layout"

        def push(self, **kwargs):
            pushed.append(kwargs)

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)
    monkeypatch.setattr(effective_config, "detect_python_version", lambda context: "3.11")
    _run_cli(
        monkeypatch,
        [
            "build",
            "--push",
            "--username",
            "registry-user",
            "--password",
            "registry-password",
        ],
    )

    assert pushed == [
        {
            "registry_url": None,
            "username": "registry-user",
            "password": "registry-password",
            "show_progress": True,
        }
    ]
    assert "registry-password" not in capsys.readouterr().out


def test_cli_rejects_username_without_password_or_password_environment(
    monkeypatch, capsys
):
    monkeypatch.delenv("REGISTRY_PASSWORD", raising=False)

    with pytest.raises(SystemExit) as error:
        _run_cli(monkeypatch, ["build", "--push", "--username", "registry-user"])

    assert error.value.code == 2
    assert "--username requires --password or REGISTRY_PASSWORD" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [
        ("unexpected-setting", "true", "Unknown [build] setting"),
        ("include_deps", '"yes"', "Invalid value for [build].include_deps"),
        ("generate-sbom", '"cyclonedx-json"', "generate_sbom must be a boolean"),
    ],
)
def test_cli_reports_invalid_config(tmp_path, monkeypatch, capsys, setting, value, message):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(f"[build]\n{setting} = {value}\n")

    class FakeImageBuilder:
        def __init__(self, config):
            pass

        def build(self):
            return "layout"

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)

    with pytest.raises(SystemExit) as error:
        _run_cli(monkeypatch, ["build", "--config", str(config_path)])

    assert error.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('[build]\ntag = "a:1"\n\n[tool.pycontainer]\ntag = "b:1"\n', "both [build] and [tool.pycontainer]"),
        ('tool = "bad"\n', "[tool] configuration must be a TOML table"),
        ('[tool]\npycontainer = "bad"\n', "[tool.pycontainer] configuration must be a TOML table"),
        ("[tool.pycontainer]\nworkdr = \"/x\"\n", "Unknown [tool.pycontainer] setting(s): 'workdr'"),
        ("[tool.pycontainer]\nexposed_ports = [\"80\"]\n", "Invalid value for [tool.pycontainer].exposed_ports"),
        ("[tool.pycontainer]\npush = true\n", "use 'pycontainer build --push'"),
    ],
)
def test_cli_reports_invalid_tool_pycontainer_config(tmp_path, monkeypatch, capsys, content, message):
    config_path = tmp_path / "pyproject.toml"
    config_path.write_text(content)
    monkeypatch.setattr(cli, "ImageBuilder", lambda config: pytest.fail("must not build"))

    with pytest.raises(SystemExit) as error:
        _run_cli(monkeypatch, ["build", "--config", str(config_path), "--tag", "app:1"])

    assert error.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("table", ["build", "tool.pycontainer"])
@pytest.mark.parametrize("field", ["_framework_default_env", "_framework_generated_state"])
def test_cli_rejects_internal_framework_fields_in_config(
    tmp_path, monkeypatch, capsys, table, field
):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(f"[{table}]\n{field} = {{}}\n")
    monkeypatch.setattr(cli, "ImageBuilder", lambda config: pytest.fail("must not build"))

    with pytest.raises(SystemExit) as error:
        _run_cli(monkeypatch, ["build", "--config", str(config_path)])

    assert error.value.code == 2
    assert f"Unknown [{table}] setting(s): '{field}'" in capsys.readouterr().err


def test_cli_reads_tool_pycontainer_table_and_cli_overrides_it(tmp_path, monkeypatch):
    config_path = tmp_path / "pyproject.toml"
    config_path.write_text(
        '[project]\nname = "demo"\n\n[tool.ruff]\nline-length = 99\n\n'
        '[tool.pycontainer]\nbase-image = "python:3.12-alpine"\nworkdir = "/srv"\nplatform = "linux/amd64"\n\n'
        '[tool.pycontainer.env]\nMODE = "production"\n'
    )

    config = _capture_config(
        monkeypatch, ["build", "--config", str(config_path), "--platform", "linux/arm64"]
    )

    assert config.base_image == "python:3.12-alpine"
    assert config.workdir == "/srv"
    assert config.env == {"MODE": "production"}
    assert config.platform == "linux/arm64"


def test_cli_status_output_survives_legacy_redirected_encoding(monkeypatch):
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")

    class FakeImageBuilder:
        def __init__(self, config):
            pass

        def build(self):
            print("\u2713 Dependency layer created")
            return "layout"

    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)
    _run_cli(monkeypatch, ["build", "--tag", "app:test"])

    stdout.flush()
    assert b"\\u2713 Dependency layer created" in stdout.buffer.getvalue()


def test_validate_config_redirected_legacy_output_preserves_source_filename(tmp_path):
    config_path = tmp_path / "config-\u03a9.toml"
    config_path.write_text("[build]\nbogus = 1\n", encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    output = tmp_path / "out.bin"
    with output.open("wb") as stream:
        completed = subprocess.run(
            [sys.executable, "-m", "pycontainer.cli", "validate", "config", str(config_path)],
            stdout=stream, stderr=subprocess.STDOUT, env=env, timeout=45,
        )

    assert completed.returncode == 2
    text = output.read_bytes().decode("cp1252")
    assert "config-\\u03a9.toml" in text
    assert "config-?.toml" not in text


def test_cli_signing_settings_use_toml_and_explicit_overrides(tmp_path, monkeypatch):
    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text(
        '[build]\nsign = true\nsign-provider = "notation"\nsign-key = "release"\n'
    )
    configs = []

    class FakeImageBuilder:
        def __init__(self, config):
            configs.append(config)

        def build(self):
            return "layout"

        def push(self, **kwargs):
            pass

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)
    _run_cli(
        monkeypatch,
        [
            "build", "--config", str(config_path), "--push",
            "--sign-timestamp-url", "https://tsa.example",
            "--sign-timestamp-root-cert", "root.pem",
            "--sign-signature-format", "cose",
            "--squash", "--analyze-layers",
        ],
    )
    assert configs[-1].sign is True
    assert configs[-1].sign_provider == "notation"
    assert configs[-1].sign_key == "release"
    assert configs[-1].sign_timestamp_url == "https://tsa.example"
    assert configs[-1].sign_timestamp_root_cert == "root.pem"
    assert configs[-1].sign_signature_format == "cose"
    assert configs[-1].squash is True
    assert configs[-1].analyze_layers is True

    _run_cli(monkeypatch, ["build", "--config", str(config_path), "--no-sign"])
    assert configs[-1].sign is False


@pytest.mark.parametrize("extra", [[], ["--push", "--dry-run"]])
def test_cli_rejects_local_only_or_dry_run_signing(monkeypatch, capsys, extra):
    class FakeImageBuilder:
        def __init__(self, config):
            pytest.fail("invalid signing request must fail before building")

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)
    with pytest.raises(SystemExit) as error:
        _run_cli(monkeypatch, ["build", "--sign", "--sign-provider", "cosign", *extra])
    assert error.value.code == 2
    assert "sign" in capsys.readouterr().err.lower()
