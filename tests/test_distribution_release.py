import importlib.util
import io
import json
from pathlib import Path
import shutil
import tarfile
import tomllib
import zipfile

import pytest
from pip._vendor.packaging.requirements import Requirement


ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke = load_script("smoke_distributions")
release = load_script("check_release_version")
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
PROVIDES_EXTRAS = "".join(
    f"Provides-Extra: {extra}\n"
    for extra in tomllib.loads((ROOT / "pyproject.toml").read_text())["project"].get("optional-dependencies", {})
)


@pytest.mark.parametrize("plugin", ["poetry-pycontainer", "hatch-pycontainer"])
def test_plugin_allows_the_current_core_release(plugin):
    project = tomllib.loads((ROOT / "plugins" / plugin / "pyproject.toml").read_text())
    requirement = next(
        Requirement(item) for item in project["project"]["dependencies"]
        if Requirement(item).name == "pycontainer-build"
    )
    assert VERSION in requirement.specifier


@pytest.mark.parametrize("tag", [f"v{VERSION}", "v0.3.1", VERSION, f"v{VERSION}rc1", "", "refs/tags/v0.4.0"])
def test_release_requires_exact_project_tag(tag):
    if tag == f"v{VERSION}":
        release.check_tag(tag)
    else:
        with pytest.raises(ValueError, match="must equal"):
            release.check_tag(tag)


def test_release_metadata_uses_one_version():
    assert release.check_release_versions() == VERSION


@pytest.fixture
def release_tree(tmp_path):
    required_files = (
        "pyproject.toml",
        "plugins/hatch-pycontainer/pyproject.toml",
        "plugins/poetry-pycontainer/pyproject.toml",
        "plugins/hatch-pycontainer/src/hatch_pycontainer/__init__.py",
        "plugins/poetry-pycontainer/src/poetry_pycontainer/__init__.py",
        "plugins/vscode-pycontainer/package.json",
        "plugins/vscode-pycontainer/package-lock.json",
    )
    for relative in required_files:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    assert release.check_release_versions(tmp_path) == VERSION
    return tmp_path


@pytest.mark.parametrize(
    "relative",
    [
        "plugins/hatch-pycontainer/pyproject.toml",
        "plugins/poetry-pycontainer/src/poetry_pycontainer/__init__.py",
        "plugins/vscode-pycontainer/package.json",
    ],
)
def test_release_rejects_package_or_module_version_mismatch(release_tree, relative):
    target = release_tree / relative
    original = target.read_text(encoding="utf-8")
    target.write_text(original.replace(f'"{VERSION}"', '"0.0.0"', 1), encoding="utf-8")

    with pytest.raises(ValueError, match="must equal core version") as error:
        release.check_release_versions(release_tree)
    assert relative in str(error.value)
    assert "'0.0.0'" in str(error.value)


@pytest.mark.parametrize("nested", [False, True], ids=["lock-version", "root-package-version"])
def test_release_rejects_vscode_lock_version_mismatch(release_tree, nested):
    target = release_tree / "plugins/vscode-pycontainer/package-lock.json"
    lock = json.loads(target.read_text(encoding="utf-8"))
    entry = lock["packages"][""] if nested else lock
    entry["version"] = "0.0.0"
    target.write_text(json.dumps(lock), encoding="utf-8")

    with pytest.raises(ValueError, match="package-lock.json versions.*must equal core version"):
        release.check_release_versions(release_tree)


def make_artifact(tmp_path, kind, *, replace=None, license_text=None, include_license=True):
    metadata = (
        f"Metadata-Version: 2.4\nName: pycontainer-build\nVersion: {VERSION}\n"
        "License-Expression: MIT\nLicense-File: LICENSE\n" + PROVIDES_EXTRAS
    )
    if replace:
        metadata = metadata.replace(*replace)
    license_text = (ROOT / "LICENSE").read_bytes() if license_text is None else license_text
    stem = f"pycontainer_build-{VERSION}"
    if kind == "wheel":
        path = tmp_path / f"{stem}-py3-none-any.whl"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{stem}.dist-info/METADATA", metadata)
            if include_license:
                archive.writestr(f"{stem}.dist-info/licenses/LICENSE", license_text)
    else:
        path = tmp_path / f"{stem}.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            members = {"PKG-INFO": metadata.encode()}
            if include_license:
                members["LICENSE"] = license_text
            for name, content in members.items():
                info = tarfile.TarInfo(f"{stem}/{name}")
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
    return path


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
def test_distribution_license_and_version(tmp_path, kind):
    smoke._check_metadata(make_artifact(tmp_path, kind))


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
@pytest.mark.parametrize(
    "replace",
    [
        ("License-Expression: MIT", "License-Expression: Apache-2.0"),
        ("License-File: LICENSE", ""),
        (f"Version: {VERSION}", "Version: 0.3.1"),
        ("Name: pycontainer-build", "Name: another-package"),
        ("Metadata-Version: 2.4", "Metadata-Version: 2.4\nRequires-Dist: unexpected"),
    ],
)
def test_distribution_rejects_wrong_metadata(tmp_path, kind, replace):
    with pytest.raises(RuntimeError):
        smoke._check_metadata(make_artifact(tmp_path, kind, replace=replace))


YAML_EXTRA = "Provides-Extra: yaml\n"


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
@pytest.mark.parametrize("marker", ['extra == "yaml"', "extra=='YAML'"])
def test_distribution_allows_declared_extra_requirements(tmp_path, kind, marker):
    replace = (YAML_EXTRA, f"{YAML_EXTRA}Requires-Dist: PyYAML>=6.0; {marker}\n")
    smoke._check_metadata(make_artifact(tmp_path, kind, replace=replace))


@pytest.mark.parametrize(
    ("requirements", "message"),
    [
        ('Requires-Dist: tomli; extra == "toml"\n', "outside a declared extra"),
        ('Requires-Dist: PyYAML>=6.0; extra == "yaml"\nRequires-Dist: requests\n', "outside a declared extra"),
        ('Requires-Dist: PyYAML; extra == "yaml" or python_version < "4"\n', "outside a declared extra"),
        ('Provides-Extra: toml\nRequires-Dist: PyYAML>=6.0; extra == "yaml"\n', "Provides-Extra"),
    ],
    ids=["undeclared-extra", "unconditional-with-extra", "or-marker", "provides-extra-mismatch"],
)
def test_distribution_rejects_ungated_or_undeclared_requirements(tmp_path, requirements, message):
    replace = (YAML_EXTRA, YAML_EXTRA + requirements)
    with pytest.raises(RuntimeError, match=message):
        smoke._check_metadata(make_artifact(tmp_path, "wheel", replace=replace))


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
def test_distribution_rejects_wrong_or_missing_license(tmp_path, kind):
    with pytest.raises(RuntimeError, match="unexpected LICENSE"):
        smoke._check_metadata(make_artifact(tmp_path, kind, license_text=b"Wrong license"))
    with pytest.raises(KeyError):
        smoke._check_metadata(make_artifact(tmp_path, kind, include_license=False))


def test_distribution_set_rejects_missing_or_extra_files(tmp_path):
    make_artifact(tmp_path, "wheel")
    with pytest.raises(RuntimeError, match="exactly one"):
        smoke._artifacts(tmp_path)
    make_artifact(tmp_path, "sdist")
    assert len(smoke._artifacts(tmp_path)) == 2
    (tmp_path / "unexpected.txt").write_text("not a release archive")
    with pytest.raises(RuntimeError, match="exactly one"):
        smoke._artifacts(tmp_path)


def test_prebuilt_smoke_never_builds(tmp_path, monkeypatch):
    def reject_build(*args, **kwargs):
        pytest.fail("Prebuilt smoke must not invoke a build")

    def stop_after_selection(path):
        assert path == tmp_path.resolve()
        raise RuntimeError("reached prebuilt selection")

    monkeypatch.setattr(smoke.subprocess, "run", reject_build)
    monkeypatch.setattr(smoke, "_artifacts", stop_after_selection)
    with pytest.raises(RuntimeError, match="reached prebuilt selection"):
        smoke.main(["--dist-dir", str(tmp_path)])
