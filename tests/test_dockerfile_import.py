import io
import json
import math
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from pycontainer import cli
from pycontainer.dockerfile_import import (
    DIAGNOSTIC_KINDS,
    import_dockerfile,
    merge_into_pyproject,
    parse_dockerfile,
    render_toml,
    run_import,
)

SAMPLE = """\
# syntax=docker/dockerfile:1
ARG PY=3.12
FROM python:${PY}-slim AS builder
RUN pip install build

FROM python:${PY}-slim
ARG APP_PORT=8000
ENV APP_ENV=prod \\
    # comment inside continuation
    GREETING="hello world"
WORKDIR /srv
WORKDIR app
LABEL org.opencontainers.image.title="demo" owner=me
EXPOSE ${APP_PORT} 9000/tcp 53/udp
COPY --from=builder /dist /dist
COPY . .
RUN pip install -r requirements.txt
HEALTHCHECK CMD curl -f http://localhost/
USER 1000
ENTRYPOINT ["python", "-m", "app"]
CMD uvicorn app:app
"""


def test_parser_handles_continuations_directives_and_stages():
    parsed = parse_dockerfile(SAMPLE)
    assert parsed.directives == {"syntax": "docker/dockerfile:1"}
    assert [s.name for s in parsed.stages] == ["builder", None]
    env = next(i for i in parsed.stages[1].instructions if i.name == "ENV")
    assert "GREETING" in env.args and "comment" not in env.args


def test_parser_custom_escape_and_heredoc():
    parsed = parse_dockerfile("# escape=`\nFROM x\nENV A=1 `\n B=2\nRUN <<EOF\nFROM fake\nEOF\nUSER u\n")
    assert len(parsed.stages) == 1
    names = [i.name for i in parsed.stages[0].instructions]
    assert names == ["ENV", "RUN", "USER"]


def test_mapping_uses_real_buildconfig_keys():
    result = import_dockerfile(SAMPLE)
    assert result.config == {
        "base_image": "python:3.12-slim",
        "workdir": "/srv/app",
        "env": {"APP_ENV": "prod", "GREETING": "hello world"},
        "labels": {"org.opencontainers.image.title": "demo", "owner": "me"},
        "exposed_ports": [8000, 9000],
        "user": "1000",
        "entrypoint": ["python", "-m", "app"],
        "cmd": ["/bin/sh", "-c", "uvicorn app:app"],
    }


def test_unsupported_instructions_warn_explicitly():
    text = "\n".join(import_dockerfile(SAMPLE).warnings)
    for expected in ("Multi-stage", "COPY unsupported", "another stage", "RUN unsupported",
                     "HEALTHCHECK unsupported", "UDP"):
        assert expected in text


def test_build_arg_override_and_undefined_arg_warning():
    result = import_dockerfile("ARG V\nFROM img:${V}\nENV X=$MISSING\n", {"V": "9"})
    assert result.config["base_image"] == "img:9"
    assert any("MISSING" in w for w in result.warnings)


def test_scratch_and_missing_from():
    assert any("scratch" in w for w in import_dockerfile("FROM scratch\n").warnings)
    with pytest.raises(ValueError):
        parse_dockerfile("RUN x\n")


def test_rendered_toml_round_trips_and_validates():
    config = import_dockerfile(SAMPLE).config
    data = tomllib.loads(render_toml(config))["tool"]["pycontainer"]
    assert data == config
    from dataclasses import fields
    from pycontainer.config import BuildConfig
    assert set(data) <= {f.name for f in fields(BuildConfig)}


def test_import_preserves_runtime_dollars_when_loading_build_config(tmp_path):
    from pycontainer.config_loader import config_from_file

    result = import_dockerfile(
        'FROM python:3.12\nENV PORT=8000\nCMD ["/bin/sh", "-c", "echo ${PORT} $$ $HOME"]\n'
    )
    path = tmp_path / "pyproject.toml"
    path.write_text(render_toml(result.config))
    config = config_from_file(path)
    assert config.cmd == ["/bin/sh", "-c", "echo ${PORT} $$ $HOME"]
    assert config.env == {"PORT": "8000"}


def test_merge_replaces_only_pycontainer_tables():
    existing = '[project]\nname = "x"\n\n[tool.pycontainer]\ntag = "old"\n\n[tool.pycontainer.env]\nA = "1"\n\n[tool.ruff]\nline-length = 99\n'
    merged = merge_into_pyproject(existing, render_toml({"workdir": "/w"}))
    data = tomllib.loads(merged)
    assert data["project"]["name"] == "x"
    assert data["tool"]["ruff"]["line-length"] == 99
    assert data["tool"]["pycontainer"] == {"workdir": "/w"}


def test_force_preserves_unrelated_multiline_text_with_table_like_lines(tmp_path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n")
    out = tmp_path / "pyproject.toml"
    existing = (
        '[project]\nname = "keep"\ndescription = """\n'
        'before\u2028same line\n[tool.pycontainer]\nimportant description\n[tool.ruff]\nafter\n"""\n'
        '\n[tool.ruff]\nline-length = 99\n'
    )
    out.write_text(existing, encoding="utf-8")

    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(out), "--force"]) == 0

    data = tomllib.loads(out.read_text(encoding="utf-8"))
    assert data["project"] == tomllib.loads(existing)["project"]
    assert data["tool"]["ruff"] == {"line-length": 99}
    assert data["tool"]["pycontainer"] == {"base_image": "python:3.12"}


def test_force_preserves_unrelated_quoted_dotted_table(tmp_path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n")
    out = tmp_path / "pyproject.toml"
    out.write_text('[tool."pycontainer.backup"]\nnote = "keep"\nratio = nan\n')

    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(out), "--force"]) == 0

    data = tomllib.loads(out.read_text())
    assert data["tool"]["pycontainer.backup"]["note"] == "keep"
    assert math.isnan(data["tool"]["pycontainer.backup"]["ratio"])
    assert data["tool"]["pycontainer"] == {"base_image": "python:3.12"}


def test_force_preserves_unrelated_array_table_context(tmp_path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n")
    out = tmp_path / "pyproject.toml"
    existing = (
        '[[fruit]]\nname = "one"\n'
        '[tool.pycontainer]\nbase_image = "old"\n'
        '[fruit.physical]\ncolor = "red"\n'
        '[[fruit]]\nname = "two"\n'
        '[tool.pycontainer.env]\nMODE = "old"\n'
    )
    out.write_text(existing)

    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(out), "--force"]) == 0

    data = tomllib.loads(out.read_text())
    assert data["fruit"] == tomllib.loads(existing)["fruit"]
    assert data["tool"]["pycontainer"] == {"base_image": "python:3.12"}


def test_force_replaces_single_quoted_pycontainer_tables(tmp_path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n")
    out = tmp_path / "pyproject.toml"
    out.write_text(
        "[tool.'pycontainer']\nbase_image = \"old\"\n"
        "[tool.'pycontainer'.env]\nMODE = \"old\"\n"
        "# Ruff compatibility settings\n"
        '[tool.ruff]\nline-length = 99\n'
    )

    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(out), "--force"]) == 0

    data = tomllib.loads(out.read_text())
    assert "# Ruff compatibility settings" in out.read_text()
    assert data["tool"]["ruff"] == {"line-length": 99}
    assert data["tool"]["pycontainer"] == {"base_image": "python:3.12"}


@pytest.mark.parametrize(
    "existing",
    [
        '[tool]\npycontainer = {base_image = "old"}\nother = "keep"\n',
        'tool.pycontainer = {base_image = "old"}\n',
    ],
)
def test_force_refuses_inline_config_without_changing_file(tmp_path, monkeypatch, capsys, existing):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n")
    out = tmp_path / "pyproject.toml"
    out.write_text(existing)

    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(out), "--force"]) == 2
    assert out.read_text() == existing
    assert "Cannot safely merge [tool.pycontainer]" in capsys.readouterr().err


def test_cli_refuses_overwrite_then_merges_with_force(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\nWORKDIR /w\nRUN echo hi\n")
    out = tmp_path / "pyproject.toml"
    out.write_text('[project]\nname = "keep"\n')

    monkeypatch.setattr("sys.argv", ["pycontainer", "import", str(dockerfile), "-o", str(out)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert out.read_text() == '[project]\nname = "keep"\n'
    report = (
        f"Migration report for {dockerfile}\n\nImported settings: base_image, workdir\n\n"
        "Warnings (1):\n  WARNING: Line 3: RUN unsupported: pycontainer does not "
        "execute commands; install dependencies on the host and use include_deps = true / "
        "requirements_file instead."
    )
    captured = capsys.readouterr()
    assert captured.out == (
        f"{report}\n\nRefusing to overwrite existing {out}; "
        "use --force to merge, or copy this snippet:\n\n"
        '[tool.pycontainer]\nbase_image = "python:3.12"\nworkdir = "/w"\n\n'
    )
    assert captured.err == ""

    monkeypatch.setattr("sys.argv", ["pycontainer", "import", str(dockerfile), "-o", str(out), "--force"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == f"{report}\n\nWrote {out}\n"
    assert captured.err == ""
    data = tomllib.loads(out.read_text())
    assert data["project"]["name"] == "keep"
    assert data["tool"]["pycontainer"]["workdir"] == "/w"


def test_cli_prints_snippet_without_output(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n")
    monkeypatch.setattr("sys.argv", ["pycontainer", "import", str(dockerfile)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert "[tool.pycontainer]" in capsys.readouterr().out


def _run_cli(monkeypatch, argv):
    monkeypatch.setattr("sys.argv", ["pycontainer", *argv])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    return exc.value.code


def test_default_import_report_remains_unchanged(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        'FROM python:3.12\nSHELL ["/bin/bash", "-c"]\nCMD echo $HOME\n',
        encoding="utf-8",
    )
    expected = (
        f"Migration report for {dockerfile}\n\n"
        "Imported settings: base_image, cmd\n"
        "  note: Line 3: CMD shell form converted to ['/bin/bash', '-c'] + command "
        "(text kept verbatim; the shell must exist in the target image).\n"
        "\nWarnings (1):\n"
        "  WARNING: Line 2: SHELL ['/bin/bash', '-c'] applied only to later shell-form "
        "CMD/ENTRYPOINT conversion; RUN is not executed, and the shell is not "
        "recorded in the image config or inherited by images built from it.\n"
        '\n[tool.pycontainer]\nbase_image = "python:3.12"\n'
        'cmd = ["/bin/bash", "-c", "echo $$HOME"]\n\n'
    )

    message, code = run_import(dockerfile, None)
    assert code == 0
    assert message + "\n" == expected
    for options in ([], ["--format", "text"]):
        assert _run_cli(monkeypatch, ["import", str(dockerfile), *options]) == 0
        captured = capsys.readouterr()
        assert captured.out == expected
        assert captured.err == ""


def test_toml_stdout_is_utf8_and_reloads_when_redirected(tmp_path):
    from pycontainer.config_loader import config_from_file

    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        'FROM python:3.12\nENV MESSAGE="caf\u00e9 \u96ea"\n'
        'CMD ["sh", "-c", "echo $HOME"]\nRUN echo skipped\n',
        encoding="utf-8",
    )
    output = tmp_path / "redirected.toml"
    env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    with output.open("wb") as stream:
        completed = subprocess.run(
            [sys.executable, "-m", "pycontainer.cli", "import", str(dockerfile), "--format", "toml"],
            stdout=stream,
            stderr=subprocess.PIPE,
            env=env,
            timeout=45,
        )

    assert completed.returncode == 0, completed.stderr.decode("cp1252")
    content = output.read_bytes()
    assert content.endswith(b"\n") and not content.endswith(b"\n\n")
    values = tomllib.loads(content.decode("utf-8"))["tool"]["pycontainer"]
    assert values["env"] == {"MESSAGE": "caf\u00e9 \u96ea"}
    assert values["cmd"] == ["sh", "-c", "echo $$HOME"]
    assert config_from_file(output).cmd == ["sh", "-c", "echo $HOME"]
    report = completed.stderr.decode("cp1252")
    assert "Migration report" in report and "Line 4: RUN unsupported" in report
    assert "[tool.pycontainer]" not in report


@pytest.mark.parametrize("existing", [None, '[project]\nname = "keep"\n'])
def test_toml_output_file_matches_text_mode(tmp_path, monkeypatch, capsys, existing):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\nRUN echo skipped\n", encoding="utf-8")
    text_output = tmp_path / "text.toml"
    toml_output = tmp_path / "toml.toml"
    options = []
    if existing is not None:
        for path in (text_output, toml_output):
            path.write_text(existing, encoding="utf-8")
        options.append("--force")

    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(text_output), *options]) == 0
    text_report = capsys.readouterr()
    assert "Wrote " in text_report.out and text_report.err == ""
    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "-o", str(toml_output), "--format", "toml", *options
    ]) == 0
    toml_report = capsys.readouterr()
    assert toml_report.out == ""
    assert "Wrote " in toml_report.err and "RUN unsupported" in toml_report.err
    assert toml_output.read_bytes() == text_output.read_bytes()
    assert tomllib.loads(toml_output.read_text(encoding="utf-8"))["tool"]["pycontainer"]["base_image"] == "python:3.12"


def test_toml_refusal_has_no_stdout_or_file_changes(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n", encoding="utf-8")
    output = tmp_path / "pyproject.toml"
    original = b'[project]\r\nname = "keep"\r\n'
    output.write_bytes(original)

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "-o", str(output), "--format", "toml"
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Refusing to overwrite" in captured.err
    assert "[tool.pycontainer]" not in captured.err
    assert output.read_bytes() == original


def test_toml_output_supports_text_only_stdout(tmp_path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n", encoding="utf-8")
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    assert _run_cli(monkeypatch, ["import", str(dockerfile), "--format", "toml"]) == 0
    assert tomllib.loads(stdout.getvalue())["tool"]["pycontainer"]["base_image"] == "python:3.12"
    assert "Migration report" in stderr.getvalue()


@pytest.mark.parametrize("output_format", ["text", "toml"])
@pytest.mark.parametrize(
    ("text", "warning"),
    [
        ("FROM python:3.12\nRUN echo skipped\n", "RUN unsupported"),
        ("FROM python:3.12\nCOPY . /app\n", "COPY unsupported"),
        ("FROM python:3.12 AS build\nFROM build\n", "Multi-stage build"),
        ("FROM python:3.12\nENV MODE=$MISSING\n", "undefined variable MISSING"),
        ("ARG VERSION\nFROM python:3.12\n", "ARG VERSION has no default"),
        ("ARG VERSION=$MISSING\nFROM python:3.12\n", "ARG VERSION references undefined variable MISSING"),
        ("FROM python:3.12\nARG VERSION=$MISSING\n", "ARG VERSION references undefined variable MISSING"),
        ("FROM --platform=$MISSING python:3.12\n", "FROM --platform could not resolve ARG MISSING"),
        ("FROM --platform=$TARGETPLATFORM python:3.12\n", "FROM --platform could not resolve ARG TARGETPLATFORM"),
        ("FROM --platform=$BUILDPLATFORM python:3.12\n", "FROM --platform could not resolve ARG BUILDPLATFORM"),
        (
            "ARG VERSION=3.12\nFROM python:3.12\nARG VERSION\nENV VERSION=$VERSION\n",
            "ARG VERSION has no explicit default",
        ),
        (
            "ARG MAJOR=3\nARG VERSION=${MAJOR}.12\nFROM python:${VERSION}\n",
            "ARG VERSION default expansion is not verified",
        ),
        ('FROM python:3.12\nSHELL ["/bin/bash", "-c"]\nCMD echo hi\n', "SHELL"),
        ("FROM python:3.12\nSHELL []\n", "SHELL must be"),
        ("FROM gcr.io/distroless/python3\nCMD python app.py\n", "distroless"),
        ("FROM python:3.12\nEXPOSE 53/udp\n", "UDP"),
    ],
)
def test_strict_rejects_warnings_without_creating_output(
    tmp_path, monkeypatch, capsys, output_format, text, warning
):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(text, encoding="utf-8")
    output = tmp_path / "pyproject.toml"

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "-o", str(output), "--format", output_format, "--strict"
    ]) == 3
    captured = capsys.readouterr()
    report = captured.out if output_format == "text" else captured.err
    assert warning in report and "Strict mode" in report
    assert "[tool.pycontainer]" not in captured.out
    if output_format == "toml":
        assert captured.out == ""
    else:
        assert captured.err == ""
    assert not output.exists()


@pytest.mark.parametrize(
    ("original", "force"),
    [
        (b'[project]\r\nname = "keep"\r\n', False),
        (b'[project]\r\nname = "keep"\r\n', True),
        (b'[build]\r\nbase_image = "old"\r\n', True),
        (b"not valid TOML\n", True),
    ],
)
def test_strict_warning_precedes_overwrite_and_merge_checks(
    tmp_path, monkeypatch, capsys, original, force
):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\nRUN echo skipped\n", encoding="utf-8")
    output = tmp_path / "pyproject.toml"
    output.write_bytes(original)
    options = ["--force"] if force else []

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "-o", str(output), "--format", "toml", "--strict", *options
    ]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "RUN unsupported" in captured.err and "Strict mode" in captured.err
    assert output.read_bytes() == original


def test_strict_warning_does_not_inspect_destination(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\nRUN echo skipped\n", encoding="utf-8")
    output = tmp_path / "pyproject.toml"
    output.write_bytes(b"existing")
    original_exists = Path.exists

    def checked_exists(path):
        if path == output:
            raise AssertionError("strict rejection must not inspect the destination")
        return original_exists(path)

    monkeypatch.setattr(Path, "exists", checked_exists)
    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "-o", str(output), "--format", "toml", "--strict", "--force"
    ]) == 3
    assert "RUN unsupported" in capsys.readouterr().err
    assert output.read_bytes() == b"existing"


@pytest.mark.parametrize("output_format", ["text", "toml"])
def test_strict_warning_without_output_does_not_emit_config(tmp_path, monkeypatch, capsys, output_format):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\nRUN echo skipped\n", encoding="utf-8")

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "--format", output_format, "--strict"
    ]) == 3
    captured = capsys.readouterr()
    assert "[tool.pycontainer]" not in captured.out
    assert "RUN unsupported" in (captured.err if output_format == "toml" else captured.out)


@pytest.mark.parametrize("write_file", [False, True])
def test_strict_allows_notes_and_shell_override(tmp_path, monkeypatch, capsys, write_file):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\nCMD echo hello\n", encoding="utf-8")
    output = tmp_path / "pyproject.toml"
    options = ["-o", str(output)] if write_file else []

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "--format", "toml", "--strict",
        "--shell", '["/bin/bash", "-c"]', *options,
    ]) == 0
    captured = capsys.readouterr()
    assert "note:" in captured.err and "No warnings." in captured.err
    content = output.read_text(encoding="utf-8") if write_file else captured.out
    assert tomllib.loads(content)["tool"]["pycontainer"]["cmd"] == ["/bin/bash", "-c", "echo hello"]
    if write_file:
        assert captured.out == ""


@pytest.mark.parametrize("declaration", ["ARG VERSION", "ARG VERSION=$MISSING"])
def test_strict_accepts_explicit_build_arg(tmp_path, monkeypatch, capsys, declaration):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        f"{declaration}\nFROM python:${{VERSION}}\n{declaration}\nENV VERSION=$VERSION\n",
        encoding="utf-8",
    )

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "--format", "toml", "--strict", "--build-arg", "VERSION=3.12"
    ]) == 0
    captured = capsys.readouterr()
    values = tomllib.loads(captured.out)["tool"]["pycontainer"]
    assert values["base_image"] == "python:3.12"
    assert values["env"] == {"VERSION": "3.12"}
    assert "No warnings." in captured.err


@pytest.mark.parametrize("value", ["VERSION", "=3.12", "INVALID-KEY=3.12"])
def test_strict_rejects_malformed_build_arg_before_writing(
    tmp_path, monkeypatch, capsys, value
):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("ARG VERSION\nFROM python:${VERSION}\n", encoding="utf-8")
    output = tmp_path / "pyproject.toml"
    original = b'[project]\nname = "keep"\n'
    output.write_bytes(original)

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "--format", "toml", "--strict",
        "--build-arg", value, "--output", str(output), "--force",
    ]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "--build-arg requires KEY=VALUE" in captured.err
    assert output.read_bytes() == original


def test_strict_accepts_explicit_empty_build_arg(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("ARG VERSION\nFROM python:3.12\nENV VERSION=$VERSION\n", encoding="utf-8")

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "--format", "toml", "--strict", "--build-arg", "VERSION="
    ]) == 0
    captured = capsys.readouterr()
    assert tomllib.loads(captured.out)["tool"]["pycontainer"]["env"] == {"VERSION": ""}
    assert "No warnings." in captured.err


@pytest.mark.parametrize(
    ("prefix", "declaration"),
    [
        ("", r"ARG VERSION=\$BASE"),
        ("# escape=`\n", "ARG VERSION=`$BASE"),
    ],
)
@pytest.mark.parametrize("scope", ["global", "stage"])
def test_strict_rejects_unverified_escaped_arg_defaults(
    tmp_path, monkeypatch, capsys, prefix, declaration, scope
):
    dockerfile = tmp_path / "Dockerfile"
    arguments = f"ARG BASE=wrong\n{declaration}\n"
    text = (
        f"{prefix}{arguments}FROM python:3.12\nENV VERSION=$VERSION\n"
        if scope == "global"
        else f"{prefix}FROM python:3.12\n{arguments}ENV VERSION=$VERSION\n"
    )
    dockerfile.write_text(text, encoding="utf-8")

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "--format", "toml", "--strict"
    ]) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and "ARG VERSION has an escaped dollar" in captured.err

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "--format", "toml", "--strict",
        "--build-arg", "VERSION=explicit",
    ]) == 0
    captured = capsys.readouterr()
    assert tomllib.loads(captured.out)["tool"]["pycontainer"]["env"] == {"VERSION": "explicit"}


@pytest.mark.parametrize("options", [[], ["--build-arg", "VERSION"]])
def test_non_strict_bare_arg_report_remains_unchanged(tmp_path, monkeypatch, capsys, options):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("ARG VERSION\nFROM python:${VERSION}\n", encoding="utf-8")

    assert _run_cli(monkeypatch, ["import", str(dockerfile), *options]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        f"Migration report for {dockerfile}\n\nImported settings: base_image\n\nNo warnings.\n\n"
        '[tool.pycontainer]\nbase_image = "python:"\n\n'
    )
    assert captured.err == ""


@pytest.mark.parametrize(
    ("original", "options", "expected_code", "error"),
    [
        (b'[project]\nname = "keep"\n', [], 1, "Refusing to overwrite"),
        (b'[build]\nbase_image = "old"\n', ["--force"], 2, "already defines [build]"),
    ],
)
def test_strict_without_warnings_keeps_output_safeguards(
    tmp_path, monkeypatch, capsys, original, options, expected_code, error
):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n", encoding="utf-8")
    output = tmp_path / "pyproject.toml"
    output.write_bytes(original)

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "-o", str(output), "--format", "toml", "--strict", *options
    ]) == expected_code
    captured = capsys.readouterr()
    assert captured.out == "" and error in captured.err
    assert output.read_bytes() == original


def test_strict_parse_error_still_exits_two(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("RUN echo missing-from\n", encoding="utf-8")
    output = tmp_path / "pyproject.toml"

    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "-o", str(output), "--format", "toml", "--strict"
    ]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "FROM" in captured.err
    assert not output.exists()


def test_diagnostics_json_v1(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    syntax = 'frontend/é"\\custom'
    text = f"# syntax={syntax}\nARG PORT\nFROM python:3.12\nHEALTHCHECK NONE\nEXPOSE 53/udp\nMYSTERY hi\n"
    Path("Dockerfile").write_text(text, encoding="utf-8")
    report = Path("diagnostics.json")
    report.write_text("stale report", encoding="utf-8")
    assert _run_cli(monkeypatch, ["import", "Dockerfile", "--strict", "--diagnostics-json", str(report)]) == 3
    payload = report.read_bytes()
    assert payload.endswith(b"\n") and not payload.endswith(b"\r\n")
    assert 'é\\"\\\\custom'.encode() in payload
    assert json.loads(payload) == {
        "schema": "pycontainer.import-diagnostics",
        "version": 1,
        "source": "Dockerfile",
        "strict": True,
        "outcome": "strict-failed",
        "summary": {"notes": 1, "warnings": 4},
        "diagnostics": [
            {"code": "PCI-SYNTAX-IGNORED", "severity": "note", "kind": "info",
             "line": None, "instruction": None,
             "message": f"Parser directive syntax={syntax} was read and ignored."},
            {"code": "PCI-ARG-NO-DEFAULT", "severity": "warning", "kind": "lossy",
             "line": 2, "instruction": "ARG",
             "message": "Line 2: ARG PORT has no default; treated as empty."},
            {"code": "PCI-INSTRUCTION-UNSUPPORTED", "severity": "warning", "kind": "unsupported",
             "line": 4, "instruction": "HEALTHCHECK",
             "message": "Line 4: HEALTHCHECK unsupported: health checks are not supported; "
                        "configure them in your runtime."},
            {"code": "PCI-EXPOSE-UDP", "severity": "warning", "kind": "unsupported",
             "line": 5, "instruction": "EXPOSE",
             "message": "Line 5: EXPOSE specifies UDP; only TCP ports are imported."},
            {"code": "PCI-INSTRUCTION-UNKNOWN", "severity": "warning", "kind": "unsupported",
             "line": 6, "instruction": "MYSTERY",
             "message": "Line 6: unknown instruction MYSTERY ignored."},
        ],
    }


def test_diagnostics_json_omits_build_arg_values(tmp_path, monkeypatch, capsys):
    sentinel = "DO-NOT-ECHO-THIS"
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        f"ARG BASE\nFROM python:3.12 AS {sentinel}\nFROM $BASE\n"
        f"ARG {sentinel}\nARG EARLIER_VALUE\nARG SECRET\n"
        "EXPOSE $SECRET\nSTOPSIGNAL $SECRET\nVOLUME $SECRET\n",
        encoding="utf-8",
    )
    report = tmp_path / "diagnostics.json"
    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "--strict", "--diagnostics-json", str(report),
        "--build-arg", f"BASE={sentinel}", "--build-arg", "SECRET=EARLIER_VALUE",
        "--build-arg", f"SECRET={sentinel} two-paths",
    ]) == 3
    assert sentinel in capsys.readouterr().out
    raw = report.read_text(encoding="utf-8")
    assert sentinel not in raw and "two-paths" not in raw and "EARLIER_VALUE" not in raw
    assert "<build-arg:BASE>" in raw and "<build-arg:SECRET>" in raw
    assert {item["code"] for item in json.loads(raw)["diagnostics"]} >= {
        "PCI-MULTI-STAGE", "PCI-FROM-STAGE", "PCI-ARG-INHERITANCE",
        "PCI-EXPOSE-INVALID", "PCI-STOPSIGNAL-INVALID", "PCI-VOLUME-INVALID",
    }


@pytest.mark.parametrize("output_format", ["text", "toml"])
@pytest.mark.parametrize(
    ("text", "original", "flags", "expected_code", "outcome"),
    [
        (SAMPLE, None, [], 0, "emitted"),
        (SAMPLE, b"old", [], 1, "refused"),
        (SAMPLE, None, ["--strict"], 3, "strict-failed"),
        (SAMPLE, b"old", ["--strict", "--force"], 3, "strict-failed"),
        ("FROM python:3.12\nCMD echo hi\n", b"[project]\n", ["--strict", "--force"], 0, "written"),
        ("FROM python:3.12\n", b"[build]\n", ["--force"], 2, "refused"),
        ("RUN echo missing-from\n", None, ["--strict"], 2, None),
    ],
)
def test_diagnostics_json_preserves_streams_and_output(
    tmp_path, monkeypatch, capsysbinary, output_format, text, original, flags, expected_code, outcome
):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(text, encoding="utf-8")
    output = tmp_path / "pyproject.toml"
    report = tmp_path / "diagnostics.json"
    args = ["import", str(dockerfile), "--format", output_format, *flags]
    if original is not None:
        output.write_bytes(original)
    if outcome != "emitted":
        args += ["--output", str(output)]

    assert _run_cli(monkeypatch, args) == expected_code
    captured = capsysbinary.readouterr()
    config = output.read_bytes() if output.exists() else None
    if original is not None:
        output.write_bytes(original)

    assert _run_cli(monkeypatch, [*args, "--diagnostics-json", str(report)]) == expected_code
    assert capsysbinary.readouterr() == captured
    assert (output.read_bytes() if output.exists() else None) == config
    if outcome is None:
        assert not report.exists()
    else:
        payload = json.loads(report.read_bytes())
        assert payload["outcome"] == outcome
        assert payload["strict"] == ("--strict" in flags)
        assert all(DIAGNOSTIC_KINDS[item["code"]] == item["kind"] for item in payload["diagnostics"])
    if expected_code != 0:
        assert config == original


@pytest.mark.parametrize("alias", ["identical", "normalized", "symlink", "hardlink"])
@pytest.mark.parametrize("target_name", ["Dockerfile", "pyproject.toml"])
def test_diagnostics_json_rejects_file_alias(tmp_path, monkeypatch, capsys, alias, target_name):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(SAMPLE, encoding="utf-8")
    output = tmp_path / "pyproject.toml"
    output.write_bytes(b"[project]\n")
    target = tmp_path / target_name
    original = target.read_bytes()
    report = target
    if alias == "normalized":
        folder = tmp_path / "folder"
        folder.mkdir()
        report = folder / ".." / target.name
    elif alias in {"symlink", "hardlink"}:
        report = tmp_path / "report.json"
        try:
            if alias == "symlink":
                report.symlink_to(target)
            else:
                os.link(target, report)
        except OSError as exc:
            pytest.skip(f"Cannot create {alias} on the test filesystem: {exc}")
    assert _run_cli(monkeypatch, [
        "import", str(dockerfile), "-o", str(output), "--strict", "--force",
        "--diagnostics-json", str(report),
    ]) == 2
    assert "must name different files" in capsys.readouterr().err
    assert target.read_bytes() == original
    assert output.read_bytes() == b"[project]\n"


def test_imported_config_is_consumed_by_build_cli(tmp_path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM python:3.12-alpine\nWORKDIR /srv\nENV MODE=production\n"
        'LABEL org.opencontainers.image.title="demo"\nEXPOSE 8080\n'
        'CMD ["python", "app.py"]\n'
    )
    out = tmp_path / "pyproject.toml"
    out.write_text('[project]\nname = "keep"\n\n[tool.ruff]\nline-length = 99\n')
    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(out), "--force"]) == 0

    configs = []

    class FakeImageBuilder:
        def __init__(self, config):
            configs.append(config)

        def build(self):
            return "layout"

    monkeypatch.setattr(cli, "ImageBuilder", FakeImageBuilder)
    monkeypatch.setattr("sys.argv", ["pycontainer", "build", "--config", str(out), "--dry-run"])
    cli.main()

    config = configs[0]
    assert config.base_image == "python:3.12-alpine"
    assert config.workdir == "/srv"
    assert config.env == {"MODE": "production"}
    assert config.labels == {"org.opencontainers.image.title": "demo"}
    assert config.exposed_ports == [8080]
    assert config.cmd == ["python", "app.py"]
    assert tomllib.loads(out.read_text())["tool"]["ruff"]["line-length"] == 99


def test_imported_config_drives_real_build(tmp_path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        'FROM python:3.12-alpine\nWORKDIR /srv\nENV MODE=production\nLABEL owner=team\n'
        'EXPOSE 8080\nCMD ["python", "app.py"]\n'
    )
    (tmp_path / "app.py").write_text("print('hello')\n")
    out = tmp_path / "pyproject.toml"
    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(out)]) == 0

    base_images = []

    def pull_base_image(builder, layers_dir, os_name, arch):
        base_images.append((builder.config.base_image, os_name, arch))
        return [], {
            "architecture": arch,
            "os": os_name,
            "config": {"Env": ["BASE=kept"], "Labels": {"base": "kept"}},
            "rootfs": {"type": "layers", "diff_ids": []},
        }

    monkeypatch.setattr(cli.ImageBuilder, "_pull_base_image", pull_base_image)
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr("sys.argv", [
        "pycontainer", "build", "--config", str(out), "--context", str(tmp_path),
        "--tag", "app:latest", "--no-cache",
    ])
    cli.main()

    blobs = tmp_path / "dist" / "image" / "blobs" / "sha256"
    index = json.loads((tmp_path / "dist" / "image" / "index.json").read_text())
    manifest_digest = index["manifests"][0]["digest"].split(":", 1)[1]
    manifest = json.loads((blobs / manifest_digest).read_text())
    config_digest = manifest["config"]["digest"].split(":", 1)[1]
    config = json.loads((blobs / config_digest).read_text())

    assert base_images == [("python:3.12-alpine", "linux", "amd64")]
    assert config["config"]["WorkingDir"] == "/srv"
    assert config["config"]["Env"] == ["BASE=kept", "MODE=production"]
    assert config["config"]["Labels"] == {"base": "kept", "owner": "team"}
    assert config["config"]["ExposedPorts"] == {"8080/tcp": {}}
    assert config["config"]["Cmd"] == ["python", "app.py"]
    assert config["rootfs"]["diff_ids"] == [layer["digest"] for layer in manifest["layers"]]


@pytest.mark.parametrize("existing", ['[build]\ntag = "a:1"\n', 'build = { tag = "a:1" }\n'])
def test_force_refuses_to_add_tool_table_beside_build(tmp_path, monkeypatch, capsys, existing):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12\n")
    out = tmp_path / "pycontainer.toml"
    out.write_text(existing)

    assert _run_cli(monkeypatch, ["import", str(dockerfile), "-o", str(out), "--force"]) == 2
    assert out.read_text() == existing
    assert "already defines [build]" in capsys.readouterr().err


def test_shell_form_uses_default_shell_and_preserves_quotes_verbatim():
    result = import_dockerfile("FROM x\nENTRYPOINT echo \"a  b\" 'c $HOME' && exec run\n")
    assert result.config["entrypoint"] == ["/bin/sh", "-c", "echo \"a  b\" 'c $HOME' && exec run"]


def test_explicit_shell_converts_shell_form_but_not_exec_form():
    text = 'FROM x\nENTRYPOINT ["python", "-m", "app"]\nCMD serve --port "8 0"\n'
    result = import_dockerfile(text, shell=["/bin/bash", "-lc"])
    assert result.config["entrypoint"] == ["python", "-m", "app"]
    assert result.config["cmd"] == ["/bin/bash", "-lc", 'serve --port "8 0"']
    assert any("/bin/bash" in n for n in result.notes)


def test_dockerfile_shell_applies_to_later_instructions_and_still_warns():
    text = 'FROM x\nCMD early\nSHELL ["/bin/ash", "-eo", "pipefail", "-c"]\nENTRYPOINT late\n'
    result = import_dockerfile(text, shell=["/bin/bash", "-c"])
    assert result.config["cmd"] == ["/bin/bash", "-c", "early"]
    assert result.config["entrypoint"] == ["/bin/ash", "-eo", "pipefail", "-c", "late"]
    assert any("SHELL" in w and "RUN" in w for w in result.warnings)


@pytest.mark.parametrize("value", ["/bin/bash -c", "[]", '[""]', '["/bin/sh", 1]', '{"a": 1}', '["/bin/sh\\u0000"]'])
def test_malformed_dockerfile_shell_is_ignored_with_warning(value):
    result = import_dockerfile(f"FROM x\nSHELL {value}\nCMD run\n")
    assert result.config["cmd"] == ["/bin/sh", "-c", "run"]
    assert any("SHELL" in w and "ignored" in w for w in result.warnings)


@pytest.mark.parametrize("shell", [[], [""], ["/bin/sh", 1], "/bin/sh -c", ["/bin/sh\x00"]])
def test_malformed_explicit_shell_is_rejected(shell):
    with pytest.raises(ValueError, match="shell"):
        import_dockerfile("FROM x\nCMD run\n", shell=shell)


@pytest.mark.parametrize("value", ["/bin/bash -c", "[]", '["/bin/sh", 1]', "not json"])
def test_cli_shell_option_rejects_malformed_arrays(tmp_path, monkeypatch, capsys, value):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM x\nCMD run\n")
    assert _run_cli(monkeypatch, ["import", str(dockerfile), "--shell", value]) == 2
    assert "shell" in capsys.readouterr().err


def test_cli_shell_option_converts_shell_form(tmp_path, monkeypatch, capsys):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM x\nCMD run it\n")
    assert _run_cli(monkeypatch, ["import", str(dockerfile), "--shell", '["/bin/bash", "-c"]']) == 0
    assert 'cmd = ["/bin/bash", "-c", "run it"]' in capsys.readouterr().out


def test_invalid_exec_json_is_shell_form_with_accurate_note():
    result = import_dockerfile("FROM x\nCMD [python, app.py]\n")
    assert result.config["cmd"] == ["/bin/sh", "-c", "[python, app.py]"]
    assert any("shell form" in n for n in result.notes)


def test_import_never_executes_shell_text(monkeypatch):
    import os
    import subprocess

    def forbidden(*args, **kwargs):
        raise AssertionError("importer must not execute commands")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    monkeypatch.setattr(os, "popen", forbidden)
    result = import_dockerfile("FROM x\nSHELL [\"/bin/bash\", \"-c\"]\nCMD touch /tmp/pwned && rm -rf /\n")
    assert result.config["cmd"] == ["/bin/bash", "-c", "touch /tmp/pwned && rm -rf /"]


def test_stopsignal_maps_docker_spellings_and_warns_on_unknown():
    assert import_dockerfile("FROM x\nSTOPSIGNAL SIGINT\n").config["stop_signal"] == "SIGINT"
    assert import_dockerfile("FROM x\nSTOPSIGNAL term\n").config["stop_signal"] == "SIGTERM"
    assert import_dockerfile("FROM x\nSTOPSIGNAL 9\n").config["stop_signal"] == "SIGKILL"
    assert import_dockerfile("FROM x\nSTOPSIGNAL rtmin+3\n").config["stop_signal"] == "SIGRTMIN+3"
    assert import_dockerfile("FROM x\nARG S=SIGQUIT\nSTOPSIGNAL $S\n").config["stop_signal"] == "SIGQUIT"
    for value in ("99", "SIGFOO"):
        result = import_dockerfile(f"FROM x\nSTOPSIGNAL {value}\n")
        assert "stop_signal" not in result.config
        assert any("STOPSIGNAL" in w for w in result.warnings)


def test_volume_maps_json_and_word_forms_and_warns_on_unsafe_paths():
    text = 'FROM x\nARG D=/data\nVOLUME ["/srv/uploads", "$D"]\nVOLUME /logs /data relative\n'
    result = import_dockerfile(text)
    assert result.config["volumes"] == ["/srv/uploads", "/data", "/logs"]
    assert any("VOLUME" in w and "relative" in w for w in result.warnings)
    assert any("metadata" in n for n in result.notes)
    data = tomllib.loads(render_toml(result.config))["tool"]["pycontainer"]
    assert data["volumes"] == ["/srv/uploads", "/data", "/logs"]


def test_imported_volume_literal_dollar_survives_config_loading(tmp_path):
    from pycontainer.config_loader import config_from_file

    result = import_dockerfile('FROM python:3.12\nVOLUME ["/cost$5"]\n')
    path = tmp_path / "pyproject.toml"
    path.write_text(render_toml(result.config))

    assert result.config["volumes"] == ["/cost$5"]
    assert config_from_file(path).volumes == ["/cost$5"]


def test_existing_import_output_is_unchanged_without_new_instructions():
    assert import_dockerfile(SAMPLE).config["cmd"] == ["/bin/sh", "-c", "uvicorn app:app"]


def test_shell_form_on_distroless_base_warns_missing_shell():
    result = import_dockerfile("FROM gcr.io/distroless/python3\nCMD python app.py\n")
    assert result.config["cmd"] == ["/bin/sh", "-c", "python app.py"]
    assert any("distroless" in w for w in result.warnings)
    exec_result = import_dockerfile('FROM gcr.io/distroless/python3\nCMD ["python", "app.py"]\n')
    assert not any("distroless" in w for w in exec_result.warnings)


@pytest.mark.parametrize("alias,canonical", [("IOT", "SIGABRT"), ("cld", "SIGCHLD"), ("SIGPOLL", "SIGIO")])
def test_stopsignal_alias_maps_to_canonical(alias, canonical):
    result = import_dockerfile(f"FROM python:3.12\nSTOPSIGNAL {alias}\n")
    assert result.config["stop_signal"] == canonical


@pytest.mark.parametrize("args", ["", "[]"])
def test_empty_volume_warns(args):
    result = import_dockerfile(f"FROM python:3.12\nVOLUME {args}\n")
    assert "volumes" not in result.config
    assert any("VOLUME has no paths" in w for w in result.warnings)
