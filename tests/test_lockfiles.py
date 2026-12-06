import hashlib
import http.server
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import tomllib
import venv
import zipfile
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from pycontainer import lockfiles as lockfile_module
from pycontainer.builder import ImageBuilder
from pycontainer.config import BuildConfig
from pycontainer.dependencies import (
    _PIP_TARGET_SCRIPT,
    _merge_site_packages,
    _scan_requirements,
    install_locked_requirements,
    install_requirements,
    staged_packages,
)
from pycontainer.lockfiles import (
    LockedPackage,
    LockfileError,
    LockSelection,
    _finalize,
    detect_lockfile,
    load_lockfile as _load_lockfile,
    pdm_content_hash,
    pipfile_hash,
    poetry_content_hash,
    preflight_lockfile as _preflight_lockfile,
    target_environment,
    verify_locked_installation,
)
from test_dependency_staging import (
    BASE_CONFIG, _base_metadata_layer, _builder, _dpkg_libc, _symlink_or_skip,
    _write_named_wheel, _write_wheel,
)

FIXTURES = Path(__file__).parent / "fixtures" / "lockfiles"
FORMATS = {
    "uv": ("uv.lock", "pyproject.toml"),
    "pdm": ("pdm.lock", "pyproject.toml"),
    "poetry": ("poetry.lock", "pyproject.toml"),
    "pipenv": ("Pipfile.lock", "Pipfile"),
}
PY311 = target_environment("linux", "amd64", "3.11", "3.11.8")
PY312 = target_environment("linux", "arm64", "3.12", "3.12.4")
EXPECTED_311 = {
    "anyio": "4.16.0",
    "certifi": "2026.10.23",
    "click": "8.5.1",
    "h11": "0.16.0",
    "httpcore": "1.0.9",
    "httpx": "0.28.1",
    "idna": "3.20",
    "iniconfig": "2.0.0",
    "socksio": "1.0.0",
    "typing-extensions": "4.16.0",
}


def load_lockfile(context_dir, relative, environment, **options):
    if Path(relative).name == "pdm.lock":
        options.setdefault("allow_pdm_filename_only", True)
    return _load_lockfile(context_dir, relative, environment, **options)


def preflight_lockfile(context_dir, relative, **options):
    if Path(relative).name == "pdm.lock":
        options.setdefault("allow_pdm_filename_only", True)
    return _preflight_lockfile(context_dir, relative, **options)


def _copy(tmp_path, kind):
    context = tmp_path / kind
    shutil.copytree(FIXTURES / kind, context)
    return context


def _selected(selection):
    return {package.name: package.version for package in selection.packages}


@pytest.mark.parametrize("kind", sorted(FORMATS))
def test_lock_selection_keeps_its_manifest_roots(tmp_path, kind):
    context = _copy(tmp_path, kind)
    lock_name, manifest_name = FORMATS[kind]
    selection = load_lockfile(context, Path(lock_name), PY311)
    roots, source = lockfile_module._locked_verification_roots(selection, context, PY311)
    assert roots

    replacement = "[packages]\n" if kind == "pipenv" else '[project]\nname = "replacement"\n'
    (context / manifest_name).write_text(replacement, encoding="utf-8")
    retained, retained_source = lockfile_module._locked_verification_roots(selection, context, PY311)

    assert tuple(map(str, retained)) == tuple(map(str, roots))
    assert retained_source == source
    with pytest.raises(LockfileError, match="roots changed after dependency selection"):
        verify_locked_installation(
            selection, context, tmp_path / "site", PY311, verification_roots=([], source)
        )
    incomplete = LockSelection(selection.kind, selection.path, selection.packages)
    with pytest.raises(LockfileError, match="missing its manifest-root snapshot"):
        verify_locked_installation(incomplete, context, tmp_path / "site", PY311)


@pytest.mark.parametrize("kind", sorted(FORMATS))
def test_lock_reader_uses_the_manifest_captured_for_roots(tmp_path, monkeypatch, kind):
    context = _copy(tmp_path, kind)
    lock_name, manifest_name = FORMATS[kind]
    manifest_path = context / manifest_name
    original_manifest = manifest_path.read_text(encoding="utf-8")
    reader = getattr(lockfile_module, f"_load_{kind}")

    def read_after_manifest_change(path, environment, context_dir, manifest=None, **options):
        manifest_path.write_text("[packages]\n", encoding="utf-8")
        try:
            return reader(path, environment, context_dir, manifest, **options)
        finally:
            manifest_path.write_text(original_manifest, encoding="utf-8")

    monkeypatch.setattr(lockfile_module, f"_load_{kind}", read_after_manifest_change)
    selection = load_lockfile(context, Path(lock_name), PY311)

    assert _selected(selection) == EXPECTED_311
    roots, _ = lockfile_module._locked_verification_roots(selection, context, PY311)
    assert roots


@pytest.mark.parametrize("kind", sorted(FORMATS))
@pytest.mark.parametrize("target_kind", ["outside", "dangling"])
@pytest.mark.parametrize("operation", ["preflight", "load", "verify"])
def test_lock_manifest_link_cannot_leave_context_or_dangle(tmp_path, kind, target_kind, operation):
    context = _copy(tmp_path, kind)
    lock_name, manifest_name = FORMATS[kind]
    selection = load_lockfile(context, Path(lock_name), PY311)
    manifest = context / manifest_name
    target = tmp_path / "outside" / manifest_name
    target.parent.mkdir()
    manifest.rename(target)
    if target_kind == "dangling":
        target.unlink()
    _symlink_or_skip(manifest, target)

    with pytest.raises(LockfileError, match="inside the build context|requires .* next to it"):
        if operation == "preflight":
            preflight_lockfile(context, Path(lock_name))
        elif operation == "load":
            load_lockfile(context, Path(lock_name), PY311)
        else:
            verify_locked_installation(selection, context, tmp_path / "site", PY311)


@pytest.mark.parametrize("kind", sorted(FORMATS))
def test_lock_manifest_link_within_context_is_supported(tmp_path, kind):
    context = _copy(tmp_path, kind)
    lock_name, manifest_name = FORMATS[kind]
    manifest = context / manifest_name
    target = context / "nested" / manifest_name
    target.parent.mkdir()
    manifest.rename(target)
    _symlink_or_skip(manifest, target)

    preflight_lockfile(context, Path(lock_name))
    assert _selected(load_lockfile(context, Path(lock_name), PY311)) == EXPECTED_311


def test_nested_lock_accepts_manifest_link_elsewhere_in_context(tmp_path):
    context = _copy(tmp_path, "uv")
    nested = context / "nested"
    nested.mkdir()
    shutil.copy2(context / "uv.lock", nested / "uv.lock")
    _symlink_or_skip(nested / "pyproject.toml", context / "pyproject.toml")

    preflight_lockfile(context, Path("nested/uv.lock"))
    assert _selected(load_lockfile(context, Path("nested/uv.lock"), PY311)) == EXPECTED_311


@pytest.mark.parametrize("kind", ["uv", "pipenv"])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("target_kind", ["outside", "dangling"])
def test_build_rejects_external_or_dangling_lock_manifest(
    tmp_path, monkeypatch, kind, dry_run, target_kind
):
    context = _copy(tmp_path, kind)
    manifest = context / FORMATS[kind][1]
    target = tmp_path / "outside" / manifest.name
    target.parent.mkdir()
    manifest.rename(target)
    if target_kind == "dangling":
        target.unlink()
    _symlink_or_skip(manifest, target)
    monkeypatch.setattr("pycontainer.builder.install_requirements", lambda *args, **kwargs: pytest.fail("pip ran"))
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True, dry_run=dry_run,
        include_paths=[], cmd=["python", "app.py"],
    )

    with pytest.raises(LockfileError, match="inside the build context|requires .* next to it"):
        builder.build()


@pytest.mark.parametrize("target_kind", ["outside", "dangling"])
@pytest.mark.parametrize("detector", ["detect_python_version", "detect_entrypoint"])
def test_project_manifest_detectors_reject_unsafe_links(tmp_path, target_kind, detector):
    from pycontainer import project

    context = _copy(tmp_path, "uv")
    manifest = context / "pyproject.toml"
    target = tmp_path / "outside.toml"
    manifest.rename(target)
    if target_kind == "dangling":
        target.unlink()
    _symlink_or_skip(manifest, target)

    with pytest.raises(ValueError, match="inside the build context|dangling"):
        getattr(project, detector)(context)


@pytest.mark.parametrize("kind", sorted(FORMATS))
@pytest.mark.parametrize(
    "environment",
    [PY311, target_environment("linux", "arm", "3.11", "3.11.8", variant="v7")],
    ids=["amd64", "arm-v7"],
)
def test_real_lockfiles_select_target_transitive_closure(tmp_path, kind, environment):
    context = _copy(tmp_path, kind)
    lock_name = FORMATS[kind][0]

    assert detect_lockfile(context) == lock_name
    selection = load_lockfile(context, Path(lock_name), environment)

    # Host-only (win32), dev-group and older-Python packages are excluded.
    assert _selected(selection) == EXPECTED_311
    assert all(package.hashes for package in selection.packages)
    assert selection.index_urls == ()
    assert {package.index for package in selection.packages} == {None}
    sets = selection.requirement_sets()
    assert [url for url, _ in sets] == ["https://pypi.org/simple"]
    assert "--index-url https://pypi.org/simple\n" in sets[0][1]
    assert "extra-index-url" not in sets[0][1]
    assert "iniconfig==2.0.0 --hash=sha256:" in sets[0][1]
    assert sets == load_lockfile(context, Path(lock_name), environment).requirement_sets()


@pytest.mark.parametrize("kind", ["uv", "pdm", "poetry"])
def test_python_version_forks_resolve_for_target(tmp_path, kind):
    context = _copy(tmp_path, kind)

    selection = load_lockfile(context, Path(FORMATS[kind][0]), PY312)

    assert _selected(selection)["iniconfig"] == "2.1.0"


@pytest.mark.parametrize("root_extra", [False, True])
def test_poetry_package_optional_flag_does_not_override_main_marker(tmp_path, root_extra):
    context = _copy(tmp_path, "poetry")
    lock = context / "poetry.lock"
    text = lock.read_text(encoding="utf-8")
    before, socksio = text.split('name = "socksio"', 1)
    socksio = socksio.replace("optional = false", "optional = true", 1)
    if root_extra:
        manifest = context / "pyproject.toml"
        project = manifest.read_text(encoding="utf-8").replace("httpx[socks]>=0.27", "httpx>=0.27")
        manifest.write_text(project, encoding="utf-8")
        metadata = tomllib.loads(text)["metadata"]
        socksio = socksio.replace('groups = ["main"]', 'groups = ["main"]\nmarkers = "extra == \'proxy\'"', 1)
        socksio = socksio.replace(metadata["content-hash"], poetry_content_hash(tomllib.loads(project)), 1)
    lock.write_text(before + 'name = "socksio"' + socksio, encoding="utf-8")

    selection = load_lockfile(context, Path("poetry.lock"), PY311)
    assert ("socksio" in _selected(selection)) is not root_extra


@pytest.mark.parametrize(
    ("constraint", "version", "accepted"),
    [
        (">=3.11,<3.14", "3.14.4", False),
        ("^3.11", "3.12.4", True),
        ("^3.11", "3.10.9", False),
        ("~3.11", "3.12.4", False),
        ("*", "3.12.4", True),
    ],
)
def test_poetry_legacy_python_range_is_enforced(tmp_path, constraint, version, accepted):
    context = _copy(tmp_path, "poetry")
    manifest = context / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8").replace('requires-python = ">=3.10"\n', "")
    text += f'\n[tool.poetry.dependencies]\npython = "{constraint}"\n'
    manifest.write_text(text, encoding="utf-8")
    lock = context / "poetry.lock"
    content = lock.read_text(encoding="utf-8")
    metadata = tomllib.loads(content)["metadata"]
    before, after = content.split("[metadata]", 1)
    after = after.replace(
        f'python-versions = "{metadata["python-versions"]}"',
        f'python-versions = "{constraint}"',
        1,
    ).replace(metadata["content-hash"], poetry_content_hash(tomllib.loads(text)), 1)
    lock.write_text(before + "[metadata]" + after, encoding="utf-8")
    environment = target_environment("linux", "amd64", version.rsplit(".", 1)[0], version)

    if accepted:
        assert load_lockfile(context, Path("poetry.lock"), environment).packages
    else:
        with pytest.raises(LockfileError, match="requires Python"):
            load_lockfile(context, Path("poetry.lock"), environment)


def test_poetry_rejects_unverifiable_python_constraint(tmp_path):
    context = _copy(tmp_path, "poetry")
    lock = context / "poetry.lock"
    content = lock.read_text(encoding="utf-8")
    before, after = content.split("[metadata]", 1)
    metadata = tomllib.loads("[metadata]" + after)["metadata"]
    after = after.replace(
        f'python-versions = "{metadata["python-versions"]}"',
        'python-versions = "^3.11 || ^4.0"',
        1,
    )
    lock.write_text(before + "[metadata]" + after, encoding="utf-8")

    with pytest.raises(LockfileError, match="Unsupported Poetry Python constraint"):
        load_lockfile(context, Path("poetry.lock"), PY312)


def _drop_poetry_package(lock, missing):
    parts = lock.read_text(encoding="utf-8").split("[[package]]\n")
    lock.write_text(
        parts[0] + "".join("[[package]]\n" + part for part in parts[1:] if not part.startswith(f'name = "{missing}"\n')),
        encoding="utf-8",
    )


@pytest.mark.parametrize("missing", ["click", "httpcore", "socksio"])
def test_poetry_rejects_missing_locked_dependencies(tmp_path, missing):
    context = _copy(tmp_path, "poetry")
    _drop_poetry_package(context / "poetry.lock", missing)

    with pytest.raises(LockfileError, match=missing):
        load_lockfile(context, Path("poetry.lock"), PY311)


@pytest.mark.parametrize("missing", ["exceptiongroup", "pluggy"])
def test_poetry_does_not_require_inactive_dependencies(tmp_path, missing):
    context = _copy(tmp_path, "poetry")
    _drop_poetry_package(context / "poetry.lock", missing)

    assert missing not in _selected(load_lockfile(context, Path("poetry.lock"), PY311))


def test_poetry_requires_target_conditional_transitive_dependency(tmp_path):
    context = _copy(tmp_path, "poetry")
    _drop_poetry_package(context / "poetry.lock", "exceptiongroup")
    python310 = target_environment("linux", "amd64", "3.10", "3.10.9")

    with pytest.raises(LockfileError, match="exceptiongroup"):
        load_lockfile(context, Path("poetry.lock"), python310)


def test_poetry_rejects_wrong_transitive_version(tmp_path):
    context = _copy(tmp_path, "poetry")
    lock = context / "poetry.lock"
    text = lock.read_text(encoding="utf-8").replace(
        'name = "httpcore"\nversion = "1.0.9"',
        'name = "httpcore"\nversion = "2.0.0"',
        1,
    )
    lock.write_text(text, encoding="utf-8")

    with pytest.raises(LockfileError, match="httpcore"):
        load_lockfile(context, Path("poetry.lock"), PY311)


@pytest.mark.parametrize("constraint", ["1.0.9", "1.0.*"])
def test_poetry_accepts_exact_or_wildcard_dependency_constraints(tmp_path, constraint):
    context = _copy(tmp_path, "poetry")
    lock = context / "poetry.lock"
    text = lock.read_text(encoding="utf-8").replace(
        'httpcore = "==1.*"', f'httpcore = "{constraint}"', 1
    )
    lock.write_text(text, encoding="utf-8")

    assert _selected(load_lockfile(context, Path("poetry.lock"), PY311))["httpcore"] == "1.0.9"


def test_poetry_rejects_package_with_incompatible_python_range(tmp_path):
    context = _copy(tmp_path, "poetry")
    lock = context / "poetry.lock"
    before, after = lock.read_text(encoding="utf-8").split('name = "click"', 1)
    after = after.replace('python-versions = ">=3.10"', 'python-versions = ">=3.12"', 1)
    lock.write_text(before + 'name = "click"' + after, encoding="utf-8")

    with pytest.raises(LockfileError, match="click.*requires Python"):
        load_lockfile(context, Path("poetry.lock"), PY311)


def test_poetry_checks_transitively_requested_extras(tmp_path):
    context = _copy(tmp_path, "poetry")
    manifest = context / "pyproject.toml"
    project = manifest.read_text(encoding="utf-8").replace("httpx[socks]>=0.27", "httpx>=0.27")
    manifest.write_text(project, encoding="utf-8")
    lock = context / "poetry.lock"
    text = lock.read_text(encoding="utf-8").replace(
        'httpcore = "==1.*"', 'httpcore = {version = "==1.*", extras = ["socks"]}', 1
    )
    before, after = text.split("[metadata]", 1)
    metadata = tomllib.loads("[metadata]" + after)["metadata"]
    after = after.replace(metadata["content-hash"], poetry_content_hash(tomllib.loads(project)), 1)
    lock.write_text(before + "[metadata]" + after, encoding="utf-8")
    _drop_poetry_package(lock, "socksio")

    with pytest.raises(LockfileError, match="socksio"):
        load_lockfile(context, Path("poetry.lock"), PY311)


def test_poetry_does_not_require_unrequested_dependency_extra(tmp_path):
    context = _copy(tmp_path, "poetry")
    manifest = context / "pyproject.toml"
    project = manifest.read_text(encoding="utf-8").replace("httpx[socks]>=0.27", "httpx>=0.27")
    manifest.write_text(project, encoding="utf-8")
    lock = context / "poetry.lock"
    before, after = lock.read_text(encoding="utf-8").split("[metadata]", 1)
    metadata = tomllib.loads("[metadata]" + after)["metadata"]
    after = after.replace(metadata["content-hash"], poetry_content_hash(tomllib.loads(project)), 1)
    lock.write_text(before + "[metadata]" + after, encoding="utf-8")
    _drop_poetry_package(lock, "socksio")

    assert "socksio" not in _selected(load_lockfile(context, Path("poetry.lock"), PY311))


def test_poetry_checks_legacy_manifest_root_dependencies(tmp_path):
    context = _copy(tmp_path, "poetry")
    project = (
        '[tool.poetry]\nname = "lockdemo"\nversion = "0.1.0"\n'
        '[tool.poetry.dependencies]\npython = ">=3.10"\nclick = ">=8.1"\n'
    )
    (context / "pyproject.toml").write_text(project, encoding="utf-8")
    lock = context / "poetry.lock"
    before, after = lock.read_text(encoding="utf-8").split("[metadata]", 1)
    metadata = tomllib.loads("[metadata]" + after)["metadata"]
    after = after.replace(metadata["content-hash"], poetry_content_hash(tomllib.loads(project)), 1)
    lock.write_text(before + "[metadata]" + after, encoding="utf-8")
    _drop_poetry_package(lock, "click")

    with pytest.raises(LockfileError, match="click"):
        load_lockfile(context, Path("poetry.lock"), PY311)


def test_pipenv_lock_rejects_target_python_mismatch(tmp_path):
    context = _copy(tmp_path, "pipenv")

    with pytest.raises(LockfileError, match="requires Python 3.11.*3.12.4"):
        load_lockfile(context, Path("Pipfile.lock"), PY312)


@pytest.mark.parametrize("kind", sorted(FORMATS))
def test_stale_lockfiles_fail_before_install(tmp_path, kind):
    context = _copy(tmp_path, kind)
    lock_name, manifest_name = FORMATS[kind]
    manifest = context / manifest_name
    text = manifest.read_text(encoding="utf-8")
    old = '">=8.1"' if kind == "pipenv" else "click>=8.1"
    manifest.write_text(text.replace(old, old.replace("8.1", "8.2")), encoding="utf-8")

    with pytest.raises(LockfileError, match="out of date"):
        load_lockfile(context, Path(lock_name), PY311)


def test_uv_freshness_compares_markers_semantically(tmp_path):
    context = _copy(tmp_path, "uv")
    manifest = context / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    manifest.write_text(text.replace("sys_platform == 'win32'", "sys_platform == 'linux'"), encoding="utf-8")

    with pytest.raises(LockfileError, match="out of date"):
        load_lockfile(context, Path("uv.lock"), PY311)


def test_uv_freshness_accepts_equivalent_python_specifier_order(tmp_path):
    context = _copy(tmp_path, "uv")
    manifest = context / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace(
        'requires-python = ">=3.10"', 'requires-python = "<4,>=3.10"'
    ))
    lock = context / "uv.lock"
    lock.write_text(lock.read_text().replace(
        'requires-python = ">=3.10"', 'requires-python = ">=3.10,<4"', 1
    ))

    assert _selected(load_lockfile(context, Path("uv.lock"), PY311)) == EXPECTED_311


def _set_uv_environments(context, project_markers, lock_markers):
    manifest = context / "pyproject.toml"
    manifest.write_text(manifest.read_text() + f"\n[tool.uv]\nenvironments = {json.dumps(project_markers)}\n")
    lock = context / "uv.lock"
    lock.write_text(lock.read_text().replace(
        'requires-python = ">=3.10"\n',
        'requires-python = ">=3.10"\n' + f"supported-markers = {json.dumps(lock_markers)}\n",
        1,
    ))


def test_uv_rejects_target_outside_locked_environments(tmp_path):
    context = _copy(tmp_path, "uv")
    _set_uv_environments(context, ["sys_platform == 'win32'"], ["sys_platform == 'win32'"])

    with pytest.raises(LockfileError, match="does not support the target"):
        load_lockfile(context, Path("uv.lock"), PY311)


def test_uv_accepts_matching_locked_environment(tmp_path):
    context = _copy(tmp_path, "uv")
    _set_uv_environments(context, ["sys_platform == 'linux'"], ["sys_platform == 'linux'"])

    assert _selected(load_lockfile(context, Path("uv.lock"), PY311)) == EXPECTED_311


def test_uv_rejects_changed_locked_environments(tmp_path):
    context = _copy(tmp_path, "uv")
    _set_uv_environments(context, ["sys_platform == 'linux'"], ["sys_platform == 'win32'"])

    with pytest.raises(LockfileError, match="Cannot verify.*environments"):
        preflight_lockfile(context, Path("uv.lock"))
    with pytest.raises(LockfileError, match="Cannot verify.*environments"):
        load_lockfile(context, Path("uv.lock"), PY311)


def test_uv_environment_normalization_does_not_change_marker_literals(tmp_path):
    context = _copy(tmp_path, "uv")
    project_marker = "sys_platform == 'linux' or platform_system == 'python_version >= \"3.13\"'"
    lock_marker = "sys_platform == 'linux' or platform_system == 'python_full_version >= \"3.13\"'"
    _set_uv_environments(context, [project_marker], [lock_marker])

    with pytest.raises(LockfileError, match="Cannot verify.*environments"):
        load_lockfile(context, Path("uv.lock"), PY311)


@pytest.mark.parametrize(
    "markers",
    [
        ["platform_release >= '6'"],
        ["sys_platform == 'linux'", "platform_release >= '6'"],
    ],
)
def test_uv_rejects_unknown_locked_environment_marker(tmp_path, markers):
    context = _copy(tmp_path, "uv")
    _set_uv_environments(context, markers, markers)

    with pytest.raises(LockfileError, match="platform_release is unknown"):
        load_lockfile(context, Path("uv.lock"), PY311)


def test_uv_accepts_normalized_python_environment_marker(tmp_path):
    context = _copy(tmp_path, "uv")
    _set_uv_environments(context, ["python_version >= '3.13'"], ["python_full_version >= '3.13'"])
    supported = target_environment("linux", "amd64", "3.13", "3.13.4")

    assert _selected(load_lockfile(context, Path("uv.lock"), supported))["iniconfig"] == "2.1.0"
    with pytest.raises(LockfileError, match="does not support the target"):
        load_lockfile(context, Path("uv.lock"), PY312)


def test_uv_accepts_normalized_compound_python_environment_marker(tmp_path):
    context = _copy(tmp_path, "uv")
    _set_uv_environments(
        context,
        ["python_version >= '3.13' and sys_platform == 'linux'"],
        ["python_full_version >= '3.13' and sys_platform == 'linux'"],
    )
    supported = target_environment("linux", "amd64", "3.13", "3.13.4")

    assert _selected(load_lockfile(context, Path("uv.lock"), supported))["iniconfig"] == "2.1.0"
    with pytest.raises(LockfileError, match="does not support the target"):
        load_lockfile(context, Path("uv.lock"), PY312)


@pytest.mark.parametrize(
    ("minor", "full"),
    [("3.13", "3.13.0rc1"), ("3.12", "3.13.4")],
)
def test_lock_requires_consistent_final_target_version(tmp_path, minor, full):
    context = _copy(tmp_path, "uv")
    environment = target_environment("linux", "amd64", minor, full)

    with pytest.raises(LockfileError, match="consistent, final full target Python version"):
        load_lockfile(context, Path("uv.lock"), environment)


@pytest.mark.parametrize("manifest_index", ["https://new.example.invalid/simple", None])
def test_uv_lock_rejects_replaced_or_removed_index(tmp_path, manifest_index):
    old = "https://old.example.invalid/simple"
    context = _write_uv_project(tmp_path / "uv", registry=old, declare_index=False)
    manifest = context / "pyproject.toml"
    original = manifest.read_text()
    manifest.write_text(
        original + f'\n[[tool.uv.index]]\nurl = "{old}/"\n'
    )
    assert load_lockfile(context, Path("uv.lock"), PY311).index_urls == (old,)
    if manifest_index:
        manifest.write_text(manifest.read_text().replace(old, manifest_index))
    else:
        manifest.write_text(original)

    with pytest.raises(LockfileError, match="out of date.*uv lock"):
        load_lockfile(context, Path("uv.lock"), PY311)


def test_uv_lock_accepts_declared_explicit_registry(tmp_path):
    registry = "https://example.invalid/simple"
    context = _write_uv_project(tmp_path / "uv", registry=registry)
    manifest = context / "pyproject.toml"
    manifest.write_text(manifest.read_text() + "explicit = true\n")

    assert load_lockfile(context, Path("uv.lock"), PY311).index_urls == (registry,)


def test_multiple_lockfiles_require_an_explicit_choice(tmp_path):
    context = _copy(tmp_path, "uv")
    shutil.copy(FIXTURES / "pdm" / "pdm.lock", context / "pdm.lock")

    with pytest.raises(LockfileError, match="Multiple lockfiles found.*--lockfile"):
        detect_lockfile(context)
    selection = load_lockfile(context, Path("uv.lock"), PY311)
    assert selection.kind == "uv"


def test_missing_full_target_python_version_is_explicit(tmp_path):
    context = _copy(tmp_path, "uv")

    with pytest.raises(LockfileError, match="full target Python version"):
        load_lockfile(context, Path("uv.lock"), target_environment("linux", "amd64", "3.11", None))


def _pipenv_with_entry(tmp_path, name, entry):
    context = _copy(tmp_path, "pipenv")
    lock_path = context / "Pipfile.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["default"][name] = entry
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    return context


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"git": "https://example.com/repo.git", "ref": "abc"}, "unsupported git source"),
        ({"editable": True, "path": "."}, "unsupported editable source"),
        ({"version": "==1.0", "hashes": []}, "no artifact hashes"),
        ({"version": "==1.0", "hashes": ["md5:abc"]}, "Unsupported artifact hash"),
        (
            {"version": "==1.0", "hashes": ["sha256:" + "0" * 64], "markers": "platform_release >= '6'"},
            "platform_release is unknown",
        ),
    ],
)
def test_unsupported_or_unverifiable_lock_entries_fail(tmp_path, entry, message):
    context = _pipenv_with_entry(tmp_path, "extra-package", entry)

    with pytest.raises(LockfileError, match=message):
        load_lockfile(context, Path("Pipfile.lock"), PY311)


PRIVATE = "https://private.example.invalid/simple"


def _poetry_with_source(tmp_path, priority, locked_source=True, declared=True):
    context = _copy(tmp_path, "poetry")
    manifest = context / "pyproject.toml"
    if declared:
        manifest.write_text(
            manifest.read_text()
            + f'\n[[tool.poetry.source]]\nname = "private"\nurl = "{PRIVATE}"\npriority = "{priority}"\n'
        )
    lock_path = context / "poetry.lock"
    lock = lock_path.read_text(encoding="utf-8")
    if locked_source:
        lock = lock.replace(
            'name = "click"\n',
            f'name = "click"\nsource = {{ type = "legacy", url = "{PRIVATE}", reference = "private" }}\n',
            1,
        )
    lock = re.sub(
        r'content-hash = "[0-9a-f]+"',
        f'content-hash = "{poetry_content_hash(tomllib.loads(manifest.read_text()))}"',
        lock,
    )
    lock_path.write_text(lock, encoding="utf-8")
    return context


def test_poetry_records_each_packages_source(tmp_path):
    context = _poetry_with_source(tmp_path, "supplemental")

    selection = load_lockfile(context, Path("poetry.lock"), PY311)

    indexes = {package.name: package.index for package in selection.packages}
    assert indexes.pop("click") == PRIVATE
    assert set(indexes.values()) == {None}
    assert [url for url, _ in selection.requirement_sets()] == ["https://pypi.org/simple", PRIVATE]


def test_poetry_checks_dependency_closure_with_multiple_sources(tmp_path):
    context = _poetry_with_source(tmp_path, "supplemental")
    _drop_poetry_package(context / "poetry.lock", "httpcore")

    with pytest.raises(LockfileError, match="httpcore"):
        load_lockfile(context, Path("poetry.lock"), PY311)


def test_poetry_source_missing_from_manifest_is_stale(tmp_path):
    context = _poetry_with_source(tmp_path, "supplemental", declared=False)

    with pytest.raises(LockfileError, match="out of date.*poetry lock"):
        load_lockfile(context, Path("poetry.lock"), PY311)


def test_poetry_package_without_source_fails_when_pypi_is_disabled(tmp_path):
    context = _poetry_with_source(tmp_path, "primary")

    with pytest.raises(LockfileError, match="PyPI is not a configured Poetry source"):
        load_lockfile(context, Path("poetry.lock"), PY311)


def _pipenv_sources(tmp_path, private_first=False):
    context = _copy(tmp_path, "pipenv")
    lock_path = context / "Pipfile.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    private = {"name": "private", "url": PRIVATE, "verify_ssl": True}
    lock["_meta"]["sources"].insert(0 if private_first else 1, private)
    lock["default"]["click"]["index"] = "private"
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    return context


@pytest.mark.parametrize("private_first", [False, True])
def test_pipenv_maps_package_indexes_and_default_source(tmp_path, private_first):
    selection = load_lockfile(_pipenv_sources(tmp_path, private_first), Path("Pipfile.lock"), PY311)

    indexes = {package.name: package.index for package in selection.packages}
    assert indexes.pop("click") == PRIVATE
    assert indexes.pop("iniconfig") is None
    # Packages without an index come from Pipenv's default (first) source.
    assert set(indexes.values()) == {PRIVATE if private_first else None}


def test_pipenv_search_all_sources_cannot_establish_provenance(tmp_path):
    context = _pipenv_sources(tmp_path)
    pipfile = context / "Pipfile"
    pipfile.write_text(pipfile.read_text() + "\n[pipenv]\ninstall_search_all_sources = true\n")

    with pytest.raises(LockfileError, match="anyio records no index"):
        load_lockfile(context, Path("Pipfile.lock"), PY311)


def _pdm_with_sources(tmp_path, *sources):
    context = _copy(tmp_path, "pdm")
    manifest = context / "pyproject.toml"
    manifest.write_text(
        manifest.read_text()
        + "".join(f'\n[[tool.pdm.source]]\nname = "{name}"\nurl = "{url}"\n' for name, url in sources)
    )
    lock_path = context / "pdm.lock"
    lock_path.write_text(
        re.sub(
            r'content_hash = "sha256:[0-9a-f]+"',
            f'content_hash = "sha256:{pdm_content_hash(tomllib.loads(manifest.read_text()))}"',
            lock_path.read_text(encoding="utf-8"),
        ),
        encoding="utf-8",
    )
    return context


def test_pdm_single_replacement_index_applies_to_every_package(tmp_path):
    context = _pdm_with_sources(tmp_path, ("pypi", PRIVATE))

    selection = load_lockfile(context, Path("pdm.lock"), PY311)

    assert {package.index for package in selection.packages} == {PRIVATE}


@pytest.mark.parametrize("preflight", [False, True])
def test_pdm_multiple_indexes_fail_closed_including_preflight(tmp_path, preflight):
    context = _pdm_with_sources(tmp_path, ("private", PRIVATE))

    with pytest.raises(LockfileError, match="single effective index"):
        if preflight:
            preflight_lockfile(context, Path("pdm.lock"))
        else:
            load_lockfile(context, Path("pdm.lock"), PY311)


PDM_ARTIFACT_URL = "https://one.example.invalid/secret-tenant/packages"


def _pdm_with_recorded_urls(tmp_path, *, static_urls=True, package="anyio", package_url=False):
    context = _copy(tmp_path, "pdm")
    lock_path = context / "pdm.lock"
    text = lock_path.read_text(encoding="utf-8")
    if static_urls:
        text = text.replace('strategy = ["inherit_metadata"]', 'strategy = ["inherit_metadata", "static_urls"]')
    if package_url:
        text = text.replace(
            f'name = "{package}"\n', f'name = "{package}"\nurl = "{PDM_ARTIFACT_URL}/{package}.whl"\n', 1
        )
    else:
        block = text.index(f'name = "{package}"\n')
        start = text.index("{file = ", block)
        end = text.index('", hash', start)
        filename = text[start + len('{file = "'):end]
        text = text[:start] + f'{{url = "{PDM_ARTIFACT_URL}/{filename}' + text[end:]
    lock_path.write_text(text, encoding="utf-8")
    return context


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"static_urls": False},
        {"static_urls": False, "package": "pluggy"},
        {"static_urls": False, "package": "pluggy", "package_url": True},
    ],
    ids=["generated", "url-without-strategy", "inactive-file-url", "inactive-package-url"],
)
@pytest.mark.parametrize("preflight", [False, True])
def test_pdm_recorded_artifact_urls_fail_closed_without_echoing_them(tmp_path, options, preflight):
    context = _pdm_with_recorded_urls(tmp_path, **options)

    with pytest.raises(LockfileError, match="artifact URLs") as error:
        if preflight:
            preflight_lockfile(context, Path("pdm.lock"))
        else:
            load_lockfile(context, Path("pdm.lock"), PY311)
    assert "example.invalid" not in str(error.value)
    assert "secret-tenant" not in str(error.value)


def test_pdm_static_urls_strategy_alone_fails_closed(tmp_path):
    context = _copy(tmp_path, "pdm")
    lock_path = context / "pdm.lock"
    lock_path.write_text(
        lock_path.read_text(encoding="utf-8").replace(
            'strategy = ["inherit_metadata"]', 'strategy = ["inherit_metadata", "static_urls"]'
        ),
        encoding="utf-8",
    )

    with pytest.raises(LockfileError, match="static_urls strategy"):
        preflight_lockfile(context, Path("pdm.lock"))


@pytest.mark.parametrize("name", [
    "https://user:synthetic-secret@example.invalid/private",
    "injected\nlog-line",
    "injected\tlog-field",
])
@pytest.mark.parametrize("diagnostic", ["package-url", "file-url", "invalid-files"])
@pytest.mark.parametrize("preflight", [False, True])
def test_pdm_url_guard_diagnostics_do_not_echo_package_names(tmp_path, name, diagnostic, preflight):
    context = _pdm_with_recorded_urls(
        tmp_path, static_urls=False, package="pluggy", package_url=diagnostic == "package-url",
    )
    lock_path = context / "pdm.lock"
    text = lock_path.read_text(encoding="utf-8").replace('name = "pluggy"', f"name = {json.dumps(name)}")
    if diagnostic == "invalid-files":
        start = text.index("files = [\n", text.index(f"name = {json.dumps(name)}"))
        text = text[:start] + 'files = [\n    "invalid",\n' + text[start + len("files = [\n"):]
    lock_path.write_text(text, encoding="utf-8")

    with pytest.raises(LockfileError) as error:
        if preflight:
            preflight_lockfile(context, Path("pdm.lock"))
        else:
            load_lockfile(context, Path("pdm.lock"), PY311)
    message = str(error.value)
    assert name not in message
    assert "synthetic-secret" not in message
    assert "\n" not in message
    assert "\t" not in message


@pytest.mark.parametrize("malformed", ["strategy", "packages", "files"])
def test_pdm_malformed_strategy_or_files_fail_closed(tmp_path, malformed):
    context = _copy(tmp_path, "pdm")
    lock_path = context / "pdm.lock"
    text = lock_path.read_text(encoding="utf-8")
    if malformed == "strategy":
        text = text.replace('strategy = ["inherit_metadata"]', 'strategy = "inherit_metadata"', 1)
    elif malformed == "packages":
        text = 'package = ["invalid"]\n' + text[:text.index("[[package]]")]
    else:
        files = text.index("files = [\n", text.index('name = "pluggy"'))
        text = text[:files] + 'files = [\n    "invalid",\n' + text[files + len("files = [\n"):]
    lock_path.write_text(text, encoding="utf-8")

    with pytest.raises(LockfileError, match="invalid"):
        preflight_lockfile(context, Path("pdm.lock"))


def test_pdm_filename_only_locks_fail_closed_by_default(tmp_path):
    context = _copy(tmp_path, "pdm")

    expected = (
        "pdm.lock filename-only entries lack per-artifact provenance. "
        "Use --allow-pdm-filename-only (config: allow_pdm_filename_only) as a temporary "
        "opt-out, or relock with `pdm lock --strategy static_urls`."
    )
    with pytest.raises(LockfileError) as preflight_error:
        _preflight_lockfile(context, Path("pdm.lock"))
    with pytest.raises(LockfileError) as load_error:
        _load_lockfile(context, Path("pdm.lock"), PY311)

    assert str(preflight_error.value) == expected
    assert str(load_error.value) == expected
    assert not any(name in expected for name in EXPECTED_311)


def test_pdm_filename_only_lock_temporary_opt_out_preserves_single_index(tmp_path):
    context = _copy(tmp_path, "pdm")

    preflight_lockfile(context, Path("pdm.lock"))
    assert _selected(load_lockfile(context, Path("pdm.lock"), PY311)) == EXPECTED_311


@pytest.mark.parametrize("cache_state", ["cold", "warm"])
def test_pdm_filename_only_gate_precedes_dependency_cache_lookup(
    tmp_path, monkeypatch, cache_state
):
    context = _copy(tmp_path, "pdm")
    (context / "app.py").write_text("print('ok')\n", encoding="utf-8")
    cache_dir = tmp_path / "cache"
    if cache_state == "warm":
        cache_dir.mkdir()
        (cache_dir / "index.json").write_text(
            '{"warm-dependency-entry": {"kind": "sentinel"}}\n', encoding="utf-8"
        )
    for method in ("_dependency_cache_key", "_cached_dependency_layer"):
        monkeypatch.setattr(
            ImageBuilder, method,
            lambda *args, _method=method, **kwargs: pytest.fail(
                f"{_method} consulted before the PDM gate"
            ),
        )
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda self, layers_dir, os_name, arch: pytest.fail("base pull followed the PDM gate"),
    )
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(tmp_path / cache_state),
        include_deps=True, allow_pdm_filename_only=False,
        use_cache=True, cache_dir=str(cache_dir),
    ))

    with pytest.raises(LockfileError, match="--allow-pdm-filename-only"):
        builder.build()


@pytest.mark.parametrize(
    "matrix_options",
    [
        {"platform": "linux/amd64,linux/arm64"},
        {"python_versions": ["3.11", "3.12"]},
    ],
    ids=["platform-matrix", "python-matrix"],
)
def test_pdm_filename_only_opt_out_warns_once_per_build(
    tmp_path, monkeypatch, caplog, matrix_options
):
    context = _copy(tmp_path, "pdm")
    (context / "app.py").write_text("print('ok')\n", encoding="utf-8")
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(tmp_path / "output"),
        include_deps=True, dry_run=True, allow_pdm_filename_only=True,
        include_paths=["app.py"], **matrix_options,
    ))
    warning = (
        "--allow-pdm-filename-only / allow_pdm_filename_only is deprecated and will be "
        "removed in v0.5.0. The pdm.lock filename-only entries lack per-artifact provenance; "
        "artifacts are resolved from the single index by filename, so the lock does not pin "
        "where they come from."
    )

    with caplog.at_level(logging.WARNING, logger="pycontainer.builder"):
        builder.build()

    assert [
        record.message for record in caplog.records
        if record.message == warning
    ] == [warning]


@pytest.mark.parametrize("dry_run", [False, True])
def test_pdm_recorded_artifact_urls_block_build_install_and_cache(tmp_path, monkeypatch, dry_run):
    context = _pdm_with_recorded_urls(tmp_path)
    (context / "app.py").write_text("print('ok')\n")
    monkeypatch.setattr(
        "pycontainer.builder.install_locked_requirements",
        lambda *args, **kwargs: pytest.fail("wrong-origin dependency install ran"),
    )
    monkeypatch.setattr(
        "pycontainer.builder.install_requirements",
        lambda *args, **kwargs: pytest.fail("dependency install ran"),
    )
    monkeypatch.setattr(
        ImageBuilder, "_cached_dependency_layer",
        lambda *args, **kwargs: pytest.fail("dependency cache was consulted"),
    )
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda self, layers_dir, os_name, arch: ([], BASE_CONFIG),
    )
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(tmp_path / "output"),
        cache_dir=str(tmp_path / "cache"), base_image="python:3.11-slim-bookworm",
        include_deps=True, dry_run=dry_run, include_paths=["app.py"], cmd=["python", "app.py"],
    ))
    assert (builder.cache is None) is dry_run

    with pytest.raises(LockfileError, match="artifact URLs"):
        builder.build()


def test_pdm_toml_index_settings_are_rejected(tmp_path):
    context = _copy(tmp_path, "pdm")
    (context / "pdm.toml").write_text(f'[pypi]\nurl = "{PRIVATE}"\n')

    with pytest.raises(LockfileError, match=r"pdm.toml \[pypi\]"):
        load_lockfile(context, Path("pdm.lock"), PY311)


@pytest.mark.parametrize("target_kind", ["outside", "dangling"])
def test_pdm_toml_link_cannot_leave_context(tmp_path, target_kind):
    context = _copy(tmp_path, "pdm")
    target = tmp_path / "outside.toml"
    if target_kind == "outside":
        target.write_text("[other]\n")
    _symlink_or_skip(context / "pdm.toml", target)

    with pytest.raises(LockfileError, match="inside the build context|requires .* next to it"):
        load_lockfile(context, Path("pdm.lock"), PY311)


def test_uv_records_each_packages_registry(tmp_path):
    context = _write_uv_project(tmp_path / "uv", registry=PRIVATE)

    selection = load_lockfile(context, Path("uv.lock"), PY311)

    assert [(package.name, package.index) for package in selection.packages] == [("fixture-dep", PRIVATE)]


def test_package_selected_from_two_indexes_fails():
    packages = [
        LockedPackage("demo", "1.0", ("sha256:" + "0" * 64,), None),
        LockedPackage("demo", "1.0", ("sha256:" + "1" * 64,), PRIVATE),
    ]

    with pytest.raises(LockfileError, match="more than one package index"):
        _finalize(packages, "uv.lock")


def test_pipenv_uses_implicit_default_source_for_unindexed_packages(tmp_path):
    context = _copy(tmp_path, "pipenv")
    manifest = context / "Pipfile"
    text = manifest.read_text(encoding="utf-8")
    text = text.replace("https://pypi.org/simple", "https://mirror.example.invalid/simple")
    text = text.replace('click = ">=8.1"\n', "").replace('iniconfig = "==2.0.0"\n', "")
    manifest.write_text(text, encoding="utf-8")
    lock_path = context / "Pipfile.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["default"].pop("click")
    lock["default"].pop("iniconfig")
    lock["_meta"]["sources"][0]["url"] = "https://mirror.example.invalid/simple"
    lock["_meta"]["hash"]["sha256"] = pipfile_hash(tomllib.loads(text))
    lock_path.write_text(json.dumps(lock), encoding="utf-8")

    selection = load_lockfile(context, Path("Pipfile.lock"), PY311)

    assert selection.index_urls == ("https://mirror.example.invalid/simple",)


def test_pipenv_rejects_missing_default_source(tmp_path):
    context = _copy(tmp_path, "pipenv")
    lock_path = context / "Pipfile.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["_meta"]["sources"] = []
    for entry in lock["default"].values():
        entry.pop("index", None)
    lock_path.write_text(json.dumps(lock), encoding="utf-8")

    with pytest.raises(LockfileError, match="no default source"):
        load_lockfile(context, Path("Pipfile.lock"), PY311)


@pytest.mark.parametrize("name", ["", "invalid name", "bad\n--index-url https://example.invalid/simple"])
def test_locked_package_names_cannot_inject_requirements(tmp_path, name):
    context = _copy(tmp_path, "pipenv")
    lock_path = context / "Pipfile.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["default"][name] = {
        "version": "==1.0", "hashes": ["sha256:" + "a" * 64], "index": "pypi",
    }
    lock_path.write_text(json.dumps(lock), encoding="utf-8")

    with pytest.raises(LockfileError, match="invalid package name"):
        load_lockfile(context, Path("Pipfile.lock"), PY311)


@pytest.mark.parametrize(("kind", "missing"), [
    ("pipenv", "click"),
    ("pdm", "click"),
    ("pdm", "socksio"),
])
def test_pipenv_and_pdm_reject_missing_locked_dependencies(tmp_path, kind, missing):
    context = _copy(tmp_path, kind)
    if kind == "pipenv":
        lock_path = context / "Pipfile.lock"
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        del lock["default"][missing]
        lock_path.write_text(json.dumps(lock), encoding="utf-8")
    else:
        lock_path = context / "pdm.lock"
        blocks = lock_path.read_text(encoding="utf-8").split("\n[[package]]\n")
        blocks = [block for block in blocks if not block.startswith(f'name = "{missing}"\n')]
        lock_path.write_text("\n[[package]]\n".join(blocks), encoding="utf-8")

    with pytest.raises(LockfileError, match=rf"does not lock {missing}"):
        load_lockfile(context, Path(FORMATS[kind][0]), PY311)


def _write_uv_project(
    context, wheel=None, *, registry="https://pypi.org/simple", digest=None, declare_index=True
):
    context.mkdir(parents=True, exist_ok=True)
    (context / "app.py").write_text("print('app')\n")
    (context / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
        'dependencies = ["fixture-dep==1.0", "colorama>=0.4; sys_platform == \'win32\'"]\n'
        + (f'\n[[tool.uv.index]]\nurl = "{registry}"\n' if declare_index else "")
    )
    if digest is None:
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest() if wheel else "0" * 64
    (context / "uv.lock").write_text(
        f"""version = 1
revision = 3
requires-python = ">=3.10"

[[package]]
name = "colorama"
version = "0.4.6"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ url = "https://example.invalid/colorama-0.4.6-py2.py3-none-any.whl", hash = "sha256:{'1' * 64}" }}]

[[package]]
name = "demo"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [
    {{ name = "colorama", marker = "sys_platform == 'win32'" }},
    {{ name = "fixture-dep" }},
]

[package.metadata]
requires-dist = [
    {{ name = "colorama", marker = "sys_platform == 'win32'", specifier = ">=0.4" }},
    {{ name = "fixture-dep", specifier = "==1.0" }},
]

[[package]]
name = "fixture-dep"
version = "1.0"
source = {{ registry = "{registry}" }}
wheels = [{{ url = "https://example.invalid/fixture_dep-1.0-py3-none-any.whl", hash = "sha256:{digest}" }}]
"""
    )
    return context


def test_index_credentials_must_be_placeholders(tmp_path):
    secret = _write_uv_project(tmp_path / "secret", registry="https://user:hunter2@example.com/simple")
    with pytest.raises(LockfileError, match="literal credentials"):
        load_lockfile(secret, Path("uv.lock"), PY311)

    placeholder = _write_uv_project(
        tmp_path / "placeholder", registry="https://${INDEX_USER}:${INDEX_TOKEN}@example.com/simple/"
    )
    selection = load_lockfile(placeholder, Path("uv.lock"), PY311)
    assert selection.index_urls == ("https://${INDEX_USER}:${INDEX_TOKEN}@example.com/simple",)
    assert "--index-url https://${INDEX_USER}" in selection.requirement_sets()[0][1]


@pytest.mark.parametrize("registry", [
    "http://${INDEX_USER}:${INDEX_TOKEN}@example.com/simple",
    "http://example.com/simple?token=${INDEX_TOKEN}",
    "http://example.com/${INDEX_TOKEN}/simple",
])
def test_index_credentials_require_https(tmp_path, registry):
    context = _write_uv_project(tmp_path / "context", registry=registry)
    with pytest.raises(LockfileError, match="HTTPS"):
        load_lockfile(context, Path("uv.lock"), PY311)


def test_plain_http_index_is_loopback_only(tmp_path):
    remote = _write_uv_project(tmp_path / "remote", registry="http://example.com/simple")
    with pytest.raises(LockfileError, match="only for loopback hosts"):
        load_lockfile(remote, Path("uv.lock"), PY311)

    loopback = _write_uv_project(tmp_path / "loopback", registry="http://127.0.0.1:8080/simple")
    text = load_lockfile(loopback, Path("uv.lock"), PY311).requirement_sets()[0][1]
    assert "--trusted-host 127.0.0.1" in text


@pytest.mark.parametrize(
    "registry, message",
    [
        ("https://example.com/simple?token=hunter2", "literal credentials or query"),
        ("https://example.com/simple\n-r /outside/requirements.txt", "control characters"),
        ("https://${INDEX_HOST}/simple", "placeholder in its host or path"),
        ("https://example.com/${INDEX_PATH}", "placeholder in its host or path"),
    ],
)
def test_index_urls_reject_query_secrets_and_injected_directives(tmp_path, registry, message):
    context = _write_uv_project(tmp_path / "ctx", registry=registry.replace("\n", "\\n"))

    with pytest.raises(LockfileError, match=message):
        load_lockfile(context, Path("uv.lock"), PY311)


@pytest.mark.parametrize("lock_format", ["uv", "poetry", "pipenv", "pdm"])
@pytest.mark.parametrize(
    "url, message",
    [
        (
            "https://dl.cloudsmith.io/aB3dE5fG7hJ9kL1mN3pQ5rS/org/repo/python/simple",
            "literal credentials",
        ),
        ("https://example.com/simple?${INDEX_KEY}=${INDEX_TOKEN}", "placeholder in a query name"),
    ],
)
def test_recorded_index_urls_reject_path_tokens_and_query_name_placeholders(
    tmp_path, monkeypatch, lock_format, url, message
):
    monkeypatch.setitem(globals(), "PRIVATE", url)
    if lock_format == "uv":
        context, lock = _write_uv_project(tmp_path / "ctx", registry=url), "uv.lock"
    elif lock_format == "poetry":
        context, lock = _poetry_with_source(tmp_path, "supplemental"), "poetry.lock"
    elif lock_format == "pipenv":
        context, lock = _pipenv_sources(tmp_path), "Pipfile.lock"
    else:
        context, lock = _pdm_with_sources(tmp_path, ("pypi", url)), "pdm.lock"

    with pytest.raises(LockfileError, match=message) as error:
        load_lockfile(context, Path(lock), PY311)
    assert "aB3dE5fG7hJ9kL1mN3pQ5rS" not in str(error.value)


def test_uv_lock_missing_root_dependency_edge_fails(tmp_path):
    context = _copy(tmp_path, "uv")
    lock = context / "uv.lock"
    text = lock.read_text(encoding="utf-8")
    lock.write_text(text.replace('    { name = "click" },\n', "", 1), encoding="utf-8")

    with pytest.raises(LockfileError, match="does not lock click"):
        load_lockfile(context, Path("uv.lock"), PY311)


@pytest.mark.parametrize(
    ("marker", "message"),
    [
        ("python_full_version >= '3.12'", "does not identify one locked package"),
        ("platform_release >= '6'", "platform_release is unknown"),
    ],
)
def test_uv_rejects_invalid_single_candidate_resolution_marker(tmp_path, marker, message):
    context = _copy(tmp_path, "uv")
    lock = context / "uv.lock"
    before, after = lock.read_text(encoding="utf-8").split('name = "iniconfig"\nversion = "2.0.0"', 1)
    after = after.replace("python_full_version < '3.12'", marker, 1)
    lock.write_text(before + 'name = "iniconfig"\nversion = "2.0.0"' + after, encoding="utf-8")

    with pytest.raises(LockfileError, match=message):
        load_lockfile(context, Path("uv.lock"), PY311)


def test_marker_literal_matching_an_unknown_variable_is_not_treated_as_variable(tmp_path):
    context = _write_uv_project(tmp_path / "ctx")
    for path in (context / "pyproject.toml", context / "uv.lock"):
        path.write_text(path.read_text().replace(
            "sys_platform == 'win32'", "platform_system == 'platform_release'"
        ))

    selection = load_lockfile(context, Path("uv.lock"), PY311)

    assert "fixture-dep" in _selected(selection)
    assert "colorama" not in _selected(selection)


@pytest.mark.parametrize("has_extra_dependencies", [False, True])
def test_uv_root_extra_without_dependency_edge(tmp_path, has_extra_dependencies):
    context = _write_uv_project(tmp_path / "ctx")
    manifest = context / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace("fixture-dep==1.0", "fixture-dep[empty]==1.0"))
    lock = context / "uv.lock"
    text = lock.read_text().replace(
        '{ name = "fixture-dep", specifier = "==1.0" }',
        '{ name = "fixture-dep", extras = ["empty"], specifier = "==1.0" }',
    )
    if has_extra_dependencies:
        text += '\n[package.optional-dependencies]\nempty = [{ name = "missing-dependency" }]\n'
    lock.write_text(text)

    if has_extra_dependencies:
        with pytest.raises(LockfileError, match="does not lock fixture-dep"):
            load_lockfile(context, Path("uv.lock"), PY311)
    else:
        assert "fixture-dep" in _selected(load_lockfile(context, Path("uv.lock"), PY311))


@pytest.mark.parametrize("parent", ["root", "transitive"])
def test_uv_explicit_empty_extra_without_optional_dependencies(tmp_path, parent):
    context = _write_uv_project(tmp_path / "ctx")
    lock = context / "uv.lock"
    text = lock.read_text()
    if parent == "root":
        manifest = context / "pyproject.toml"
        manifest.write_text(manifest.read_text().replace("fixture-dep==1.0", "fixture-dep[empty]==1.0"))
        text = text.replace(
            '{ name = "fixture-dep" },', '{ name = "fixture-dep", extra = ["empty"] },', 1
        ).replace(
            '{ name = "fixture-dep", specifier = "==1.0" }',
            '{ name = "fixture-dep", extras = ["empty"], specifier = "==1.0" }',
        )
    else:
        text += f"""
dependencies = [{{ name = "empty-child", extra = ["empty"] }}]

[[package]]
name = "empty-child"
version = "1.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ url = "https://example.invalid/empty_child-1.0-py3-none-any.whl", hash = "sha256:{'2' * 64}" }}]
"""
    lock.write_text(text)

    selected = _selected(load_lockfile(context, Path("uv.lock"), PY311))
    assert "fixture-dep" in selected
    if parent == "transitive":
        assert "empty-child" in selected


def test_uv_lock_without_wheels_fails(tmp_path):
    context = _write_uv_project(tmp_path / "ctx")
    lock = context / "uv.lock"
    text = lock.read_text(encoding="utf-8")
    sdist = f'sdist = {{ url = "https://example.invalid/fixture_dep-1.0.tar.gz", hash = "sha256:{"2" * 64}" }}\n'
    lock.write_text(text.rsplit("wheels = ", 1)[0] + sdist, encoding="utf-8")

    with pytest.raises(LockfileError, match="no locked wheels"):
        load_lockfile(context, Path("uv.lock"), PY311)


class _SimpleIndex:
    """Loopback PEP 503 index that records every request path."""

    def __init__(self, wheels=()):
        self.wheels = {}
        self.requests = []
        for wheel in wheels:
            self.add(wheel)
        index = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                index.requests.append(self.path)
                parts = [part for part in self.path.split("?", 1)[0].split("/") if part]
                body, content_type = None, "text/html"
                if len(parts) == 2 and parts[0] == "simple":
                    links = [
                        f'<a href="/files/{wheel.name}#sha256={hashlib.sha256(wheel.read_bytes()).hexdigest()}">'
                        f"{wheel.name}</a>"
                        for wheel in index.wheels.values()
                        if wheel.name.split("-", 1)[0].replace("_", "-") == parts[1]
                    ]
                    if links:
                        body = ("<html><body>" + "".join(links) + "</body></html>").encode()
                elif len(parts) == 2 and parts[0] == "files":
                    wheel = next((w for w in index.wheels.values() if w.name == parts[1]), None)
                    if wheel:
                        body, content_type = wheel.read_bytes(), "application/octet-stream"
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/simple"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, wheel):
        self.wheels[wheel.name] = wheel

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def indexes():
    servers = []

    def create(*wheels):
        servers.append(_SimpleIndex(wheels))
        return servers[-1]

    yield create
    for server in servers:
        server.close()


def _named_wheel(directory, name, requires=(), extras=(), *, stub_only=False):
    module = name.replace("-", "_")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{module}-1.0-py3-none-any.whl"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n"
    metadata += "".join(f"Provides-Extra: {extra}\n" for extra in extras)
    metadata += "".join(f"Requires-Dist: {requirement}\n" for requirement in requires)
    module_file = "__init__.pyi" if stub_only else "__init__.py"
    files = {
        f"{module}/{module_file}": b"",
        f"{module}-1.0.dist-info/METADATA": (metadata + "\n").encode(),
        f"{module}-1.0.dist-info/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    files[f"{module}-1.0.dist-info/RECORD"] = "".join(f"{item},,\n" for item in [*files, f"{module}-1.0.dist-info/RECORD"]).encode()
    with zipfile.ZipFile(path, "w") as archive:
        for item, content in files.items():
            archive.writestr(zipfile.ZipInfo(item, (2020, 1, 1, 0, 0, 0)), content)
    return path


def _ambient_pip(monkeypatch, tmp_path, rogue_url, wheelhouse):
    """Point every ambient pip channel at an unauthorized source."""
    config = tmp_path / "pip.conf"
    config.write_text(f"[global]\nindex-url = {rogue_url}\nextra-index-url = {rogue_url}\n")
    monkeypatch.setenv("PIP_CONFIG_FILE", str(config))
    monkeypatch.setenv("PIP_INDEX_URL", rogue_url)
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", rogue_url)
    monkeypatch.setenv("PIP_FIND_LINKS", str(wheelhouse))
    monkeypatch.setenv("pip_no_index", "1")


def test_uv_dynamic_dependencies_fail_before_installation(tmp_path):
    context = _write_uv_project(tmp_path / "ctx")
    manifest = context / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    text = text.replace(
        'dependencies = ["fixture-dep==1.0", "colorama>=0.4; sys_platform == \'win32\'"]',
        'dynamic = ["dependencies"]',
    )
    manifest.write_text(text, encoding="utf-8")

    with pytest.raises(LockfileError, match="Dynamic dependencies are unsupported"):
        preflight_lockfile(context, Path("uv.lock"))


def _layer_names(layer):
    with tarfile.open(layer.tar_path) as archive:
        return archive.getnames()


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("copy_kind", ["original", "replace", "json"])
def test_build_arguments_preserve_locked_staging_and_redact_paths(
    tmp_path, monkeypatch, capsys, indexes, dry_run, copy_kind
):
    value = "private-lock-context"
    context = tmp_path / "context"
    project = context / value
    wheel = _write_wheel(project / "wheelhouse")
    recorded, rogue = indexes(wheel), indexes(wheel)
    _ambient_pip(monkeypatch, tmp_path, rogue.url, project / "wheelhouse")
    _write_uv_project(project, wheel, registry=recorded.url)
    (context / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True,
        build_args={"DIRECTORY": value, "NESTED": "${UNSET}"},
        env={"VALUE": "${NESTED}"}, workdir="/${DIRECTORY}", dry_run=dry_run,
        lockfile=f"{value}/uv.lock",
    )
    if copy_kind == "replace":
        builder = ImageBuilder(replace(builder.config))
    elif copy_kind == "json":
        builder = ImageBuilder(BuildConfig(**json.loads(json.dumps(asdict(builder.config)))))

    assert builder.config.env["VALUE"] == "${UNSET}"
    assert builder.config.entrypoint[:2] == ["uvicorn", "app:app"]
    assert builder.config.labels["framework"] == "fastapi"

    builder.build()

    output = capsys.readouterr().out
    assert value not in output
    assert "<redacted>" in output
    if dry_run:
        assert "Dependency Source: lock" in output
        assert not recorded.requests
    else:
        assert "Staging 1 locked packages" in output
        assert "fixture-dep" in {name for name, _ in builder._staged_packages}
        assert any(path.startswith("/files/fixture_dep-1.0") for path in recorded.requests)
        assert any(
            f"{value}/.python/site-packages/fixture_dep/__init__.py" in _layer_names(layer)
            for layer in builder.layers
        )
    assert not rogue.requests


def _write_pipenv_project(context, *, requires=(), extras=(), registry="https://pypi.org/simple"):
    wheelhouse = context / "wheelhouse"
    _write_named_wheel(wheelhouse, "marker-root", requires=requires, extras=extras)
    wheel = wheelhouse / "marker_root-1.0-py3-none-any.whl"
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    extra_text = ", extras = [" + ", ".join(f'"{extra}"' for extra in extras) + "]" if extras else ""
    pipfile = (
        f'[[source]]\nname = "pypi"\nurl = "{registry}"\nverify_ssl = true\n'
        f'\n[packages]\nmarker-root = {{version = "==1.0"{extra_text}}}\n'
    )
    (context / "Pipfile").write_text(pipfile, encoding="utf-8")
    lock = {
        "_meta": {
            "pipfile-spec": 6,
            "hash": {"sha256": pipfile_hash(tomllib.loads(pipfile))},
            "requires": {},
            "sources": [{"name": "pypi", "url": registry, "verify_ssl": True}],
        },
        "default": {
            "marker-root": {"version": "==1.0", "hashes": [f"sha256:{digest}"], "index": "pypi"},
        },
    }
    (context / "Pipfile.lock").write_text(json.dumps(lock), encoding="utf-8")
    return context


@pytest.mark.parametrize("kind", ["uv", "pipenv"])
def test_build_rechecks_manifest_link_after_installation(tmp_path, monkeypatch, indexes, kind):
    context = tmp_path / "context"
    context.mkdir()
    if kind == "uv":
        wheel = _write_wheel(context / "wheelhouse")
        _write_uv_project(context, wheel, registry=indexes(wheel).url)
    else:
        index = indexes()
        _write_pipenv_project(context, registry=index.url)
        index.add(context / "wheelhouse" / "marker_root-1.0-py3-none-any.whl")
    manifest = context / FORMATS[kind][1]
    target = tmp_path / manifest.name

    def install_and_replace_manifest(*args, **kwargs):
        install_locked_requirements(*args, **kwargs)
        manifest.rename(target)
        _symlink_or_skip(manifest, target)

    monkeypatch.setattr("pycontainer.builder.install_locked_requirements", install_and_replace_manifest)
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True,
        include_paths=[], cmd=["python", "app.py"],
    )
    with pytest.raises(LockfileError, match="inside the build context"):
        builder.build()


def test_pipenv_build_rejects_missing_target_transitive_dependency(tmp_path, monkeypatch, indexes):
    index = indexes()
    context = _write_pipenv_project(
        tmp_path / "context",
        requires=["missing-child>=1.0; platform_machine == 'x86_64'"],
        registry=index.url,
    )
    index.add(context / "wheelhouse" / "marker_root-1.0-py3-none-any.whl")
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True,
    )

    with pytest.raises(LockfileError, match="marker-root.*missing-child"):
        builder.build()


@pytest.mark.parametrize(("arch", "requirement", "message"), [
    ("arm64", "missing-child>=1; platform_machine == 'x86_64'", None),
    ("amd64", "missing-child>=1; platform_machine == 'x86_64'", "marker-root.*missing-child"),
    ("amd64", "missing-child; platform_release >= '6'", "platform_release is unknown"),
])
def test_pipenv_staged_wheel_closure_uses_target_markers(tmp_path, arch, requirement, message):
    context = _write_pipenv_project(tmp_path / "context")
    environment = target_environment("linux", arch, "3.11", "3.11.8")
    selection = load_lockfile(context, Path("Pipfile.lock"), environment)
    site = tmp_path / "site-packages"
    metadata = site / "marker_root-1.0.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(
        f"Metadata-Version: 2.1\nName: marker-root\nVersion: 1.0\nRequires-Dist: {requirement}\n\n",
        encoding="utf-8",
    )

    if message:
        with pytest.raises(LockfileError, match=message):
            verify_locked_installation(selection, context, site, environment)
    else:
        verify_locked_installation(selection, context, site, environment)


def test_staged_wheel_closure_allows_an_extra_with_no_dependencies(tmp_path):
    context = _write_pipenv_project(tmp_path / "context", extras=["feature"])
    selection = load_lockfile(context, Path("Pipfile.lock"), PY311)
    site = tmp_path / "site-packages"
    metadata = site / "marker_root-1.0.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(
        "Metadata-Version: 2.1\nName: marker-root\nVersion: 1.0\nProvides-Extra: feature\n\n",
        encoding="utf-8",
    )

    verify_locked_installation(selection, context, site, PY311)


@pytest.mark.parametrize(
    ("operator", "literal", "expected"),
    [
        ("==", "Speed_Ups", True),
        ("!=", "Speed_Ups", False),
        ("in", "other,Speed_Ups", True),
        ("not in", "other,Speed_Ups", False),
    ],
)
def test_extra_markers_normalize_with_legacy_packaging(monkeypatch, operator, literal, expected):
    marker_type = lockfile_module.Marker

    class LegacyMarker:
        def __init__(self, expression):
            self.expression = expression
            self._markers = marker_type(expression)._markers
            self._markers[0][2].value = literal

        def __str__(self):
            return self.expression

        def evaluate(self, values):
            extra, value = values["extra"], self._markers[0][2].value
            return {
                "==": extra == value,
                "!=": extra != value,
                "in": extra in value,
                "not in": extra not in value,
            }[operator]

    monkeypatch.setattr(lockfile_module, "Marker", LegacyMarker)

    assert lockfile_module._marker_applies(
        f"extra {operator} '{literal}'", PY311, "wheel metadata", "speed-ups"
    ) is expected


def test_lock_marker_rejects_unrecognized_packaging_structure(monkeypatch):
    class UnsupportedMarker:
        def __init__(self, expression):
            self._markers = [object()]

        def __str__(self):
            return "extra == 'feature'"

        def evaluate(self, values):
            return True

    monkeypatch.setattr(lockfile_module, "Marker", UnsupportedMarker)

    with pytest.raises(LockfileError, match="Cannot inspect environment marker"):
        lockfile_module._marker_applies("extra == 'feature'", PY311, "wheel metadata", "feature")


def test_extra_marker_normalization_does_not_change_platform_values():
    assert not lockfile_module._marker_applies(
        "sys_platform == 'LINUX' or extra == 'Speed_Ups'", PY311, "wheel metadata", "other"
    )


@pytest.mark.parametrize(
    ("marker", "extra", "expected"),
    [
        ('extra in "other,Speed_Ups"', "speed-ups", True),
        ('"Speed" in extra', "speed-ups", True),
        ('extra not in "other,Speed_Ups"', "speed-ups", False),
        ('extra in "a,b"', "", True),
    ],
)
def test_locked_extra_markers_keep_substring_semantics(marker, extra, expected):
    assert lockfile_module._marker_applies(marker, PY311, "wheel metadata", extra) is expected


def test_locked_extra_marker_evaluation_failure_is_explicit(monkeypatch):
    marker_type = lockfile_module.Marker

    class InvalidVersionMarker:
        def __init__(self, expression):
            self._markers = marker_type(expression)._markers

        def evaluate(self, values):
            raise lockfile_module.InvalidVersion("synthetic invalid version")

    monkeypatch.setattr(lockfile_module, "Marker", InvalidVersionMarker)
    with pytest.raises(LockfileError, match="Cannot evaluate environment marker"):
        lockfile_module._marker_applies('extra == "1.0"', PY311, "wheel metadata", "1.0")


def test_staged_wheel_closure_checks_normalized_requested_extras(tmp_path):
    context = _write_pipenv_project(tmp_path / "context", extras=["speed-ups"])
    selection = load_lockfile(context, Path("Pipfile.lock"), PY311)
    site = tmp_path / "site-packages"
    metadata = site / "marker_root-1.0.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(
        "Metadata-Version: 2.1\nName: marker-root\nVersion: 1.0\n"
        "Requires-Dist: missing-child; extra == 'Speed_Ups'\n\n",
        encoding="utf-8",
    )

    with pytest.raises(LockfileError, match="marker-root.*missing-child"):
        verify_locked_installation(selection, context, site, PY311)


@pytest.mark.parametrize("requested", [False, True])
def test_staged_wheel_closure_rejects_only_applicable_direct_urls(tmp_path, requested):
    context = _write_pipenv_project(tmp_path / "context", extras=["feature"] if requested else [])
    selection = load_lockfile(context, Path("Pipfile.lock"), PY311)
    site = tmp_path / "site-packages"
    metadata = site / "marker_root-1.0.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(
        "Metadata-Version: 2.1\nName: marker-root\nVersion: 1.0\n"
        "Requires-Dist: optional @ https://example.invalid/optional.whl ; extra == 'feature'\n\n",
        encoding="utf-8",
    )

    if requested:
        with pytest.raises(LockfileError, match="Direct URL requirement optional"):
            verify_locked_installation(selection, context, site, PY311)
    else:
        verify_locked_installation(selection, context, site, PY311)


@pytest.mark.parametrize(("root_dependency", "middle_dependency", "message"), [
    ("middle[feature]>=1.0", "missing-child>=1.0; extra == 'feature'", "middle.*missing-child"),
    ("middle>=2.0", "missing-child; extra == 'feature'", "marker-root.*middle"),
])
def test_pipenv_staged_wheel_closure_checks_versions_and_transitive_extras(
    tmp_path, root_dependency, middle_dependency, message
):
    context = _write_pipenv_project(tmp_path / "context")
    lock_path = context / "Pipfile.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["default"]["middle"] = {
        "version": "==1.0", "hashes": ["sha256:" + "a" * 64], "index": "pypi",
    }
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    selection = load_lockfile(context, Path("Pipfile.lock"), PY311)
    site = tmp_path / "site-packages"
    for name, dependency in (
        ("marker-root", root_dependency),
        ("middle", middle_dependency),
    ):
        metadata = site / f"{name.replace('-', '_')}-1.0.dist-info" / "METADATA"
        metadata.parent.mkdir(parents=True)
        metadata.write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\nRequires-Dist: {dependency}\n\n",
            encoding="utf-8",
        )

    with pytest.raises(LockfileError, match=message):
        verify_locked_installation(selection, context, site, PY311)


@pytest.mark.parametrize("headers", [
    "Name: marker-root\nName: other\nVersion: 1.0\n",
    "Name: marker-root\nVersion: 1.0\nRequires-Python: >=3.10\nRequires-Python: >=3.12\n",
    "Name: marker-root\nVersion: 1.0\nRequires-Dist missing-colon\n",
])
def test_staged_wheel_closure_rejects_malformed_metadata(tmp_path, headers):
    context = _write_pipenv_project(tmp_path / "context")
    selection = load_lockfile(context, Path("Pipfile.lock"), PY311)
    site = tmp_path / "site-packages"
    metadata = site / "marker_root-1.0.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(f"Metadata-Version: 2.1\n{headers}\n", encoding="utf-8")

    with pytest.raises(LockfileError, match="Invalid staged package metadata"):
        verify_locked_installation(selection, context, site, PY311)


@pytest.mark.parametrize(
    "invalid", ["oversized", "mismatched-directory", "unsupported-version", "missing"]
)
def test_staged_wheel_closure_checks_metadata_bounds_and_identity(tmp_path, monkeypatch, invalid):
    context = _write_pipenv_project(tmp_path / "context")
    selection = load_lockfile(context, Path("Pipfile.lock"), PY311)
    site = tmp_path / "site-packages"
    directory = "other-1.0.dist-info" if invalid == "mismatched-directory" else "marker_root-1.0.dist-info"
    metadata = site / directory / "METADATA"
    metadata.parent.mkdir(parents=True)
    if invalid != "missing":
        metadata_version = "3.0" if invalid == "unsupported-version" else "2.1"
        metadata.write_text(
            f"Metadata-Version: {metadata_version}\nName: marker-root\nVersion: 1.0\n\n",
            encoding="utf-8",
        )
    if invalid == "oversized":
        monkeypatch.setattr("pycontainer.dependencies.MAX_METADATA_BYTES", 16)

    with pytest.raises(LockfileError, match="Invalid staged package metadata"):
        verify_locked_installation(selection, context, site, PY311)


@pytest.mark.parametrize("kind", ["uv", "uv-extra", "poetry", "poetry-legacy"])
def test_staged_wheel_closure_rejects_unrecorded_dependencies(tmp_path, kind):
    context = tmp_path / "context"
    if kind in {"uv", "uv-extra"}:
        _write_uv_project(context)
        lock_name = "uv.lock"
        if kind == "uv-extra":
            manifest = context / "pyproject.toml"
            manifest.write_text(
                manifest.read_text(encoding="utf-8").replace("fixture-dep==1.0", "fixture-dep[feature]==1.0"),
                encoding="utf-8",
            )
            lock_path = context / lock_name
            lock_path.write_text(
                lock_path.read_text(encoding="utf-8")
                .replace('{ name = "fixture-dep" },', '{ name = "fixture-dep", extra = ["feature"] },', 1)
                .replace(
                    '{ name = "fixture-dep", specifier = "==1.0" }',
                    '{ name = "fixture-dep", extras = ["feature"], specifier = "==1.0" }',
                    1,
                ),
                encoding="utf-8",
            )
    else:
        context.mkdir()
        if kind == "poetry":
            manifest = (
                '[project]\nname = "demo"\nversion = "1.0"\nrequires-python = ">=3.10"\n'
                'dependencies = ["fixture-dep[feature]==1.0"]\n'
            )
        else:
            manifest = (
                '[tool.poetry]\nname = "demo"\nversion = "1.0"\n'
                '[tool.poetry.dependencies]\npython = ">=3.10"\n'
                'fixture-dep = {version = "1.0", extras = ["feature"]}\n'
            )
        (context / "pyproject.toml").write_text(manifest, encoding="utf-8")
        (context / "poetry.lock").write_text(
            f'''[[package]]
name = "fixture-dep"
version = "1.0"
python-versions = ">=3.10"
groups = ["main"]
files = [{{file = "fixture_dep-1.0-py3-none-any.whl", hash = "sha256:{"a" * 64}"}}]

[metadata]
lock-version = "2.1"
python-versions = ">=3.10"
content-hash = "{poetry_content_hash(tomllib.loads(manifest))}"
''',
            encoding="utf-8",
        )
        lock_name = "poetry.lock"
    selection = load_lockfile(context, Path(lock_name), PY311)
    site = tmp_path / "site-packages"
    metadata = site / "fixture_dep-1.0.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    marker = "" if kind == "uv" else "; extra == 'feature'"
    metadata.write_text(
        "Metadata-Version: 2.1\nName: fixture-dep\nVersion: 1.0\n"
        f"Requires-Dist: missing-child>=1.0{marker}\n\n",
        encoding="utf-8",
    )

    with pytest.raises(LockfileError, match="fixture-dep.*missing-child"):
        verify_locked_installation(selection, context, site, PY311)


def test_pdm_build_rejects_missing_extra_dependency_from_wheel_metadata(tmp_path, monkeypatch, indexes):
    context = tmp_path / "context"
    wheelhouse = context / "wheelhouse"
    _write_named_wheel(
        wheelhouse, "marker-root",
        requires=["missing-child>=1.0; extra == 'feature'"], extras=["feature"],
    )
    wheel = wheelhouse / "marker_root-1.0-py3-none-any.whl"
    index = indexes(wheel)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    manifest = (
        '[project]\nname = "demo"\nversion = "1.0"\nrequires-python = ">=3.10"\n'
        'dependencies = ["marker-root[feature]==1.0"]\n'
        f'[[tool.pdm.source]]\nname = "pypi"\nurl = "{index.url}"\n'
    )
    (context / "pyproject.toml").write_text(manifest, encoding="utf-8")
    (context / "pdm.lock").write_text(
        f'''[metadata]
lock_version = "4.5.1"
strategy = ["inherit_metadata"]
content_hash = "sha256:{pdm_content_hash(tomllib.loads(manifest))}"

[[package]]
name = "marker-root"
version = "1.0"
groups = ["default"]
files = [{{file = "{wheel.name}", hash = "sha256:{digest}"}}]
''',
        encoding="utf-8",
    )
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True,
        allow_pdm_filename_only=True,
    )

    with pytest.raises(LockfileError, match="marker-root.*missing-child"):
        builder.build()


def _write_target_marker_uv_project(context, registry="https://pypi.org/simple"):
    wheelhouse = context / "wheelhouse"
    _write_named_wheel(
        wheelhouse,
        "fixture-dep",
        requires=[
            'marker-trans-amd; platform_machine == "x86_64"',
            'marker-trans-arm; platform_machine == "aarch64"',
            'marker-trans-armv7; platform_machine == "armv7l"',
            'marker-trans-win; sys_platform == "win32"',
        ],
    )
    names = (
        "marker-root-amd", "marker-root-arm", "marker-trans-amd", "marker-trans-arm",
        "marker-root-armv7", "marker-trans-armv7", "marker-trans-win",
    )
    for name in names:
        tag = "py3-none-manylinux2014_armv7l" if name == "marker-root-armv7" else "py3-none-any"
        _write_named_wheel(wheelhouse, name, tag=tag)
    _write_uv_project(context, wheelhouse / "fixture_dep-1.0-py3-none-any.whl", registry=registry)
    manifest = context / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    text = text.replace(
        '"colorama>=0.4; sys_platform == \'win32\'"]',
        '"colorama>=0.4; sys_platform == \'win32\'", '
        '"marker-root-amd==1.0; platform_machine == \'x86_64\'", '
        '"marker-root-arm==1.0; platform_machine == \'aarch64\'", '
        '"marker-root-armv7==1.0; platform_machine == \'armv7l\'"]',
    )
    manifest.write_text(text, encoding="utf-8")

    lock = context / "uv.lock"
    text = lock.read_text(encoding="utf-8").replace(
        '    { name = "fixture-dep" },\n]',
        '    { name = "fixture-dep" },\n'
        '    { name = "marker-root-amd", marker = "platform_machine == \'x86_64\'" },\n'
        '    { name = "marker-root-arm", marker = "platform_machine == \'aarch64\'" },\n'
        '    { name = "marker-root-armv7", marker = "platform_machine == \'armv7l\'" },\n]',
        1,
    ).replace(
        '    { name = "fixture-dep", specifier = "==1.0" },\n]',
        '    { name = "fixture-dep", specifier = "==1.0" },\n'
        '    { name = "marker-root-amd", marker = "platform_machine == \'x86_64\'", specifier = "==1.0" },\n'
        '    { name = "marker-root-arm", marker = "platform_machine == \'aarch64\'", specifier = "==1.0" },\n'
        '    { name = "marker-root-armv7", marker = "platform_machine == \'armv7l\'", specifier = "==1.0" },\n]',
        1,
    )
    before, package = text.split('name = "fixture-dep"\nversion = "1.0"\n', 1)
    package = package.replace(
        f'source = {{ registry = "{registry}" }}\n',
        f'source = {{ registry = "{registry}" }}\n'
        'dependencies = [\n'
        '    { name = "marker-trans-amd", marker = "platform_machine == \'x86_64\'" },\n'
        '    { name = "marker-trans-arm", marker = "platform_machine == \'aarch64\'" },\n'
        '    { name = "marker-trans-armv7", marker = "platform_machine == \'armv7l\'" },\n'
        '    { name = "marker-trans-win", marker = "sys_platform == \'win32\'" },\n'
        ']\n',
        1,
    )
    text = before + 'name = "fixture-dep"\nversion = "1.0"\n' + package
    for name in names:
        tag = "py3-none-manylinux2014_armv7l" if name == "marker-root-armv7" else "py3-none-any"
        wheel = wheelhouse / f"{name.replace('-', '_')}-1.0-{tag}.whl"
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        text += (
            f'\n[[package]]\nname = "{name}"\nversion = "1.0"\n'
            f'source = {{ registry = "{registry}" }}\n'
            f'wheels = [{{ url = "https://example.invalid/{wheel.name}", hash = "sha256:{digest}" }}]\n'
        )
    lock.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("variant", [None, "v6"])
def test_locked_target_rejects_arm_without_v7(variant):
    with pytest.raises(LockfileError, match="linux/arm"):
        target_environment("linux", "arm", "3.11", "3.11.9", variant=variant)


def test_locked_build_stages_root_and_transitive_markers_for_each_target(tmp_path, monkeypatch, indexes):
    context = tmp_path / "context"
    index = indexes()
    _write_target_marker_uv_project(context, registry=index.url)
    for wheel in (context / "wheelhouse").glob("*.whl"):
        index.add(wheel)
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)

    for arch, suffix in (("amd64", "amd"), ("arm64", "arm")):
        layers = tmp_path / f"layers-{arch}"
        layers.mkdir()
        layer = builder._create_deps_layer(
            layers, base_config={**BASE_CONFIG, "architecture": arch}, os_name="linux", arch=arch
        )
        names = _layer_names(layer)
        assert f"app/.python/site-packages/marker_root_{suffix}/__init__.py" in names
        assert f"app/.python/site-packages/marker_trans_{suffix}/__init__.py" in names
        other = "arm" if suffix == "amd" else "amd"
        assert not any(f"marker_root_{other}/" in name or f"marker_trans_{other}/" in name for name in names)
        assert not any("marker_trans_win/" in name for name in names)


@pytest.mark.parametrize("location", ["root", "transitive"])
def test_locked_build_rejects_unknown_target_markers_before_pip(tmp_path, monkeypatch, location):
    context = tmp_path / "context"
    _write_target_marker_uv_project(context)
    lock = context / "uv.lock"
    text = lock.read_text(encoding="utf-8")
    if location == "root":
        manifest = context / "pyproject.toml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                "platform_machine == 'x86_64'", "platform_release >= '6'"
            ),
            encoding="utf-8",
        )
        text = text.replace(
            "platform_machine == 'x86_64'", "platform_release >= '6'", 2
        )
    else:
        before, package = text.split('name = "fixture-dep"\nversion = "1.0"\n', 1)
        package = package.replace("platform_machine == 'x86_64'", "platform_release >= '6'", 1)
        text = before + 'name = "fixture-dep"\nversion = "1.0"\n' + package
    lock.write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        "pycontainer.dependencies.subprocess.Popen",
        lambda *args, **kwargs: pytest.fail("pip must not run for an unknown target marker"),
    )
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)
    layers = tmp_path / "layers"
    layers.mkdir()

    with pytest.raises(LockfileError, match="platform_release is unknown"):
        builder._create_deps_layer(layers, base_config=BASE_CONFIG)


def test_lock_selection_cache_distinguishes_target_python_versions(tmp_path, monkeypatch):
    context = _copy(tmp_path, "uv")
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True, base_image="python:latest")
    python312 = {
        **BASE_CONFIG,
        "config": {**BASE_CONFIG["config"], "Env": ["PYTHON_VERSION=3.12.4"]},
    }

    first = builder._lock_selection(BASE_CONFIG, "linux", "amd64", base_image_tag_verified=True)
    second = builder._lock_selection(python312, "linux", "amd64", base_image_tag_verified=True)

    assert _selected(first)["iniconfig"] == "2.0.0"
    assert _selected(second)["iniconfig"] == "2.1.0"


def test_lock_selection_cache_distinguishes_target_python_patch_versions(tmp_path, monkeypatch):
    context = tmp_path / "context"
    _write_target_marker_uv_project(context)
    for filename in ("pyproject.toml", "uv.lock"):
        path = context / filename
        text = path.read_text(encoding="utf-8")
        for machine, marker in (
            ("x86_64", "python_full_version < '3.11.9'"),
            ("aarch64", "python_full_version >= '3.11.9'"),
        ):
            text = text.replace(f"platform_machine == '{machine}'", marker, 2)
        path.write_text(text, encoding="utf-8")
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)
    python3119 = {
        **BASE_CONFIG,
        "config": {**BASE_CONFIG["config"], "Env": ["PYTHON_VERSION=3.11.9"]},
    }

    first = builder._lock_selection(BASE_CONFIG, "linux", "amd64", base_image_tag_verified=True)
    second = builder._lock_selection(python3119, "linux", "amd64", base_image_tag_verified=True)

    assert "marker-root-amd" in _selected(first)
    assert "marker-root-arm" in _selected(second)


def test_repeated_build_rechecks_lockfile_freshness(tmp_path, monkeypatch, indexes):
    context = tmp_path / "context"
    wheel = _write_wheel(context / "wheelhouse")
    index = indexes(wheel)
    _write_uv_project(context, wheel, registry=index.url)
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)
    builder.build()
    manifest = context / "pyproject.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("fixture-dep==1.0", "fixture-dep==1.1"),
        encoding="utf-8",
    )

    with pytest.raises(LockfileError, match="out of date"):
        builder.build()


@pytest.mark.parametrize(
    ("arch", "expected"), [("amd64", "marker-amd"), ("arm64", "marker-arm")]
)
def test_locked_requirements_use_target_marker_bootstrap(tmp_path, arch, expected):
    context = tmp_path / "context"
    wheelhouse = context / "wheelhouse"
    for name in ("marker-amd", "marker-arm"):
        _write_named_wheel(wheelhouse, name)
    requirements = context / "requirements.txt"
    lines = ["--no-index", "--find-links ./wheelhouse"]
    for name, machine in (("marker-amd", "x86_64"), ("marker-arm", "aarch64")):
        wheel = wheelhouse / f"{name.replace('-', '_')}-1.0-py3-none-any.whl"
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        lines.append(f'{name}==1.0; platform_machine == "{machine}" --hash=sha256:{digest}')
    requirements.write_text("\n".join(lines) + "\n", encoding="utf-8")
    destination = tmp_path / "stage" / "site-packages"

    install_requirements(
        requirements, destination, context, "linux", arch, "3.11", "python:3.11-slim-bookworm",
        BASE_CONFIG, locked=True, base_image_tag_verified=True,
    )

    assert {name for name, _ in staged_packages(destination)} == {expected}


def test_locked_requirements_fail_closed_for_unknown_target_marker(tmp_path):
    context = tmp_path / "context"
    wheelhouse = context / "wheelhouse"
    _write_named_wheel(wheelhouse, "marker-root")
    wheel = wheelhouse / "marker_root-1.0-py3-none-any.whl"
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    requirements = context / "requirements.txt"
    requirements.write_text(
        "--no-index\n--find-links ./wheelhouse\n"
        f'marker-root==1.0; platform_release >= "1" --hash=sha256:{digest}\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="refusing to stage.*platform_release"):
        install_requirements(
            requirements, tmp_path / "stage" / "site-packages", context, "linux", "amd64",
            "3.11", "python:3.11-slim-bookworm", BASE_CONFIG, locked=True, base_image_tag_verified=True,
        )


@pytest.mark.parametrize(
    ("line", "message"),
    [("--platform=win_amd64", "cannot override"), ("-r ../outside.txt", "inside the build context")],
)
def test_generated_locked_requirements_validate_options_before_pip(tmp_path, monkeypatch, line, message):
    context = tmp_path / "context"
    stage = tmp_path / "stage"
    context.mkdir()
    stage.mkdir()
    (tmp_path / "outside.txt").write_text("outside==1.0\n", encoding="utf-8")
    requirements = context / "locked-requirements.txt"
    requirements.write_text(line + "\n", encoding="utf-8")
    monkeypatch.setattr(
        "pycontainer.dependencies.subprocess.Popen",
        lambda *args, **kwargs: pytest.fail("pip must not run for invalid generated requirements"),
    )

    with pytest.raises(ValueError, match=message):
        install_requirements(
            requirements, stage / "site-packages", context, "linux", "amd64", "3.11",
            "python:3.11-slim-bookworm", BASE_CONFIG, locked=True, base_image_tag_verified=True,
        )


@pytest.mark.parametrize("invalid", ["oversized", "outside-context"])
def test_generated_locked_requirements_enforce_size_and_location(tmp_path, monkeypatch, invalid):
    context = tmp_path / "context"
    stage = tmp_path / "stage"
    context.mkdir()
    stage.mkdir()
    requirements = (
        context / "locked-requirements.txt"
        if invalid == "oversized"
        else stage / "locked-requirements.txt"
    )
    requirements.write_text("fixture-dep==1.0 --hash=sha256:" + "a" * 64, encoding="utf-8")
    if invalid == "oversized":
        monkeypatch.setattr("pycontainer.dependencies.MAX_REQUIREMENTS_BYTES", 32)
    monkeypatch.setattr(
        "pycontainer.dependencies.subprocess.Popen",
        lambda *args, **kwargs: pytest.fail("pip must not run for invalid generated requirements"),
    )
    message = "combined .* limit" if invalid == "oversized" else "inside the build context"

    with pytest.raises(ValueError, match=message):
        install_requirements(
            requirements, stage / "site-packages", context, "linux", "amd64", "3.11",
            "python:3.11-slim-bookworm", BASE_CONFIG, locked=True, base_image_tag_verified=True,
        )


@pytest.mark.parametrize("installation_fails", [False, True])
@pytest.mark.parametrize("include_paths", [
    ["."],
    [".pycontainer-lockfile-concurrent/requirements.txt", "app.py"],
])
def test_locked_build_keeps_generated_requirements_inside_context_and_cleans_up(
    tmp_path, monkeypatch, installation_fails, include_paths
):
    context = _write_uv_project(tmp_path / "context")
    other_build = context / ".pycontainer-lockfile-concurrent" / "requirements.txt"
    other_build.parent.mkdir()
    other_build.write_text("temporary requirements from another build\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    builder = _builder(
        tmp_path, monkeypatch, context=Path("context"), include_deps=True,
        include_paths=include_paths, exclude_defaults=False,
    )
    requirements_paths = []

    def install(requirements, destination, context_dir, *args, **kwargs):
        requirements_paths.append(requirements)
        assert requirements.is_absolute()
        assert requirements.resolve().is_relative_to(context_dir.resolve())
        assert "--hash=sha256:" in requirements.read_text(encoding="utf-8")
        assert kwargs["locked"] is True
        if installation_fails:
            raise RuntimeError("installation failed")
        destination.mkdir(parents=True)
        (destination / "fixture_dep.py").write_text("value = 1\n", encoding="utf-8")
        metadata = destination / "fixture_dep-1.0.dist-info" / "METADATA"
        metadata.parent.mkdir()
        metadata.write_text("Metadata-Version: 2.1\nName: fixture-dep\nVersion: 1.0\n\n", encoding="utf-8")

    monkeypatch.setattr("pycontainer.dependencies.install_requirements", install)
    layers = tmp_path / "layers"
    layers.mkdir()
    if installation_fails:
        with pytest.raises(RuntimeError, match="installation failed"):
            builder._create_deps_layer(layers, base_config=BASE_CONFIG)
    else:
        builder._create_deps_layer(layers, base_config=BASE_CONFIG)
        app_layer = builder._create_app_layer(layers, builder.context_include_paths)
        assert not any(".pycontainer-lockfile-" in name for name in _layer_names(app_layer))

    assert len(requirements_paths) == 1
    assert not requirements_paths[0].exists()
    assert not requirements_paths[0].parent.exists()
    assert other_build.exists()


@pytest.mark.parametrize(
    ("base_image", "environment", "wheel_tag"),
    [
        ("python:3.11-slim-bookworm", [], "cp311-cp311-manylinux2014_x86_64"),
        ("python:3.11-alpine3.20", [], "cp311-cp311-musllinux_1_2_x86_64"),
        (
            "python:3.11-slim@sha256:" + "a" * 64,
            ["PYTHON_IMPLEMENTATION=CPython", "PYTHON_LIBC=musl-1.2"],
            "cp311-cp311-musllinux_1_2_x86_64",
        ),
    ],
)
def test_locked_build_uses_verified_base_abi_and_libc(
    tmp_path, monkeypatch, indexes, base_image, environment, wheel_tag
):
    context = tmp_path / "context"
    wheel = _write_wheel(context / "wheelhouse", tag=wheel_tag)
    recorded, rogue = indexes(wheel), indexes(wheel)
    _ambient_pip(monkeypatch, tmp_path, rogue.url, context / "wheelhouse")
    _write_uv_project(context, wheel, registry=recorded.url)
    base_config = {
        **BASE_CONFIG,
        "config": {
            **BASE_CONFIG["config"],
            "Env": ["PYTHON_VERSION=3.11.8", *environment],
        },
    }
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True, base_image=base_image
    )
    def pull(*args):
        builder._base_image_tag_verified = "@" not in base_image
        return [], base_config

    monkeypatch.setattr(builder, "_pull_base_image", pull)

    builder.build()

    assert "app/.python/site-packages/fixture_dep/__init__.py" in _layer_names(builder.layers[0])
    assert any(path.startswith("/files/fixture_dep-1.0") for path in recorded.requests)
    assert not rogue.requests


@pytest.mark.parametrize(
    ("base_image", "version", "family"),
    [
        ("python:3.11-slim", "3.11", "glibc"),
        ("python:3.8.0-alpine", "3.8", "musl"),
        ("python:3.4-wheezy", "3.4", "glibc"),
    ],
)
def test_locked_requirements_reject_unproven_base_libc_before_pip(
    tmp_path, monkeypatch, base_image, version, family
):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("fixture-dep==1.0 --hash=sha256:" + "a" * 64)
    monkeypatch.setattr(
        "pycontainer.dependencies.subprocess.Popen",
        lambda *args, **kwargs: pytest.fail("pip ran without validated target libc"),
    )

    with pytest.raises(ValueError, match=f"Cannot validate target {family}"):
        install_requirements(
            requirements, tmp_path / "stage", tmp_path, "linux", "amd64", version,
            base_image, {"config": {"Env": [f"PYTHON_VERSION={version}.0"]}},
            locked=True, base_image_tag_verified=True,
        )


@pytest.mark.parametrize(("wheel_minor", "success"), [(28, True), (31, False)])
def test_locked_build_uses_libc_derived_from_verified_base_layers(
    tmp_path, monkeypatch, indexes, wheel_minor, success
):
    context = tmp_path / "context"
    wheel = _write_wheel(
        context / "wheelhouse", tag=f"cp311-cp311-manylinux_2_{wheel_minor}_x86_64"
    )
    _write_uv_project(context, wheel, registry=indexes(wheel).url)
    layer = _base_metadata_layer(tmp_path, [("var/lib/dpkg/status", _dpkg_libc("2.28-1"))])
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True, base_image="python:3.11-slim"
    )
    base_config = {
        **BASE_CONFIG,
        "config": {**BASE_CONFIG["config"], "Env": ["PYTHON_VERSION=3.11.8"]},
    }

    def pull(*args):
        builder._base_image_tag_verified = True
        return [layer], base_config

    monkeypatch.setattr(builder, "_pull_base_image", pull)

    if not success:
        with pytest.raises(RuntimeError, match="Only wheels compatible with linux/amd64"):
            builder.build()
        return

    builder.build()
    assert "app/.python/site-packages/fixture_dep/__init__.py" in _layer_names(builder.layers[1])


@pytest.mark.parametrize(
    ("base_image", "environment", "message"),
    [
        (
            "python:3.11-slim@sha256:" + "a" * 64,
            ["PYTHON_IMPLEMENTATION=CPython"],
            "unverified",
        ),
        ("python@sha256:" + "a" * 64, ["PYTHON_LIBC=musl-1.2"], "Python ABI"),
        ("python:3.11-slim", ["PYTHON_LIBC=musl-1.2"], "conflicts"),
    ],
)
def test_locked_build_rejects_unverified_base_before_pip(
    tmp_path, monkeypatch, base_image, environment, message
):
    context = _write_uv_project(tmp_path / "context")
    base_config = {
        **BASE_CONFIG,
        "config": {
            **BASE_CONFIG["config"],
            "Env": ["PYTHON_VERSION=3.11.8", *environment],
        },
    }
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True, base_image=base_image
    )
    def pull(*args):
        builder._base_image_tag_verified = "@" not in base_image
        return [], base_config

    monkeypatch.setattr(builder, "_pull_base_image", pull)
    monkeypatch.setattr(
        "pycontainer.dependencies.subprocess.Popen",
        lambda *args, **kwargs: pytest.fail("pip ran before validating the base image"),
    )

    with pytest.raises(ValueError, match=message):
        builder.build()


def test_locked_build_installs_only_from_recorded_index_reproducibly(tmp_path, monkeypatch, indexes):
    context = tmp_path / "context"
    wheel = _write_wheel(context / "wheelhouse")
    recorded, rogue = indexes(wheel), indexes(wheel)
    _ambient_pip(monkeypatch, tmp_path, rogue.url, context / "wheelhouse")
    _write_uv_project(context, wheel, registry=recorded.url)
    (context / "requirements.txt").write_text("unrelated-package==9.9\n")
    monkeypatch.chdir(tmp_path)

    digests = []
    for run in range(2):
        builder = _builder(
            tmp_path / f"run-{run}", monkeypatch,
            context=Path("context") if run == 0 else context,
            include_deps=True, generate_sbom=True,
        )
        builder.build()
        digests.append(builder.layers[0].digest)

    names = _layer_names(builder.layers[0])
    assert "app/.python/site-packages/fixture_dep/__init__.py" in names
    assert not [name for name in names if "colorama" in name or name.endswith("requirements.txt")]
    assert digests[0] == digests[1]
    assert any(path.startswith("/files/fixture_dep-1.0") for path in recorded.requests)
    assert rogue.requests == []
    sbom = json.loads((Path(builder.config.output_dir) / "sbom.json").read_text())
    assert [(package["name"], package["versionInfo"]) for package in sbom["packages"]] == [
        ("fixture-dep", "1.0")
    ]


def test_locked_build_does_not_fall_back_to_another_source_with_the_same_hash(
    tmp_path, monkeypatch, indexes
):
    context = tmp_path / "context"
    wheel = _write_wheel(context / "wheelhouse")
    recorded, rogue = indexes(), indexes(wheel)
    _ambient_pip(monkeypatch, tmp_path, rogue.url, context / "wheelhouse")
    _write_uv_project(context, wheel, registry=recorded.url)
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)

    with pytest.raises(RuntimeError, match="must match their recorded hashes"):
        builder.build()
    assert recorded.requests and rogue.requests == []


def test_locked_build_rejects_artifact_hash_mismatch(tmp_path, monkeypatch, indexes):
    context = tmp_path / "context"
    recorded = indexes(_write_wheel(context / "wheelhouse"))
    _write_uv_project(context, digest="2" * 64, registry=recorded.url)
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)

    with pytest.raises(RuntimeError, match="must match their recorded hashes"):
        builder.build()


def test_locked_packages_install_from_their_own_indexes(tmp_path, monkeypatch, indexes):
    first = _write_wheel(tmp_path / "wheels")
    second = _named_wheel(tmp_path / "wheels", "other-dep")
    index_a, index_b = indexes(first, second), indexes(first, second)
    _ambient_pip(monkeypatch, tmp_path, index_b.url, tmp_path / "wheels")
    digest = lambda wheel: (f"sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}",)
    selection = LockSelection(
        "uv",
        Path("uv.lock"),
        (
            LockedPackage("fixture-dep", "1.0", digest(first), index_a.url),
            LockedPackage("other-dep", "1.0", digest(second), index_b.url),
        ),
    )
    site_packages = tmp_path / "stage" / "site-packages"
    site_packages.parent.mkdir()

    install_locked_requirements(
        selection.requirement_sets(), site_packages, tmp_path, "linux", "amd64", "3.11", "python:3.11-slim",
        {"config": {"Env": ["PYTHON_LIBC=glibc-2.36"]}}, base_image_tag_verified=True,
    )

    assert {path.name for path in site_packages.iterdir()} >= {"fixture_dep", "other_dep"}
    assert not [path for path in index_a.requests if "other" in path]
    assert not [path for path in index_b.requests if "fixture" in path]
    assert any("fixture" in path for path in index_a.requests)
    assert any("other" in path for path in index_b.requests)


def test_each_locked_index_install_evaluates_markers_for_the_target(tmp_path, monkeypatch, indexes):
    wheelhouse = tmp_path / "wheels"
    first = _named_wheel(wheelhouse, "marker-first")
    second = _named_wheel(wheelhouse, "marker-second")
    index_a, index_b, rogue = (indexes(first, second) for _ in range(3))
    _ambient_pip(monkeypatch, tmp_path, rogue.url, wheelhouse)
    digest = lambda wheel: (f"sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}",)
    selection = LockSelection(
        "uv",
        Path("uv.lock"),
        (
            LockedPackage("marker-first", "1.0", digest(first), index_a.url),
            LockedPackage("marker-second", "1.0", digest(second), index_b.url),
        ),
    )
    requirements = []
    # Lock selection normally removes markers; exercise each pip invocation directly.
    for index, text in selection.requirement_sets():
        for name in ("marker-first", "marker-second"):
            text = text.replace(
                f"{name}==1.0 ",
                f"{name}==1.0; python_version == '3.9' and "
                "platform_machine == 'aarch64' and sys_platform == 'linux' ",
            )
        requirements.append((index, text))
    site_packages = tmp_path / "stage" / "site-packages"
    site_packages.parent.mkdir()
    commands = []
    environments = []
    popen = subprocess.Popen

    def record_pip(command, *args, **kwargs):
        commands.append(command)
        environments.append(kwargs["env"])
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", record_pip)

    install_locked_requirements(
        requirements, site_packages, tmp_path, "linux", "arm64", "3.9",
        "python:3.9-slim", {"config": {"Env": ["PYTHON_VERSION=3.9.18", "PYTHON_LIBC=glibc-2.36"]}},
        base_image_tag_verified=True,
    )

    bootstrap = _PIP_TARGET_SCRIPT.read_text(encoding="utf-8")
    assert len(commands) == 2
    assert all(command[1:5] == ["-E", "-P", "-c", bootstrap] for command in commands)
    assert all(
        {"--isolated", "--no-deps", "--require-hashes"} <= set(command)
        for command in commands
    )
    assert all(
        {key.upper(): value for key, value in env.items() if key.upper().startswith("PIP_")}
        == {"PIP_CONFIG_FILE": os.devnull}
        for env in environments
    )
    assert {path.name for path in site_packages.iterdir()} >= {"marker_first", "marker_second"}
    assert any("marker-first" in path for path in index_a.requests)
    assert any("marker-second" in path for path in index_b.requests)
    assert not [path for path in index_a.requests if "marker-second" in path]
    assert not [path for path in index_b.requests if "marker-first" in path]
    assert not rogue.requests


@pytest.mark.parametrize(
    ("arch", "selected_arch", "excluded_arch", "missing_transitive", "strip_type_stubs"),
    [
        pytest.param("amd64", "amd-dep", "arm-dep", False, False, id="amd64"),
        pytest.param("amd64", "amd-dep", "arm-dep", True, False, id="amd64-missing"),
        pytest.param("arm64", "arm-dep", "amd-dep", False, False, id="arm64"),
        pytest.param("arm64", "arm-dep", "amd-dep", True, False, id="arm64-missing"),
        pytest.param("arm64", "arm-dep", "amd-dep", False, True, id="arm64-strip-stubs"),
    ],
)
def test_locked_build_selects_target_transitive_markers_across_indexes(
    tmp_path, monkeypatch, capsys, indexes, arch, selected_arch, excluded_arch,
    missing_transitive, strip_type_stubs,
):
    wheelhouse = tmp_path / "wheels"
    wheels = {
        "root-dep": _named_wheel(
            wheelhouse,
            "root-dep",
            requires=[
                "common-dep==1.0; python_version < '3.12'",
                "newpy-dep==1.0; python_version >= '3.12'",
                "amd-dep==1.0; platform_machine == 'x86_64'",
                "arm-dep==1.0; platform_machine == 'aarch64'",
                "win-dep==1.0; sys_platform == 'win32'",
                "feature-dep==1.0; extra == 'feature' and sys_platform == 'linux'",
                *(["types-root==1.0; platform_machine == 'aarch64'"] if strip_type_stubs else []),
            ],
            extras=["feature"],
        ),
    }
    for name in ("common-dep", "newpy-dep", "amd-dep", "arm-dep", "win-dep", "feature-dep"):
        requires = ["missing-dep>=1.0; sys_platform == 'linux'"] if missing_transitive and name == "feature-dep" else ()
        wheels[name] = _named_wheel(wheelhouse, name, requires=requires)
    if strip_type_stubs:
        wheels["types-root"] = _named_wheel(wheelhouse, "types-root", stub_only=True)
    index_a, index_b, rogue = (indexes(*wheels.values()) for _ in range(3))
    _ambient_pip(monkeypatch, tmp_path, rogue.url, wheelhouse)

    context = tmp_path / "context"
    context.mkdir()
    (context / "app.py").write_text("print('app')\n")
    (context / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
        'dependencies = ["root-dep[feature]==1.0"]\n'
        f'\n[[tool.uv.index]]\nurl = "{index_a.url}"\n'
        f'\n[[tool.uv.index]]\nurl = "{index_b.url}"\n'
    )
    lock = f"""version = 1
requires-python = ">=3.10"

[[package]]
name = "demo"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [{{ name = "root-dep", extra = ["feature"] }}]

[package.metadata]
requires-dist = [{{ name = "root-dep", extras = ["feature"], specifier = "==1.0" }}]
"""
    for name, wheel in wheels.items():
        registry = index_a.url if name in {"root-dep", "common-dep"} else index_b.url
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        lock += f"""
[[package]]
name = "{name}"
version = "1.0"
source = {{ registry = "{registry}" }}
wheels = [{{ url = "{registry}/{wheel.name}", hash = "sha256:{digest}" }}]
"""
        if name == "root-dep":
            lock += """
dependencies = [
    { name = "common-dep", marker = "python_version < '3.12'" },
    { name = "newpy-dep", marker = "python_version >= '3.12'" },
    { name = "amd-dep", marker = "platform_machine == 'x86_64'" },
    { name = "arm-dep", marker = "platform_machine == 'aarch64'" },
    { name = "win-dep", marker = "sys_platform == 'win32'" },
"""
            if strip_type_stubs:
                lock += """    { name = "types-root", marker = "platform_machine == 'aarch64'" },\n"""
            lock += """]

[package.optional-dependencies]
feature = [{ name = "feature-dep", marker = "sys_platform == 'linux'" }]
"""
    (context / "uv.lock").write_text(lock)
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True,
        generate_sbom=True, platform=f"linux/{arch}", strip_type_stubs=strip_type_stubs,
        build_args={"STUB": "types-root"} if strip_type_stubs else None,
    )
    if strip_type_stubs:
        builder = ImageBuilder(replace(builder.config, build_args=None))
    monkeypatch.setattr(
        ImageBuilder, "_pull_base_image",
        lambda self, layers_dir, os_name, target_arch: ([], {**BASE_CONFIG, "architecture": target_arch}),
    )
    commands = []
    if strip_type_stubs:
        popen = subprocess.Popen

        def record_pip(command, *args, **kwargs):
            commands.append(command)
            return popen(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", record_pip)

    if missing_transitive:
        with pytest.raises(LockfileError, match="feature-dep.*missing-dep"):
            builder.build()
        assert any("root-dep" in path for path in index_a.requests)
        assert any("feature-dep" in path for path in index_b.requests)
        assert not rogue.requests
        return

    builder.build()

    expected = {"root-dep", "common-dep", "feature-dep", selected_arch}
    names = _layer_names(builder.layers[0])
    assert {
        name for name in wheels
        if f"app/.python/site-packages/{name.replace('-', '_')}/__init__.py" in names
    } == expected
    sbom = json.loads((Path(builder.config.output_dir) / "sbom.json").read_text())
    assert {(package["name"], package["versionInfo"]) for package in sbom["packages"]} == {
        (name, "1.0") for name in expected
    }
    if strip_type_stubs:
        output = capsys.readouterr().out
        assert "Removed type stub distributions: <redacted>" in output
        assert "types-root" not in output
        assert not any(name.endswith(".pyi") or "types_root" in name for name in names)
        bootstrap = _PIP_TARGET_SCRIPT.read_text(encoding="utf-8")
        assert len(commands) == 2
        assert all(command[1:5] == ["-E", "-P", "-c", bootstrap] for command in commands)
        assert all(
            json.loads(command[5])["environment"]["platform_machine"] == "aarch64"
            for command in commands
        )
    requested_a = {path.split("/")[2] for path in index_a.requests if path.startswith("/simple/")}
    requested_b = {path.split("/")[2] for path in index_b.requests if path.startswith("/simple/")}
    assert requested_a == {"root-dep", "common-dep"}
    assert requested_b == {"feature-dep", selected_arch} | ({"types-root"} if strip_type_stubs else set())
    assert excluded_arch not in requested_a | requested_b
    assert "win-dep" not in requested_a | requested_b
    assert rogue.requests == []


def test_plain_requirements_keep_ambient_pip_configuration(tmp_path, monkeypatch, indexes):
    context = tmp_path / "context"
    context.mkdir()
    (context / "app.py").write_text("print('app')\n")
    configured = indexes(_write_wheel(tmp_path / "wheels"))
    monkeypatch.setenv("PIP_INDEX_URL", configured.url)
    (context / "requirements.txt").write_text("fixture-dep==1.0\n")

    _builder(tmp_path, monkeypatch, context=context, include_deps=True).build()

    assert any(path.startswith("/files/fixture_dep-1.0") for path in configured.requests)


def test_merging_index_installs_rejects_conflicting_files(tmp_path):
    source, destination = tmp_path / "source", tmp_path / "destination"
    for root, content in ((source, "same"), (destination, "same")):
        (root / "namespace").mkdir(parents=True)
        (root / "namespace" / "__init__.py").write_text(content)
    (source / "namespace" / "module.py").write_text("new")
    _merge_site_packages(source, destination)
    assert (destination / "namespace" / "module.py").read_text() == "new"

    (source / "namespace" / "__init__.py").write_text("different")
    with pytest.raises(RuntimeError, match="different indexes both install namespace/__init__.py"):
        _merge_site_packages(source, destination)


def test_locked_build_requires_a_matching_wheel_hash_for_each_target(tmp_path, monkeypatch, indexes):
    context = tmp_path / "context"
    wheelhouse = context / "wheelhouse"
    amd = _write_wheel(wheelhouse, tag="cp311-cp311-manylinux2014_x86_64")
    arm = _write_wheel(wheelhouse, tag="cp311-cp311-manylinux2014_aarch64")
    amd_hash = hashlib.sha256(amd.read_bytes()).hexdigest()
    arm_hash = hashlib.sha256(arm.read_bytes()).hexdigest()
    index = indexes(amd, arm)
    _write_uv_project(context, digest=amd_hash, registry=index.url)
    layers = tmp_path / "layers"
    layers.mkdir()
    base = {**BASE_CONFIG, "architecture": "arm64"}

    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)
    with pytest.raises(RuntimeError, match="must match their recorded hashes"):
        builder._create_deps_layer(layers, base_config=base, os_name="linux", arch="arm64")

    lock = context / "uv.lock"
    lock.write_text(
        lock.read_text(encoding="utf-8").replace(
            f'hash = "sha256:{amd_hash}" }}]',
            f'hash = "sha256:{amd_hash}" }}, '
            f'{{ url = "https://example.invalid/{arm.name}", hash = "sha256:{arm_hash}" }}]',
        ),
        encoding="utf-8",
    )
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)
    layer = builder._create_deps_layer(layers, base_config=base, os_name="linux", arch="arm64")
    assert "app/.python/site-packages/fixture_dep/__init__.py" in _layer_names(layer)


def _bypass_locked_pip_isolation(monkeypatch, key):
    """Negative control: disable every locked isolation layer so host settings reach pip."""
    from pycontainer import dependencies

    monkeypatch.setattr(
        dependencies,
        "_locked_pip_environment",
        lambda temporary_dir, _source_environment=None: {
            **os.environ,
            **{name: str(temporary_dir) for name in ("TMP", "TEMP", "TMPDIR")},
        },
    )
    monkeypatch.setattr(
        dependencies,
        "_PIP_LOCKED_CONFIG_ALLOWED",
        [*dependencies._PIP_LOCKED_CONFIG_ALLOWED, key],
    )
    popen = dependencies.subprocess.Popen
    monkeypatch.setattr(
        dependencies.subprocess,
        "Popen",
        lambda command, *args, **kwargs: popen(
            [arg for arg in command if arg != "--isolated"], *args, **kwargs
        ),
    )


def _locked_index_project(context, indexes):
    wheel = _write_wheel(context / "wheelhouse")
    _write_uv_project(context, wheel, registry=indexes(wheel).url)


@pytest.mark.parametrize("explicit", [False, True])
def test_lock_stages_wheels_without_copying_conda_prefix(
    tmp_path, monkeypatch, indexes, caplog, explicit
):
    from pycontainer.history import BuildHistory

    context = tmp_path / "context"
    _locked_index_project(context, indexes)
    (context / "environment.yml").write_text("name: host-env\n")
    prefix = context / ".venv"
    (prefix / "conda-meta").mkdir(parents=True)
    (prefix / "host-package.txt").write_text("host-only\n")
    (context / "requirements.txt").write_text("unrelated-package==9.9\n")
    history = tmp_path / "history"
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True,
        lockfile="uv.lock" if explicit else None,
        include_paths=["app.py", "environment.yml", ".venv"],
        exclude_defaults=False,
        record_history=True, history_dir=str(history),
    )

    builder.build()

    assert "Conda inputs ignored" in caplog.text
    names = [name for layer in builder.layers for name in _layer_names(layer)]
    assert "app/.python/site-packages/fixture_dep/__init__.py" in names
    assert not any("host-package.txt" in name or "conda-meta" in name for name in names)
    record = BuildHistory(history).list()[0]
    assert record["status"] == "success"
    assert {"base_image", "dependencies", "application"} <= record["phases_ns"].keys()


@pytest.mark.parametrize("dry_run", [False, True])
def test_explicit_lock_inside_conda_prefix_fails_before_pull(tmp_path, monkeypatch, dry_run):
    context = tmp_path / "context"
    prefix = context / ".venv"
    (prefix / "conda-meta").mkdir(parents=True)
    (prefix / "uv.lock").write_text("not a supported source\n")
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True,
        lockfile=".venv/uv.lock", dry_run=dry_run,
    )
    monkeypatch.setattr(builder, "_pull_base_image", lambda *args: pytest.fail("base image pulled"))

    with pytest.raises(ValueError, match="Conda"):
        builder.build()


def _host_pip_setting(monkeypatch, tmp_path, source, key, value, *, bypass):
    from pycontainer import dependencies

    config = tmp_path / "pip.ini"
    if source == "environment":
        monkeypatch.setenv(f"PIP_{key.upper()}", value)
        config.write_text("")
    else:
        config.write_text(f"[install]\n{key} = {value}\n")
    monkeypatch.setenv("PIP_CONFIG_FILE", str(config))
    if bypass:
        # Negative control: allowlisting the key must let it reach pip.
        monkeypatch.setattr(
            dependencies,
            "_PIP_ENVIRONMENT_ALLOWED",
            dependencies._PIP_ENVIRONMENT_ALLOWED | {f"PIP_{key.upper()}"},
        )
        monkeypatch.setattr(
            dependencies, "_PIP_CONFIG_ALLOWED", [*dependencies._PIP_CONFIG_ALLOWED, key]
        )


@pytest.mark.parametrize("bypass", [False, True])
@pytest.mark.parametrize("source", ["environment", "pip-config"])
def test_locked_build_ignores_host_requirement_injection(
    tmp_path, monkeypatch, indexes, source, bypass
):
    context = tmp_path / "context"
    _locked_index_project(context, indexes)
    extra_wheels = tmp_path / "extra-wheels"
    _write_named_wheel(extra_wheels, "injected-dep")
    injected = extra_wheels / "injected_dep-1.0-py3-none-any.whl"
    extra = tmp_path / "extra.txt"
    extra.write_text(
        f"--find-links {extra_wheels.as_uri()}\n"
        f"injected-dep==1.0 --hash=sha256:{hashlib.sha256(injected.read_bytes()).hexdigest()}\n"
    )
    _host_pip_setting(monkeypatch, tmp_path, source, "requirement", str(extra), bypass=False)
    if bypass:
        _bypass_locked_pip_isolation(monkeypatch, "requirement")
    layers = tmp_path / "layers"
    layers.mkdir()
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)

    if bypass:
        with pytest.raises(LockfileError, match="Unexpected or duplicate staged package injected-dep"):
            builder._create_deps_layer(layers, base_config=BASE_CONFIG, os_name="linux", arch="amd64")
        return
    layer = builder._create_deps_layer(layers, base_config=BASE_CONFIG, os_name="linux", arch="amd64")
    names = _layer_names(layer)
    assert "app/.python/site-packages/fixture_dep/__init__.py" in names
    assert not any("injected_dep" in name for name in names)


@pytest.mark.parametrize("source", ["environment", "pip-config"])
def test_locked_build_ignores_host_target_platform_override(tmp_path, monkeypatch, source):
    # Allowlisting platform trips _pip_target's self-test; test_private_index proves raw pip honors it.
    context = tmp_path / "context"
    wheelhouse = context / "wheelhouse"
    wheel = _write_wheel(wheelhouse, tag="py3-none-win_amd64")
    _write_uv_project(context, wheel)
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(wheelhouse))
    _host_pip_setting(monkeypatch, tmp_path, source, "platform", "win_amd64", bypass=False)
    layers = tmp_path / "layers"
    layers.mkdir()
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)

    with pytest.raises(RuntimeError, match="Only wheels compatible with linux/amd64"):
        builder._create_deps_layer(layers, base_config=BASE_CONFIG, os_name="linux", arch="amd64")


@pytest.mark.parametrize("scope", ["global", "site"])
@pytest.mark.parametrize("bypass", [False, True])
def test_locked_build_filters_global_and_site_pip_config(
    tmp_path, monkeypatch, indexes, scope, bypass
):
    context = tmp_path / "context"
    _locked_index_project(context, indexes)
    extra_wheels = tmp_path / "extra-wheels"
    _write_named_wheel(extra_wheels, "injected-dep")
    injected = extra_wheels / "injected_dep-1.0-py3-none-any.whl"
    extra = tmp_path / "extra.txt"
    extra.write_text(
        f"--find-links {extra_wheels.as_uri()}\n"
        f"injected-dep==1.0 --hash=sha256:{hashlib.sha256(injected.read_bytes()).hexdigest()}\n"
    )

    env_dir = tmp_path / "builder-env"
    venv.EnvBuilder(with_pip=False).create(env_dir)
    scripts = "Scripts" if os.name == "nt" else "bin"
    python = env_dir / scripts / ("python.exe" if os.name == "nt" else "python")
    site = (
        env_dir / "Lib" / "site-packages"
        if os.name == "nt"
        else env_dir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    )
    import pip
    shutil.copytree(Path(pip.__file__).parent, site / "pip")
    config = (
        env_dir / ("pip.ini" if os.name == "nt" else "pip.conf")
        if scope == "site" else tmp_path / "global-pip.conf"
    )
    config.write_text(f"[install]\nrequirement = {extra}\n")
    # Redirect global discovery to a temporary file; preserve pip's real site path.
    (site / "sitecustomize.py").write_text(
        "import pip._internal.configuration as c\n"
        "_original = c.get_configuration_files\n"
        "def _files():\n"
        "    files = _original()\n"
        f"    files['global'] = {[str(config)] if scope == 'global' else []!r}\n"
        "    files['user'] = []\n"
        "    return files\n"
        "c.get_configuration_files = _files\n"
    )
    for name in list(os.environ):
        if name.upper().startswith(("PIP_", "_PIP_")):
            monkeypatch.delenv(name)
    probe = subprocess.run(
        [
            str(python), "-E", "-P", "-c",
            "from pip._internal.configuration import Configuration; "
            "c=Configuration(isolated=False); c.load(); print(c.get_value('install.requirement'))",
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == str(extra)

    if bypass:
        _bypass_locked_pip_isolation(monkeypatch, "requirement")
    monkeypatch.setattr(sys, "executable", str(python))
    layers = tmp_path / "layers"
    layers.mkdir()
    builder = _builder(tmp_path, monkeypatch, context=context, include_deps=True)
    if bypass:
        with pytest.raises(LockfileError, match="Unexpected or duplicate staged package injected-dep"):
            builder._create_deps_layer(layers, base_config=BASE_CONFIG, os_name="linux", arch="amd64")
    else:
        layer = builder._create_deps_layer(layers, base_config=BASE_CONFIG, os_name="linux", arch="amd64")
        names = _layer_names(layer)
        assert "app/.python/site-packages/fixture_dep/__init__.py" in names
        assert not any("injected_dep" in name for name in names)


def _source(tmp_path, context, **options):
    builder = ImageBuilder(
        BuildConfig(context_dir=str(context), output_dir=str(tmp_path / "out"), use_cache=False, **options)
    )
    kind, value = builder._dependency_source()
    return kind, value if kind != "venv" else "venv"


def test_dependency_source_precedence(tmp_path, capsys):
    context = _write_uv_project(tmp_path / "context")
    (context / "requirements.txt").write_text("fixture-dep==1.0\n")
    (context / "requirements-prod.txt").write_text("fixture-dep==1.0\n")
    site = context / ".venv" / "lib" / "python3.11" / "site-packages" / "pkg"
    site.mkdir(parents=True)
    (site / "__init__.py").write_text("")

    assert _source(tmp_path, context, include_deps=True) == ("lock", Path("uv.lock"))
    assert "Using lockfile uv.lock" in capsys.readouterr().out
    assert _source(tmp_path, context, include_deps=True, requirements_file="requirements-prod.txt") == (
        "requirements",
        Path("requirements-prod.txt"),
    )
    assert _source(tmp_path, context, include_deps=True, use_lockfile=False) == ("venv", "venv")
    shutil.rmtree(context / ".venv")
    assert _source(tmp_path, context, include_deps=True, use_lockfile=False) == (
        "requirements",
        Path("requirements.txt"),
    )
    with pytest.raises(ValueError, match="mutually exclusive"):
        BuildConfig(lockfile="uv.lock", requirements_file="requirements.txt")
    with pytest.raises(ValueError, match="stay inside the context"):
        _source(tmp_path, context, include_deps=True, lockfile="../uv.lock")


def test_dry_run_reports_dependency_source(tmp_path, capsys):
    context = _write_uv_project(tmp_path / "context")
    builder = ImageBuilder(
        BuildConfig(context_dir=str(context), output_dir=str(tmp_path / "out"), include_deps=True, dry_run=True)
    )

    builder.build()

    output = capsys.readouterr().out
    assert "Dependency Source: lock (uv.lock)" in output
    assert "including uv marker freshness" in output


def test_repeated_dry_run_redetects_new_lockfile(tmp_path, capsys):
    context = tmp_path / "context"
    context.mkdir()
    (context / "requirements.txt").write_text("fixture-dep==1.0\n", encoding="utf-8")
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(tmp_path / "out"), include_deps=True, dry_run=True
    ))
    builder.build()
    assert "Dependency Source: requirements (requirements.txt)" in capsys.readouterr().out

    _write_uv_project(context)
    builder.build()

    assert "Dependency Source: lock (uv.lock)" in capsys.readouterr().out


def test_dry_run_can_preview_without_dependencies(tmp_path, capsys):
    builder = ImageBuilder(BuildConfig(context_dir=str(tmp_path), include_deps=True, dry_run=True))

    assert builder.build() == builder.config.tag
    assert "no supported lockfile, virtualenv site-packages or requirements.txt" in capsys.readouterr().out


@pytest.mark.parametrize("kind", sorted(FORMATS))
def test_dry_run_rejects_stale_lock_offline(tmp_path, kind, monkeypatch):
    context = _copy(tmp_path, kind)
    _, manifest_name = FORMATS[kind]
    manifest = context / manifest_name
    manifest.write_text(manifest.read_text().replace("8.1", "8.2"))
    output = tmp_path / "out"
    builder = ImageBuilder(
        BuildConfig(
            context_dir=str(context), output_dir=str(output), include_deps=True, dry_run=True,
            allow_pdm_filename_only=kind == "pdm",
        )
    )
    monkeypatch.setattr(builder, "_pull_base_image", lambda *args: pytest.fail("dry-run pulled the base"))

    with pytest.raises(LockfileError, match="out of date"):
        builder.build()
    assert not output.exists()


def test_dry_run_rejects_ambiguous_lockfiles(tmp_path):
    context = _copy(tmp_path, "uv")
    (context / "poetry.lock").touch()
    builder = ImageBuilder(
        BuildConfig(context_dir=str(context), output_dir=str(tmp_path / "out"), include_deps=True, dry_run=True)
    )

    with pytest.raises(LockfileError, match="Multiple lockfiles found"):
        builder.build()


def test_cli_and_toml_select_lockfile_options(tmp_path, monkeypatch):
    from test_cli_config import _capture_config

    config = _capture_config(monkeypatch, ["build", "--lockfile", "poetry.lock"])
    assert config.lockfile == "poetry.lock"
    assert _capture_config(monkeypatch, ["build", "--no-lockfile"]).use_lockfile is False

    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text('[build]\nlockfile = "uv.lock"\n')
    assert _capture_config(monkeypatch, ["build", "--config", str(config_path)]).lockfile == "uv.lock"


_EXTRA_PACKAGES = ("base-dep", "proxy-dep", "shared-dep", "socks-dep", "web-dep", "win-dep")


def _write_uv_extras_project(context, *, registry="https://pypi.org/simple", digests=None):
    """Synthetic uv project whose root declares extras with markers and a transitive extra."""
    digests = digests or {}
    context.mkdir(parents=True, exist_ok=True)
    (context / "app.py").write_text("print('app')\n")
    (context / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
        'dependencies = ["base-dep==1.0"]\n\n'
        "[project.optional-dependencies]\n"
        'Web_API = ["web-dep==1.0", "shared-dep==1.0"]\n'
        "cli = [\"shared-dep==1.0\", \"win-dep==1.0; sys_platform == 'win32'\"]\n"
        'socks = ["proxy-dep[socks]==1.0"]\n'
        "empty = []\n"
        f'\n[[tool.uv.index]]\nurl = "{registry}"\n',
        encoding="utf-8",
    )
    blocks = []
    for name in _EXTRA_PACKAGES:
        module = name.replace("-", "_")
        digest = digests.get(name, "0" * 64)
        block = (
            f'[[package]]\nname = "{name}"\nversion = "1.0"\nsource = {{ registry = "{registry}" }}\n'
            f'wheels = [{{ url = "https://example.invalid/{module}-1.0-py3-none-any.whl", '
            f'hash = "sha256:{digest}" }}]\n'
        )
        if name == "proxy-dep":
            block += '\n[package.optional-dependencies]\nsocks = [{ name = "socks-dep" }]\n'
        blocks.append(block)
    blocks.append(
        """[[package]]
name = "demo"
version = "0.1.0"
source = { virtual = "." }
dependencies = [{ name = "base-dep" }]

[package.optional-dependencies]
cli = [
    { name = "shared-dep" },
    { name = "win-dep", marker = "sys_platform == 'win32'" },
]
socks = [{ name = "proxy-dep", extra = ["socks"] }]
web-api = [
    { name = "shared-dep" },
    { name = "web-dep" },
]

[package.metadata]
requires-dist = [
    { name = "base-dep", specifier = "==1.0" },
    { name = "proxy-dep", extras = ["socks"], marker = "extra == 'socks'", specifier = "==1.0" },
    { name = "shared-dep", marker = "extra == 'cli'", specifier = "==1.0" },
    { name = "shared-dep", marker = "extra == 'web-api'", specifier = "==1.0" },
    { name = "web-dep", marker = "extra == 'web-api'", specifier = "==1.0" },
    { name = "win-dep", marker = "sys_platform == 'win32' and extra == 'cli'", specifier = "==1.0" },
]
provides-extras = ["web-api", "cli", "socks", "empty"]
"""
    )
    (context / "uv.lock").write_text(
        'version = 1\nrevision = 3\nrequires-python = ">=3.10"\n\n' + "\n".join(blocks),
        encoding="utf-8",
    )
    return context


@pytest.mark.parametrize(
    ("extras", "canonical", "expected"),
    [
        ((), (), {"base-dep"}),
        (("Web_API",), ("web-api",), {"base-dep", "shared-dep", "web-dep"}),
        (("cli",), ("cli",), {"base-dep", "shared-dep"}),
        (("cli", "Web.API", "web-api"), ("cli", "web-api"), {"base-dep", "shared-dep", "web-dep"}),
        (("socks",), ("socks",), {"base-dep", "proxy-dep", "socks-dep"}),
        (("empty",), ("empty",), {"base-dep"}),
    ],
)
def test_uv_root_extras_select_target_closure(tmp_path, extras, canonical, expected):
    context = _write_uv_extras_project(tmp_path / "ctx")

    selection = load_lockfile(context, Path("uv.lock"), PY311, root_extras=extras)

    assert set(_selected(selection)) == expected
    assert selection.root_extras == canonical
    preflight_lockfile(context, Path("uv.lock"), root_extras=extras)


def test_uv_root_extras_evaluate_target_markers_and_verification_roots(tmp_path):
    context = _write_uv_extras_project(tmp_path / "ctx")

    plain = load_lockfile(context, Path("uv.lock"), PY311)
    linux = load_lockfile(context, Path("uv.lock"), PY311, root_extras=("cli", "socks"))
    windows = load_lockfile(
        context, Path("uv.lock"), {**PY311, "sys_platform": "win32"}, root_extras=("cli",)
    )

    assert plain.verification_roots == (("base-dep==1.0",), "pyproject.toml")
    assert sorted(linux.verification_roots[0]) == [
        "base-dep==1.0", "proxy-dep[socks]==1.0", "shared-dep==1.0",
    ]
    assert "win-dep" in _selected(windows)
    assert "win-dep==1.0" in windows.verification_roots[0]


@pytest.mark.parametrize(
    ("edit", "extras", "message"),
    [
        (None, ("missing",), r"Unknown root extra\(s\) missing; pyproject.toml declares: cli, empty, socks, web-api"),
        (("empty = []\n", 'empty = []\n"web-api" = []\n'), ("cli",), "normalize to the same name 'web-api'"),
        (('requires-python = ">=3.10"\n', 'requires-python = ">=3.10"\ndynamic = ["optional-dependencies"]\n'),
         ("cli",), "dynamic optional dependencies are unsupported"),
        (('Web_API = ["web-dep==1.0", ', 'Web_API = ["web-dep==1.0", "new-dep==1.0", '), ("cli",), "out of date"),
    ],
)
def test_uv_root_extras_reject_unsupported_manifests(tmp_path, edit, extras, message):
    context = _write_uv_extras_project(tmp_path / "ctx")
    if edit:
        manifest = context / "pyproject.toml"
        manifest.write_text(manifest.read_text(encoding="utf-8").replace(*edit), encoding="utf-8")

    with pytest.raises(LockfileError, match=message):
        load_lockfile(context, Path("uv.lock"), PY311, root_extras=extras)
    with pytest.raises(LockfileError, match=message):
        preflight_lockfile(context, Path("uv.lock"), root_extras=extras)


def test_uv_root_extras_require_locked_root_edges(tmp_path):
    context = _write_uv_extras_project(tmp_path / "ctx")
    lock = context / "uv.lock"
    text = lock.read_text(encoding="utf-8")
    lock.write_text(text.replace('    { name = "shared-dep" },\n    { name = "web-dep" },\n', '    { name = "shared-dep" },\n'), encoding="utf-8")

    assert set(_selected(load_lockfile(context, Path("uv.lock"), PY311))) == {"base-dep"}
    with pytest.raises(LockfileError, match="does not lock web-dep"):
        load_lockfile(context, Path("uv.lock"), PY311, root_extras=("web-api",))


def test_uv_root_extras_require_own_edge_when_reached_elsewhere(tmp_path):
    context = _write_uv_extras_project(tmp_path / "ctx")
    lock = context / "uv.lock"
    text = lock.read_text(encoding="utf-8")
    lock.write_text(text.replace('    { name = "shared-dep" },\n    { name = "web-dep" },\n', '    { name = "web-dep" },\n'), encoding="utf-8")

    assert set(_selected(load_lockfile(context, Path("uv.lock"), PY311, root_extras=("cli",)))) == {
        "base-dep", "shared-dep",
    }
    with pytest.raises(LockfileError, match=r"does not lock shared-dep==1.0 for root extra 'web-api'"):
        load_lockfile(context, Path("uv.lock"), PY311, root_extras=("cli", "web-api"))


def test_uv_root_extras_require_own_edge_extras(tmp_path):
    context = _write_uv_extras_project(tmp_path / "ctx")
    pyproject = context / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace('"shared-dep==1.0"]\ncli', '"shared-dep==1.0", "proxy-dep==1.0"]\ncli'),
        encoding="utf-8",
    )
    lock = context / "uv.lock"
    text = lock.read_text(encoding="utf-8")
    text = text.replace(
        'web-api = [\n    { name = "shared-dep" },',
        'web-api = [\n    { name = "proxy-dep" },\n    { name = "shared-dep" },',
    ).replace(
        '    { name = "shared-dep", marker = "extra == \'web-api\'", specifier = "==1.0" },\n',
        '    { name = "proxy-dep", marker = "extra == \'web-api\'", specifier = "==1.0" },\n'
        '    { name = "shared-dep", marker = "extra == \'web-api\'", specifier = "==1.0" },\n',
    )
    lock.write_text(text, encoding="utf-8")
    load_lockfile(context, Path("uv.lock"), PY311, root_extras=("socks", "web-api"))

    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace('"proxy-dep==1.0"]\ncli', '"proxy-dep[socks]==1.0"]\ncli'),
        encoding="utf-8",
    )
    lock.write_text(text.replace(
        '{ name = "proxy-dep", marker = "extra == \'web-api\'", specifier = "==1.0" }',
        '{ name = "proxy-dep", extras = ["socks"], marker = "extra == \'web-api\'", specifier = "==1.0" }',
    ), encoding="utf-8")
    with pytest.raises(LockfileError, match=r"does not lock proxy-dep\[socks\]==1.0 for root extra 'web-api'"):
        load_lockfile(context, Path("uv.lock"), PY311, root_extras=("socks", "web-api"))


@pytest.mark.parametrize("kind", ["pdm", "poetry", "pipenv"])
def test_root_extras_are_rejected_for_non_uv_locks(tmp_path, kind):
    context = _copy(tmp_path, kind)

    with pytest.raises(LockfileError, match="supported only with uv.lock"):
        load_lockfile(context, Path(FORMATS[kind][0]), PY311, root_extras=("socks",))
    with pytest.raises(LockfileError, match="supported only with uv.lock"):
        preflight_lockfile(context, Path(FORMATS[kind][0]), root_extras=("socks",))


@pytest.mark.parametrize("dry_run", [False, True])
def test_root_extras_reject_requirements_source_before_base_pull(tmp_path, monkeypatch, dry_run):
    context = tmp_path / "context"
    context.mkdir()
    (context / "requirements.txt").write_text("fixture-dep==1.0\n", encoding="utf-8")
    builder = ImageBuilder(BuildConfig(
        context_dir=str(context), output_dir=str(tmp_path / "out"), include_deps=True,
        root_extras=["web"], dry_run=dry_run,
    ))
    monkeypatch.setattr(builder, "_pull_base_image", lambda *args: pytest.fail("pulled the base"))

    with pytest.raises(LockfileError, match="require a uv.lock dependency source; the selected source is requirements"):
        builder.build()


def test_root_extras_dry_run_checks_manifest_offline(tmp_path, monkeypatch, capsys):
    context = _write_uv_extras_project(tmp_path / "ctx")

    def builder(extras):
        image = ImageBuilder(BuildConfig(
            context_dir=str(context), output_dir=str(tmp_path / "out"), include_deps=True,
            root_extras=extras, dry_run=True,
        ))
        monkeypatch.setattr(image, "_pull_base_image", lambda *args: pytest.fail("pulled the base"))
        return image

    builder(["Web_API", "socks"]).build()
    assert "Root Extras: socks, web-api" in capsys.readouterr().out
    with pytest.raises(LockfileError, match="Unknown root extra"):
        builder(["nope"]).build()


def test_root_extras_stage_selected_packages(tmp_path, monkeypatch, indexes, capsys):
    wheelhouse = tmp_path / "wheelhouse"
    wheels = {
        name: _named_wheel(
            wheelhouse, name,
            requires=["socks-dep==1.0; extra == 'socks'"] if name == "proxy-dep" else (),
            extras=["socks"] if name == "proxy-dep" else (),
        )
        for name in _EXTRA_PACKAGES
    }
    index = indexes(*wheels.values())
    context = _write_uv_extras_project(
        tmp_path / "ctx", registry=index.url,
        digests={name: hashlib.sha256(wheel.read_bytes()).hexdigest() for name, wheel in wheels.items()},
    )
    builder = _builder(
        tmp_path, monkeypatch, context=context, include_deps=True, root_extras=["Web_API", "socks"]
    )

    builder.build()

    staged = {name for name, _ in builder._staged_packages}
    assert staged == {"base-dep", "proxy-dep", "shared-dep", "socks-dep", "web-dep"}
    assert "Staging 5 locked packages" in capsys.readouterr().out


def test_root_extras_config_canonicalizes_and_requires_dependencies():
    config = BuildConfig(include_deps=True, root_extras=["Web_API", "web-api", "CLI"])
    assert config.root_extras == ["cli", "web-api"]
    with pytest.raises(ValueError, match="requires include_deps"):
        BuildConfig(root_extras=["cli"])
    with pytest.raises(ValueError, match="not a valid extra name"):
        BuildConfig(include_deps=True, root_extras=["-bad"])
    with pytest.raises(ValueError, match="not a valid extra name"):
        BuildConfig(include_deps=True, root_extras=["web api"])


def test_cli_root_extras_replace_or_clear_toml(tmp_path, monkeypatch, capsys):
    from test_cli_config import _capture_config

    config_path = tmp_path / "pycontainer.toml"
    config_path.write_text('[build]\ninclude_deps = true\nroot_extras = ["Web_API", "cli"]\n')
    base = ["build", "--config", str(config_path)]

    assert _capture_config(monkeypatch, base).root_extras == ["cli", "web-api"]
    assert _capture_config(monkeypatch, [*base, "--extra", "socks", "--extra", "Socks"]).root_extras == ["socks"]
    assert _capture_config(monkeypatch, [*base, "--no-extras"]).root_extras == []
    with pytest.raises(SystemExit):
        _capture_config(monkeypatch, [*base, "--extra", "socks", "--no-extras"])
    assert "not allowed with argument" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("lines", "pinned"),
    [
        (["requests==2.32.3 --hash=sha256:" + "a" * 64], True),
        (["requests[socks]==2.32.3 ; python_version < '3.12' \\", "    --hash sha256:" + "a" * 64], True),
        (["requests==2.32.3"], False),
        (["requests>=2,<3 --hash=sha256:" + "a" * 64], False),
        (["-e."], False),
        (["-e ."], False),
        (["-r base.txt", "idna==3.7 --hash=sha256:" + "b" * 64], False),
        (["-c constraints.txt", "idna==3.7 --hash=sha256:" + "b" * 64], True),
    ],
)
def test_requirements_hash_pinning_detection(tmp_path, lines, pinned):
    (tmp_path / "base.txt").write_text("certifi==2024.1.1\n")
    (tmp_path / "constraints.txt").write_text("certifi<2025\n")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("\n".join(lines) + "\n")

    _, _, hash_pinned = _scan_requirements(requirements, tmp_path)
    assert hash_pinned is pinned


@pytest.mark.parametrize(
    "includes",
    ["-r shared.txt\n-c shared.txt\n", "-c shared.txt\n-r shared.txt\n"],
)
def test_requirements_also_used_as_constraints_still_need_hashes(tmp_path, monkeypatch, includes):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(includes)
    shared = tmp_path / "shared.txt"
    shared.write_text("fixture-dep==1.0\n")
    monkeypatch.setattr(
        "pycontainer.dependencies.MAX_REQUIREMENTS_BYTES",
        requirements.stat().st_size + shared.stat().st_size,
    )

    roots, _, hash_pinned = _scan_requirements(requirements, tmp_path)
    assert roots == ["fixture-dep==1.0"]
    assert not hash_pinned


def test_unhashed_requirements_warn_that_layer_is_not_reproducible(tmp_path, monkeypatch, caplog):
    context = tmp_path / "context"
    context.mkdir()
    (context / "app.py").write_text("print('app')\n")
    wheel = _write_wheel(context / "wheelhouse")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    prefix = "--no-index\n--find-links ./wheelhouse\n"

    (context / "requirements.txt").write_text(prefix + "fixture-dep==1.0\n")
    with caplog.at_level(logging.WARNING, logger="pycontainer.dependencies"):
        _builder(tmp_path / "a", monkeypatch, context=context, include_deps=True).build()
    assert "not reproducible" in caplog.text

    caplog.clear()
    (context / "requirements.txt").write_text(prefix + f"fixture-dep==1.0 --hash=sha256:{digest}\n")
    with caplog.at_level(logging.WARNING, logger="pycontainer.dependencies"):
        _builder(tmp_path / "b", monkeypatch, context=context, include_deps=True).build()
    assert "not reproducible" not in caplog.text
