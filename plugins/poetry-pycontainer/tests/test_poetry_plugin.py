"""Poetry plugin tests."""

from importlib.metadata import entry_points
from pathlib import Path
import shutil
import subprocess
import os
import sys
import tomllib
from types import SimpleNamespace

import pytest
from poetry_pycontainer.plugin import ContainerBuildCommand, PycontainerPlugin
from pycontainer.lockfiles import pdm_content_hash


def test_poetry_application_plugin_entry_point_is_registered():
    registered = entry_points(group="poetry.application.plugin")

    registered_plugin = next(
        entry
        for entry in registered
        if entry.name == "pycontainer"
        and entry.value == "poetry_pycontainer.plugin:PycontainerPlugin"
    )
    assert registered_plugin.load() is PycontainerPlugin


def test_poetry_cli_loads_plugin_and_builds_fixture(tmp_path):
    fixture_source = Path(__file__).parent / "fixtures" / "poetry-project"
    fixture = tmp_path / "poetry-project"
    shutil.copytree(fixture_source, fixture)
    poetry = shutil.which("poetry") or str(
        Path(sys.executable).parent / ("poetry.exe" if os.name == "nt" else "poetry")
    )

    result = subprocess.run(
        [
            poetry,
            "build-container",
            "--dry-run",
            "--tag",
            "sample-app:test",
        ],
        cwd=fixture,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "Build Plan for sample-app:test" in result.stdout
    assert "Base Image: python:3.12-slim" in result.stdout


def test_command_maps_build_and_push_options(monkeypatch, tmp_path):
    import pycontainer.builder

    builders = []

    class FakeBuilder:
        def __init__(self, config):
            self.config = config
            self.push_registry = None
            builders.append(self)

        def build(self):
            return "dist/image"

        def push(self, registry_url=None):
            self.push_registry = registry_url

    monkeypatch.setattr(pycontainer.builder, "ImageBuilder", FakeBuilder)

    package = SimpleNamespace(
        name="sample-app",
        version="1.2.3",
        description="Sample application",
        authors=["Example Author"],
    )
    config_labels = {"custom.label": "kept"}
    pyproject = SimpleNamespace(
        data={
            "tool": {
                "pycontainer": {
                    "registry": "ghcr.io/example/sample-app:stable",
                    "push": True,
                    "base_image": "python:3.12-slim",
                    "include_deps": False,
                    "sbom": "cyclonedx",
                    "dry_run": True,
                    "no_cache": True,
                    "env": {"APP_MODE": "test"},
                    "labels": config_labels,
                    "user": "app",
                }
            }
        }
    )
    poetry = SimpleNamespace(
        package=package,
        pyproject=pyproject,
        file=SimpleNamespace(path=tmp_path / "pyproject.toml"),
    )

    class TestCommand(ContainerBuildCommand):
        def __init__(self):
            self._options = {
                "tag": None,
                "base-image": None,
                "registry": None,
                "push": None,
                "include-deps": True,
                "sbom": None,
                "verbose": None,
                "dry-run": None,
                "no-cache": None,
                "image-user": "",
            }
            self._poetry = poetry
            self._io = SimpleNamespace(
                is_verbose=lambda: False,
                input=SimpleNamespace(has_parameter_option=lambda name: name == "--image-user"),
            )
            self.output = []

        @property
        def poetry(self):
            return self._poetry

        @property
        def io(self):
            return self._io

        def option(self, name):
            return self._options[name]

        def line(self, message):
            self.output.append(message)

        def line_error(self, message):
            self.output.append(message)

    command = TestCommand()

    assert command.handle() == 0

    builder = builders[0]
    assert builder.config.tag == "sample-app:1.2.3"
    assert builder.config.context_dir == str(tmp_path)
    assert builder.config.base_image == "python:3.12-slim"
    assert builder.config.include_deps is False
    assert builder.config.generate_sbom == "cyclonedx"
    assert builder.config.dry_run is True
    assert builder.config.use_cache is False
    assert builder.config.env == {"APP_MODE": "test"}
    assert builder.config.labels["custom.label"] == "kept"
    assert builder.config.user == ""
    assert builder.push_registry == "ghcr.io/example/sample-app:stable"
    assert config_labels == {"custom.label": "kept"}


@pytest.mark.parametrize("key", ["allow-pdm-filename-only", "allow_pdm_filename_only", "allow-pdm_filename-only"])
@pytest.mark.parametrize("value", [True, False])
def test_removed_pdm_setting_rejected(key, value):
    class TestCommand(ContainerBuildCommand):
        @property
        def poetry(self):
            return SimpleNamespace(
                package=SimpleNamespace(),
                pyproject=SimpleNamespace(data={"tool": {"pycontainer": {key: value}}}),
            )

        def line_error(self, message):
            self.error_message = message

    command = TestCommand()
    assert command.handle() == 1
    assert "removed" in command.error_message
    assert "pdm lock -S static_urls" in command.error_message


@pytest.mark.parametrize("static", [True, False])
def test_command_preflights_pdm_lock(tmp_path, static):
    manifest = '[project]\nname = "demo"\nversion = "1.0"\ndependencies = ["demo-dep==1.0"]\n'
    (tmp_path / "pyproject.toml").write_text(manifest, encoding="utf-8")
    (tmp_path / "app.py").write_text("print('ok')\n", encoding="utf-8")
    strategy = '["inherit_metadata", "static_urls"]' if static else '["inherit_metadata"]'
    artifact = (
        'url = "https://files.example.invalid/demo_dep-1.0-py3-none-any.whl"'
        if static else 'file = "demo_dep-1.0-py3-none-any.whl"'
    )
    (tmp_path / "pdm.lock").write_text(
        f'[metadata]\nlock_version = "4.5.1"\nstrategy = {strategy}\n'
        f'content_hash = "sha256:{pdm_content_hash(tomllib.loads(manifest))}"\n'
        f'[[package]]\nname = "demo-dep"\nversion = "1.0"\ngroups = ["default"]\n'
        f'files = [{{{artifact}, hash = "sha256:{"a" * 64}"}}]\n',
        encoding="utf-8",
    )

    class TestCommand(ContainerBuildCommand):
        @property
        def poetry(self):
            return SimpleNamespace(
                package=SimpleNamespace(name="demo", version="1.0", description="", authors=[]),
                pyproject=SimpleNamespace(data={"tool": {"pycontainer": {"dry_run": True, "no_cache": True}}}),
                file=SimpleNamespace(path=tmp_path / "pyproject.toml"),
            )

        @property
        def io(self):
            return SimpleNamespace(
                is_verbose=lambda: False,
                input=SimpleNamespace(has_parameter_option=lambda name: False),
            )

        def option(self, name):
            return None

        def line(self, message):
            pass

        def line_error(self, message):
            self.error_message = message

    command = TestCommand()
    assert command.handle() == (0 if static else 1)
    if not static:
        assert "pdm lock -S static_urls" in command.error_message
