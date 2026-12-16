"""Opt-in listener records (#232): parsing, binding, claims and CLI I/O.

These tests are hermetic. A matching record is an advisory claim; nothing here proves that a
process binds a port at runtime.
"""
import copy
import hashlib
import io
import json
import socket
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from pycontainer import builder, cli, image_validation, listener_record
from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig
from pycontainer.listener_record import (
    MAX_RECORD_BYTES,
    MAX_RECORD_IMAGES,
    MAX_RECORD_LISTENERS,
    ListenerRecordError,
    listener_record_bytes,
    parse_listener_record,
)

from test_validate_image import LAYER, REF, SOURCE, VERSION, _image, _layout


OTHER = "sha256:" + "f" * 64
SECRET = "s3cr3t-value"
GRADIO_DEFAULT = "import gradio as gr\ndemo = gr.Blocks()\ndemo.launch()\n"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("listener records must not contact a network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def _run(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["pycontainer", *args])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


def _encode(record):
    return json.dumps(record).encode()


def _entry(manifest, config, *, platform=None, intent="configured", listeners=()):
    return {
        "manifest_digest": manifest,
        "config_digest": config,
        "platform": platform or {"os": "linux", "architecture": "amd64"},
        "exposed_ports_intent": intent,
        "listeners": list(listeners),
    }


def _document(*images, index_digest=None):
    return {
        "schema": listener_record.SCHEMA, "version": 1,
        "index_digest": index_digest, "images": list(images),
    }


def _valid():
    return _document(_entry("sha256:" + "a" * 64, "sha256:" + "b" * 64,
                            listeners=[{"origin": "command", "port": 8000}]))


def _synthetic(tmp_path, config, *, tag=None):
    descriptor, config_descriptor, _ = _image(tmp_path, config=config, tag=tag)
    _layout(tmp_path, [descriptor])
    return descriptor, config_descriptor


def _record_for(descriptor, config_descriptor, **kwargs):
    return _encode(_document(_entry(descriptor["digest"], config_descriptor["digest"], **kwargs)))


def _evaluate(tmp_path, data, **kwargs):
    report = image_validation.validate_image(tmp_path, listener_record=data, **kwargs)
    return report["listener_record"], {item["rule_id"]: item for item in report["findings"]}


# --- parser boundaries and rejections ---------------------------------------------------------

def test_parser_accepts_records_at_every_limit():
    record = _valid()
    record["images"][0]["listeners"] = [
        {"origin": "command", "port": port} for port in range(1, MAX_RECORD_LISTENERS + 1)
    ]
    record["images"][0]["platform"]["variant"] = "v8"
    assert parse_listener_record(_encode(record)) == record

    images = [
        _entry(f"sha256:{index:064x}", "sha256:" + "b" * 64,
               platform={"os": "linux", "architecture": f"a{index}"})
        for index in range(MAX_RECORD_IMAGES)
    ]
    assert parse_listener_record(_encode(_document(*images, index_digest=OTHER)))

    padded = _encode(_valid())
    padded += b" " * (MAX_RECORD_BYTES - len(padded))
    assert len(padded) == MAX_RECORD_BYTES and parse_listener_record(padded)


def _mutate(change):
    record = _valid()
    change(record)
    return _encode(record)


def _image_field(name, value):
    return _mutate(lambda record: record["images"][0].__setitem__(name, value))


def _listener(value):
    return _image_field("listeners", [value])


MALFORMED = {
    "oversized": _encode(_valid()) + b" " * MAX_RECORD_BYTES,
    "too deep": b'{"x":' + b"[" * 8 + b"]" * 8 + b"}",
    "not utf-8": b'{"schema": "\xff"}',
    "repeated key": b'{"version": 1, "version": 1}',
    "non-finite constant": b'{"version": NaN}',
    "not an object": b"[]",
    "boolean version": _mutate(lambda record: record.__setitem__("version", True)),
    "future version": _mutate(lambda record: record.__setitem__("version", 2)),
    "string version": _mutate(lambda record: record.__setitem__("version", "1")),
    "wrong schema": _mutate(lambda record: record.__setitem__("schema", "other")),
    "unknown field": _mutate(lambda record: record.__setitem__("labels", {})),
    "missing field": _mutate(lambda record: record.pop("index_digest")),
    "no images": _mutate(lambda record: record.__setitem__("images", [])),
    "unknown image field": _image_field("tag", "latest"),
    "uppercase digest": _image_field("manifest_digest", "sha256:" + "A" * 64),
    "other algorithm": _image_field("config_digest", "sha512:" + "a" * 128),
    "bad index digest": _mutate(lambda record: record.__setitem__("index_digest", "sha256:1")),
    "platform separator": _image_field("platform", {"os": "linux/amd64", "architecture": "x"}),
    "platform field": _image_field("platform", {"os": "linux", "architecture": "amd64", "x": "y"}),
    "unknown intent": _image_field("exposed_ports_intent", "maybe"),
    "boolean port": _listener({"origin": "command", "port": True}),
    "zero port": _listener({"origin": "command", "port": 0}),
    "high port": _listener({"origin": "command", "port": 65536}),
    "float port": _listener({"origin": "command", "port": 8000.0}),
    "string port": _listener({"origin": "command", "port": "8000"}),
    "label origin": _listener({"origin": "label", "port": 8000}),
    "env outside allowlist": _listener({"origin": "environment", "env": "PATH"}),
    "env value": _listener({"origin": "environment", "env": "UVICORN_PORT", "value": "1"}),
    "port on env claim": _listener({"origin": "environment", "env": "UVICORN_PORT", "port": 1}),
    "too many listeners": _image_field(
        "listeners", [{"origin": "command", "port": port} for port in range(1, MAX_RECORD_LISTENERS + 2)]
    ),
    "repeated port": _image_field(
        "listeners", [{"origin": "command", "port": 80}, {"origin": "command", "port": 80}]
    ),
    "combined origins": _image_field(
        "listeners", [{"origin": "command", "port": 80}, {"origin": "framework-default", "port": 81}]
    ),
    "several images without index": _mutate(
        lambda record: record["images"].append(
            _entry(OTHER, OTHER, platform={"os": "linux", "architecture": "arm64"})
        )
    ),
    "too many images": _encode(_document(
        *(_entry(f"sha256:{index:064x}", OTHER, platform={"os": "linux", "architecture": f"a{index}"})
          for index in range(MAX_RECORD_IMAGES + 1)),
        index_digest=OTHER,
    )),
    "repeated manifest": _encode(_document(
        _entry(OTHER, OTHER), _entry(OTHER, OTHER, platform={"os": "linux", "architecture": "arm64"}),
        index_digest=OTHER,
    )),
    "repeated platform": _encode(_document(
        _entry(OTHER, OTHER), _entry("sha256:" + "e" * 64, OTHER), index_digest=OTHER,
    )),
}


@pytest.mark.parametrize("data", MALFORMED.values(), ids=MALFORMED.keys())
def test_parser_rejects_malformed_records(data):
    with pytest.raises(ListenerRecordError):
        parse_listener_record(data)


def test_depth_limit_is_checked_before_other_errors():
    within = b'{"x":' + b"[" * 7 + b"]" * 7 + b', "s": "[[[[[[[[[["}'
    with pytest.raises(ListenerRecordError, match="unsupported version"):
        parse_listener_record(within)
    with pytest.raises(ListenerRecordError, match="nesting depth"):
        parse_listener_record(MALFORMED["too deep"])


# --- binding to exact image, index and platform -----------------------------------------------

UVICORN_ENV = {
    "Entrypoint": ["uvicorn", "main:app", "--host", "0.0.0.0"],
    "Env": ["UVICORN_PORT=8000", f"GREETING={SECRET}"],
    "ExposedPorts": {"8000/tcp": {}},
}
ENV_CLAIM = [{"origin": "environment", "env": "UVICORN_PORT"}]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"manifest": OTHER}, "no entry for the selected image manifest"),
        ({"config": OTHER}, "different image config"),
        ({"platform": {"os": "linux", "architecture": "arm64"}}, "different platform"),
        ({"platform": {"os": "linux", "architecture": "amd64", "variant": "v8"}}, "different platform"),
        ({"index_digest": OTHER}, "different image index"),
        ({"intent": "empty"}, "intent does not match"),
        ({"listeners": [{"origin": "environment", "env": "FLASK_RUN_PORT"}]}, "listener claim does not match"),
        ({"listeners": [{"origin": "command", "port": 8000}]}, "listener claim does not match"),
        ({"listeners": [{"origin": "framework-default", "port": 7860}]}, "listener claim does not match"),
    ],
)
def test_mismatched_records_supply_no_claim(tmp_path, change, reason):
    descriptor, config_descriptor = _synthetic(tmp_path, UVICORN_ENV)
    entry = _entry(
        change.get("manifest", descriptor["digest"]), change.get("config", config_descriptor["digest"]),
        platform=change.get("platform"), intent=change.get("intent", "configured"),
        listeners=change.get("listeners", ENV_CLAIM),
    )
    section, findings = _evaluate(tmp_path, _encode(_document(entry, index_digest=change.get("index_digest"))))
    assert section["status"] == "mismatched" and reason in section["reason"]
    assert section["claims"] == [] and not section["applied"]
    assert "PCB014" not in findings and "PCB010" in findings


@pytest.mark.parametrize(
    "env",
    [
        ["UVICORN_PORT=08000"],
        ["UVICORN_PORT=8000", "UVICORN_PORT=9000"],
        ["UVICORN_PORT=$PORT"],
        [],
    ],
    ids=["non-canonical", "ambiguous", "dynamic", "unset"],
)
def test_environment_claim_requires_one_canonical_value(tmp_path, env):
    descriptor, config_descriptor = _synthetic(tmp_path, {**UVICORN_ENV, "Env": env})
    section, findings = _evaluate(tmp_path, _record_for(descriptor, config_descriptor, listeners=ENV_CLAIM))
    assert section["status"] == "mismatched" and "PCB014" not in findings


def test_tag_change_keeps_the_record_bound(tmp_path):
    descriptor, config_descriptor = _synthetic(tmp_path, UVICORN_ENV, tag="v1")
    data = _record_for(descriptor, config_descriptor, listeners=ENV_CLAIM)
    descriptor["annotations"] = {REF: "v2"}
    _layout(tmp_path, [descriptor])
    section, _ = _evaluate(tmp_path, data, tag="v2")
    assert section["status"] == "matched"


# --- rule interaction -----------------------------------------------------------------------

def test_matching_environment_claim_keeps_pcb010_and_raises_pcb014(tmp_path, monkeypatch, capsys):
    descriptor, config_descriptor = _synthetic(tmp_path, {**UVICORN_ENV, "ExposedPorts": {"9000/tcp": {}}})
    record = tmp_path / "listener.json"
    record.write_bytes(_record_for(descriptor, config_descriptor, listeners=ENV_CLAIM))
    args = ["validate", "image", "--output", str(tmp_path), "--listener-record", str(record)]

    assert _run(monkeypatch, [*args, "--format", "json"]) == 1
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    findings = {item["rule_id"]: item for item in report["findings"]}
    assert set(findings) == {"PCB010", "PCB014"}
    assert findings["PCB010"]["severity"] == "info"
    assert findings["PCB014"]["severity"] == "warning"
    assert "UVICORN_PORT" in findings["PCB014"]["message"] and "9000/tcp" in findings["PCB014"]["message"]
    assert "not an observed bind" in findings["PCB014"]["message"]
    assert report["listener_record"] == {
        "status": "matched", "reason": None, "exposed_ports_intent": "configured",
        "claims": ENV_CLAIM, "applied": True, "note": listener_record.TRUST_NOTE,
    }
    assert SECRET not in captured.out + captured.err

    assert _run(monkeypatch, [*args, "--ignore", "PCB014"]) == 0
    out = capsys.readouterr().out
    assert "PCB014" not in out and "info: PCB010:" in out
    assert "Listener record: matched; its claim was compared" in out and SECRET not in out


def test_matching_claim_with_exposed_port_adds_no_finding(tmp_path):
    descriptor, config_descriptor = _synthetic(tmp_path, UVICORN_ENV)
    section, findings = _evaluate(tmp_path, _record_for(descriptor, config_descriptor, listeners=ENV_CLAIM))
    assert section["status"] == "matched" and section["applied"]
    assert "PCB014" not in findings and "PCB010" in findings


def test_direct_listener_check_is_not_replaced_by_a_record(tmp_path):
    descriptor, config_descriptor = _synthetic(tmp_path, {
        "Entrypoint": ["uvicorn", "main:app", "--port", "8000"], "ExposedPorts": {"9000/tcp": {}},
    })
    section, findings = _evaluate(tmp_path, _record_for(
        descriptor, config_descriptor, listeners=[{"origin": "command", "port": 8000}],
    ))
    assert section["status"] == "matched" and not section["applied"]
    assert "PCB009" in findings and "PCB014" not in findings


@pytest.mark.parametrize(("claimed_port", "status"), [
    pytest.param(8891, "matched", id="argv-port"),
    pytest.param(8892, "mismatched", id="exposed-port"),
])
def test_jupyter_labapp_port_mismatch_is_not_replaced_by_a_record(tmp_path, claimed_port, status):
    descriptor, config_descriptor = _synthetic(tmp_path, {
        "Entrypoint": ["jupyter", "lab"],
        "Cmd": ["--LabApp.port", "8891"],
        "ExposedPorts": {"8892/tcp": {}},
    })
    before = image_validation.validate_image(tmp_path)
    report = image_validation.validate_image(tmp_path, listener_record=_record_for(
        descriptor, config_descriptor, listeners=[{"origin": "command", "port": claimed_port}],
    ))
    section = report["listener_record"]
    assert section["status"] == status and not section["applied"]
    assert report["findings"] == before["findings"]
    assert [(item["rule_id"], item["severity"]) for item in report["findings"]] == [("PCB009", "warning")]
    assert image_validation.finding_exit_code(report) == 1


def test_cleared_exposed_ports_are_not_read_as_no_listener(tmp_path):
    descriptor, config_descriptor = _synthetic(tmp_path, {
        "Entrypoint": ["python", "demo.py"], "ExposedPorts": {},
    })
    section, findings = _evaluate(tmp_path, _record_for(
        descriptor, config_descriptor, intent="empty",
        listeners=[{"origin": "framework-default", "port": 7860}],
    ))
    assert section["status"] == "matched"
    message = findings["PCB014"]["message"]
    assert "7860/tcp" in message and "does not mean nothing listens" in message


def test_labels_and_neighbouring_files_are_never_read(tmp_path, monkeypatch, capsys):
    descriptor, _ = _synthetic(tmp_path, {
        **UVICORN_ENV, "ExposedPorts": {"9000/tcp": {}},
        "Labels": {
            SOURCE: "https://example.test/repo", VERSION: "1",
            "org.pycontainer.listener": "8000", "listener-record": "{}",
        },
    })
    (tmp_path / "listener.json").write_bytes(_encode(_valid()))
    before = image_validation.validate_image(tmp_path)
    assert _run(monkeypatch, ["validate", "image", "--output", str(tmp_path), "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == before and "listener_record" not in report
    assert "PCB014" not in {item["rule_id"] for item in report["findings"]}


# --- explicit file I/O ----------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_unreadable_record_is_an_operational_error(tmp_path, monkeypatch, capsys, kind):
    _synthetic(tmp_path, UVICORN_ENV)
    path = tmp_path / "record"
    if kind == "directory":
        path.mkdir()
    code = _run(monkeypatch, ["validate", "image", "--output", str(tmp_path), "--listener-record", str(path)])
    assert code == 2
    assert "could not read listener record" in capsys.readouterr().err


def test_empty_record_path_is_a_usage_error(tmp_path, monkeypatch, capsys):
    _synthetic(tmp_path, UVICORN_ENV)
    assert _run(monkeypatch, ["validate", "image", "--output", str(tmp_path), "--listener-record", ""]) == 2
    assert "--listener-record must not be empty" in capsys.readouterr().err


def test_malformed_record_file_supplies_no_claim(tmp_path, monkeypatch, capsys):
    _synthetic(tmp_path, {**UVICORN_ENV, "ExposedPorts": {"9000/tcp": {}}})
    record = tmp_path / "listener.json"
    record.write_bytes(MALFORMED["boolean port"])
    args = ["validate", "image", "--output", str(tmp_path), "--listener-record", str(record)]
    assert _run(monkeypatch, [*args, "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["listener_record"]["status"] == "invalid"
    assert "integer from 1 to 65535" in report["listener_record"]["reason"]
    assert "PCB014" not in {item["rule_id"] for item in report["findings"]}
    assert _run(monkeypatch, args) == 0
    assert "Listener record: invalid; no claim was used." in capsys.readouterr().out


# --- records written from real builds -------------------------------------------------------

BASE = {
    "architecture": "amd64",
    "os": "linux",
    "config": {
        "Env": [], "WorkingDir": "/", "User": "1000",
        "Labels": {SOURCE: "https://example.test/repo", VERSION: "1"},
    },
    "rootfs": {"type": "layers", "diff_ids": []},
}


def _write(context, name, content):
    path = context / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _project(tmp_path, files):
    context = tmp_path / "context"
    for name, content in files.items():
        _write(context, name, content)
    return context


def _builder(tmp_path, monkeypatch, files, *, base_env=(), output="image", **options):
    context = _project(tmp_path, files) if files else tmp_path / "context"
    config = BuildConfig(
        context_dir=str(context), output_dir=str(tmp_path / output),
        use_cache=options.pop("use_cache", False), **options,
    )
    image = ImageBuilder(config)
    base = copy.deepcopy(BASE)
    base["config"]["Env"] = list(base_env)
    monkeypatch.setattr(image, "_pull_base_image", lambda *args: ([], copy.deepcopy(base)))
    return image


def _built(tmp_path, monkeypatch, files, **options):
    image = _builder(tmp_path, monkeypatch, files, **options)
    image.build()
    return image


def _claim(image):
    data = listener_record_bytes(image)
    record = json.loads(data)
    assert len(record["images"]) == 1
    return data, record["images"][0]


GRADIO = {"requirements.txt": "gradio\n", "demo.py": GRADIO_DEFAULT}


@pytest.mark.parametrize(
    ("files", "env", "listeners", "exposed"),
    [
        (GRADIO, {}, [{"origin": "framework-default", "port": 7860}], {"7860/tcp": {}}),
        ({**GRADIO, "demo.py": GRADIO_DEFAULT.replace("launch()", "launch(server_port=8080)")}, {},
         [{"origin": "source-literal", "port": 8080}], {"8080/tcp": {}}),
        (GRADIO, {"GRADIO_SERVER_PORT": "8123"},
         [{"origin": "environment", "env": "GRADIO_SERVER_PORT"}], {"8123/tcp": {}}),
        ({"requirements.txt": "streamlit\n", "app.py": "import streamlit\n"}, {},
         [{"origin": "command", "port": 8501}], {"8501/tcp": {}}),
        ({"requirements.txt": "streamlit\n", "app.py": "import streamlit\n"}, {"STREAMLIT_SERVER_PORT": "8600"},
         [{"origin": "command", "port": 8600}], {"8600/tcp": {}}),
    ],
    ids=["gradio-default", "gradio-literal", "gradio-env", "streamlit", "streamlit-env"],
)
def test_framework_builds_record_statically_supported_claims(tmp_path, monkeypatch, files, env, listeners, exposed):
    image = _built(tmp_path, monkeypatch, files, env=env)
    data, entry = _claim(image)
    assert entry["listeners"] == listeners and entry["exposed_ports_intent"] == "default"
    assert entry["manifest_digest"] == image.manifest_digest
    assert entry["config_digest"] == image.platform_images[0].config_digest
    assert entry["platform"] == {"os": "linux", "architecture": "amd64"}
    if listeners[0]["origin"] == "environment":
        assert all(value.encode() not in data for value in env.values())
    assert b"demo.py" not in data and b"app.py" not in data and str(tmp_path).encode() not in data

    report = image_validation.validate_image(image.config.output_dir, listener_record=data)
    assert report["listener_record"]["status"] == "matched"
    assert "PCB014" not in {item["rule_id"] for item in report["findings"]}
    config = json.loads(
        (Path(image.config.output_dir) / "blobs" / "sha256" / entry["config_digest"][7:]).read_bytes()
    )
    assert config["config"]["ExposedPorts"] == exposed


def test_environment_claim_from_an_explicit_uvicorn_command(tmp_path, monkeypatch):
    image = _built(
        tmp_path, monkeypatch, {"main.py": "app = None\n"},
        entrypoint=["uvicorn", "main:app", "--host", "0.0.0.0"],
        env={"UVICORN_PORT": "8000", "GREETING": SECRET}, exposed_ports=[8000],
    )
    data, entry = _claim(image)
    assert entry["listeners"] == ENV_CLAIM and entry["exposed_ports_intent"] == "configured"
    assert SECRET.encode() not in data and b"8000" not in data
    report = image_validation.validate_image(image.config.output_dir, listener_record=data)
    findings = {item["rule_id"] for item in report["findings"]}
    assert report["listener_record"]["applied"] and "PCB010" in findings and "PCB014" not in findings


@pytest.mark.parametrize(
    ("options", "intent"),
    [({}, "unset"), ({"exposed_ports": []}, "empty"), ({"exposed_ports": [8000]}, "configured")],
)
def test_exposed_port_intent_follows_the_configuration(tmp_path, monkeypatch, options, intent):
    image = _built(tmp_path, monkeypatch, {"app.py": "print('hello')\n"},
                   entrypoint=["python", "app.py"], **options)
    _, entry = _claim(image)
    assert entry["exposed_ports_intent"] == intent and entry["listeners"] == []


@pytest.mark.parametrize(
    ("files", "options"),
    [
        ({"main.py": ""}, {"entrypoint": ["sh", "-c", "uvicorn main:app"], "env": {"UVICORN_PORT": "8000"}}),
        ({"main.py": ""}, {"entrypoint": ["uvicorn", "main:app", "--port", "${PORT}"],
                           "env": {"UVICORN_PORT": "8000"}}),
        ({"main.py": ""}, {"entrypoint": ["uvicorn", "main:app", "--env-file", ".env"],
                           "env": {"UVICORN_PORT": "8000"}}),
        ({"main.py": ""}, {"entrypoint": ["uvicorn", "main:app"], "env": {"UVICORN_PORT": "08000"}}),
        (GRADIO, {"entrypoint": ["sh", "-c", "python demo.py"]}),
        ({**GRADIO, "demo.py": "import os\n" + GRADIO_DEFAULT + "os.environ['PORT'] = '1'\n"}, {}),
        ({**GRADIO, "demo.py": "import os\nos.putenv('X', '1')\n" + GRADIO_DEFAULT}, {}),
        ({**GRADIO, "settings.py": "from dotenv import load_dotenv\nload_dotenv()\n"}, {}),
        ({**GRADIO, "helper.py": "import os\nos.environ['GRADIO_SERVER_PORT'] = '9'\n"}, {}),
        ({**GRADIO, "gradio.py": "def Blocks():\n    pass\n"}, {}),
        ({**GRADIO, "demo.py": GRADIO_DEFAULT + "demo.launch()\n"}, {}),
        ({**GRADIO, "demo.py": GRADIO_DEFAULT.replace("launch()", "launch(True)")}, {}),
        (GRADIO, {"env": {"PYTHONPATH": "/elsewhere"}}),
    ],
    ids=[
        "shell-wrapper", "dynamic-port", "env-file", "non-canonical-env", "gradio-shell-wrapper",
        "environ-write", "putenv", "dotenv", "env-marker", "shadowed-gradio", "two-launches",
        "positional-launch", "pythonpath",
    ],
)
def test_unestablished_listeners_produce_no_claim(tmp_path, monkeypatch, files, options):
    image = _built(tmp_path, monkeypatch, files, **options)
    if "demo.py" in files:
        assert image.config._framework_detection.name == "Gradio"
    _, entry = _claim(image)
    assert entry["listeners"] == []


def test_claim_reads_emitted_bytes_not_the_detected_source(tmp_path, monkeypatch):
    image = _builder(tmp_path, monkeypatch, GRADIO)
    original = ImageBuilder._create_app_layer

    def edit_then_layer(self, *args, **kwargs):
        _write(tmp_path / "context", "demo.py", GRADIO_DEFAULT.replace("launch()", "launch(server_port=9000)"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ImageBuilder, "_create_app_layer", edit_then_layer)
    image.build()
    _, entry = _claim(image)
    assert entry["listeners"] == []


def test_record_is_unchanged_by_later_source_edits(tmp_path, monkeypatch):
    image = _built(tmp_path, monkeypatch, GRADIO)
    first = listener_record_bytes(image)
    _write(tmp_path / "context", "demo.py", "import os\nos.putenv('GRADIO_SERVER_PORT', '1')\n")
    assert listener_record_bytes(image) == first


def test_record_bytes_are_deterministic_and_survive_cache_reuse(tmp_path, monkeypatch):
    first = _built(tmp_path, monkeypatch, GRADIO, use_cache=True, output="one")
    data = listener_record_bytes(first)
    assert data == listener_record_bytes(first)
    assert data.endswith(b"\n") and data == (json.dumps(json.loads(data), indent=2, sort_keys=True) + "\n").encode()
    second = _built(tmp_path, monkeypatch, None, use_cache=True, output="two")
    assert listener_record_bytes(second) == data
    _, entry = _claim(second)
    assert entry["listeners"] == [{"origin": "framework-default", "port": 7860}]


def test_multi_platform_record_binds_the_index(tmp_path, monkeypatch, capsys):
    image = _builder(tmp_path, monkeypatch, GRADIO, platform="linux/arm64,linux/amd64")

    def base(layers_dir, os_name, arch):
        return [], {**copy.deepcopy(BASE), "architecture": arch, "os": os_name}

    monkeypatch.setattr(image, "_pull_base_image", base)
    image.build()
    capsys.readouterr()
    data = listener_record_bytes(image)
    record = json.loads(data)
    assert record["index_digest"] == image.index_digest
    assert [entry["platform"]["architecture"] for entry in record["images"]] == ["amd64", "arm64"]
    path = tmp_path / "listener.json"
    path.write_bytes(data)
    output = image.config.output_dir
    for platform in ("linux/amd64", "linux/arm64"):
        assert _run(monkeypatch, ["validate", "image", "--output", output, "--platform", platform,
                                  "--listener-record", str(path), "--format", "json"]) == 0
        assert json.loads(capsys.readouterr().out)["listener_record"]["status"] == "matched"

    record["index_digest"] = None
    record["images"] = record["images"][:1]
    section = image_validation.validate_image(
        output, platform="linux/amd64", listener_record=_encode(record)
    )["listener_record"]
    assert section["status"] == "mismatched" and "different image index" in section["reason"]


# --- defensive layer scanning ---------------------------------------------------------------

def _tar(*members, gzip_layer=False):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz" if gzip_layer else "w") as tar:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind == tarfile.SYMTYPE or kind == tarfile.LNKTYPE:
                info.linkname = data
                tar.addfile(info)
            elif kind == tarfile.DIRTYPE:
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _layers(root, *blobs, media_type=LAYER):
    layers = []
    for blob in blobs:
        digest = hashlib.sha256(blob).hexdigest()
        (root / digest).write_bytes(blob)
        layers.append((f"sha256:{digest}", len(blob), media_type))
    return layers


SCRIPT = ("app/demo.py", tarfile.REGTYPE, GRADIO_DEFAULT.encode())


def _scan_claim(tmp_path, layers, env=()):
    layout = SimpleNamespace(_blob_path=lambda digest: tmp_path / digest.split(":", 1)[1])
    detection = SimpleNamespace(name="Gradio", entrypoint=["python", "demo.py"], ports=[7860],
                                port_from_source=False)
    config = SimpleNamespace(workdir="/app", _framework_detection=detection)
    runtime = {"WorkingDir": "/app", "Entrypoint": ["python", "demo.py"], "Env": list(env)}
    return listener_record._gradio_claim(layout, runtime, layers, config, ["python", "demo.py"], {})


def test_scan_claims_from_a_plain_or_gzip_top_layer(tmp_path):
    assert _scan_claim(tmp_path, _layers(tmp_path, _tar(SCRIPT))) == [
        {"origin": "framework-default", "port": 7860}
    ]
    assert _scan_claim(tmp_path, _layers(tmp_path, _tar(SCRIPT, gzip_layer=True),
                                         media_type=LAYER + "+gzip"))
    assert _scan_claim(tmp_path, _layers(tmp_path, _tar(SCRIPT)), env=["GRADIO_SERVER_PORT=7000"]) == [
        {"origin": "environment", "env": "GRADIO_SERVER_PORT"}
    ]


@pytest.mark.parametrize(
    "layers",
    [
        [[("app/demo.py", tarfile.SYMTYPE, "/elsewhere.py")]],
        [[("app/other.py", tarfile.REGTYPE, b""), ("app/demo.py", tarfile.LNKTYPE, "app/other.py")]],
        [[SCRIPT, SCRIPT]],
        [[SCRIPT, ("app/.wh.demo.py", tarfile.REGTYPE, b"")]],
        [[SCRIPT, ("app/.wh..wh..opq", tarfile.REGTYPE, b"")]],
        [[("app", tarfile.SYMTYPE, "/srv")], [SCRIPT]],
        [[("app/gradio.py", tarfile.REGTYPE, b"")], [SCRIPT]],
        [[("app/gradio/__init__.py", tarfile.REGTYPE, b"")], [SCRIPT]],
        [[("app/sitecustom.py", tarfile.REGTYPE, b"from dotenv import x")], [SCRIPT]],
        [[SCRIPT, ("../escape", tarfile.REGTYPE, b"")]],
        [[SCRIPT], [("app/other.py", tarfile.REGTYPE, b"")]],
        [[("app/demo.py", tarfile.REGTYPE, b"import gradio as gr\ndemo = gr.Blocks(\n")]],
        [[("app/demo.py", tarfile.REGTYPE, b"\xff\xfe")]],
    ],
    ids=[
        "symlink", "hardlink", "duplicate", "whiteout", "opaque-whiteout", "ancestor-symlink",
        "shadow-module", "shadow-package", "lower-layer-marker", "parent-reference",
        "script-not-in-top-layer", "syntax-error", "undecodable",
    ],
)
def test_scan_fails_closed_on_unestablished_layers(tmp_path, layers):
    assert _scan_claim(tmp_path, _layers(tmp_path, *(_tar(*members) for members in layers))) == []


def test_scan_refuses_unsupported_compression(tmp_path):
    assert _scan_claim(tmp_path, _layers(tmp_path, _tar(SCRIPT), media_type=LAYER + "+zstd")) == []


def test_scan_rejects_a_layer_that_changed_after_verification(tmp_path):
    layers = _layers(tmp_path, _tar(SCRIPT))
    (tmp_path / layers[0][0].split(":", 1)[1]).write_bytes(_tar(SCRIPT) + b"\0" * 1024)
    with pytest.raises(image_validation.ImageValidationError, match="changed"):
        _scan_claim(tmp_path, layers)


# --- build command ------------------------------------------------------------------------------

def _cli_project(tmp_path, monkeypatch, files=None):
    context = _project(tmp_path, files or GRADIO)
    config = tmp_path / "pycontainer.toml"
    config.write_text(
        f'[build]\ncontext-dir = "{context.name}"\noutput-dir = "output"\n'
        'base-image = "python:3.11-slim"\nuse-cache = false\n'
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(builder.ImageBuilder, "_pull_base_image",
                        lambda self, layers_dir, os_name, arch: ([], copy.deepcopy(BASE)))
    pushes = []
    monkeypatch.setattr(builder.ImageBuilder, "push", lambda self, **kwargs: pushes.append(kwargs))
    return config, pushes


def test_build_writes_a_record_that_validate_image_matches(tmp_path, monkeypatch, capsys):
    config, pushes = _cli_project(tmp_path, monkeypatch)
    record = tmp_path / "listener.json"
    assert _run(monkeypatch, ["build", "--config", str(config), "--write-listener-record", str(record),
                              "--validate", "--push"]) == 0
    out = capsys.readouterr().out
    assert "Wrote listener record (advisory claim, not proof of a bind):" in out
    assert len(pushes) == 1 and "Listener record:" not in out
    entry = json.loads(record.read_bytes())["images"][0]
    assert entry["listeners"] == [{"origin": "framework-default", "port": 7860}]
    assert not list(tmp_path.glob("listener.json.*"))

    assert _run(monkeypatch, ["validate", "image", "--output", "output",
                              "--listener-record", str(record), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["listener_record"]["status"] == "matched"


def test_build_without_the_flag_writes_no_record(tmp_path, monkeypatch, capsys):
    config, pushes = _cli_project(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "write_listener_record", lambda *args: pytest.fail("no record requested"))
    assert _run(monkeypatch, ["build", "--config", str(config), "--validate", "--push"]) == 0
    out = capsys.readouterr().out
    assert "listener record" not in out.lower() and len(pushes) == 1
    assert not [path for path in tmp_path.rglob("*.json") if "output" not in path.parts]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--write-listener-record", ""], "must not be empty"),
        (["--write-listener-record", "record.json", "--dry-run"], "cannot be used with --dry-run"),
        (["--write-listener-record", "output/record.json"], "outside the output directory"),
        (["--write-listener-record", "output"], "outside the output directory"),
        (["--write-listener-record", "context"], "must name a file"),
        (["--write-listener-record", "missing/record.json"], "existing directory"),
        (["--write-listener-record", "record.json", "--python-version", "3.11,3.12"],
         "not supported for Python version matrices"),
        (["--write-listener-record", "report.json", "--scan", "--scan-report", "context/../report.json"],
         "must not be the scan report path"),
    ],
)
def test_build_record_usage_errors_precede_building(tmp_path, monkeypatch, capsys, args, message):
    config, _ = _cli_project(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "ImageBuilder", lambda *_: pytest.fail("must reject before building"))
    assert _run(monkeypatch, ["build", "--config", str(config), *args]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(("name", "extra"), [
    ("pyproject.toml", []),
    ("uv.lock", []),
    ("resolved.txt", ["--requirements", "resolved.txt"]),
])
def test_build_record_does_not_create_a_discoverable_input(tmp_path, monkeypatch, capsys, name, extra):
    config, _ = _cli_project(tmp_path, monkeypatch)
    target = tmp_path / "context" / name
    monkeypatch.setattr(cli, "ImageBuilder", lambda *_: pytest.fail("must reject before building"))
    assert _run(monkeypatch, ["build", "--config", str(config), "--write-listener-record", str(target), *extra]) == 2
    assert "must not be a project metadata or dependency input path" in capsys.readouterr().err
    assert not target.exists()


@pytest.mark.parametrize("name", ["pycontainer.toml", "context/demo.py", "context/settings.json"])
def test_build_record_never_replaces_an_unrelated_file(tmp_path, monkeypatch, capsys, name):
    config, _ = _cli_project(tmp_path, monkeypatch)
    target = tmp_path / name
    if not target.exists():
        target.write_text('{"schema": "not-a-listener-record", "version": 1}\n')
    before = target.read_bytes()
    monkeypatch.setattr(cli, "ImageBuilder", lambda *_: pytest.fail("must reject before building"))
    assert _run(monkeypatch, ["build", "--config", str(config), "--write-listener-record", name]) == 2
    assert "is not a listener record, so it was not replaced" in capsys.readouterr().err
    assert target.read_bytes() == before


def test_build_record_never_replaces_a_link_even_to_a_record(tmp_path, monkeypatch, capsys):
    config, _ = _cli_project(tmp_path, monkeypatch)
    target = tmp_path / "elsewhere.json"
    target.write_bytes(_encode(_valid()))
    link = tmp_path / "listener.json"
    try:
        link.symlink_to(target)
    except OSError as error:
        pytest.skip(f"File symlinks unavailable: {error}")
    monkeypatch.setattr(cli, "ImageBuilder", lambda *_: pytest.fail("must reject before building"))
    assert _run(monkeypatch, ["build", "--config", str(config), "--write-listener-record", "listener.json"]) == 2
    assert "is not a regular file" in capsys.readouterr().err
    assert link.is_symlink() and target.read_bytes() == _encode(_valid())


def test_build_record_in_the_context_is_written_then_refreshed(tmp_path, monkeypatch, capsys):
    config, _ = _cli_project(tmp_path, monkeypatch)
    record = tmp_path / "context" / "listener.json"
    args = ["build", "--config", str(config), "--write-listener-record", "context/listener.json"]
    assert _run(monkeypatch, args) == 0
    first = json.loads(record.read_bytes())["images"][0]["manifest_digest"]
    _write(tmp_path / "context", "demo.py", GRADIO_DEFAULT + "# edited\n")
    assert _run(monkeypatch, args) == 0
    second = json.loads(record.read_bytes())["images"][0]["manifest_digest"]
    index = json.loads((tmp_path / "output" / "index.json").read_bytes())
    assert first != second and [entry["digest"] for entry in index["manifests"]] == [second]
    assert "Wrote listener record" in capsys.readouterr().out


def _layout_files(output):
    return {path.relative_to(output).as_posix(): path.read_bytes()
            for path in output.rglob("*") if path.is_file()}


def _image_paths(output):
    blobs = output / "blobs" / "sha256"
    [entry] = json.loads((output / "index.json").read_bytes())["manifests"]
    manifest = json.loads((blobs / entry["digest"].split(":", 1)[1]).read_bytes())
    names = set()
    for layer in manifest["layers"]:
        with tarfile.open(blobs / layer["digest"].split(":", 1)[1]) as tar:
            names.update(tar.getnames())
    return names


def test_build_record_in_the_context_is_not_an_input_of_the_next_build(tmp_path, monkeypatch):
    decoy = '{"decoy": true}\n'
    config, _ = _cli_project(
        tmp_path, monkeypatch, {**GRADIO, "listener1.json": decoy, "sub/listener[1].json": decoy},
    )
    config.write_text(config.read_text().replace(
        "use-cache = false", 'use-cache = true\ncache-dir = "cache"\ninclude-paths = ["."]',
    ))
    lookups = []
    get_layer = builder.LayerCache.get_layer

    def recorded(self, files, **kwargs):
        cached = get_layer(self, files, **kwargs)
        lookups.append(({relative.as_posix() for _, relative in files}, cached is not None))
        return cached

    monkeypatch.setattr(builder.LayerCache, "get_layer", recorded)
    record = tmp_path / "context" / "listener[1].json"
    output = tmp_path / "output"
    args = ["build", "--config", str(config), "--write-listener-record", "context/listener[1].json"]

    assert _run(monkeypatch, args) == 0
    first = (_layout_files(output), record.read_bytes())
    lookups.clear()
    assert _run(monkeypatch, args) == 0
    assert (_layout_files(output), record.read_bytes()) == first
    expected = {"demo.py", "listener1.json", "requirements.txt", "sub/listener[1].json"}
    assert lookups == [(expected, True)]
    assert {name.removeprefix("app/") for name in _image_paths(output)} == expected


def test_build_record_never_replaces_a_file_the_build_created(tmp_path, monkeypatch, capsys):
    config, pushes = _cli_project(tmp_path, monkeypatch)
    record = tmp_path / "listener.json"
    build = builder.ImageBuilder.build

    def build_then_create(self):
        result = build(self)
        record.write_text("created during the build\n")
        return result

    monkeypatch.setattr(builder.ImageBuilder, "build", build_then_create)
    code = _run(monkeypatch, ["build", "--config", str(config), "--write-listener-record", "listener.json",
                              "--validate", "--push"])
    err = capsys.readouterr().err
    assert code == 1 and pushes == [] and record.read_text() == "created during the build\n"
    assert "is not a listener record, so it was not replaced" in err
    assert "nothing was validated or pushed" in err


def test_build_record_write_failure_stops_before_validation_and_push(tmp_path, monkeypatch, capsys):
    config, pushes = _cli_project(tmp_path, monkeypatch)
    with config.open("a") as stream:
        stream.write('\n[build.build-args]\nTOKEN = "declared-default"\n')

    def fail(*args):
        raise OSError(f"disk full {SECRET}")

    monkeypatch.setattr(cli, "write_listener_record", fail)
    monkeypatch.setattr(cli, "validate_image", lambda *args, **kwargs: pytest.fail("must not validate"))
    code = _run(monkeypatch, ["build", "--config", str(config), "--build-arg", f"TOKEN={SECRET}",
                              "--write-listener-record", "record.json", "--validate", "--push"])
    err = capsys.readouterr().err
    assert code == 1 and pushes == [] and SECRET not in err
    assert "could not write listener record" in err and "nothing was validated or pushed" in err
    assert (tmp_path / "output" / "index.json").is_file() and not (tmp_path / "record.json").exists()
