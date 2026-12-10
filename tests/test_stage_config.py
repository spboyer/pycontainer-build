import json
import sys
from dataclasses import asdict

import pytest

from pycontainer import cli
from pycontainer.config import CopyFromConfig, StageConfig
from pycontainer.effective_config import ConfigValidationError, resolve_build_config


DIGEST = "sha256:" + "a" * 64


def _resolve(tmp_path, body, table="build"):
    path = tmp_path / "config.toml"
    path.write_text(f"[{table}]\n{body}", encoding="utf-8")
    return path, resolve_build_config(path, {})[0]


def _run(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["pycontainer", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


@pytest.mark.parametrize("table", ["build", "tool.pycontainer"])
def test_valid_stage_config_is_normalized(tmp_path, table):
    _, cfg = _resolve(
        tmp_path,
        'target = "final"\n'
        f'[[{table}.stages]]\nname = "tools"\nbase = "example.test/tools:v1@{DIGEST}"\n'
        f'[[{table}.copy_from]]\nstage = "tools"\nsrc = "/bin/tool"\n'
        'dest = "/usr/local/bin/"\nowner = "0:4294967295"\nmode = "0755"\n',
        table,
    )

    assert cfg.stages == [
        StageConfig(
            name="tools",
            base=f"example.test/tools:v1@{DIGEST}",
        )
    ]
    assert cfg.copy_from == [
        CopyFromConfig(
            stage="tools",
            src="/bin/tool",
            dest="/usr/local/bin/",
            owner="0:4294967295",
            mode="0755",
        )
    ]


@pytest.mark.parametrize(
    ("name", "base", "message"),
    [
        ("Tools", f"repo@{DIGEST}", "must be a string matching"),
        ("bad.name", f"repo@{DIGEST}", "must be a string matching"),
        ("final", f"repo@{DIGEST}", "reserved"),
        ("tools", "repo:latest", "must be pinned"),
        ("tools", "repo@sha512:" + "a" * 64, "must be pinned"),
        ("tools", "repo@sha256:" + "A" * 64, "must be pinned"),
    ],
)
def test_stage_name_and_base_rejections(tmp_path, name, base, message):
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            '[[build.stages]]\n'
            f'name = "{name}"\nbase = "{base}"\n',
        )

    assert "build.stages[0]" in str(exc.value)
    assert message in str(exc.value)


def test_duplicate_stage_name_has_indexed_diagnostic(tmp_path):
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "other@{DIGEST}"\n',
        )

    assert "build.stages[1].name: duplicate stage name" in str(exc.value)


@pytest.mark.parametrize(
    ("target", "message"),
    [
        (None, 'build.target: target is required; add target = "final"'.replace(
            "target is required", "target is required when stages are declared"
        )),
        ('target = "tools"\n', 'build.target: target only supports "final"'),
        ('target = 3\n', 'build.target: target only supports "final"'),
    ],
)
def test_target_rejections(tmp_path, target, message):
    body = target or ""
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            body
            + f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n',
        )

    assert message in str(exc.value)


def test_target_without_stages_only_accepts_final(tmp_path):
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(tmp_path, 'target = "tools"\n')

    assert 'build.target: target only supports "final"' in str(exc.value)


@pytest.mark.parametrize("key", ["cmd", "script", "shell", "entrypoint", "surprise"])
def test_unknown_stage_keys_are_rejected(tmp_path, key):
    value = '["true"]' if key in {"cmd", "entrypoint"} else '"true"'
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n{key} = {value}\n',
        )

    assert f"build.stages[0].{key}: unknown setting" in str(exc.value)


@pytest.mark.parametrize(
    ("stage_extra", "copy_extra", "path"),
    [
        ('run = "make"\n', "", "build.stages[0].run"),
        ("", 'run = "make"\n', "build.copy_from[0].run"),
    ],
)
def test_run_has_specific_diagnostic(tmp_path, stage_extra, copy_extra, path):
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n{stage_extra}'
            f'[[build.copy_from]]\nstage = "tools"\nsrc = "/a"\ndest = "/b"\n{copy_extra}',
        )

    assert str(exc.value).endswith(
        f"{path}: "
        "copy-only stages: RUN steps are not supported yet (see #22)"
    )


def test_stage_copy_from_is_an_unsupported_reference(tmp_path):
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
            'copy-from = []\n',
        )

    assert (
        "build.stages[0].copy_from: unsupported stage-to-stage reference"
        in str(exc.value)
    )


def test_copy_from_stage_must_be_declared(tmp_path):
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
            '[[build.copy_from]]\nstage = "missing"\nsrc = "/x"\ndest = "/x"\n',
        )

    assert "build.copy_from[0].stage: copy_from.stage references unknown stage" in str(
        exc.value
    )


@pytest.mark.parametrize("key", ["cmd", "surprise"])
def test_unknown_copy_from_keys_are_rejected(tmp_path, key):
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
            '[[build.copy_from]]\nstage = "tools"\nsrc = "/x"\ndest = "/x"\n'
            f'{key} = "true"\n',
        )

    assert f"build.copy_from[0].{key}: unknown setting" in str(exc.value)


@pytest.mark.parametrize(
    ("src", "dest", "message"),
    [
        ("../secret", "/x", "absolute POSIX path"),
        ("/a/../secret", "/x", "'..' segments"),
        ("/x\\secret", "/x", "backslashes"),
        ("/x", "relative", "absolute POSIX path"),
        ("/x", "/a/../x", "'..' segments"),
        ("/x", "/x\\y", "backslashes"),
        ("/x", "/proc", "must not be"),
        ("/x", "/sys/kernel", "must not be"),
        ("/x", "/dev/null", "must not be"),
        ("/x", "//proc/self", "normalized path"),
        ("/x", "/./proc", "normalized path"),
        ("/x", "/usr//bin/x", "normalized path"),
        ("//x", "/x", "normalized path"),
        ("/x/*", "/usr/bin/tool", "requires dest to end"),
        ("/x/*", "/usr/bin/*", "dest must not contain"),
        ("/x/*/tool", "/usr/bin/", "last path segment"),
        ("/x/**", "/usr/bin/", "does not support '**'"),
        ("/x/[abc", "/usr/bin/", "malformed bracket"),
        ("/x/[]", "/usr/bin/", "malformed bracket"),
        ("/x/[z-a]", "/usr/bin/", "malformed bracket"),
    ],
)
def test_copy_path_rejections(tmp_path, src, dest, message):
    src_value = json.dumps(src)
    dest_value = json.dumps(dest)
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
            f'[[build.copy_from]]\nstage = "tools"\nsrc = {src_value}\ndest = {dest_value}\n',
        )

    assert "build.copy_from[0]" in str(exc.value)
    assert message in str(exc.value)


@pytest.mark.parametrize(
    ("owner", "mode", "message"),
    [
        ("root:0", None, "owner must be"),
        ("-1:0", None, "owner must be"),
        ("4294967296:0", None, "owner must be"),
        ("１２:0", None, "owner must be"),
        ("0", None, "owner must be"),
        (None, "755", "mode must be"),
        (None, "1000", "mode must be"),
        (None, "1777", "mode must be"),
        (None, "0788", "mode must be"),
    ],
)
def test_owner_and_mode_rejections(tmp_path, owner, mode, message):
    optional = ""
    if owner is not None:
        optional += f'owner = "{owner}"\n'
    if mode is not None:
        optional += f'mode = "{mode}"\n'
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
            '[[build.copy_from]]\nstage = "tools"\nsrc = "/x"\ndest = "/bin/x"\n'
            + optional,
        )

    assert "build.copy_from[0]" in str(exc.value)
    assert message in str(exc.value)


@pytest.mark.parametrize(
    "extra",
    [
        '[[build.copy_from]]\nstage = "tools"\nsrc = "/one"\ndest = "/app/x"\n',
        '[[build.copy_from]]\nstage = "tools"\nsrc = "/child"\ndest = "/app/x/y"\n',
        '[[build.copy_from]]\nstage = "tools"\nsrc = "/bin/[a-z]"\ndest = "/app/"\n',
    ],
)
def test_duplicate_or_parent_file_destinations_are_rejected(tmp_path, extra):
    entries = (
        '[[build.copy_from]]\nstage = "tools"\nsrc = "/x"\ndest = "/app/x"\n'
        + extra
    )
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
            + entries,
        )

    assert "destination" in str(exc.value)


@pytest.mark.parametrize("src", ["/lib/", "/lib/*.so"])
def test_identical_multi_target_copies_are_rejected(tmp_path, src):
    entry = f'[[build.copy_from]]\nstage = "tools"\nsrc = "{src}"\ndest = "/opt/"\n'
    with pytest.raises(ConfigValidationError) as exc:
        _resolve(
            tmp_path,
            'target = "final"\n'
            f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
            + entry
            + entry,
        )

    assert "build.copy_from[1]" in str(exc.value)
    assert "repeats copy_from[0]" in str(exc.value)


def test_multi_target_sources_may_share_a_destination_directory(tmp_path):
    _, cfg = _resolve(
        tmp_path,
        'target = "final"\n'
        f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
        '[[build.copy_from]]\nstage = "tools"\nsrc = "/a/"\ndest = "/opt/"\n'
        '[[build.copy_from]]\nstage = "tools"\nsrc = "/b/*.so"\ndest = "/opt/"\n'
        '[[build.copy_from]]\nstage = "tools"\nsrc = "/c/tool"\ndest = "/opt/"\n',
    )

    assert len(cfg.copy_from) == 3


def test_effective_config_serializes_normalized_entries(tmp_path):
    _, cfg = _resolve(
        tmp_path,
        'target = "final"\n'
        f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n'
        '[[build.copy_from]]\nstage = "tools"\nsrc = "/tool"\ndest = "/bin/"\n',
    )

    effective = asdict(cfg)
    assert effective["stages"] == [{"name": "tools", "base": f"repo@{DIGEST}"}]
    assert effective["copy_from"] == [
        {
            "stage": "tools",
            "src": "/tool",
            "dest": "/bin/",
            "owner": None,
            "mode": None,
        }
    ]


def test_validate_config_surfaces_unused_stage_warning(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "pycontainer.toml"
    path.write_text(
        '[build]\ntarget = "final"\n'
        f'[[build.stages]]\nname = "used"\nbase = "used@{DIGEST}"\n'
        f'[[build.stages]]\nname = "unused"\nbase = "unused@{DIGEST}"\n'
        '[[build.copy_from]]\nstage = "used"\nsrc = "/x"\ndest = "/bin/x"\n',
        encoding="utf-8",
    )

    assert _run(monkeypatch, ["validate", "config", str(path)]) == 0

    captured = capsys.readouterr()
    assert f"ok: {path} [build]" in captured.out
    assert (
        f"warning: {path}: build.stages[1].name: stage 'unused' is declared but unused"
        in captured.err
    )


def test_build_accepts_stage_configuration_without_legacy_guard(
    tmp_path, monkeypatch
):
    path = tmp_path / "pycontainer.toml"
    path.write_text(
        '[build]\ntarget = "final"\n'
        f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n',
        encoding="utf-8",
    )
    built = []

    class Builder:
        def __init__(self, config):
            built.append(config)

        def build(self):
            return "local/test:latest"

    monkeypatch.setattr(cli, "ImageBuilder", Builder)

    assert _run(monkeypatch, ["build", "--config", str(path), "--dry-run"]) == 0
    assert built[0].stages[0].name == "tools"


def test_preview_advances_past_former_stage_copy_guard(tmp_path):
    from pycontainer import preview

    _, cfg = _resolve(
        tmp_path,
        'target = "final"\n'
        f'[[build.stages]]\nname = "tools"\nbase = "repo@{DIGEST}"\n',
    )

    def continued(_baseline):
        raise RuntimeError("preview advanced past the former stage-copy guard")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(preview, "_parse_baseline", continued)
    try:
        with pytest.raises(RuntimeError, match="advanced past"):
            preview.preview_image(cfg, "local/base:latest")
    finally:
        monkeypatch.undo()
