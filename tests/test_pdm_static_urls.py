"""PDM ``static_urls`` locks install only verified wheels from their recorded HTTPS URLs (#59)."""
import hashlib
import json
import os
import ssl
import subprocess
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pycontainer import locked_artifacts
from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig
from pycontainer.dependencies import install_requirements
from pycontainer.locked_artifacts import _supported_tags, select_wheel
from pycontainer.lockfiles import (
    LockedFile,
    LockedPackage,
    LockfileError,
    load_lockfile,
    pdm_content_hash,
    preflight_lockfile,
    target_environment,
)

from test_dependency_staging import BASE_CONFIG, _builder, _write_named_wheel
from test_lockfiles import _ambient_pip, _layer_names, _named_wheel

trustme = pytest.importorskip("trustme", reason="the loopback package index uses a temporary TLS CA")

PY311 = target_environment("linux", "amd64", "3.11", "3.11.8")
GLIBC_217 = ["manylinux_2_17_x86_64", "manylinux2014_x86_64"]
PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


class _ArtifactServer:
    """Loopback HTTPS file host that records every request path."""

    def __init__(self, server_context):
        self.files, self.redirects, self.requests = {}, {}, []
        state = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                state.requests.append(self.path)
                if self.path in state.redirects:
                    self.send_response(302)
                    self.send_header("Location", state.redirects[self.path])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = state.files.get(self.path)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = server_context.wrap_socket(self.server.socket, server_side=True)
        self.base = f"https://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, path, body):
        self.files[path] = body
        return self.base + path

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def artifact_server(monkeypatch):
    ca = trustme.CA()
    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("127.0.0.1").configure_cert(server_context)
    client_context = ssl.create_default_context()
    ca.configure_trust(client_context)
    monkeypatch.setattr(locked_artifacts, "ssl_context", lambda: client_context)
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    servers = []

    def create():
        servers.append(_ArtifactServer(server_context))
        return servers[-1]

    yield create
    for server in servers:
        server.close()


def _sha256(data):
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _write_static_project(context, files, *, name="fixture-one", strategy='"inherit_metadata", "static_urls"'):
    """A synthetic PDM lock; ``files`` holds the raw TOML file entries for the package."""
    context.mkdir(parents=True, exist_ok=True)
    manifest = (
        '[project]\nname = "demo"\nversion = "1.0"\nrequires-python = ">=3.10"\n'
        f'dependencies = ["{name}==1.0"]\n'
    )
    (context / "pyproject.toml").write_text(manifest, encoding="utf-8")
    (context / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (context / "pdm.lock").write_text(
        f'''[metadata]
groups = ["default"]
strategy = [{strategy}]
lock_version = "4.5.1"
content_hash = "sha256:{pdm_content_hash(tomllib.loads(manifest))}"

[[package]]
name = "{name}"
version = "1.0"
requires_python = ">=3.10"
groups = ["default"]
files = [
{"".join(f"    {entry},{chr(10)}" for entry in files)}]
''',
        encoding="utf-8",
    )
    return context


def _url_entry(url, digest):
    return f'{{url = "{url}", hash = "{digest}"}}'


def _hosted_project(tmp_path, server, *, digest=None):
    wheel = _named_wheel(tmp_path / "wheels", "fixture-one")
    data = wheel.read_bytes()
    url = server.add(f"/artifacts/{wheel.name}", data)
    sdist = server.add("/artifacts/fixture_one-1.0.tar.gz", b"sdist")
    context = _write_static_project(
        tmp_path / "context",
        [_url_entry(url, digest or _sha256(data)), _url_entry(sdist, _sha256(b"sdist"))],
    )
    return context, wheel


def test_pdm_build_rejects_missing_extra_dependency_from_wheel_metadata(
    tmp_path, monkeypatch, artifact_server
):
    wheelhouse = tmp_path / "wheels"
    _write_named_wheel(
        wheelhouse, "marker-root",
        requires=["missing-child>=1.0; extra == 'feature'"], extras=["feature"],
    )
    wheel = wheelhouse / "marker_root-1.0-py3-none-any.whl"
    data = wheel.read_bytes()
    url = artifact_server().add(f"/artifacts/{wheel.name}", data)
    context = _write_static_project(
        tmp_path / "context", [_url_entry(url, _sha256(data))], name="marker-root"
    )
    manifest_path = context / "pyproject.toml"
    manifest = manifest_path.read_text(encoding="utf-8").replace(
        "marker-root==1.0", "marker-root[feature]==1.0"
    )
    manifest_path.write_text(manifest, encoding="utf-8")
    lock_path = context / "pdm.lock"
    text = lock_path.read_text(encoding="utf-8")
    old_hash = text.split('content_hash = "sha256:', 1)[1].split('"', 1)[0]
    lock_path.write_text(
        text.replace(old_hash, pdm_content_hash(tomllib.loads(manifest))),
        encoding="utf-8",
    )
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)
    with pytest.raises(LockfileError, match="marker-root.*missing-child"):
        builder.build()


def test_static_lock_records_wheel_urls_without_an_index(tmp_path):
    url = "https://files.example.invalid/packages/ab/cd/fixture_one-1.0-py3-none-any.whl"
    context = _write_static_project(tmp_path, [_url_entry(url, "sha256:" + "1" * 64)])

    preflight_lockfile(context, Path("pdm.lock"))
    selection = load_lockfile(context, Path("pdm.lock"), PY311)

    assert selection.static_urls
    [package] = selection.packages
    assert package.index is None
    assert [(item.filename, item.url) for item in package.files] == [("fixture_one-1.0-py3-none-any.whl", url)]
    assert url not in repr(selection)
    with pytest.raises(LockfileError, match="artifact URLs"):
        selection.requirement_sets()


@pytest.mark.parametrize("url", [
    "http://files.example.invalid/fixture_one-1.0-py3-none-any.whl",
    "https://user:synthetic-secret@files.example.invalid/fixture_one-1.0-py3-none-any.whl",
    "https://files.example.invalid/fixture_one-1.0-py3-none-any.whl?sig=synthetic-secret",
    "https://files.example.invalid/fixture_one-1.0-py3-none-any.whl#sha256=synthetic-secret",
    "https://files.example.invalid/ghp_abcdefghijklmnopqrstuvwxyz0123456789/fixture_one-1.0-py3-none-any.whl",
    "https://files.example.invalid/${TOKEN}/fixture_one-1.0-py3-none-any.whl",
    "https://files.example.invalid/synthetic-secret/",
    "file:///synthetic-secret/fixture_one-1.0-py3-none-any.whl",
])
@pytest.mark.parametrize("preflight", [False, True])
def test_static_lock_rejects_unsafe_urls_without_echoing_them(tmp_path, url, preflight):
    context = _write_static_project(tmp_path, [_url_entry(url, "sha256:" + "1" * 64)])

    with pytest.raises(LockfileError) as error:
        if preflight:
            preflight_lockfile(context, Path("pdm.lock"))
        else:
            load_lockfile(context, Path("pdm.lock"), PY311)
    message = str(error.value)
    assert "synthetic-secret" not in message and "example.invalid" not in message
    assert "ghp_" not in message


@pytest.mark.parametrize("filename, message", [
    ("other_package-1.0-py3-none-any.whl", "does not match"),
    ("fixture_one-2.0-py3-none-any.whl", "does not match"),
    ("fixture_one-1.0.tar.gz", "records no wheel URL"),
])
def test_static_lock_requires_a_matching_wheel_for_selected_packages(tmp_path, filename, message):
    url = f"https://files.example.invalid/{filename}"
    context = _write_static_project(tmp_path, [_url_entry(url, "sha256:" + "1" * 64)])

    with pytest.raises(LockfileError, match=message):
        load_lockfile(context, Path("pdm.lock"), PY311)


def test_static_lock_rejects_filename_only_entries_and_extra_keys(tmp_path):
    url = "https://files.example.invalid/fixture_one-1.0-py3-none-any.whl"
    entry = f'{{url = "{url}", file = "fixture_one-1.0-py3-none-any.whl", hash = "sha256:{"1" * 64}"}}'
    context = _write_static_project(tmp_path, [entry])

    with pytest.raises(LockfileError, match="exactly a url and hash"):
        preflight_lockfile(context, Path("pdm.lock"))


def _package(*filenames, build_hashes=None):
    files = tuple(
        LockedFile(name, f"https://files.example.invalid/{position}/{name}", "sha256:" + str(position) * 64)
        for position, name in enumerate(filenames, 1)
    )
    return LockedPackage("fixture-one", "1.0", tuple(item.hash for item in files), files=files)


def test_wheel_selection_prefers_the_most_specific_target_tag():
    supported = _supported_tags("3.11", GLIBC_217)
    package = _package(
        "fixture_one-1.0-py3-none-any.whl",
        "fixture_one-1.0-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        "fixture_one-1.0-cp311-cp311-musllinux_1_1_x86_64.whl",
        "fixture_one-1.0-cp311-cp311-manylinux_2_28_x86_64.whl",
        "fixture_one-1.0-cp312-cp312-manylinux_2_17_x86_64.whl",
    )

    assert select_wheel(package, supported).filename.startswith("fixture_one-1.0-cp311-cp311-manylinux_2_17")


def test_wheel_selection_uses_the_legacy_x86_64_alias_pip_accepts():
    supported = _supported_tags("3.11", GLIBC_217)

    assert select_wheel(_package("fixture_one-1.0-cp311-cp311-manylinux1_x86_64.whl"), supported)


def test_wheel_selection_prefers_the_highest_build_tag():
    supported = _supported_tags("3.11", GLIBC_217)
    package = _package("fixture_one-1.0-1-py3-none-any.whl", "fixture_one-1.0-2-py3-none-any.whl")

    assert select_wheel(package, supported).filename == "fixture_one-1.0-2-py3-none-any.whl"


def test_wheel_selection_rejects_incompatible_or_ambiguous_artifacts():
    supported = _supported_tags("3.11", GLIBC_217)

    with pytest.raises(LockfileError, match="compatible"):
        select_wheel(_package("fixture_one-1.0-cp311-cp311-musllinux_1_1_x86_64.whl"), supported)
    with pytest.raises(LockfileError, match="equally specific"):
        select_wheel(_package("fixture_one-1.0-py3-none-any.whl", "fixture_one-1.0-py3-none-any.whl"), supported)


def test_build_installs_only_the_recorded_wheel_despite_ambient_pip(tmp_path, monkeypatch, artifact_server, indexes):
    server = artifact_server()
    context, wheel = _hosted_project(tmp_path, server)
    rogue = indexes(wheel)
    _ambient_pip(monkeypatch, tmp_path, rogue.url, wheel.parent)
    commands = []
    original = subprocess.Popen

    def record(command, *args, **kwargs):
        commands.append(command)
        return original(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", record)
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)

    builder.build()

    names = _layer_names(builder.layers[0])
    assert "app/.python/site-packages/fixture_one/__init__.py" in names
    assert not any("direct_url.json" in name for name in names)
    assert server.requests == [f"/artifacts/{wheel.name}"]
    assert rogue.requests == []
    [pip] = [command for command in commands if "install" in command]
    assert {"--isolated", "--no-deps", "--require-hashes", "--no-index"} <= set(pip)
    assert not list(context.glob(".pycontainer-lockfile-*"))


def test_signed_push_contains_verified_static_url_dependencies(tmp_path, monkeypatch, artifact_server):
    from test_signing import COSIGN_KEYLESS, FakeRegistry, _use_registry

    server = artifact_server()
    context, wheel = _hosted_project(tmp_path, server)
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True,
        tag="registry.example/team/app:v1", sign=True, sign_provider="cosign",
        **COSIGN_KEYLESS,
    )
    builder.build()
    assert server.requests == [f"/artifacts/{wheel.name}"]
    assert "app/.python/site-packages/fixture_one/__init__.py" in _layer_names(builder.layers[0])

    registry = FakeRegistry()
    _use_registry(monkeypatch, registry)
    builder.push(show_progress=False)

    subject = f"registry.example/team/app@{builder.manifest_digest}"
    assert ("blob", builder.layers[0].digest) in registry.events
    assert registry.events.index(("sign", subject)) < registry.events.index(("verify", subject))
    assert registry.events.index(("verify", subject)) < registry.events.index(("manifest", "v1"))


def test_build_rejects_a_redirect_without_following_it(tmp_path, monkeypatch, artifact_server):
    server = artifact_server()
    context, wheel = _hosted_project(tmp_path, server)
    elsewhere = server.add("/mirror/" + wheel.name, wheel.read_bytes())
    server.redirects[f"/artifacts/{wheel.name}"] = elsewhere
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)

    with pytest.raises(LockfileError, match="no other source is tried") as error:
        builder.build()
    assert "HTTP 302" in str(error.value)
    assert "127.0.0.1" not in str(error.value)
    assert server.requests == [f"/artifacts/{wheel.name}"]


@pytest.mark.parametrize("failure", ["hash", "missing"])
def test_build_fails_closed_on_artifact_hash_or_fetch_failure(tmp_path, monkeypatch, artifact_server, indexes, failure):
    server = artifact_server()
    context, wheel = _hosted_project(tmp_path, server, digest="sha256:" + "2" * 64 if failure == "hash" else None)
    if failure == "missing":
        server.files.pop(f"/artifacts/{wheel.name}")
    rogue = indexes(wheel)
    _ambient_pip(monkeypatch, tmp_path, rogue.url, wheel.parent)
    monkeypatch.setattr(
        "pycontainer.locked_artifacts.install_requirements",
        lambda *args, **kwargs: pytest.fail("pip ran after a failed artifact download"),
    )
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)

    with pytest.raises(LockfileError, match="no other source is tried") as error:
        builder.build()
    assert ("locked hash" if failure == "hash" else "HTTP 404") in str(error.value)
    assert "127.0.0.1" not in str(error.value) and "artifacts" not in str(error.value)
    assert rogue.requests == []


def _cacheable_environment(monkeypatch):
    for name in tuple(os.environ):
        if name.upper().startswith("PYTHON") or name.upper() in {
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
        }:
            monkeypatch.delenv(name)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NETRC", os.devnull)
    monkeypatch.setattr("pycontainer.dependency_cache._system_proxies", lambda: {})


def test_static_lock_caches_verified_artifact_installation(tmp_path, monkeypatch, artifact_server, capsys):
    server = artifact_server()
    context, wheel = _hosted_project(tmp_path, server)
    _cacheable_environment(monkeypatch)
    monkeypatch.setattr(ImageBuilder, "_pull_base_image", lambda self, layers_dir, os_name, arch: ([], BASE_CONFIG))
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(tmp_path / "output"), cache_dir=str(tmp_path / "cache"),
        base_image="python:3.11-slim-bookworm", include_deps=True,
    ))
    assert builder.cache is not None

    builder.build()
    builder.build()

    assert "Dependency layer cache hit" in capsys.readouterr().out
    assert server.requests == [f"/artifacts/{wheel.name}"]


def test_grouped_static_lock_caches_cold_and_warm(
    tmp_path, monkeypatch, artifact_server, capsys
):
    server = artifact_server()
    context, wheel = _hosted_project(tmp_path, server)
    _cacheable_environment(monkeypatch)
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda self, layers_dir, os_name, arch: ([], BASE_CONFIG),
    )

    for run in ("cold", "warm"):
        builder = ImageBuilder(BuildConfig(
            context_dir=str(context), output_dir=str(tmp_path / run),
            cache_dir=str(tmp_path / "cache"),
            base_image="python:3.11-slim-bookworm", include_deps=True,
            dependency_layer_strategy="explicit",
            include_paths=["app.py"], stable_dependencies=["fixture-one"],
        ))
        assert builder.cache is not None
        builder.build()

    output = capsys.readouterr().out
    assert "Dependency group cache hit" in output
    assert server.requests == [f"/artifacts/{wheel.name}"]


@pytest.mark.parametrize("change", ["url", "hash", "filename"])
def test_static_artifact_cache_identity_covers_recorded_sources(
    tmp_path, monkeypatch, artifact_server, change
):
    from dataclasses import replace

    server = artifact_server()
    context, _ = _hosted_project(tmp_path, server)
    _cacheable_environment(monkeypatch)
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)
    selection = load_lockfile(context, Path("pdm.lock"), PY311)

    def key(selected):
        return builder._dependency_cache_key(
            "lock", Path("pdm.lock"), BASE_CONFIG, "linux", "amd64", "3.11",
            "python:3.11-slim-bookworm", True, selection_override=selected,
        )[0].layer

    package = selection.packages[0]
    artifact = package.files[0]
    value = {
        "url": artifact.url.replace("/artifacts/", "/mirror/"),
        "hash": "sha256:" + "f" * 64,
        "filename": "other-1.0-py3-none-any.whl",
    }[change]
    changed = replace(
        selection, packages=(replace(package, files=(replace(artifact, **{change: value}),)),)
    )
    assert key(selection) != key(changed)
    assert selection.subset([package.name]).static_urls


def test_grouped_static_url_change_cannot_reuse_old_bundle(
    tmp_path, monkeypatch, artifact_server
):
    server = artifact_server()
    context, wheel = _hosted_project(tmp_path, server)
    _cacheable_environment(monkeypatch)
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda self, layers_dir, os_name, arch: ([], BASE_CONFIG),
    )
    options = dict(
        context_dir=str(context), cache_dir=str(tmp_path / "cache"),
        base_image="python:3.11-slim-bookworm", include_deps=True,
        dependency_layer_strategy="explicit", include_paths=["app.py"],
        stable_dependencies=["fixture-one"],
    )
    cold = ImageBuilder(BuildConfig(output_dir=str(tmp_path / "cold"), **options))
    cold.build()
    lock = context / "pdm.lock"
    lock.write_text(
        lock.read_text(encoding="utf-8").replace("/artifacts/", "/mirror/"),
        encoding="utf-8",
    )
    server.files[f"/mirror/{wheel.name}"] = server.files[f"/artifacts/{wheel.name}"]
    changed = ImageBuilder(BuildConfig(output_dir=str(tmp_path / "changed"), **options))
    changed.build()
    assert server.requests == [f"/artifacts/{wheel.name}", f"/mirror/{wheel.name}"]
    assert cold.layers[0].digest == changed.layers[0].digest


def test_history_selects_pdm_static_url_snapshots(tmp_path):
    from pycontainer.dependency_groups import plan_groups
    from test_dependency_groups import _git

    url = "https://files.example.invalid/fixture_one-1.0-py3-none-any.whl"
    context = _write_static_project(tmp_path, [_url_entry(url, "sha256:" + "1" * 64)])
    _git(context, "init", "-b", "main")
    _git(context, "config", "--local", "user.name", "Fixture")
    _git(context, "config", "--local", "user.email", "fixture@example.invalid")
    _git(context, "add", "--", "pdm.lock", "pyproject.toml")
    _git(context, "commit", "-m", "test: first snapshot")
    with (context / "pdm.lock").open("a", encoding="utf-8") as lock:
        lock.write("\n# second distinct snapshot\n")
    _git(context, "add", "--", "pdm.lock")
    _git(context, "commit", "-m", "test: second snapshot")
    selection = load_lockfile(context, Path("pdm.lock"), PY311)
    plan = plan_groups(
        selection, "history", [], [], context, "HEAD", "linux/amd64", environment=PY311
    )
    assert plan.assignments == (("fixture-one", "stable"),)
    assert plan.history_snapshot == _git(context, "rev-parse", "HEAD")


def test_static_lock_rejects_inactive_sdist_only_entries(tmp_path):
    url = "https://files.example.invalid/fixture_one-1.0-py3-none-any.whl"
    context = _write_static_project(tmp_path, [_url_entry(url, "sha256:" + "1" * 64)])
    with (context / "pdm.lock").open("a", encoding="utf-8") as lock:
        lock.write(
            '\n[[package]]\nname = "dev-only"\nversion = "1.0"\ngroups = ["dev"]\nfiles = [\n'
            f'    {_url_entry("https://files.example.invalid/dev_only-1.0.tar.gz", "sha256:" + "2" * 64)},\n]\n'
        )

    with pytest.raises(LockfileError, match="entry 2 records no wheel URL"):
        preflight_lockfile(context, Path("pdm.lock"))


def test_static_strategy_marks_an_empty_selection_static(tmp_path):
    url = "https://files.example.invalid/fixture_one-1.0-py3-none-any.whl"
    context = _write_static_project(tmp_path, [_url_entry(url, "sha256:" + "1" * 64)])
    lock = context / "pdm.lock"
    lock.write_text(
        lock.read_text(encoding="utf-8").replace('requires_python = ">=3.10"', 'marker = "sys_platform == \'win32\'"'),
        encoding="utf-8",
    )
    manifest = context / "pyproject.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace('"fixture-one==1.0"', '"fixture-one==1.0; sys_platform == \'win32\'"'),
        encoding="utf-8",
    )
    lock.write_text(
        lock.read_text(encoding="utf-8").replace(
            lock.read_text(encoding="utf-8").split('content_hash = "')[1].split('"')[0],
            "sha256:" + pdm_content_hash(tomllib.loads(manifest.read_text(encoding="utf-8"))),
        ),
        encoding="utf-8",
    )

    selection = load_lockfile(context, Path("pdm.lock"), PY311)

    assert selection.packages == () and selection.static_urls


_WITHOUT_PIP = r"""
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))

class _Blocked:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {"pip", "packaging"}:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)

sys.meta_path.insert(0, _Blocked())
mode = sys.argv.pop(1)
if mode == "install":
    from pycontainer.locked_artifacts import install_locked_artifacts
    from pycontainer.lockfiles import LockfileError
    try:
        install_locked_artifacts([], None, None, "linux", "amd64", "3.11", "python:3.11", None)
    except LockfileError as error:
        print(error)
else:
    sys.argv[0] = "pycontainer"
    runpy.run_module("pycontainer.cli", run_name="__main__")
"""


def _run_without_pip(*args):
    source = str(Path(locked_artifacts.__file__).parents[1])
    return subprocess.run(
        [sys.executable, "-c", _WITHOUT_PIP, source, *args],
        capture_output=True, text=True, timeout=120,
    )


def test_cli_and_plain_builds_work_without_pip_or_packaging(tmp_path):
    (tmp_path / "app.py").write_text("print('ok')\n", encoding="utf-8")

    help_result = _run_without_pip("cli", "--help")
    build = _run_without_pip("cli", "build", "--dry-run", "--tag", "audit:local", "--context", str(tmp_path))

    assert help_result.returncode == 0, help_result.stderr
    assert build.returncode == 0, build.stderr + build.stdout


def test_static_url_build_without_pip_fails_explicitly(tmp_path):
    url = "https://files.example.invalid/fixture_one-1.0-py3-none-any.whl"
    context = _write_static_project(tmp_path, [_url_entry(url, "sha256:" + "1" * 64)])

    build = _run_without_pip(
        "cli", "build", "--dry-run", "--tag", "audit:local", "--context", str(context),
        "--include-deps", "--lockfile", "pdm.lock",
    )
    install = _run_without_pip("install")

    assert build.returncode == 2
    assert "cannot import pip" in build.stderr
    assert "uv tool install --with pip pycontainer-build" in build.stderr
    assert "Traceback" not in build.stderr
    assert "cannot import pip" in install.stdout, install.stderr


def test_wheelhouse_installs_require_locked_mode(tmp_path):
    with pytest.raises(ValueError, match="locked installs"):
        install_requirements(
            tmp_path / "requirements.txt", tmp_path / "site", tmp_path, "linux", "amd64", "3.11",
            "python:3.11-slim-bookworm", BASE_CONFIG, wheelhouse=tmp_path,
        )


def test_static_urls_remain_unsupported_for_requirement_sets_in_json(tmp_path):
    """Regression guard: a static selection never yields index requirement text."""
    url = "https://files.example.invalid/fixture_one-1.0-py3-none-any.whl"
    context = _write_static_project(tmp_path, [_url_entry(url, "sha256:" + "1" * 64)])
    selection = load_lockfile(context, Path("pdm.lock"), PY311)

    with pytest.raises(LockfileError):
        json.dumps(selection.requirement_sets())
