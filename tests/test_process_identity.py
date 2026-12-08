"""OCI image-config User process identity (#162)."""
import json
from pathlib import Path

import pytest

from pycontainer import cli
from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig
from pycontainer.config_loader import config_from_file
from pycontainer.dockerfile_import import import_dockerfile, run_import
from pycontainer.oci import build_config_json

VALID = ["app", "1000", "app:staff", "1000:1001", "1000:staff", "app:1001", "0", "0:0", "www-data", "app.user:Domain Users"]
INVALID = [
    "1000:1001:bad", ":1000", "1000:", ":", " 1000", "1000 ", "app :staff", "app: staff",
    "app\t", "a\x00b", "a\nb", "a\x7fb", "a\x85b", "a\u200bb", "app:st\x1baff",
]
BASE = {
    "architecture": "amd64",
    "os": "linux",
    "config": {"Env": [], "WorkingDir": "/", "User": " odd::inherited "},
    "rootfs": {"type": "layers", "diff_ids": []},
}


def _cfg(**kwargs):
    return build_config_json("amd64", "linux", {}, "/app", ["python"], [], **kwargs)


@pytest.mark.parametrize("user", VALID)
def test_supported_oci_linux_forms_are_preserved(user):
    assert BuildConfig(user=user).user == user
    assert _cfg(user=user)["config"]["User"] == user
    assert _cfg(user=user, base_config=BASE)["config"]["User"] == user


@pytest.mark.parametrize("user", INVALID)
def test_malformed_identities_are_rejected_without_echoing_the_value(user):
    with pytest.raises(ValueError, match="user") as error:
        BuildConfig(user=user)
    if user.strip(" :\t"):
        assert repr(user) not in str(error.value)
    with pytest.raises(ValueError, match="user"):
        _cfg(user=user)


@pytest.mark.parametrize("user", [1000, ["app"], b"app"])
def test_non_string_identity_is_rejected(user):
    with pytest.raises(ValueError, match="user must be a string"):
        BuildConfig(user=user)


@pytest.mark.parametrize("user", [None, ""])
def test_unset_or_empty_identity_inherits_base_value_verbatim(user):
    assert _cfg(user=user, base_config=BASE)["config"]["User"] == " odd::inherited "
    assert "User" not in _cfg(user=user)["config"]
    assert BuildConfig(user=user).user == user


def test_toml_and_cli_precedence(tmp_path, monkeypatch):
    path = tmp_path / "pycontainer.toml"
    path.write_text('[build]\nuser = "app:staff"\n')
    assert config_from_file(path).user == "app:staff"
    assert config_from_file(path, {"user": "1000"}).user == "1000"
    assert config_from_file(path, {"user": ""}).user == ""
    path.write_text('[build]\nuser = "a:b:c"\n')
    with pytest.raises(ValueError, match="user"):
        config_from_file(path)


def _capture_cli(monkeypatch, *argv):
    configs = []

    class FakeImageBuilder:
        def __init__(self, config):
            configs.append(config)

        def build(self):
            return "layout"

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)
    monkeypatch.setattr("sys.argv", ["pycontainer", *argv])
    cli.main()
    return configs


def test_cli_image_user_overrides_and_empty_clears_file(tmp_path, monkeypatch):
    path = tmp_path / "pycontainer.toml"
    path.write_text('[build]\nbase_image = "python:3.12-slim"\nuser = "app"\n')
    (config,) = _capture_cli(monkeypatch, "build", "--config", str(path), "--image-user", "1000:1001")
    assert config.user == "1000:1001"
    (config,) = _capture_cli(monkeypatch, "build", "--config", str(path), "--image-user", "")
    assert config.user == ""
    (config,) = _capture_cli(monkeypatch, "build", "--config", str(path))
    assert config.user == "app"


def test_cli_rejects_malformed_image_user(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["pycontainer", "build", "--base-image", "python:3.12-slim", "--image-user", "a:b:c"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "user" in err and "a:b:c" not in err


def test_validate_config_attributes_image_user(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv",
        ["pycontainer", "validate", "config", "--base-image", "python:3.12-slim", "--image-user", ":1000"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "CLI option --image-user" in capsys.readouterr().err


def test_legacy_user_abbreviation_dry_run_needs_no_registry_password(monkeypatch, capsys):
    monkeypatch.delenv("REGISTRY_PASSWORD", raising=False)
    monkeypatch.setattr(
        "sys.argv",
        ["pycontainer", "build", "--user", "synthetic", "--push", "--dry-run", "--tag", "audit:local"],
    )
    cli.main()
    output = capsys.readouterr()
    assert "Built:" not in output.out
    assert "DRY RUN: Would push image to docker.io/library/audit:local" in output.out
    assert not output.err


def test_build_arguments_expand_and_redact(tmp_path):
    path = tmp_path / "pycontainer.toml"
    path.write_text(
        '[build]\nuser = "${UID}:${GROUP}"\n'
        '[build.build-args]\nUID = "1000"\nGROUP = "staff"\n'
    )
    assert config_from_file(path).user == "1000:staff"
    assert config_from_file(path, {}, ["UID=0"]).user == "0:staff"
    with pytest.raises(ValueError) as error:
        config_from_file(path, {}, ["GROUP=private-group:extra"])
    assert "private-group" not in str(error.value)
    assert "user" in str(error.value)


def _context(tmp_path):
    context = tmp_path / "context"
    context.mkdir()
    (context / "app.py").write_text("print('hi')\n")
    return context


def test_mutated_config_is_revalidated_before_side_effects(tmp_path, monkeypatch):
    context = _context(tmp_path)
    cache = tmp_path / "cache"
    output = tmp_path / "out"
    config = BuildConfig(context_dir=str(context), output_dir=str(output), cache_dir=str(cache), include_paths=["app.py"])
    config.user = "a:b:c"
    with pytest.raises(ValueError, match="user"):
        ImageBuilder(config)
    assert not cache.exists()

    config.user = "1000"
    builder = ImageBuilder(config)
    builder.config.user = "1000:"

    def fail_pull(*args, **kwargs):
        raise AssertionError("base image must not be pulled")

    monkeypatch.setattr(ImageBuilder, "_pull_base_image", fail_pull)
    with pytest.raises(ValueError, match="user"):
        builder.build()
    assert not output.exists()


@pytest.mark.parametrize(("user", "expected"), [("1000:1001", "1000:1001"), ("app:staff", "app:staff"), ("", " odd::inherited "), (None, " odd::inherited ")])
def test_built_config_bytes_carry_selected_or_inherited_user(tmp_path, monkeypatch, user, expected):
    context = _context(tmp_path)
    monkeypatch.setattr(ImageBuilder, "_pull_base_image", lambda self, layers_dir, os_name, arch: ([], BASE))
    output = tmp_path / "out"
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(output), include_paths=["app.py"], use_cache=False, user=user,
    ))
    builder.build()
    blob = output / "blobs" / "sha256" / builder.config_digest.split(":", 1)[1]
    assert json.loads(blob.read_bytes())["config"]["User"] == expected


@pytest.mark.parametrize("user", ["app", "1000:1001", "app:1001"])
def test_dockerfile_user_imports_valid_identity(user):
    assert import_dockerfile(f"FROM python:3.12-slim\nUSER {user}\n").config["user"] == user


def test_dockerfile_user_expands_build_args():
    text = "FROM python:3.12-slim\nARG UID=1000\nUSER ${UID}:staff\n"
    assert import_dockerfile(text).config["user"] == "1000:staff"
    assert import_dockerfile(text, {"UID": "0"}).config["user"] == "0:staff"


@pytest.mark.parametrize(
    ("instruction", "message"),
    [
        ("USER $UNDEFINED", "undefined"),
        ("USER 1000:1001:bad", "user"),
        ("USER :1000", "user"),
        ("USER", "empty"),
    ],
)
def test_dockerfile_user_rejects_unresolved_empty_or_malformed(instruction, message):
    with pytest.raises(ValueError, match=message):
        import_dockerfile(f"FROM python:3.12-slim\n{instruction}\n")


def test_dockerfile_user_empty_arg_and_secret_value_are_rejected_without_leak(tmp_path):
    with pytest.raises(ValueError, match="empty"):
        import_dockerfile("FROM python:3.12-slim\nARG UID\nUSER $UID\n")
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12-slim\nARG UID=1000\nUSER $UID\n")
    output = tmp_path / "pyproject.toml"
    with pytest.raises(ValueError) as error:
        run_import(dockerfile, output, build_args={"UID": "private-uid:a:b"})
    assert "private-uid" not in str(error.value)
    assert not output.exists()


def test_dockerfile_user_errors_do_not_echo_literal_or_padded_values():
    with pytest.raises(ValueError) as error:
        import_dockerfile("FROM python:3.12-slim\nUSER private-name:a:b\n")
    assert "private-name" not in str(error.value)
    with pytest.raises(ValueError, match="whitespace"):
        import_dockerfile('FROM python:3.12-slim\nARG U=" app"\nUSER ${U}\n')
