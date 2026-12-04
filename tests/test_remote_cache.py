"""Hermetic tests for the registry-backed remote application-layer cache."""
import base64
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import tarfile
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, replace
from email.message import Message
from pathlib import Path

import pytest

from pycontainer import remote_cache
from pycontainer import auth as auth_module
from pycontainer import builder as builder_module
from pycontainer import cache as cache_module
from pycontainer import cli as cli_module
from pycontainer.auth import (
    AzureCLIAuthProvider,
    ChainAuthProvider,
    EnvironmentAuthProvider,
    RegistryAuth,
)
from pycontainer.blob_store import BlobIntegrityError
from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig
from pycontainer.fs_utils import select_context_files
from pycontainer.history import BuildHistory
from pycontainer.preview import plan_app_layer
from pycontainer.registry_client import (
    RegistryAuthenticationError,
    RegistryClient,
    RegistryConnectionError,
    RegistryQuotaError,
    RegistryRateLimitError,
    RegistryRequestError,
    SafeRedirect,
)
from pycontainer.remote_cache import (
    RegistryCacheRef,
    RegistryLayerCache,
    RemoteCacheError,
    app_layer_cache_key,
    build_record,
    cache_tag,
    parse_cache_spec,
)
from test_lockfiles import indexes


CACHE_HOST = "cache.example"
CACHE_REPO = "team/app-cache"
CACHE_SPEC = f"type=registry,ref={CACHE_HOST}/{CACHE_REPO}"
STORAGE_HOST = "storage.example"
CACHE_AUTH = "Basic " + base64.b64encode(b"cache-user:cache-pass").decode()
BASE_CONFIG = {
    "architecture": "amd64",
    "os": "linux",
    "config": {"Env": [], "WorkingDir": "/"},
    "rootfs": {"type": "layers", "diff_ids": []},
}


def _digest(data):
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


class _Response:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.headers = headers or {}
        self._body = io.BytesIO(body)

    def read(self, size=-1):
        return self._body.read(size if size is not None else -1)

    def close(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _http_error(url, code, headers=None, body=b""):
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError(url, code, "error", message, io.BytesIO(body))


class FakeRegistry:
    """In-memory Registry v2 subset reached through patched transports."""

    def __init__(self):
        self.blobs = {}
        self.manifests = {}
        self.requests = []
        self.fail = {}
        self.redirect_blobs = False
        self.lock = threading.Lock()
        self._uploads = 0

    def open(self, request, timeout=None):
        if isinstance(request, str):
            request = urllib.request.Request(request)
        url = request.full_url
        parsed = urllib.parse.urlsplit(url)
        method = request.get_method()
        with self.lock:
            self.requests.append(
                (parsed.netloc, method, parsed.path, request.get_header("Authorization"))
            )
        if parsed.netloc == STORAGE_HOST:
            digest = urllib.parse.parse_qs(parsed.query)["digest"][0]
            return self._blob_response(digest)
        if parsed.netloc != CACHE_HOST:
            raise urllib.error.URLError(f"unknown host {parsed.netloc}")
        if request.get_header("Authorization") != CACHE_AUTH:
            raise _http_error(url, 401)

        prefix = f"/v2/{CACHE_REPO}/"
        path = parsed.path[len(prefix):]
        for (fail_method, fail_path), code in self.fail.items():
            if method == fail_method and path.startswith(fail_path):
                raise _http_error(url, code)
        if path.startswith("manifests/"):
            return self._manifest(url, method, path.split("/", 1)[1], request)
        if path == "blobs/uploads/" and method == "POST":
            with self.lock:
                self._uploads += 1
                upload = self._uploads
            return _Response(202, headers={"Location": f"{prefix}blobs/uploads/{upload}"})
        if path.startswith("blobs/uploads/") and method == "PUT":
            digest = urllib.parse.parse_qs(parsed.query)["digest"][0]
            data = request.data.read() if hasattr(request.data, "read") else request.data
            if _digest(data) != digest:
                raise _http_error(url, 400)
            with self.lock:
                self.blobs[digest] = data
            return _Response(201)
        if path.startswith("blobs/"):
            digest = path.split("/", 1)[1]
            if digest not in self.blobs:
                raise _http_error(url, 404)
            if method == "HEAD":
                return _Response(200)
            if self.redirect_blobs:
                raise _http_error(
                    url, 307, {"Location": f"https://{STORAGE_HOST}/b?digest={digest}"}
                )
            return self._blob_response(digest)
        raise _http_error(url, 404)

    def _blob_response(self, digest):
        data = self.blobs[digest]
        return _Response(200, data, {"Content-Length": str(len(data))})

    def _manifest(self, url, method, reference, request):
        if method == "PUT":
            with self.lock:
                self.manifests[reference] = bytes(request.data)
            return _Response(201)
        if reference not in self.manifests:
            raise _http_error(url, 404)
        body = self.manifests[reference]
        return _Response(200, body, {"Docker-Content-Digest": _digest(body)})

    def put_record(self, tag, manifest):
        self.manifests[tag] = json.dumps(manifest).encode()

    def manifest_puts(self):
        return [r for r in self.requests if r[1] == "PUT" and "/manifests/" in r[2]]


@pytest.fixture
def registry(monkeypatch):
    fake = FakeRegistry()
    auth_requests = []

    def fake_auth(host, **_):
        auth_requests.append(host)
        if host == CACHE_HOST:
            return RegistryAuth(username="cache-user", password="cache-pass")
        return RegistryAuth()

    class _Opener:
        def open(self, request, timeout=None):
            return fake.open(request, timeout)

    monkeypatch.setattr(
        "pycontainer.registry_client.urllib.request.build_opener",
        lambda *handlers: _Opener(),
    )
    monkeypatch.setattr(remote_cache, "get_registry_auth", fake_auth)
    monkeypatch.setattr(
        ImageBuilder,
        "_pull_base_image",
        lambda self, layers_dir, os_name, arch: ([], BASE_CONFIG),
    )
    fake.auth_requests = auth_requests
    return fake


def _builder(tmp_path, name, **options):
    context = tmp_path / "context"
    context.mkdir(exist_ok=True)
    if not (context / "app.py").exists():
        (context / "app.py").write_text("print('hello')\n")
    options.setdefault("cache_dir", str(tmp_path / f"{name}-cache"))
    options.setdefault("include_paths", ["app.py"])
    return ImageBuilder(
        BuildConfig(
            context_dir=str(context),
            output_dir=str(tmp_path / f"{name}-out"),
            **options,
        )
    )


def _app_layer(builder, tmp_path, name):
    layers = tmp_path / f"{name}-layers"
    layers.mkdir()
    return builder._create_app_layer(layers, builder.context_include_paths)


def _key_for(builder):
    files = [(Path(builder.config.context_dir) / "app.py", Path("app.py"))]
    identity = builder.cache.files_identity(
        files, "/app", True, namespace=builder.config.cache_identity()
    )
    return app_layer_cache_key(identity)


def _forbid_tar_build(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("expected a remote cache hit, not a rebuild")

    monkeypatch.setattr(ImageBuilder, "_write_app_layer", fail)


def _export(tmp_path, registry):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    layer = _app_layer(writer, tmp_path, "writer")
    return writer, layer


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("type=s3,ref=bucket/app", "#61"),
        ("type=registry", "requires ref"),
        ("ref=cache.example/app", "only type=registry"),
        (f"{CACHE_SPEC},mode=max", "unsupported key"),
        ("type=registry,type=registry,ref=cache.example/app", "more than once"),
        ("type=registry,ref=cache.example/app:tag", "without a tag"),
        (f"type=registry,ref=cache.example/app@sha256:{'a' * 64}", "without a tag"),
        ("registry", "key=value"),
    ],
)
def test_cache_spec_rejects_unsupported_input(spec, message):
    with pytest.raises(ValueError, match=message):
        parse_cache_spec(spec)


def test_cache_spec_and_config_validation():
    assert parse_cache_spec("type=registry,ref=localhost:5000/cache") == RegistryCacheRef(
        "localhost:5000", "cache"
    )
    with pytest.raises(ValueError, match="#61"):
        BuildConfig(cache_from="type=gcs,ref=bucket/cache")
    with pytest.raises(ValueError, match="reproducible"):
        BuildConfig(cache_to=CACHE_SPEC, reproducible=False)


def test_cache_key_covers_sources_and_toolchain(monkeypatch):
    baseline = app_layer_cache_key("v4:sha256:" + "1" * 64)
    assert app_layer_cache_key("v4:sha256:" + "2" * 64) != baseline
    assert app_layer_cache_key("v3:sha256:" + "1" * 64) != baseline
    monkeypatch.setattr(remote_cache.platform, "python_version", lambda: "0.0.0")
    assert app_layer_cache_key("v4:sha256:" + "1" * 64) != baseline
    assert len(cache_tag(baseline)) <= 128


def test_cold_export_then_warm_import_skips_rebuild(tmp_path, registry, monkeypatch):
    writer, cold = _export(tmp_path, registry)
    key = _key_for(writer)
    assert cache_tag(key) in registry.manifests
    assert cold.digest in registry.blobs

    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    _forbid_tar_build(monkeypatch)
    warm = _app_layer(reader, tmp_path, "reader")

    assert (warm.digest, warm.size) == (cold.digest, cold.size)
    assert _digest(Path(warm.tar_path).read_bytes()) == cold.digest
    registry.requests.clear()
    local = _app_layer(reader, tmp_path, "reader-local")
    assert local.digest == cold.digest
    assert registry.requests == []


@pytest.mark.parametrize("hardlinked", [False, True])
def test_preview_matches_exported_and_imported_app_layer(tmp_path, registry, monkeypatch, hardlinked):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC, include_paths=["app.py", "copy.py"])
    context = Path(writer.config.context_dir)
    source, copy = context / "app.py", context / "copy.py"
    if hardlinked:
        try:
            os.link(source, copy)
        except OSError as error:
            pytest.skip(f"Hard links are unavailable: {error}")
    else:
        copy.write_bytes(source.read_bytes())

    exported = _app_layer(writer, tmp_path, "writer")
    files = select_context_files(context, writer.context_include_paths, writer.context_excludes)
    planned_digest, _ = plan_app_layer(files, writer.config.workdir, writer.config.reproducible)
    assert planned_digest == exported.digest
    with tarfile.open(exported.tar_path) as archive:
        assert archive.getmember("app/copy.py").islnk() == hardlinked

    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC, include_paths=["app.py", "copy.py"])
    _forbid_tar_build(monkeypatch)
    imported = _app_layer(reader, tmp_path, "reader")
    assert imported.digest == planned_digest


def test_remote_cache_preserves_build_argument_namespace_and_private_paths(
    tmp_path, registry, monkeypatch
):
    context = tmp_path / "context"
    context.mkdir()
    (context / "private-module.py").write_text("print('hello')\n")

    def builder(name, version, unused, **options):
        return _builder(
            tmp_path, name,
            include_paths=["${MODULE}.py"],
            labels={"version": "${VERSION}"},
            build_args={"MODULE": "private-module", "VERSION": version, "UNUSED": unused},
            **options,
        )

    writer = builder("writer", "release-one", "unused-one", cache_to=CACHE_SPEC)
    cold = _app_layer(writer, tmp_path, "writer")
    reader = builder("reader", "release-one", "unused-two", cache_from=CACHE_SPEC)
    with monkeypatch.context() as patch:
        _forbid_tar_build(patch)
        warm = _app_layer(reader, tmp_path, "reader")
    assert warm.digest == cold.digest
    for build in (writer, reader):
        metadata = build.cache.index_file.read_text(encoding="utf-8")
        assert "private-module" not in metadata
        assert "release-one" not in metadata
        assert all(entry["source_files"] == [] for entry in json.loads(metadata).values())

    real_write = ImageBuilder._write_app_layer
    writes = []

    def record_write(self, *args, **kwargs):
        writes.append(True)
        return real_write(self, *args, **kwargs)

    monkeypatch.setattr(ImageBuilder, "_write_app_layer", record_write)
    changed = builder("changed", "release-two", "unused-two", cache_from=CACHE_SPEC)
    rebuilt = _app_layer(changed, tmp_path, "changed")
    assert writes == [True]
    assert rebuilt.digest == cold.digest


def test_remote_cache_keeps_retained_argument_paths_out_of_local_indexes(
    tmp_path, registry, monkeypatch
):
    value = "private-retained-module"
    context = tmp_path / "context"
    context.mkdir()
    (context / f"{value}.py").write_text("print('hello')\n")

    def builder(name, option):
        config = BuildConfig(
            context_dir=str(context), output_dir=str(tmp_path / f"{name}-out"),
            cache_dir=str(tmp_path / f"{name}-cache"),
            include_paths=["${MODULE}.py"], build_args={"MODULE": value},
            **{option: CACHE_SPEC},
        )
        config.build_args.clear()
        return ImageBuilder(config)

    writer = builder("writer", "cache_to")
    cold = _app_layer(writer, tmp_path, "writer")
    reader = builder("reader", "cache_from")
    with monkeypatch.context() as patch:
        _forbid_tar_build(patch)
        warm = _app_layer(reader, tmp_path, "reader")
    assert warm.digest == cold.digest
    for build in (writer, reader):
        metadata = build.cache.index_file.read_text(encoding="utf-8")
        assert value not in metadata
        assert all(entry["source_files"] == [] for entry in json.loads(metadata).values())


def test_remote_cache_keeps_empty_argument_build_paths_out_of_local_indexes(
    tmp_path, registry, monkeypatch
):
    writer = _builder(tmp_path, "writer", build_args={"EMPTY": ""}, cache_to=CACHE_SPEC)
    cold = _app_layer(writer, tmp_path, "writer")
    reader = _builder(tmp_path, "reader", build_args={"EMPTY": ""}, cache_from=CACHE_SPEC)
    with monkeypatch.context() as patch:
        _forbid_tar_build(patch)
        warm = _app_layer(reader, tmp_path, "reader")
    assert warm.digest == cold.digest
    for build in (writer, reader):
        metadata = build.cache.index_file.read_text(encoding="utf-8")
        assert all(entry["source_files"] == [] for entry in json.loads(metadata).values())


@pytest.mark.parametrize("matrix", [False, True])
def test_remote_cache_reuses_conditional_files_with_retained_redactions(
    tmp_path, registry, monkeypatch, caplog, capsys, matrix
):
    secret = "conditional-sensitive-mode"
    context = tmp_path / "context"
    conditional = context / "features"
    conditional.mkdir(parents=True)
    (conditional / "keep.py").write_text("KEEP = True\n", encoding="utf-8")
    (conditional / "skip.py").write_text("SKIP = True\n", encoding="utf-8")
    rules = [
        {"when": f'MODE == "{secret}" and target.arch == "amd64"', "include": "features/**"},
        {"when": f'MODE == "{secret}"', "exclude": "features/skip.py"},
    ]
    options = {
        "build_args": {"MODE": secret},
        "file_rules": rules,
        "python_versions": ["3.11", "3.12"] if matrix else [],
    }

    def pull_base(builder, _layers_dir, os_name, architecture):
        config = {
            **BASE_CONFIG,
            "os": os_name,
            "architecture": architecture,
            "config": {
                **BASE_CONFIG["config"],
                "Env": [f"PYTHON_VERSION={getattr(builder, 'expected_python_version', '3.11')}.9"],
            },
        }
        return [], config

    def layers(build):
        if matrix:
            return {
                version: child._app_layer
                for version, child in build._python_matrix.children.items()
            }
        return {"single": build._app_layer}

    monkeypatch.setattr(ImageBuilder, "_pull_base_image", pull_base)
    writer = _builder(tmp_path, "conditional-writer", cache_to=CACHE_SPEC, **options)
    writer.build()
    expected = layers(writer)
    planned_digest, _ = plan_app_layer(
        writer.context_files, writer.config.workdir, writer.config.reproducible
    )
    assert len(registry.manifests) == len(expected)
    for layer in expected.values():
        assert layer.digest == planned_digest
        with tarfile.open(layer.tar_path) as archive:
            assert archive.getnames() == ["app/app.py", "app/features/keep.py"]

    registry.requests.clear()
    _forbid_tar_build(monkeypatch)
    reader = _builder(tmp_path, "conditional-reader", cache_from=CACHE_SPEC, **options)
    reader.config.build_args = None
    with caplog.at_level(logging.INFO):
        reader.build()
    assert {version: layer.digest for version, layer in layers(reader).items()} == {
        version: layer.digest for version, layer in expected.items()
    }
    assert len([
        request for request in registry.requests
        if request[1] == "GET" and "/manifests/" in request[2]
    ]) == len(expected)

    registry.requests.clear()
    local = _builder(
        tmp_path, "conditional-local", cache_from=CACHE_SPEC,
        cache_dir=reader.config.cache_dir, **options,
    )
    local.config.build_args = None
    local.build()
    assert {version: layer.digest for version, layer in layers(local).items()} == {
        version: layer.digest for version, layer in expected.items()
    }
    assert not registry.requests
    for build in (writer, reader, local):
        metadata = build.cache.index_file.read_text(encoding="utf-8")
        assert secret not in metadata
        assert all(not entry["source_files"] for entry in json.loads(metadata).values())
        assert build.config.redact(secret) == "<redacted>"
    assert secret not in capsys.readouterr().out + caplog.text


@pytest.mark.parametrize("change_during", ["emission", "remote-fetch"])
def test_remote_cache_rechecks_new_conditionally_selected_files(
    tmp_path, registry, monkeypatch, change_during
):
    options = {
        "build_args": {"MODE": "dev"},
        "file_rules": [{"when": 'MODE == "dev"', "include": "features/**"}],
    }
    writer = _builder(tmp_path, "conditional-writer", cache_to=CACHE_SPEC, **options)
    conditional = Path(writer.config.context_dir) / "features"
    conditional.mkdir()

    def add_selected_file():
        (conditional / "new.py").write_text("NEW = True\n", encoding="utf-8")

    if change_during == "emission":
        collect_hardlinks = builder_module.emitted_hardlinks

        def change_after_emission(ordered_files, members):
            hardlinks = collect_hardlinks(ordered_files, members)
            add_selected_file()
            return hardlinks

        monkeypatch.setattr(builder_module, "emitted_hardlinks", change_after_emission)
        candidate = writer
    else:
        _app_layer(writer, tmp_path, "conditional-writer")
        candidate = _builder(
            tmp_path, "conditional-reader",
            cache_from=CACHE_SPEC, cache_to=CACHE_SPEC, **options,
        )
        fetch = candidate.remote_cache_from.fetch

        def change_after_fetch(*args, **kwargs):
            result = fetch(*args, **kwargs)
            add_selected_file()
            return result

        monkeypatch.setattr(candidate.remote_cache_from, "fetch", change_after_fetch)
        registry.requests.clear()

    with pytest.raises(RemoteCacheError, match="changed during the build"):
        _app_layer(candidate, tmp_path, "conditional-candidate")
    assert not registry.manifest_puts()


@pytest.mark.parametrize("redact", [False, True])
@pytest.mark.parametrize("error_type", [ValueError, OSError])
def test_conditional_recheck_preserves_or_redacts_selection_errors(
    tmp_path, registry, monkeypatch, redact, error_type
):
    value = "sensitive-selection"
    condition = f'MODE == "{value}"' if redact else 'target.os == "linux"'
    options = {
        "file_rules": [{"when": condition, "include": "features/**"}],
        "build_args": {"MODE": value} if redact else None,
    }
    writer = _builder(tmp_path, "conditional-error", cache_to=CACHE_SPEC, **options)
    if redact:
        writer.config.build_args.clear()
    conditional = Path(writer.config.context_dir) / "features"
    conditional.mkdir()
    (conditional / "keep.py").write_text("KEEP = True\n", encoding="utf-8")
    select = builder_module.select_context_files
    failure = error_type(f"unsafe selected path {value}/link.py")
    calls = []

    def fail_recheck(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            raise failure
        return select(*args, **kwargs)

    monkeypatch.setattr(builder_module, "select_context_files", fail_recheck)
    expected_error = RemoteCacheError if redact else error_type
    with pytest.raises(expected_error) as caught:
        _app_layer(writer, tmp_path, "conditional-error")

    if redact:
        assert value not in "".join(traceback.format_exception(caught.value))
        assert "<redacted>" in str(caught.value)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    else:
        assert caught.value is failure
    assert not registry.manifest_puts()


@pytest.mark.parametrize("platform", ["linux/amd64", "linux/amd64,linux/arm64"])
def test_python_matrix_reuses_remote_app_cache_with_retained_redactions(
    tmp_path, registry, monkeypatch, caplog, capsys, platform
):
    def pull_base(builder, _layers_dir, os_name, architecture):
        config = {
            **BASE_CONFIG,
            "os": os_name,
            "architecture": architecture,
            "config": {
                **BASE_CONFIG["config"],
                "Env": [f"PYTHON_VERSION={builder.expected_python_version}.9"],
            },
        }
        return [], config

    monkeypatch.setattr(ImageBuilder, "_pull_base_image", pull_base)
    options = {
        "python_versions": ["3.11", "3.12"],
        "platform": platform,
        "build_args": {"REGISTRY": CACHE_HOST},
    }
    writer = _builder(tmp_path, "matrix-writer", cache_to=CACHE_SPEC, **options)
    with caplog.at_level(logging.INFO):
        writer.build()
        assert len(registry.manifests) == 2
        registry.requests.clear()

        reader = _builder(tmp_path, "matrix-reader", cache_from=CACHE_SPEC, **options)
        reader.config.build_args.clear()
        _forbid_tar_build(monkeypatch)
        reader.build()

    for version in options["python_versions"]:
        original = writer._python_matrix.children[version]
        restored = reader._python_matrix.children[version]
        assert restored._app_layer.digest == original._app_layer.digest
        metadata = restored.cache.index_file.read_text(encoding="utf-8")
        assert all(not entry["source_files"] for entry in json.loads(metadata).values())
    assert len([
        request for request in registry.requests
        if request[1] == "GET" and "/manifests/" in request[2]
    ]) == 2
    assert CACHE_HOST not in caplog.text
    assert CACHE_HOST not in capsys.readouterr().out


@pytest.mark.parametrize("option", ["cache_from", "cache_to"])
def test_remote_cache_redacts_build_arguments_in_diagnostics(
    tmp_path, registry, monkeypatch, caplog, option
):
    registry.fail[("GET", "manifests/")] = 403
    builder = _builder(
        tmp_path, "redaction", build_args={"REGISTRY": CACHE_HOST},
        **{option: CACHE_SPEC},
    )
    with caplog.at_level(logging.DEBUG):
        if option == "cache_to":
            with pytest.raises(RemoteCacheError) as error:
                _app_layer(builder, tmp_path, "redaction")
        else:
            _app_layer(builder, tmp_path, "redaction")

    assert CACHE_HOST not in caplog.text
    if option == "cache_to":
        assert "<redacted>" in str(error.value)
        assert CACHE_HOST not in str(error.value)
        assert CACHE_HOST not in "".join(traceback.format_exception(error.value))
        assert error.value.__context__ is None
        assert not [request for request in registry.requests if request[1] in ("POST", "PUT", "PATCH", "DELETE")]
    else:
        assert "<redacted>" in caplog.text


@pytest.mark.parametrize("operation", ["import", "export"])
def test_remote_cache_redacts_retained_build_argument_diagnostics(
    tmp_path, registry, monkeypatch, caplog, operation
):
    value = "sample-marker-165"
    later = "later-marker-188"
    config = BuildConfig(
        context_dir=str(tmp_path), output_dir=str(tmp_path / "out"),
        cache_dir=str(tmp_path / "cache"), cache_from=CACHE_SPEC,
        cache_to=CACHE_SPEC, build_args={"VALUE": value},
        file_rules=[{"when": f'VALUE == "{value}"', "include": "features/**"}],
    )
    config.build_args["LATER"] = later
    assert config.redact(later) == "<redacted>"
    config.build_args.clear()
    assert config.redact(value) == "<redacted>"
    builder = ImageBuilder(config)

    def fail_lookup(*args, **kwargs):
        raise RegistryRequestError(f"synthetic lookup failure: {value}, {later}")

    monkeypatch.setattr(RegistryClient, "pull_manifest", fail_lookup)
    with caplog.at_level(logging.WARNING):
        if operation == "import":
            assert builder.remote_cache_from.fetch("a" * 64, tmp_path / "layers") is None
        else:
            data = b"synthetic layer"
            layer = tmp_path / "layer.tar"
            layer.write_bytes(data)
            with pytest.raises(RemoteCacheError) as error:
                builder.remote_cache_to.store("a" * 64, _digest(data), layer, len(data))

    assert value not in caplog.text
    assert later not in caplog.text
    if operation == "import":
        assert "<redacted>" in caplog.text
    else:
        assert "<redacted>" in str(error.value)
        assert value not in "".join(traceback.format_exception(error.value))
        assert later not in "".join(traceback.format_exception(error.value))
        assert error.value.__context__ is None


@pytest.mark.parametrize("operation", ["import", "export"])
@pytest.mark.parametrize("arguments", [None, {"EMPTY": ""}])
@pytest.mark.parametrize("client_ready", [False, True])
def test_remote_cache_redacts_arguments_added_after_construction(
    tmp_path, registry, monkeypatch, caplog, operation, arguments, client_ready
):
    value = "late-cache-redaction-205"
    config = BuildConfig(
        context_dir=str(tmp_path), output_dir=str(tmp_path / "out"),
        cache_dir=str(tmp_path / "cache"), cache_from=CACHE_SPEC,
        cache_to=CACHE_SPEC, build_args=None if arguments is None else dict(arguments),
    )
    builder = ImageBuilder(config)
    cache = builder.remote_cache_from if operation == "import" else builder.remote_cache_to
    if client_ready:
        cache.client
    if builder.config.build_args is None:
        builder.config.build_args = {}
    builder.config.build_args["VALUE"] = value

    def fail_lookup(*args, **kwargs):
        raise RegistryRequestError(f"synthetic lookup failure: {value}")

    monkeypatch.setattr(RegistryClient, "pull_manifest", fail_lookup)
    with caplog.at_level(logging.WARNING):
        if operation == "import":
            assert cache.fetch("a" * 64, tmp_path / "layers") is None
        else:
            data = b"synthetic layer"
            layer = tmp_path / "layer.tar"
            layer.write_bytes(data)
            with pytest.raises(RemoteCacheError) as error:
                cache.store("a" * 64, _digest(data), layer, len(data))

    builder.config.build_args.clear()
    assert builder.config.redact(value) == "<redacted>"
    assert value not in caplog.text
    if operation == "import":
        assert "<redacted>" in caplog.text
    else:
        assert "<redacted>" in str(error.value)
        assert value not in "".join(traceback.format_exception(error.value))
        assert error.value.__context__ is None


@pytest.mark.parametrize("arguments", [None, {"EMPTY": ""}])
def test_remote_cache_preserves_failure_cause_without_redactable_values(
    tmp_path, registry, monkeypatch, arguments
):
    config = BuildConfig(
        context_dir=str(tmp_path), output_dir=str(tmp_path / "out"),
        cache_dir=str(tmp_path / "cache"), cache_to=CACHE_SPEC, build_args=arguments,
    )
    builder = ImageBuilder(config)

    def fail_lookup(*args, **kwargs):
        raise RegistryRequestError("synthetic lookup failure")

    monkeypatch.setattr(RegistryClient, "pull_manifest", fail_lookup)
    data = b"synthetic layer"
    layer = tmp_path / "layer.tar"
    layer.write_bytes(data)
    with pytest.raises(RemoteCacheError) as error:
        builder.remote_cache_to.store("a" * 64, _digest(data), layer, len(data))
    assert isinstance(error.value.__cause__, RegistryRequestError)


@pytest.mark.parametrize("redact", [False, True])
def test_cli_remote_cache_error_suppresses_sensitive_context_only(
    tmp_path, monkeypatch, capsys, redact
):
    value = "synthetic-cache-error-205"
    config = BuildConfig(
        context_dir=str(tmp_path), use_cache=False,
        build_args={"VALUE": value} if redact else None,
    )

    class FailedBuilder:
        def __init__(self, _config):
            pass

        def build(self):
            try:
                raise OSError(value)
            except OSError as error:
                raise RemoteCacheError(f"cache failed: {value}") from error

    monkeypatch.setattr(cli_module, "resolve_build_config", lambda *args: (config, None))
    monkeypatch.setattr(cli_module, "ImageBuilder", FailedBuilder)
    monkeypatch.setattr(sys, "argv", ["pycontainer", "build", "--context", str(tmp_path)])
    with pytest.raises(SystemExit) as error:
        cli_module.main()
    assert error.value.code == 1
    stderr = capsys.readouterr().err
    traceback_text = "".join(traceback.format_exception(error.value))
    if redact:
        assert value not in stderr + traceback_text
        assert "<redacted>" in stderr
    else:
        assert value in stderr and value in traceback_text


def test_remote_cache_success_redacts_build_arguments(tmp_path, registry, monkeypatch, caplog):
    with caplog.at_level(logging.INFO):
        writer = _builder(
            tmp_path, "writer", build_args={"REGISTRY": CACHE_HOST}, cache_to=CACHE_SPEC
        )
        cold = _app_layer(writer, tmp_path, "writer")
        reader = _builder(
            tmp_path, "reader", build_args={"REGISTRY": CACHE_HOST}, cache_from=CACHE_SPEC
        )
        _forbid_tar_build(monkeypatch)
        warm = _app_layer(reader, tmp_path, "reader")

    assert warm.digest == cold.digest
    assert "Exported remote cache record" in caplog.text
    assert "Remote cache hit" in caplog.text
    assert CACHE_HOST not in caplog.text


@pytest.mark.parametrize("late_argument", [False, True])
def test_remote_cache_azure_auth_redacts_build_arguments(
    tmp_path, registry, monkeypatch, caplog, late_argument
):
    host = "private.azurecr.io"
    monkeypatch.setattr(remote_cache, "get_registry_auth", auth_module.get_registry_auth)
    monkeypatch.setattr(auth_module.Path, "home", lambda: tmp_path / "home")
    for name in ("REGISTRY_USERNAME", "REGISTRY_PASSWORD", "REGISTRY_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        auth_module.subprocess, "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, stdout=""),
    )
    builder = _builder(
        tmp_path, "redaction", build_args={"EMPTY": ""} if late_argument else {"REGISTRY": host},
        cache_from=f"type=registry,ref={host}/{CACHE_REPO}",
    )
    if late_argument:
        builder.config.build_args["REGISTRY"] = host
    with caplog.at_level(logging.WARNING):
        _app_layer(builder, tmp_path, "redaction")

    warnings = [record.getMessage() for record in caplog.records if record.name == auth_module.__name__]
    assert warnings
    assert all(host not in warning and "<redacted>" in warning for warning in warnings)


@pytest.mark.parametrize("retain_values", [False, True])
def test_cached_layer_verification_redacts_build_arguments(
    tmp_path, registry, monkeypatch, caplog, retain_values
):
    value = "private-cache-path"
    builder = _builder(tmp_path, "redaction", build_args={"VALUE": value})
    if retain_values:
        builder.config.build_args.clear()

    def fail_identity(*_args, **_kwargs):
        raise OSError(f"Could not read {value}")

    monkeypatch.setattr(cache_module.LayerCache, "app_layer_identity", fail_identity)
    with caplog.at_level(logging.WARNING):
        assert not builder._cached_app_layer_matches(tmp_path / "layer", [], "identity")
    assert value not in caplog.text
    assert "<redacted>" in caplog.text

    with pytest.raises(RemoteCacheError) as error:
        builder._verify_app_layer_identity(tmp_path / "layer", [], "identity")
    assert value not in "".join(traceback.format_exception(error.value))
    assert error.value.__context__ is None


@pytest.mark.parametrize("arguments", [None, {"EMPTY": ""}])
def test_cache_verification_preserves_failure_cause_without_redactable_values(
    tmp_path, registry, monkeypatch, arguments
):
    builder = _builder(tmp_path, "redaction", build_args=arguments)

    def fail_identity(*args, **kwargs):
        raise OSError("synthetic verification failure")

    monkeypatch.setattr(cache_module.LayerCache, "app_layer_identity", fail_identity)
    with pytest.raises(RemoteCacheError) as error:
        builder._verify_app_layer_identity(tmp_path / "layer", [], "identity")
    assert isinstance(error.value.__cause__, OSError)


@pytest.mark.parametrize("squash", [False, True])
def test_locked_build_remote_cache_excludes_concurrent_staging(
    tmp_path, registry, monkeypatch, indexes, squash
):
    from test_dependency_staging import BASE_CONFIG as LOCKED_BASE_CONFIG, _write_wheel
    from test_lockfiles import _ambient_pip, _write_uv_project

    context = tmp_path / "context"
    wheelhouse = tmp_path / "wheelhouse"
    wheel = _write_wheel(wheelhouse)
    recorded, rogue = indexes(wheel), indexes(wheel)
    _ambient_pip(monkeypatch, tmp_path, rogue.url, wheelhouse)
    _write_uv_project(context, wheel, registry=recorded.url)
    staging = context / ".pycontainer-lockfile-concurrent" / "locked-requirements.txt"
    staging.parent.mkdir()
    staging.write_text("first\n", encoding="utf-8")
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda self, layers_dir, os_name, arch: ([], LOCKED_BASE_CONFIG),
    )
    options = {
        "base_image": "python:3.11-slim-bookworm",
        "include_deps": True,
        "include_paths": ["."],
        "squash": squash,
    }

    writer = _builder(tmp_path, "locked-writer", cache_to=CACHE_SPEC, **options)
    writer.build()
    cold = writer._app_layer
    with tarfile.open(cold.tar_path) as archive:
        names = archive.getnames()
    assert "app/uv.lock" in names
    assert not any(".pycontainer-lockfile-" in name for name in names)
    assert cold.digest in registry.blobs
    assert any(path.startswith("/files/fixture_dep-1.0") for path in recorded.requests)

    staging.write_text("changed\n", encoding="utf-8")
    registry.requests.clear()
    recorded.requests.clear()
    _forbid_tar_build(monkeypatch)
    reader = _builder(tmp_path, "locked-reader", cache_from=CACHE_SPEC, **options)
    reader.build()
    assert reader._app_layer.digest == cold.digest
    assert reader.layers[-1].digest == writer.layers[-1].digest
    assert any(
        method == "GET" and "/manifests/" in path
        for _, method, path, _ in registry.requests
    )
    assert any(path.startswith("/files/fixture_dep-1.0") for path in recorded.requests)
    assert not rogue.requests
    for builder in (writer, reader):
        layer = builder.layers[-1] if squash else builder.layers[-2]
        with tarfile.open(layer.tar_path) as archive:
            assert "app/.python/site-packages/fixture_dep/__init__.py" in archive.getnames()


@pytest.mark.parametrize("strategy", ["single", "explicit"])
@pytest.mark.parametrize(
    ("argument_state", "strip_stubs"), [
        ("none", False),
        ("present", False),
        ("cleared", False),
        ("empty", False),
        ("restored", False),
        ("restored-local", False),
        ("restored-copy", False),
        ("restored-json", False),
        ("restored-local-copy", False),
        ("restored-local-json", False),
        ("restored-copy", True),
        ("restored-local-json", True),
    ]
)
def test_remote_app_cache_with_restored_dependency_cache(
    tmp_path, registry, monkeypatch, indexes, strategy, argument_state, strip_stubs
):
    from pycontainer import dependency_cache
    from test_dependency_groups import _fixture, _stub_fixture
    from test_dependency_staging import BASE_CONFIG as LOCKED_BASE_CONFIG

    for name in tuple(os.environ):
        if name.upper().startswith(("PIP_", "PYTHON")) or name.upper() in {
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
        }:
            monkeypatch.delenv(name)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NETRC", os.devnull)
    monkeypatch.setattr(dependency_cache, "_system_proxies", lambda: {})
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda self, layers_dir, os_name, arch: ([], LOCKED_BASE_CONFIG),
    )
    if strip_stubs:
        _, index = _stub_fixture(tmp_path, indexes, stub_only=True)
    else:
        _, _, index = _fixture(tmp_path, indexes)
    conditional = tmp_path / "context" / "features"
    conditional.mkdir()
    (conditional / "keep.py").write_text("KEEP = True\n", encoding="utf-8")
    (conditional / "skip.py").write_text("SKIP = True\n", encoding="utf-8")
    options = {
        "include_deps": True,
        "include_paths": ["app.py"],
        "dependency_layer_strategy": strategy,
        "strip_type_stubs": strip_stubs,
        "file_rules": [
            {"when": 'target.arch == "amd64"', "include": "features/**"},
            {"when": 'target.arch == "amd64"', "exclude": "features/skip.py"},
        ],
    }
    if argument_state != "none":
        options["build_args"] = (
            {"EMPTY": ""} if argument_state == "empty" else {"LOCKFILE": "uv.lock"}
        )
    if strategy == "explicit":
        options.update(
            stable_dependencies=["stable-dep"],
            frequent_dependencies=["frequent-dep"],
        )

    writer_options = dict(options)
    if argument_state.startswith("restored"):
        writer_options.pop("build_args")
    elif "build_args" in writer_options:
        writer_options["build_args"] = dict(writer_options["build_args"])
    writer = _builder(tmp_path, "combined-writer", cache_to=CACHE_SPEC, **writer_options)
    if argument_state == "cleared":
        writer.config.build_args.clear()
    writer.build()
    metadata = writer.cache.index_file.read_text(encoding="utf-8")
    cached = json.loads(metadata)
    dependencies = {key: entry for key, entry in cached.items() if key.startswith("deps-")}
    assert dependencies
    if argument_state == "none" or argument_state.startswith("restored"):
        assert any(entry["source_files"] for entry in dependencies.values())
    else:
        assert "uv.lock" not in metadata
        assert all(not entry["source_files"] for entry in cached.values())
    restored_dir = tmp_path / "restored-dependency-cache"
    restored = cache_module.LayerCache(cache_dir=restored_dir)
    entries = cached if argument_state.startswith("restored-local") else dependencies
    for key, entry in entries.items():
        digest, path = writer.cache.get_entry(key)
        restored.store_entry(key, digest, path, entry["source_files"])

    _forbid_tar_build(monkeypatch)
    monkeypatch.setattr(
        builder_module, "install_locked_requirements",
        lambda *_args, **_kwargs: pytest.fail("restored dependency cache invoked pip"),
    )
    index.requests.clear()
    registry.requests.clear()
    reader = _builder(
        tmp_path, "combined-reader", cache_dir=str(restored_dir),
        cache_from=CACHE_SPEC, **options,
    )
    if argument_state == "cleared":
        reader.config.build_args.clear()
    if argument_state.endswith(("-copy", "-json")):
        for value in ("first-observed-value", "second-observed-value"):
            reader.config.build_args["EXTRA"] = value
            assert reader.config.redact(value) == "<redacted>"
        reader.config.build_args.clear()
        if argument_state.endswith("-copy"):
            restored_config = replace(reader.config, build_args=None)
        else:
            restored_config = BuildConfig(**json.loads(json.dumps(asdict(reader.config))))
        for value in ("uv.lock", "first-observed-value", "second-observed-value"):
            assert restored_config.redact(value) == "<redacted>"
        reader = ImageBuilder(restored_config)
    reader.build()

    assert not index.requests
    if argument_state.startswith("restored-local"):
        assert not registry.requests
    else:
        assert any(method == "GET" and "/manifests/" in path for _, method, path, _ in registry.requests)
    assert [layer.digest for layer in reader.layers] == [layer.digest for layer in writer.layers]
    assert reader._app_layer.digest == writer._app_layer.digest
    with tarfile.open(reader._app_layer.tar_path) as archive:
        assert archive.getnames() == ["app/app.py", "app/features/keep.py"]
    if strip_stubs:
        for layer in reader.layers[:-1]:
            with tarfile.open(layer.tar_path) as archive:
                assert not any(name.endswith(".pyi") for name in archive.getnames())
    if argument_state != "none":
        metadata = reader.cache.index_file.read_text(encoding="utf-8")
        assert "uv.lock" not in metadata
        assert all(not entry["source_files"] for entry in json.loads(metadata).values())


def test_cache_key_distinguishes_hardlinks(tmp_path, registry):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    writer.context_include_paths.append("copy.py")
    context = Path(writer.config.context_dir)
    source, copy = context / "app.py", context / "copy.py"
    copy.write_bytes(source.read_bytes())
    independent = _app_layer(writer, tmp_path, "writer")
    with tarfile.open(independent.tar_path) as archive:
        assert archive.getmember("app/copy.py").isreg()

    copy.unlink()
    try:
        os.link(source, copy)
    except OSError as error:
        pytest.skip(f"Hard links are unavailable: {error}")
    writer.remote_cache_to = None
    local = _app_layer(writer, tmp_path, "writer-linked")
    with tarfile.open(local.tar_path) as archive:
        assert archive.getmember("app/copy.py").islnk()
    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    reader.context_include_paths.append("copy.py")
    linked = _app_layer(reader, tmp_path, "reader")
    with tarfile.open(linked.tar_path) as archive:
        assert archive.getmember("app/copy.py").islnk()
    assert linked.digest == local.digest
    assert linked.digest != independent.digest


@pytest.mark.parametrize("use_cache", [True, False])
def test_remote_export_rejects_transient_hardlink_topology_change(
    tmp_path, registry, monkeypatch, use_cache
):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC, use_cache=use_cache)
    writer.context_include_paths.append("copy.py")
    context = Path(writer.config.context_dir)
    source, copy = context / "app.py", context / "copy.py"
    content = source.read_bytes()
    copy.write_bytes(content)
    write_layer = ImageBuilder._write_app_layer
    collect_hardlinks = builder_module.emitted_hardlinks

    def restore_after_emission(ordered_files, members):
        hardlinks = collect_hardlinks(ordered_files, members)
        copy.unlink()
        copy.write_bytes(content)
        return hardlinks

    def write_with_transient_links(self, *args, **kwargs):
        copy.unlink()
        try:
            os.link(source, copy)
        except OSError as error:
            pytest.skip(f"Hard links are unavailable: {error}")
        try:
            return write_layer(self, *args, **kwargs)
        finally:
            copy.unlink()
            copy.write_bytes(content)

    monkeypatch.setattr(builder_module, "emitted_hardlinks", restore_after_emission)
    monkeypatch.setattr(ImageBuilder, "_write_app_layer", write_with_transient_links)
    with pytest.raises(RemoteCacheError, match="changed during the build"):
        _app_layer(writer, tmp_path, "writer")

    assert not registry.manifest_puts()


@pytest.mark.parametrize("use_cache", [True, False])
def test_remote_export_rejects_transient_content_change(
    tmp_path, registry, monkeypatch, use_cache
):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC, use_cache=use_cache)
    source = Path(writer.config.context_dir) / "app.py"
    content = source.read_bytes()
    changed = bytes([content[0] ^ 1]) + content[1:]
    write_layer = ImageBuilder._write_app_layer
    collect_hardlinks = builder_module.emitted_hardlinks

    def restore_after_emission(ordered_files, members):
        hardlinks = collect_hardlinks(ordered_files, members)
        source.write_bytes(content)
        return hardlinks

    def write_with_transient_content(self, *args, **kwargs):
        source.write_bytes(changed)
        try:
            return write_layer(self, *args, **kwargs)
        finally:
            source.write_bytes(content)

    monkeypatch.setattr(builder_module, "emitted_hardlinks", restore_after_emission)
    monkeypatch.setattr(ImageBuilder, "_write_app_layer", write_with_transient_content)
    with pytest.raises(RemoteCacheError, match="changed during the build"):
        _app_layer(writer, tmp_path, "writer")

    assert not registry.manifest_puts()
    if writer.cache:
        assert writer.cache.get_layer(
            [(source, Path("app.py"))], workdir="/app", reproducible=True,
            namespace=writer.config.cache_identity(),
        ) is None


@pytest.mark.parametrize(
    ("cache_source", "export"),
    [("local", True), ("remote", True), ("local", False), ("remote", False)],
)
def test_remote_cache_rebuilds_mismatched_cached_layer(
    tmp_path, registry, caplog, cache_source, export
):
    other = _builder(tmp_path, "other", use_cache=False)
    source = Path(other.config.context_dir) / "app.py"
    content = source.read_bytes()
    source.write_bytes(bytes([content[0] ^ 1]) + content[1:])
    mismatched = _app_layer(other, tmp_path, "other")
    source.write_bytes(content)

    writer = _builder(
        tmp_path,
        "writer",
        cache_from=CACHE_SPEC if cache_source == "remote" or not export else None,
        cache_to=CACHE_SPEC if export else None,
    )
    files = [(source, Path("app.py"))]
    if cache_source == "local":
        writer.cache.store_layer(
            files, mismatched.digest, Path(mismatched.tar_path),
            workdir="/app", reproducible=True,
            namespace=writer.config.cache_identity(),
        )
    else:
        RegistryLayerCache(parse_cache_spec(CACHE_SPEC)).store(
            _key_for(writer), mismatched.digest, Path(mismatched.tar_path), mismatched.size
        )

    with caplog.at_level(logging.WARNING, logger="pycontainer.builder"):
        rebuilt = _app_layer(writer, tmp_path, "writer")

    with tarfile.open(rebuilt.tar_path) as archive:
        assert archive.extractfile("app/app.py").read() == content
    assert rebuilt.digest != mismatched.digest
    assert "cached application layer" in caplog.text
    assert writer.cache.get_layer(
        files, workdir="/app", reproducible=True,
        namespace=writer.config.cache_identity(),
    )[0] == rebuilt.digest
    if export:
        record = json.loads(registry.manifests[cache_tag(_key_for(writer))])
        assert record["layers"][0]["digest"] == rebuilt.digest


@pytest.mark.parametrize("direction", ["from", "to"])
def test_remote_cache_rejects_new_source_during_emission(
    tmp_path, registry, monkeypatch, direction
):
    options = {f"cache_{direction}": CACHE_SPEC}
    writer = _builder(tmp_path, "writer", **options)
    writer.context_include_paths = ["."]
    context = Path(writer.config.context_dir)
    collect_hardlinks = builder_module.emitted_hardlinks

    def add_source_after_emission(ordered_files, members):
        hardlinks = collect_hardlinks(ordered_files, members)
        (context / "new.py").write_text("new")
        return hardlinks

    monkeypatch.setattr(builder_module, "emitted_hardlinks", add_source_after_emission)
    with pytest.raises(RemoteCacheError, match="changed during the build"):
        _app_layer(writer, tmp_path, "writer")

    assert not registry.manifest_puts()
    assert writer.cache.get_layer(
        [(context / "app.py", Path("app.py"))], workdir="/app", reproducible=True,
        namespace=writer.config.cache_identity(),
    ) is None


@pytest.mark.parametrize("workdir", ["/", "/app/", "/srv/app"])
def test_remote_export_accepts_workdir_paths(tmp_path, registry, workdir):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC, workdir=workdir)
    cold = _app_layer(writer, tmp_path, "writer")
    warm = _app_layer(writer, tmp_path, "warm")

    assert warm.digest == cold.digest
    with tarfile.open(cold.tar_path) as archive:
        assert archive.getnames() == [f"{workdir.lstrip('/')}/app.py".lstrip("/")]


def test_remote_export_accepts_symlinks(tmp_path, registry):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    link = Path(writer.config.context_dir) / "link.py"
    try:
        link.symlink_to("app.py")
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")
    writer.context_include_paths.append("link.py")

    cold = _app_layer(writer, tmp_path, "writer")
    warm = _app_layer(writer, tmp_path, "warm")

    assert warm.digest == cold.digest
    with tarfile.open(cold.tar_path) as archive:
        assert archive.getmember("app/link.py").linkname == "app.py"


def test_remote_cache_reuses_nested_symlink_with_normalized_target(
    tmp_path, registry, monkeypatch
):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    context = Path(writer.config.context_dir)
    (context / "nested").mkdir()
    link = context / "nested" / "link.py"
    try:
        link.symlink_to(os.path.join("..", "app.py"))
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")
    writer.context_include_paths.append("nested")

    cold = _app_layer(writer, tmp_path, "writer")
    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    reader.context_include_paths.append("nested")
    _forbid_tar_build(monkeypatch)
    warm = _app_layer(reader, tmp_path, "reader")

    assert warm.digest == cold.digest
    with tarfile.open(cold.tar_path) as archive:
        assert archive.getmember("app/nested/link.py").linkname == "../app.py"


def test_remote_export_rechecks_symlink_target_selection(tmp_path, registry, monkeypatch):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    context = Path(writer.config.context_dir)
    (context / "other.py").write_text("unselected")
    link = context / "link.py"
    try:
        link.symlink_to("app.py")
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")
    writer.context_include_paths.append("link.py")
    collect_hardlinks = builder_module.emitted_hardlinks

    def retarget_after_emission(ordered_files, members):
        hardlinks = collect_hardlinks(ordered_files, members)
        link.unlink()
        link.symlink_to("other.py")
        return hardlinks

    monkeypatch.setattr(builder_module, "emitted_hardlinks", retarget_after_emission)
    with pytest.raises(ValueError, match="another selected file"):
        _app_layer(writer, tmp_path, "writer")

    assert not registry.manifest_puts()


def test_remote_export_rechecks_one_shot_include_paths(tmp_path, registry):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    layers = tmp_path / "layers"
    layers.mkdir()

    layer = writer._create_app_layer(layers, iter(writer.context_include_paths))

    assert layer.digest in registry.blobs


def test_remote_export_accepts_extended_tar_paths(tmp_path, registry):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    name = "x" * 105 + "\u00e9.py"
    (Path(writer.config.context_dir) / name).write_bytes(b"content")
    writer.context_include_paths.append(name)

    cold = _app_layer(writer, tmp_path, "writer")
    warm = _app_layer(writer, tmp_path, "warm")

    assert warm.digest == cold.digest
    with tarfile.open(cold.tar_path) as archive:
        assert archive.extractfile(f"app/{name}").read() == b"content"


def test_remote_export_rejects_transient_symlink_change(tmp_path, registry, monkeypatch):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    context = Path(writer.config.context_dir)
    (context / "other.py").write_text("different")
    link = context / "link.py"
    try:
        link.symlink_to("app.py")
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")
    writer.context_include_paths.append("link.py")
    write_layer = ImageBuilder._write_app_layer
    collect_hardlinks = builder_module.emitted_hardlinks

    def restore_after_emission(ordered_files, members):
        hardlinks = collect_hardlinks(ordered_files, members)
        link.unlink()
        link.symlink_to("app.py")
        return hardlinks

    def write_with_transient_link(self, *args, **kwargs):
        link.unlink()
        link.symlink_to("other.py")
        try:
            return write_layer(self, *args, **kwargs)
        finally:
            link.unlink()
            link.symlink_to("app.py")

    monkeypatch.setattr(builder_module, "emitted_hardlinks", restore_after_emission)
    monkeypatch.setattr(ImageBuilder, "_write_app_layer", write_with_transient_link)
    with pytest.raises(RemoteCacheError, match="changed during the build"):
        _app_layer(writer, tmp_path, "writer")

    assert not registry.manifest_puts()


@pytest.mark.parametrize(
    ("header", "value", "message"),
    [
        ("comment", "x" * (16 * 1024 + 1), "exceeds"),
        ("SCHILY.xattr.security.capability", "unexpected", "unexpected metadata"),
    ],
    ids=["oversized", "unsupported"],
)
def test_remote_export_rebuilds_layer_with_invalid_tar_metadata(
    tmp_path, registry, monkeypatch, caplog, header, value, message
):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    source = Path(writer.config.context_dir) / "app.py"
    content = source.read_bytes()
    path = tmp_path / "large-header.tar"
    info = tarfile.TarInfo("app/app.py")
    info.size = len(content)
    info.mode = source.stat().st_mode & 0o7777
    info.uid = info.gid = info.mtime = 0
    info.uname = info.gname = "root"
    info.pax_headers = {header: value}
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(info, io.BytesIO(content))
    digest = _digest(path.read_bytes())
    writer.cache.store_layer(
        [(source, Path("app.py"))], digest, path, workdir="/app", reproducible=True,
        namespace=writer.config.cache_identity(),
    )
    monkeypatch.setattr(cache_module, "_MAX_TAR_READ_BYTES", 16 * 1024)

    with caplog.at_level(logging.WARNING, logger="pycontainer.builder"):
        rebuilt = _app_layer(writer, tmp_path, "writer")

    assert rebuilt.digest != digest
    assert message in caplog.text


def test_remote_cache_rebuilds_layer_with_trailing_tar_data(tmp_path, registry, caplog):
    writer = _builder(tmp_path, "writer", cache_from=CACHE_SPEC)
    source = Path(writer.config.context_dir) / "app.py"
    content = source.read_bytes()
    path = tmp_path / "trailing.tar"
    info = tarfile.TarInfo("app/app.py")
    info.size = len(content)
    info.mode = source.stat().st_mode & 0o7777
    info.uid = info.gid = info.mtime = 0
    info.uname = info.gname = "root"
    with tarfile.open(path, "w") as archive:
        archive.addfile(info, io.BytesIO(content))
    with path.open("ab") as archive:
        archive.write(b"unexpected trailing data")
    digest = _digest(path.read_bytes())
    writer.cache.store_layer(
        [(source, Path("app.py"))], digest, path, workdir="/app", reproducible=True,
        namespace=writer.config.cache_identity(),
    )

    with caplog.at_level(logging.WARNING, logger="pycontainer.builder"):
        rebuilt = _app_layer(writer, tmp_path, "writer")

    assert rebuilt.digest != digest
    assert "trailer" in caplog.text


def test_hardlinked_layer_round_trips_through_remote_cache(tmp_path, registry, monkeypatch):
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)
    writer.context_include_paths.append("copy.py")
    context = Path(writer.config.context_dir)
    try:
        os.link(context / "app.py", context / "copy.py")
    except OSError as error:
        pytest.skip(f"Hard links are unavailable: {error}")
    cold = _app_layer(writer, tmp_path, "writer")

    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    reader.context_include_paths.append("copy.py")
    _forbid_tar_build(monkeypatch)
    warm = _app_layer(reader, tmp_path, "reader")
    assert warm.digest == cold.digest
    with tarfile.open(warm.tar_path) as archive:
        assert archive.getmember("app/copy.py").islnk()


def test_full_build_uses_remote_layer(tmp_path, registry, monkeypatch):
    _, cold = _export(tmp_path, registry)
    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    _forbid_tar_build(monkeypatch)

    reader.build()

    assert [layer.digest for layer in reader.layers] == [cold.digest]
    assert (Path(reader.config.output_dir) / "index.json").is_file()


def test_remote_cache_bypasses_base_image_mirrors(tmp_path, registry, monkeypatch):
    mirrors = {CACHE_HOST: ["mirror.example"]}
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC, registry_mirrors=mirrors)
    cold = _app_layer(writer, tmp_path, "writer")

    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC, registry_mirrors=mirrors)
    _forbid_tar_build(monkeypatch)
    warm = _app_layer(reader, tmp_path, "reader")

    assert warm.digest == cold.digest
    assert registry.requests
    assert all(host == CACHE_HOST for host, *_ in registry.requests)


@pytest.mark.parametrize("export_fails", [False, True])
def test_remote_export_records_build_outcome(tmp_path, registry, export_fails):
    history_dir = tmp_path / "history"
    writer = _builder(
        tmp_path, "writer", cache_to=CACHE_SPEC,
        record_history=True, history_dir=str(history_dir),
    )
    if export_fails:
        registry.fail[("POST", "blobs/uploads/")] = 500
        with pytest.raises(RemoteCacheError, match="Failed to export"):
            writer.build()
    else:
        writer.build()

    records = BuildHistory(history_dir).list()
    assert len(records) == 1
    assert records[0]["status"] == ("failed" if export_fails else "success")
    assert "application" in records[0]["phases_ns"]


def test_no_cache_disables_remote_import(tmp_path):
    builder = _builder(tmp_path, "nocache", cache_from=CACHE_SPEC, cache_to=CACHE_SPEC, use_cache=False)
    assert builder.remote_cache_from is None
    assert builder.remote_cache_to is not None


def test_cache_transport_http_opt_in_is_scoped_to_each_registry(
    tmp_path, registry, caplog
):
    builder = _builder(
        tmp_path,
        "transport",
        cache_from="type=registry,ref=localhost:5000/team/cache",
        cache_to="type=registry,ref=localhost:5001/team/cache",
        insecure_registries=["localhost:5000"],
    )
    with caplog.at_level(logging.WARNING, logger="pycontainer.builder"):
        source = builder.remote_cache_from.client
        destination = builder.remote_cache_to.client

    assert source.base_url == "http://localhost:5000/v2"
    assert destination.base_url == "https://localhost:5001/v2"
    warnings = [record for record in caplog.records if "insecure registry" in record.message]
    assert len(warnings) == 1
    assert "localhost:5000" in warnings[0].message


def test_export_is_idempotent_and_concurrent_writers_agree(tmp_path, registry):
    writer, layer = _export(tmp_path, registry)
    key = _key_for(writer)
    tag = cache_tag(key)
    record = registry.manifests[tag]

    puts_before = len(registry.manifest_puts())
    assert writer.remote_cache_to.store(key, layer.digest, Path(layer.tar_path), layer.size) is False
    assert len(registry.manifest_puts()) == puts_before

    del registry.manifests[tag]
    errors = []

    def write():
        try:
            RegistryLayerCache(writer.remote_cache_to.ref).store(
                key, layer.digest, Path(layer.tar_path), layer.size
            )
        except Exception as error:  # pragma: no cover - reported below
            errors.append(error)

    threads = [threading.Thread(target=write) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert registry.manifests[tag] == record
    assert RegistryLayerCache(writer.remote_cache_to.ref).fetch(key, tmp_path / "x") is not None


@pytest.mark.parametrize("missing", ["layer", "config"])
def test_export_restores_missing_blob_for_current_record(tmp_path, registry, missing):
    writer, layer = _export(tmp_path, registry)
    key = _key_for(writer)
    tag = cache_tag(key)
    record = json.loads(registry.manifests[tag])
    digest = layer.digest if missing == "layer" else record["config"]["digest"]
    del registry.blobs[digest]
    manifest_puts = len(registry.manifest_puts())

    assert writer.remote_cache_to.store(
        key, layer.digest, Path(layer.tar_path), layer.size
    ) is False
    assert digest in registry.blobs
    assert len(registry.manifest_puts()) == manifest_puts
    assert RegistryLayerCache(writer.remote_cache_to.ref).fetch(key, tmp_path / "reader")


@pytest.fixture
def unpublished_cache_layer(tmp_path):
    data = b"synthetic application layer"
    path = tmp_path / "application.tar"
    path.write_bytes(data)
    return "a" * 64, _digest(data), path, len(data)


def _assert_export_fails_without_writes(
    tmp_path, registry, cache, layer, error_type, caplog
):
    manifests = registry.manifests.copy()
    blobs = registry.blobs.copy()
    with pytest.raises(RemoteCacheError, match="Failed to export") as error:
        cache.store(*layer)
    assert isinstance(error.value.__cause__, error_type)
    assert registry.manifests == manifests
    assert registry.blobs == blobs
    assert not [request for request in registry.requests if request[1] in ("POST", "PUT", "PATCH", "DELETE")]

    with caplog.at_level(logging.WARNING, logger="pycontainer.remote_cache"):
        assert cache.fetch(layer[0], tmp_path / "reader") is None
    assert "could not import" in caplog.text


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (429, RegistryRateLimitError),
        (413, RegistryQuotaError),
        (403, RegistryRequestError),
        (500, RegistryRequestError),
    ],
)
def test_export_stops_on_manifest_http_failure(
    tmp_path, registry, monkeypatch, caplog, unpublished_cache_layer, status, error_type
):
    monkeypatch.setattr("pycontainer.registry_client.time.sleep", lambda _: None)
    registry.fail[("GET", "manifests/")] = status
    cache = RegistryLayerCache(parse_cache_spec(CACHE_SPEC))

    _assert_export_fails_without_writes(
        tmp_path, registry, cache, unpublished_cache_layer, error_type, caplog
    )


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [("network", RegistryConnectionError), ("recursion", RecursionError)],
)
def test_export_stops_on_manifest_connection_failure(
    tmp_path, registry, monkeypatch, caplog, unpublished_cache_layer, failure, error_type
):
    original = registry.open

    def offline_manifest(request, timeout=None):
        if request.get_method() == "GET" and "/manifests/" in request.full_url:
            registry.requests.append((CACHE_HOST, "GET", urllib.parse.urlsplit(request.full_url).path, None))
            if failure == "network":
                raise urllib.error.URLError("synthetic connection failure")
            raise RecursionError("synthetic transport recursion")
        return original(request, timeout)

    monkeypatch.setattr(registry, "open", offline_manifest)
    monkeypatch.setattr("pycontainer.registry_client.time.sleep", lambda _: None)
    cache = RegistryLayerCache(parse_cache_spec(CACHE_SPEC))

    _assert_export_fails_without_writes(
        tmp_path, registry, cache, unpublished_cache_layer, error_type, caplog
    )


def test_export_stops_on_manifest_token_exchange_failure(
    tmp_path, registry, monkeypatch, caplog, unpublished_cache_layer
):
    original = registry.open

    def reject_token_exchange(request, timeout=None):
        url = request.full_url
        parsed = urllib.parse.urlsplit(url)
        if request.get_method() == "GET" and "/manifests/" in parsed.path:
            registry.requests.append((parsed.netloc, "GET", parsed.path, None))
            challenge = 'Bearer realm="https://auth.example/token",service="cache.example"'
            raise _http_error(url, 401, {"WWW-Authenticate": challenge})
        if parsed.netloc == "auth.example":
            registry.requests.append((parsed.netloc, "GET", parsed.path, None))
            raise _http_error(url, 403)
        return original(request, timeout)

    monkeypatch.setattr(registry, "open", reject_token_exchange)
    cache = RegistryLayerCache(parse_cache_spec(CACHE_SPEC))

    _assert_export_fails_without_writes(
        tmp_path, registry, cache, unpublished_cache_layer, RegistryAuthenticationError, caplog
    )


@pytest.mark.parametrize("body", [b'{}', b'\xff', b''])
@pytest.mark.parametrize(("algorithm", "hex_length"), [("sha256", 64), ("sha512", 128)])
def test_export_stops_on_manifest_digest_mismatch(
    tmp_path, registry, monkeypatch, caplog, unpublished_cache_layer, body,
    algorithm, hex_length,
):
    registry.manifests[cache_tag(unpublished_cache_layer[0])] = body
    original = registry._manifest

    def mismatched_manifest(url, method, reference, request):
        response = original(url, method, reference, request)
        if method == "GET":
            response.headers["Docker-Content-Digest"] = f"{algorithm}:" + "0" * hex_length
        return response

    monkeypatch.setattr(registry, "_manifest", mismatched_manifest)
    cache = RegistryLayerCache(parse_cache_spec(CACHE_SPEC))

    _assert_export_fails_without_writes(
        tmp_path, registry, cache, unpublished_cache_layer, BlobIntegrityError, caplog
    )


def test_export_stops_on_oversized_manifest(
    tmp_path, registry, caplog, unpublished_cache_layer
):
    registry.manifests[cache_tag(unpublished_cache_layer[0])] = (
        b" " * (remote_cache.MAX_RECORD_MANIFEST_BYTES + 1)
    )
    cache = RegistryLayerCache(parse_cache_spec(CACHE_SPEC))

    _assert_export_fails_without_writes(
        tmp_path, registry, cache, unpublished_cache_layer, RegistryRequestError, caplog
    )


def test_export_manifest_failure_redacts_traceback(
    registry, monkeypatch, caplog, unpublished_cache_layer
):
    monkeypatch.setattr("pycontainer.registry_client.time.sleep", lambda _: None)
    registry.fail[("GET", "manifests/")] = 429
    cache = RegistryLayerCache(
        parse_cache_spec(CACHE_SPEC),
        log_redact=lambda value: value.replace(CACHE_HOST, "<redacted>"),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RemoteCacheError, match="Failed to export") as error:
            cache.store(*unpublished_cache_layer)
    assert "<redacted>" in str(error.value)
    assert CACHE_HOST not in str(error.value)
    assert CACHE_HOST not in "".join(traceback.format_exception(error.value))
    assert CACHE_HOST not in caplog.text
    assert error.value.__context__ is None
    assert registry.blobs == {} and registry.manifests == {}
    assert not registry.manifest_puts()


def test_export_creates_missing_record_without_warning(
    registry, caplog, unpublished_cache_layer
):
    cache = RegistryLayerCache(parse_cache_spec(CACHE_SPEC))
    with caplog.at_level(logging.WARNING, logger="pycontainer.remote_cache"):
        assert cache.store(*unpublished_cache_layer) is True
    assert caplog.text == ""
    assert cache_tag(unpublished_cache_layer[0]) in registry.manifests


def test_manifest_error_fails_build_without_registry_writes(tmp_path, registry, monkeypatch):
    history_dir = tmp_path / "history"
    writer = _builder(
        tmp_path, "writer", cache_to=CACHE_SPEC,
        record_history=True, history_dir=str(history_dir),
    )
    registry.fail[("GET", "manifests/")] = 429
    monkeypatch.setattr("pycontainer.registry_client.time.sleep", lambda _: None)

    with pytest.raises(RemoteCacheError, match="Failed to export"):
        writer.build()

    assert BuildHistory(history_dir).list()[0]["status"] == "failed"
    assert registry.blobs == {} and registry.manifests == {}
    assert not [request for request in registry.requests if request[1] in ("POST", "PUT", "PATCH", "DELETE")]


def test_export_replaces_manifest_with_invalid_utf8(tmp_path, registry):
    writer, layer = _export(tmp_path, registry)
    key = _key_for(writer)
    tag = cache_tag(key)
    registry.manifests[tag] = b"\xff"

    assert writer.remote_cache_to.store(
        key, layer.digest, Path(layer.tar_path), layer.size
    ) is True
    assert json.loads(registry.manifests[tag])["layers"][0]["digest"] == layer.digest


@pytest.mark.parametrize(
    "body",
    [b"", b"not-json", b"[]", b"[" * 20000 + b"]" * 20000, b'{"n":' + b"9" * 5000 + b"}"],
    ids=["empty", "invalid-json", "non-object", "deeply-nested", "oversized-integer"],
)
def test_export_replaces_unparseable_existing_manifest(tmp_path, registry, body):
    writer, layer = _export(tmp_path, registry)
    key = _key_for(writer)
    tag = cache_tag(key)
    registry.manifests[tag] = body

    assert writer.remote_cache_to.store(
        key, layer.digest, Path(layer.tar_path), layer.size
    ) is True
    assert json.loads(registry.manifests[tag])["layers"][0]["digest"] == layer.digest


@pytest.mark.parametrize("failure", [("PUT", "manifests/"), ("POST", "blobs/uploads/")])
def test_partial_publication_raises_and_readers_miss(tmp_path, registry, failure):
    registry.fail[failure] = 500
    writer = _builder(tmp_path, "writer", cache_to=CACHE_SPEC)

    with pytest.raises(RemoteCacheError, match="Failed to export"):
        _app_layer(writer, tmp_path, "writer")

    assert registry.manifests == {}
    registry.fail.clear()
    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    rebuilt = _app_layer(reader, tmp_path, "reader")
    assert _digest(Path(rebuilt.tar_path).read_bytes()) == rebuilt.digest


def _rewrite_record(registry, tag, mutate):
    manifest = json.loads(registry.manifests[tag])
    mutate(manifest)
    registry.put_record(tag, manifest)


def _add_config(registry, config):
    data = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    registry.blobs[_digest(data)] = data
    return {"mediaType": remote_cache.CACHE_CONFIG_MEDIA_TYPE, "digest": _digest(data), "size": len(data)}


def _swap_layer(registry):
    other = b"not the application layer"
    registry.blobs[_digest(other)] = other

    def mutate(manifest):
        manifest["layers"][0].update(digest=_digest(other), size=len(other))

    return mutate


@pytest.mark.parametrize(
    "case",
    [
        "tampered-layer",
        "layer-swap",
        "wrong-artifact-type",
        "extra-field",
        "two-layers",
        "config-key-mismatch",
        "oversized-manifest",
        "uppercase-digest",
        "nested-manifest",
        "nested-config",
    ],
)
def test_invalid_records_are_rejected_and_rebuilt(tmp_path, registry, monkeypatch, caplog, case):
    writer, cold = _export(tmp_path, registry)
    key = _key_for(writer)
    tag = cache_tag(key)

    if case == "tampered-layer":
        registry.blobs[cold.digest] = b"x" * cold.size
    elif case == "layer-swap":
        _rewrite_record(registry, tag, _swap_layer(registry))
    elif case == "wrong-artifact-type":
        _rewrite_record(registry, tag, lambda m: m.update(artifactType="application/x"))
    elif case == "extra-field":
        _rewrite_record(registry, tag, lambda m: m.update(annotations={}))
    elif case == "two-layers":
        _rewrite_record(registry, tag, lambda m: m["layers"].append(m["layers"][0]))
    elif case == "config-key-mismatch":
        layer = {"mediaType": remote_cache.APP_LAYER_MEDIA_TYPE, "digest": cold.digest, "size": cold.size}
        config = _add_config(registry, remote_cache._record_config("0" * 64, layer))
        _rewrite_record(registry, tag, lambda m: m.update(config=config))
    elif case == "oversized-manifest":
        registry.manifests[tag] = b" " * (remote_cache.MAX_RECORD_MANIFEST_BYTES + 1)
    elif case == "uppercase-digest":
        _rewrite_record(
            registry, tag, lambda m: m["layers"][0].update(digest=m["layers"][0]["digest"].upper())
        )
    elif case == "nested-manifest":
        registry.manifests[tag] = b"[" * 20000 + b"]" * 20000
    elif case == "nested-config":
        nested = b"[" * 7000 + b"]" * 7000
        registry.blobs[_digest(nested)] = nested
        config = {"mediaType": remote_cache.CACHE_CONFIG_MEDIA_TYPE, "digest": _digest(nested), "size": len(nested)}
        _rewrite_record(registry, tag, lambda m: m.update(config=config))

    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    calls = []
    original = ImageBuilder._write_app_layer
    monkeypatch.setattr(
        ImageBuilder,
        "_write_app_layer",
        lambda self, *args: calls.append(1) or original(self, *args),
    )
    with caplog.at_level(logging.WARNING, logger="pycontainer.remote_cache"):
        layer = _app_layer(reader, tmp_path, "reader")

    assert calls == [1]
    assert layer.digest == cold.digest
    assert _digest(Path(layer.tar_path).read_bytes()) == cold.digest
    assert "Remote cache miss" in caplog.text


def test_record_for_another_key_is_rejected(tmp_path, registry, caplog):
    writer, _ = _export(tmp_path, registry)
    key = _key_for(writer)
    other_key = "f" * 64
    registry.manifests[cache_tag(other_key)] = registry.manifests[cache_tag(key)]

    with caplog.at_level(logging.WARNING, logger="pycontainer.remote_cache"):
        result = RegistryLayerCache(writer.remote_cache_to.ref).fetch(other_key, tmp_path / "l")

    assert result is None
    assert "rejected record" in caplog.text


def test_missing_record_is_a_quiet_miss(tmp_path, registry, caplog):
    cache = RegistryLayerCache(parse_cache_spec(CACHE_SPEC))
    with caplog.at_level(logging.WARNING, logger="pycontainer.remote_cache"):
        assert cache.fetch("0" * 64, tmp_path) is None
    assert caplog.text == ""


@pytest.mark.parametrize("failure", ["auth", "network"])
def test_import_errors_warn_and_build_correctly(tmp_path, registry, monkeypatch, caplog, failure):
    _, cold = _export(tmp_path, registry)
    if failure == "auth":
        monkeypatch.setattr(
            remote_cache, "get_registry_auth", lambda host, **_: RegistryAuth(username="x", password="y")
        )
    else:
        def offline(request, timeout=None):
            raise urllib.error.URLError("offline")

        monkeypatch.setattr(registry, "open", offline)
        monkeypatch.setattr("pycontainer.registry_client.time.sleep", lambda _: None)

    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    with caplog.at_level(logging.WARNING, logger="pycontainer.remote_cache"):
        layer = _app_layer(reader, tmp_path, "reader")

    assert layer.digest == cold.digest
    assert "could not import" in caplog.text
    assert "cache-pass" not in caplog.text


def test_cache_credentials_stay_on_cache_host_and_off_storage(tmp_path, registry, monkeypatch):
    _export(tmp_path, registry)
    registry.redirect_blobs = True
    registry.requests.clear()
    reader = _builder(tmp_path, "reader", cache_from=CACHE_SPEC)
    _forbid_tar_build(monkeypatch)

    _app_layer(reader, tmp_path, "reader")

    assert set(registry.auth_requests) == {CACHE_HOST}
    storage = [r for r in registry.requests if r[0] == STORAGE_HOST]
    assert storage and all(auth is None for *_, auth in storage)
    cache_requests = [r for r in registry.requests if r[0] == CACHE_HOST]
    assert all(auth == CACHE_AUTH for *_, auth in cache_requests)


@pytest.mark.parametrize("option", ["cache_from", "cache_to"])
@pytest.mark.parametrize("credential", ["basic", "bearer"])
def test_cache_rejects_http_token_realm_without_sending_credentials(
    tmp_path, registry, monkeypatch, caplog, option, credential
):
    auth = (
        RegistryAuth(username="cache-user", password="cache-pass")
        if credential == "basic"
        else RegistryAuth(bearer_token="synthetic-cache-token")
    )
    monkeypatch.setattr(remote_cache, "get_registry_auth", lambda host, **_: auth)
    requests = []

    def challenged_open(request, timeout=None):
        requests.append((request.full_url, request.get_header("Authorization")))
        if urllib.parse.urlsplit(request.full_url).scheme == "http":
            return _Response(200, b'{"token":"synthetic-realm-token"}')
        raise _http_error(
            request.full_url,
            401,
            {"WWW-Authenticate": 'Bearer realm="http://token.example/token",service="cache.example"'},
        )

    monkeypatch.setattr(registry, "open", challenged_open)
    builder = _builder(tmp_path, "credentials", **{option: CACHE_SPEC})
    if option == "cache_to":
        with pytest.raises(RemoteCacheError, match="Failed to export"):
            _app_layer(builder, tmp_path, "credentials")
    else:
        with caplog.at_level(logging.WARNING, logger="pycontainer.remote_cache"):
            layer = _app_layer(builder, tmp_path, "credentials")
        assert Path(layer.tar_path).is_file()
        assert "could not import" in caplog.text

    assert requests[0][1] == (
        CACHE_AUTH if credential == "basic" else "Bearer synthetic-cache-token"
    )
    insecure = [
        bool(header) for url, header in requests if urllib.parse.urlsplit(url).scheme == "http"
    ]
    assert not insecure, f"HTTP token realm contacted; Authorization present: {insecure}"
    assert "cache-pass" not in caplog.text
    assert "synthetic-cache-token" not in caplog.text


@pytest.mark.parametrize("option", ["cache_from", "cache_to"])
def test_cache_token_realm_never_receives_generic_destination_credentials(
    tmp_path, registry, monkeypatch, option
):
    monkeypatch.setenv("REGISTRY_TOKEN", "synthetic-dest-token")
    monkeypatch.setenv("REGISTRY_USERNAME", "dest-user")
    monkeypatch.setenv("REGISTRY_PASSWORD", "synthetic-dest-password")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(auth_module.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(remote_cache, "get_registry_auth", auth_module.get_registry_auth)
    monkeypatch.setattr(auth_module.AzureCLIAuthProvider, "get_token", lambda self, host: None)
    requests = []

    def challenged_open(request, timeout=None):
        requests.append((request.full_url, request.get_header("Authorization")))
        if urllib.parse.urlsplit(request.full_url).netloc == "auth.cache.example":
            return _Response(401)
        raise _http_error(
            request.full_url,
            401,
            {"WWW-Authenticate": 'Bearer realm="https://auth.cache.example/token",service="cache.example"'},
        )

    monkeypatch.setattr(registry, "open", challenged_open)
    builder = _builder(tmp_path, "credentials", **{option: CACHE_SPEC})
    if option == "cache_to":
        with pytest.raises(RemoteCacheError, match="Failed to export"):
            _app_layer(builder, tmp_path, "credentials")
    else:
        _app_layer(builder, tmp_path, "credentials")

    hosts = {urllib.parse.urlsplit(url).netloc for url, _ in requests}
    assert "auth.cache.example" in hosts
    basic = "Basic " + base64.b64encode(b"dest-user:synthetic-dest-password").decode()
    for _, header in requests:
        assert header not in {"Bearer synthetic-dest-token", basic}
        assert "synthetic-dest" not in (header or "")

@pytest.mark.parametrize("option", ["cache_from", "cache_to"])
@pytest.mark.parametrize(
    ("host", "authorization", "azure_calls", "login_server"),
    [
        ("ghcr.io", "Bearer synthetic-github-token", 0, None),
        ("ghcr.io:0443", "Bearer synthetic-github-token", 0, None),
        ("ghcr.io.attacker.test", None, 0, None),
        ("trusted.azurecr.io", "Bearer synthetic-azure-token", 1, "trusted.azurecr.io"),
        ("trusted.azurecr.io:0443", "Bearer synthetic-azure-token", 1, "trusted.azurecr.io"),
        ("trusted.azurecr.io", None, 2, "other.azurecr.io"),
        ("trusted.azurecr.io.attacker.test", None, 0, None),
    ],
)
def test_cache_registry_credentials_are_scoped_to_the_actual_host(
    tmp_path, monkeypatch, option, host, authorization, azure_calls, login_server
):
    for name in ("REGISTRY_USERNAME", "REGISTRY_PASSWORD", "REGISTRY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-github-token")
    monkeypatch.setattr(
        auth_module,
        "get_default_auth_provider",
        lambda *, include_generic_environment=True, log_redact=None: ChainAuthProvider([
            EnvironmentAuthProvider(include_generic_environment=include_generic_environment),
            AzureCLIAuthProvider(log_redact=log_redact),
        ]),
    )
    azure_requests = []

    def fake_azure(command, **kwargs):
        azure_requests.append(command)
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps({
                "accessToken": "synthetic-azure-token",
                "loginServer": login_server,
            })
        )

    monkeypatch.setattr(auth_module.subprocess, "run", fake_azure)
    requests = []

    def fake_open(request, timeout=None):
        requests.append((request.full_url, request.get_header("Authorization")))
        if request.get_method() in {"GET", "HEAD"}:
            return _Response(404)
        if request.get_method() == "POST":
            return _Response(
                202, headers={"Location": f"/v2/{CACHE_REPO}/blobs/uploads/1"}
            )
        return _Response(201)

    class Opener:
        def open(self, request, timeout=None):
            return fake_open(request, timeout)

    monkeypatch.setattr(
        "pycontainer.registry_client.urllib.request.build_opener",
        lambda *handlers: Opener(),
    )
    builder = _builder(
        tmp_path, "credentials", **{option: f"type=registry,ref={host}/{CACHE_REPO}"}
    )
    _app_layer(builder, tmp_path, "credentials")

    assert requests
    assert all(urllib.parse.urlsplit(url).netloc == host for url, _ in requests)
    assert all(header == authorization for _, header in requests)
    assert len(azure_requests) == azure_calls


@pytest.mark.parametrize("option", ["cache_from", "cache_to"])
@pytest.mark.parametrize("generic_auth", ["bearer", "basic", "both"])
@pytest.mark.parametrize("scoped_cache_auth", [False, True])
@pytest.mark.parametrize("image_registry", ["push.example", CACHE_HOST])
def test_cache_ignores_generic_environment_credentials(
    tmp_path, registry, monkeypatch, option, generic_auth, scoped_cache_auth, image_registry
):
    writer = _builder(
        tmp_path, "writer", tag=f"{image_registry}/team/app:latest", cache_to=CACHE_SPEC
    )
    _app_layer(writer, tmp_path, "writer")
    registry.requests.clear()
    if option == "cache_to":
        registry.manifests.clear()
    home = tmp_path / "home"
    docker_dir = home / ".docker"
    docker_dir.mkdir(parents=True)
    auths = {
        host: {"username": "cache-user", "password": "cache-pass"}
        for host in ("push.example", f"{CACHE_HOST}:8443", f"{CACHE_HOST}.attacker.test")
    }
    if scoped_cache_auth:
        auths[CACHE_HOST] = {"username": "cache-user", "password": "cache-pass"}
    (docker_dir / "config.json").write_text(json.dumps({"auths": auths}))
    monkeypatch.setattr(auth_module.Path, "home", lambda: home)
    monkeypatch.setattr(remote_cache, "get_registry_auth", auth_module.get_registry_auth)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    for name in ("REGISTRY_USERNAME", "REGISTRY_PASSWORD", "REGISTRY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    if generic_auth in {"bearer", "both"}:
        monkeypatch.setenv("REGISTRY_TOKEN", "synthetic-push-token")
    if generic_auth in {"basic", "both"}:
        monkeypatch.setenv("REGISTRY_USERNAME", "push-user")
        monkeypatch.setenv("REGISTRY_PASSWORD", "synthetic-push-password")

    push_auth = auth_module.get_registry_auth(image_registry)
    if generic_auth == "basic":
        assert (push_auth.username, push_auth.password) == (
            "push-user", "synthetic-push-password"
        )
    else:
        assert push_auth.bearer_token == "synthetic-push-token"

    builder = _builder(
        tmp_path, "credentials", tag=f"{image_registry}/team/app:latest", **{option: CACHE_SPEC}
    )
    if option == "cache_to" and not scoped_cache_auth:
        with pytest.raises(RemoteCacheError, match="Failed to export"):
            _app_layer(builder, tmp_path, "credentials")
    else:
        if option == "cache_from" and scoped_cache_auth:
            _forbid_tar_build(monkeypatch)
        _app_layer(builder, tmp_path, "credentials")

    assert registry.requests
    expected = CACHE_AUTH if scoped_cache_auth else None
    assert all(host == CACHE_HOST for host, *_ in registry.requests)
    assert all(header == expected for *_, header in registry.requests)
    if option == "cache_to" and scoped_cache_auth:
        assert registry.manifest_puts()


def test_blob_redirect_to_plain_http_is_refused():
    client = RegistryClient(CACHE_HOST, CACHE_REPO)
    with pytest.raises(RegistryRequestError, match="HTTPS-to-HTTP"):
        client._open_blob_redirect(
            f"https://{CACHE_HOST}/v2/x/blobs/y", "http://storage.example/blob"
        )


def test_insecure_registry_blob_redirect_to_plain_http_is_refused(monkeypatch):
    client = RegistryClient("localhost:5000", CACHE_REPO, insecure=True)

    def forbidden(*_args, **_kwargs):
        pytest.fail("A plain HTTP blob redirect must not be opened")

    monkeypatch.setattr(client._opener, "open", forbidden)
    with pytest.raises(RegistryRequestError, match="blob redirects must use HTTPS"):
        client._open_blob_redirect(
            "http://localhost:5000/v2/x/blobs/y", "http://storage.example/blob"
        )


@pytest.mark.parametrize(
    "location",
    ["https://user:secret@storage.example/blob", "https://@storage.example/blob"],
)
def test_blob_redirect_rejects_embedded_credentials(monkeypatch, location):
    client = RegistryClient(CACHE_HOST, CACHE_REPO)

    def forbidden(*args, **kwargs):
        pytest.fail("A credential-bearing redirect must not be opened")

    monkeypatch.setattr(client._opener, "open", forbidden)
    with pytest.raises(RegistryRequestError):
        client._open_blob_redirect(
            f"https://{CACHE_HOST}/blob", location
        )


@pytest.mark.parametrize(
    ("location", "allowed"),
    [
        ("https://storage.example/final", True),
        ("http://storage.example/final", False),
        ("https://user:secret@storage.example/final", False),
    ],
)
@pytest.mark.parametrize("redirect_host", [CACHE_HOST, STORAGE_HOST])
def test_blob_redirect_checks_every_hop(monkeypatch, location, allowed, redirect_host):
    requests = []

    class StorageHandler(urllib.request.BaseHandler):
        handler_order = 100

        def https_open(self, request):
            return self._respond(request)

        def http_open(self, request):
            return self._respond(request)

        def _respond(self, request):
            requests.append(request)
            headers = Message()
            if request.full_url.endswith("/first"):
                headers["Location"] = location
                code, content = 302, b""
            else:
                code, content = 200, b"blob"
            response = urllib.response.addinfourl(
                io.BytesIO(content), headers, request.full_url, code
            )
            response.msg = "redirect" if code == 302 else "OK"
            return response

    build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        "pycontainer.registry_client.urllib.request.build_opener",
        lambda *handlers: build_opener(
            urllib.request.ProxyHandler({}), *handlers, StorageHandler()
        ),
    )
    client = RegistryClient(CACHE_HOST, CACHE_REPO, auth_token="registry-secret")
    initial_location = f"https://{redirect_host}/first"
    if allowed:
        with client._open_blob_redirect(
            f"https://{CACHE_HOST}/blob", initial_location
        ) as response:
            assert response.read() == b"blob"
        assert len(requests) == 2
    else:
        with pytest.raises(RegistryRequestError):
            client._open_blob_redirect(
                f"https://{CACHE_HOST}/blob", initial_location
            )
        assert len(requests) == 1
    assert all(
        request.get_header(header) is None
        for request in requests
        for header in ("Authorization", "Proxy-authorization", "Cookie")
    )


@pytest.mark.parametrize(
    ("target", "keeps_auth"),
    [
        (f"https://{CACHE_HOST}/v2/other", True),
        (f"https://{CACHE_HOST}:443/v2/other", True),
        (f"https://{STORAGE_HOST}/blob", False),
        (f"https://{CACHE_HOST}:8443/v2/other", False),
    ],
)
def test_control_redirects_strip_authorization_across_origins(target, keeps_auth):
    request = urllib.request.Request(
        f"https://{CACHE_HOST}/v2/x/manifests/y", headers={"Authorization": CACHE_AUTH}
    )
    redirected = SafeRedirect().redirect_request(
        request, None, 307, "redirect", Message(), target
    )
    assert redirected.has_header("Authorization") is keeps_auth


def test_record_serialization_is_deterministic():
    first = build_record("a" * 64, "sha256:" + "b" * 64, 10)
    assert first == build_record("a" * 64, "sha256:" + "b" * 64, 10)
    manifest = json.loads(first[1])
    assert manifest["artifactType"] == remote_cache.CACHE_ARTIFACT_TYPE
    assert manifest["config"]["digest"] == _digest(first[0])


def test_oversized_layer_export_is_rejected(tmp_path):
    cache = RegistryLayerCache(parse_cache_spec(CACHE_SPEC), client=object())
    with pytest.raises(RemoteCacheError, match="limited"):
        cache.store("a" * 64, "sha256:" + "b" * 64, tmp_path, remote_cache.MAX_CACHED_LAYER_BYTES + 1)


def test_dry_run_plan_shows_remote_cache(tmp_path, capsys):
    builder = _builder(tmp_path, "plan", cache_from=CACHE_SPEC, cache_to=CACHE_SPEC, dry_run=True)
    assert builder.remote_cache_from is None and builder.remote_cache_to is None
    builder.build()
    output = capsys.readouterr().out
    assert f"Cache From: {CACHE_SPEC}" in output and f"Cache To: {CACHE_SPEC}" in output


def test_dry_run_redacts_build_arguments_in_cache_ref(tmp_path, capsys):
    builder = _builder(
        tmp_path, "plan", cache_from=CACHE_SPEC, cache_to=CACHE_SPEC,
        build_args={"VALUE": CACHE_HOST}, dry_run=True,
    )
    builder.build()
    output = capsys.readouterr().out
    assert CACHE_HOST not in output
    assert "Cache From: type=registry,ref=<redacted>/team/app-cache" in output
    assert "Cache To: type=registry,ref=<redacted>/team/app-cache" in output
