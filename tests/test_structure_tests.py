"""Offline container structure tests (`pycontainer test`)."""
import gzip
import io
import json
import socket
import sys
import tarfile
from pathlib import Path

import pytest
from test_layer_inspect import CONFIG_TYPE, INDEX_TYPE, MANIFEST_TYPE, sha

from pycontainer import cli, structure_tests
from pycontainer.local_image import OCI_GZIP_LAYER
from pycontainer.structure_tests import StructureTestConfigError, load_config, load_image, run_tests

REPO_ROOT = Path(__file__).resolve().parents[1]

RUNTIME = {
    "Env": ["PATH=/usr/bin", "APP_ENV=prod", "EMPTY="],
    "Entrypoint": ["/usr/bin/app"],
    "Cmd": ["--serve"],
    "WorkingDir": "/app",
    "User": "1000:1000",
    "ExposedPorts": {"8080/tcp": {}, "53/udp": {}},
    "Labels": {"org.opencontainers.image.version": "1.2.3"},
}


def _file(content: bytes, mode=0o644, uid=0, gid=0):
    return {"mode": mode, "uid": uid, "gid": gid, "data": content}


def _layer(*entries) -> bytes:
    """Like test_layer_inspect.tar, but dict entries may also carry file ``data``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, content in entries:
            if content is None:
                content = {"type": tarfile.DIRTYPE, "mode": 0o755}
            elif isinstance(content, bytes):
                content = {"data": content}
            info = tarfile.TarInfo(name)
            info.mtime = 0
            data = content.get("data")
            for key, value in content.items():
                if key != "data":
                    setattr(info, key, value)
            if data is not None:
                info.size = len(data)
            archive.addfile(info, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


LOWER = _layer(
    ("usr", None), ("usr/bin", None),
    ("usr/bin/app", _file(b"#!/bin/sh\necho hello\n", mode=0o755, uid=1000, gid=1000)),
    ("usr/bin/su", _file(b"su", mode=0o4755)),
    ("etc", None),
    ("etc/os-release", b"ID=test\nVERSION=1\n"),
    ("etc/old", b"old\n"),
    ("opt", None), ("opt/data", None), ("opt/data/a", b"a"),
    ("data", None),
    ("data/orig", b"original bytes\n"),
    ("data/hard", {"type": tarfile.LNKTYPE, "linkname": "data/orig", "mode": 0o644}),
    ("data/ghost", b"ghost bytes\n"),
    ("data/ghostlink", {"type": tarfile.LNKTYPE, "linkname": "data/ghost", "mode": 0o644}),
    ("link", {"type": tarfile.SYMTYPE, "linkname": "usr/bin/app", "mode": 0o777}),
    ("abslink", {"type": tarfile.SYMTYPE, "linkname": "/etc/os-release", "mode": 0o777}),
    ("escape", {"type": tarfile.SYMTYPE, "linkname": "../../etc/os-release", "mode": 0o777}),
    ("loop1", {"type": tarfile.SYMTYPE, "linkname": "loop2", "mode": 0o777}),
    ("loop2", {"type": tarfile.SYMTYPE, "linkname": "loop1", "mode": 0o777}),
    ("dangling", {"type": tarfile.SYMTYPE, "linkname": "/nowhere", "mode": 0o777}),
)
UPPER = _layer(
    ("etc/.wh.old", b""),
    ("opt/data/.wh..wh..opq", b""),
    ("opt/data/b", b"b"),
    ("data/orig", b"replaced\n"),
    ("data/.wh.ghost", b""),
)


class Layout:
    def __init__(self, root: Path):
        self.root = root
        (root / "blobs" / "sha256").mkdir(parents=True)
        (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
        self.descriptors = []

    def blob(self, data: bytes, media_type: str) -> dict:
        (self.root / "blobs" / "sha256" / sha(data).split(":")[1]).write_bytes(data)
        return {"mediaType": media_type, "digest": sha(data), "size": len(data)}

    def add(self, layers, runtime=None, arch="amd64", ref=None):
        blobs = [self.blob(gzip.compress(layer, mtime=0), OCI_GZIP_LAYER) for layer in layers]
        config = {
            "architecture": arch, "os": "linux", "config": runtime if runtime is not None else RUNTIME,
            "rootfs": {"type": "layers", "diff_ids": [sha(layer) for layer in layers]},
        }
        manifest = {
            "schemaVersion": 2, "mediaType": MANIFEST_TYPE,
            "config": self.blob(json.dumps(config).encode(), CONFIG_TYPE), "layers": blobs,
        }
        descriptor = self.blob(json.dumps(manifest).encode(), MANIFEST_TYPE)
        descriptor["platform"] = {"os": "linux", "architecture": arch}
        if ref:
            descriptor["annotations"] = {"org.opencontainers.image.ref.name": ref}
        self.descriptors.append(descriptor)
        (self.root / "index.json").write_text(
            json.dumps({"schemaVersion": 2, "mediaType": INDEX_TYPE, "manifests": self.descriptors})
        )
        return blobs


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("structure tests must not contact a network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def image_dir(tmp_path):
    Layout(tmp_path / "image").add([LOWER, UPPER])
    return tmp_path / "image"


def _config(tmp_path, body, name="tests.json") -> Path:
    path = tmp_path / name
    path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return path


def _results(tmp_path, image_dir, body, **image):
    report = run_tests(load_config(_config(tmp_path, body)), load_image(image_dir, **image))
    return {result["name"]: result for result in report["results"]}


def _exists(name, path, should=True, **extra):
    return {"name": name, "path": path, "shouldExist": should, **extra}


def _contents(name, path, expected=(), excluded=()):
    return {"name": name, "path": path, "expectedContents": list(expected), "excludedContents": list(excluded)}


def _run(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["pycontainer", *args])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


def _config_error(tmp_path, body, name="tests.json") -> str:
    with pytest.raises(StructureTestConfigError) as error:
        load_config(_config(tmp_path, body, name))
    return str(error.value)


def test_existence_follows_whiteouts_opaque_dirs_and_lstat_semantics(tmp_path, image_dir):
    results = _results(tmp_path, image_dir, {"schemaVersion": "2.0.0", "fileExistenceTests": [
        _exists("app", "/usr/bin/app", permissions="-rwxr-xr-x", uid=1000, gid=1000, isExecutableBy="other"),
        _exists("setuid", "/usr/bin/su", permissions="urwxr-xr-x"),
        _exists("dir", "/etc", permissions="drwxr-xr-x"),
        _exists("symlink itself", "/link", permissions="Lrwxrwxrwx"),
        _exists("dangling symlink exists", "/dangling"),
        _exists("whited out", "/etc/old", should=False),
        _exists("opaque hides lower", "/opt/data/a", should=False),
        _exists("opaque keeps upper", "/opt/data/b"),
        _exists("hardlink survives whiteout", "/data/ghostlink"),
        _exists("normalized", "/usr/./bin/../bin//app"),
        _exists("wrong mode", "/usr/bin/app", permissions="-rwxrwxrwx"),
        _exists("wrong uid", "/usr/bin/app", uid=0),
        _exists("not executable", "/etc/os-release", isExecutableBy="any"),
        _exists("missing", "/nope"),
        _exists("present", "/etc/os-release", should=False),
        _exists("through file", "/etc/os-release/x"),
    ]})
    passed = {name for name, result in results.items() if result["status"] == "pass"}
    assert passed == {
        "app", "setuid", "dir", "symlink itself", "dangling symlink exists", "whited out",
        "opaque hides lower", "opaque keeps upper", "hardlink survives whiteout", "normalized",
    }
    assert results["wrong mode"]["message"] == "/usr/bin/app permissions are -rwxr-xr-x, expected -rwxrwxrwx"
    assert results["wrong uid"]["message"] == "/usr/bin/app uid is 1000, expected 0"
    assert results["not executable"]["message"] == "/etc/os-release is not executable by any"
    assert results["missing"]["message"] == "/nope does not exist"
    assert results["present"]["message"] == "/etc/os-release exists but should not"
    assert results["through file"]["message"] == "/etc/os-release/x does not exist"


def test_content_resolves_symlinks_hardlinks_and_reports_failures(tmp_path, image_dir):
    results = _results(tmp_path, image_dir, {"schemaVersion": "2.0.0", "fileContentTests": [
        _contents("file", "/etc/os-release", [r"(?m)^ID=test$", r"\AID="], ["DEBUG", r"^VERSION"]),
        _contents("relative symlink", "/link", ["echo hello"]),
        _contents("absolute symlink", "/abslink", ["VERSION=1"]),
        _contents("hardlink keeps original after overwrite", "/data/hard", ["original bytes"], ["replaced"]),
        _contents("hardlink keeps original after whiteout", "/data/ghostlink", ["ghost bytes"]),
        _contents("overwritten path", "/data/orig", ["replaced"]),
        _contents("missing expected", "/etc/os-release", ["ID=other"]),
        _contents("found excluded", "/etc/os-release", [], ["VERSION"]),
        _contents("directory", "/etc"),
        _contents("loop", "/loop1"),
        _contents("escape", "/escape"),
        _contents("whited out", "/etc/old"),
    ]})
    for name in ("file", "relative symlink", "absolute symlink", "hardlink keeps original after overwrite",
                 "hardlink keeps original after whiteout", "overwritten path"):
        assert results[name]["status"] == "pass", results[name]
    assert results["missing expected"]["message"] == (
        "expected content matching 'ID=other' not found in /etc/os-release"
    )
    assert results["found excluded"]["message"] == "excluded content matching 'VERSION' found in /etc/os-release"
    assert results["directory"]["message"] == "/etc is a directory"
    assert "symlink hops" in results["loop"]["message"]
    assert "escapes the image root" in results["escape"]["message"]
    assert "is missing" in results["whited out"]["message"]
    assert all(results[name]["status"] == "fail" for name in
               ("missing expected", "found excluded", "directory", "loop", "escape", "whited out"))


def test_content_over_cap_fails_instead_of_truncating(tmp_path, image_dir, monkeypatch):
    monkeypatch.setattr(structure_tests, "MAX_CONTENT_BYTES", 4)
    results = _results(tmp_path, image_dir, {"schemaVersion": "2.0.0", "fileContentTests": [
        _contents("big", "/etc/os-release", ["ID"]),
    ]})
    assert results["big"]["status"] == "fail"
    assert results["big"]["message"] == "/etc/os-release is 18 bytes, exceeding the 4-byte content limit"


def test_metadata_passes_and_reports_each_mismatch(tmp_path, image_dir):
    passing = {
        "env": [{"key": "APP_ENV", "value": "prod"}, {"key": "PATH", "value": "^/usr", "isRegex": True},
                {"key": "EMPTY", "value": ""}],
        "labels": [{"key": "org.opencontainers.image.version", "value": r"^\d+\.\d+\.\d+$", "isRegex": True}],
        "entrypoint": ["/usr/bin/app"], "cmd": ["--serve"], "workdir": "/app", "user": "1000:1000",
        "exposedPorts": ["8080", "8080/tcp", "53/udp"], "unexposedPorts": ["22", "53/tcp"],
    }
    results = _results(tmp_path, image_dir, {"schemaVersion": "2.0.0", "metadataTest": passing})
    assert results["Metadata Test"] == {
        "name": "Metadata Test", "type": "metadata", "status": "pass", "message": "image metadata matches",
    }
    failing = {
        "env": [{"key": "APP_ENV", "value": "dev"}, {"key": "MISSING", "value": "x"}],
        "labels": [{"key": "org.opencontainers.image.version", "value": "^2", "isRegex": True}],
        "entrypoint": [], "cmd": ["--other"], "workdir": "/", "user": "root",
        "exposedPorts": ["9090"], "unexposedPorts": ["8080"],
    }
    message = _results(tmp_path, image_dir, {"schemaVersion": "2.0.0", "metadataTest": failing})[
        "Metadata Test"]["message"]
    assert message.split("; ") == [
        "env 'APP_ENV' is 'prod', expected 'dev'",
        "env 'MISSING' is not set",
        "label 'org.opencontainers.image.version' is '1.2.3', expected to match '^2'",
        'entrypoint is ["/usr/bin/app"], expected []',
        'cmd is ["--serve"], expected ["--other"]',
        "workdir is '/app', expected '/'",
        "user is '1000:1000', expected 'root'",
        "port 9090 is not exposed",
        "port 8080 is exposed",
    ]


@pytest.mark.parametrize(("body", "message"), [
    ({"schemaVersion": "1.0.0"}, 'schemaVersion "1.0.0" is not supported; use "2.0.0"'),
    ({"fileExistenceTests": []}, "schemaVersion null is not supported"),
    ({"schemaVersion": "2.0.0", "commandTests": [{"name": "python version", "command": "python"}]},
     "commandTests ('python version') requires a container runtime; not supported offline."),
    ({"schemaVersion": "2.0.0", "licenseTests": [{"debian": True}]}, "licenseTests are not supported."),
    ({"schemaVersion": "2.0.0", "globalEnvVars": []}, "unsupported top-level key(s): globalEnvVars."),
    ({"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("x", "/a", isExecutableBy="owner", mode="x")]},
     "fileExistenceTests 'x' has unsupported field(s): mode."),
    ({"schemaVersion": "2.0.0", "fileContentTests": [{**_contents("c", "/a"), "expectedOutput": []}]},
     "fileContentTests 'c' has unsupported field(s): expectedOutput."),
    ({"schemaVersion": "2.0.0", "metadataTest": {"volumes": []}}, "metadataTest has unsupported field(s): volumes."),
    ({"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("x", "/../etc")]}, "escapes the image root."),
    ({"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("x", "/a/../../b")]}, "escapes the image root."),
    ({"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("x", "etc/passwd")]}, "must be an absolute image path."),
    ({"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("x", "/a\x00b")]}, "contains a NUL byte."),
    ({"schemaVersion": "2.0.0", "fileExistenceTests": [{"name": "x", "path": "/a"}]},
     "shouldExist is required and must be a boolean."),
    ({"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("x", "/a", should=False, uid=0)]},
     "sets uid but shouldExist is false."),
    ({"schemaVersion": "2.0.0", "fileContentTests": [_contents("c", "/a", ["("])]},
     "is not a valid Python regular expression"),
    ({"schemaVersion": "2.0.0", "fileContentTests": [_contents("c", "/a", ["x" * 1025])]},
     "exceeds 1024 characters."),
    ({"schemaVersion": "2.0.0", "fileExistenceTests": [_exists(f"t{i}", "/a") for i in range(1001)]},
     "defines 1001 tests; the limit is 1000."),
])
def test_rejects_unsupported_or_invalid_configs(tmp_path, body, message):
    assert message in _config_error(tmp_path, body)


def test_json_config_rejects_duplicate_keys_and_oversize(tmp_path):
    assert "Duplicate JSON key" in _config_error(tmp_path, '{"schemaVersion": "2.0.0", "schemaVersion": "2.0.0"}')
    big = json.dumps({"schemaVersion": "2.0.0", "pad": "x" * structure_tests.MAX_CONFIG_BYTES})
    assert "exceeds the 1048576-byte limit" in _config_error(tmp_path, big)
    assert "must end in .json, .yaml or .yml" in _config_error(tmp_path, "{}", "tests.toml")


def test_pattern_at_the_limit_is_accepted(tmp_path):
    tests = load_config(_config(tmp_path, {"schemaVersion": "2.0.0", "fileContentTests": [
        _contents("c", "/a", ["x" * 1024]),
    ]}))
    assert tests[0].patterns["expectedContents"][0].pattern == "x" * 1024


def test_yaml_without_parser_reports_install_hint(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "yaml", None)
    message = _config_error(tmp_path, 'schemaVersion: "2.0.0"\n', "tests.yaml")
    assert message.endswith('YAML configs need the optional parser: pip install "pycontainer-build[yaml]"')


YAML_CONFIG = """\
schemaVersion: "2.0.0"
metadataTest:
  workdir: /app
fileExistenceTests:
  - name: app
    path: /usr/bin/app
    shouldExist: true
    permissions: "-rwxr-xr-x"
fileContentTests:
  - name: release
    path: /etc/os-release
    expectedContents: ["ID=test"]
"""


def test_yaml_config_matches_json_shapes(tmp_path, image_dir):
    pytest.importorskip("yaml", reason="YAML structure-test configs require PyYAML")
    yaml_tests = load_config(_config(tmp_path, YAML_CONFIG, "tests.yml"))
    report = run_tests(yaml_tests, load_image(image_dir))
    assert [(r["name"], r["status"]) for r in report["results"]] == [
        ("Metadata Test", "pass"), ("app", "pass"), ("release", "pass"),
    ]


@pytest.mark.parametrize(("body", "message"), [
    ('schemaVersion: "2.0.0"\nschemaVersion: "2.0.0"\n', "duplicate mapping key 'schemaVersion'"),
    ('base: &b {name: x}\nschemaVersion: "2.0.0"\nmetadataTest: *b\n', "anchors and aliases are not supported"),
    ('schemaVersion: !!str 2.0.0\n', "explicit tag"),
    ('schemaVersion: "2.0.0"\nmetadataTest:\n  workdir: 2024-01-01\n', "contains a date value"),
    ('- 1\n', "must contain a mapping"),
])
def test_yaml_rejects_non_plain_documents(tmp_path, body, message):
    pytest.importorskip("yaml", reason="YAML structure-test configs require PyYAML")
    assert message in _config_error(tmp_path, body, "tests.yaml")


def test_cli_exit_codes_and_text_output(tmp_path, image_dir, monkeypatch, capsys):
    good = _config(tmp_path, {"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("app", "/usr/bin/app")]},
                   "good.json")
    bad = _config(tmp_path, {"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("gone", "/gone")]},
                  "bad.json")
    invalid = _config(tmp_path, {"schemaVersion": "2.0.0", "commandTests": []}, "invalid.json")

    assert _run(monkeypatch, ["test", "--config", str(good), "--output", str(image_dir)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("Image sha256:") and out[0].endswith("(linux/amd64)")
    assert out[1:] == ["PASS app: file existence and attributes match", "1 tests: 1 passed, 0 failed."]

    assert _run(monkeypatch, ["test", "--config", str(good), "--config", str(bad), "--output", str(image_dir)]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[2:] == ["FAIL gone: /gone does not exist", "2 tests: 1 passed, 1 failed."]

    assert _run(monkeypatch, ["test", "--config", str(invalid), "--output", str(image_dir)]) == 2
    assert "commandTests requires a container runtime" in capsys.readouterr().err
    assert _run(monkeypatch, ["test", "--config", str(good), "--output", str(tmp_path / "none")]) == 2
    assert capsys.readouterr().err.startswith("error: ")
    assert _run(monkeypatch, ["test", "--config", str(good), "--tag", ""]) == 2
    assert "--tag must not be empty" in capsys.readouterr().err
    assert _run(monkeypatch, ["test", "--output", str(image_dir)]) == 2


def test_cli_json_output_shape(tmp_path, image_dir, monkeypatch, capsys):
    config = _config(tmp_path, {"schemaVersion": "2.0.0", "metadataTest": {"workdir": "/srv"},
                                "fileContentTests": [_contents("release", "/etc/os-release", ["ID=test"])]})
    assert _run(monkeypatch, ["test", "--config", str(config), "--output", str(image_dir), "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["image"].startswith("sha256:") and report["platform"] == "linux/amd64"
    assert report["results"] == [
        {"name": "Metadata Test", "type": "metadata", "status": "fail", "message": "workdir is '/app', expected '/srv'"},
        {"name": "release", "type": "fileContent", "status": "pass", "message": "file contents match"},
    ]
    assert report["summary"] == {"total": 2, "passed": 1, "failed": 1}


def test_cli_corrupt_layer_blob_is_integrity_error(tmp_path, monkeypatch, capsys):
    layout = Layout(tmp_path / "image")
    blob = layout.add([LOWER])[0]
    path = tmp_path / "image" / "blobs" / "sha256" / blob["digest"].split(":")[1]
    data = bytearray(path.read_bytes())
    data[-1] ^= 0xFF
    path.write_bytes(bytes(data))
    config = _config(tmp_path, {"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("app", "/usr/bin/app")]})
    assert _run(monkeypatch, ["test", "--config", str(config), "--output", str(tmp_path / "image")]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_wrong_diff_id_is_integrity_error(tmp_path, monkeypatch, capsys):
    layout = Layout(tmp_path / "image")
    blobs = [layout.blob(gzip.compress(LOWER, mtime=0), OCI_GZIP_LAYER)]
    image_config = {"architecture": "amd64", "os": "linux", "config": RUNTIME,
                    "rootfs": {"type": "layers", "diff_ids": [sha(b"not the layer")]}}
    manifest = {"schemaVersion": 2, "mediaType": MANIFEST_TYPE,
                "config": layout.blob(json.dumps(image_config).encode(), CONFIG_TYPE), "layers": blobs}
    descriptor = layout.blob(json.dumps(manifest).encode(), MANIFEST_TYPE)
    (tmp_path / "image" / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "mediaType": INDEX_TYPE, "manifests": [descriptor]}))
    config = _config(tmp_path, {"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("app", "/usr/bin/app")]})
    assert _run(monkeypatch, ["test", "--config", str(config), "--output", str(tmp_path / "image")]) == 2
    assert "error:" in capsys.readouterr().err


def test_platform_selection_in_multi_platform_index(tmp_path, monkeypatch, capsys):
    layout = Layout(tmp_path / "image")
    layout.add([_layer(("amd", b"x"))], arch="amd64")
    layout.add([_layer(("arm", b"x"))], arch="arm64")
    config = _config(tmp_path, {"schemaVersion": "2.0.0", "fileExistenceTests": [_exists("arm only", "/arm")]})
    base = ["test", "--config", str(config), "--output", str(tmp_path / "image")]
    assert _run(monkeypatch, [*base, "--platform", "linux/arm64"]) == 0
    assert "(linux/arm64)" in capsys.readouterr().out
    assert _run(monkeypatch, [*base, "--platform", "linux/amd64"]) == 1
    capsys.readouterr()
    assert _run(monkeypatch, base) == 2
    assert "error:" in capsys.readouterr().err


def test_example_config_runs_against_matching_image(tmp_path):
    main = (REPO_ROOT / "examples" / "fastapi-app" / "app" / "main.py").read_bytes()
    runtime = {"WorkingDir": "/app", "ExposedPorts": {"8000/tcp": {}},
               "Labels": {"org.opencontainers.image.version": "0.7.0"}}
    Layout(tmp_path / "image").add([_layer(("app", None), ("app/app", None), ("app/app/main.py", main))], runtime)
    tests = load_config(REPO_ROOT / "examples" / "structure-tests" / "tests.json")
    report = run_tests(tests, load_image(tmp_path / "image"))
    assert report["summary"] == {"total": 4, "passed": 4, "failed": 0}, report
