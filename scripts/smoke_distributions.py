"""Build and smoke-test wheel and sdist installs in temporary virtual environments."""
import argparse
from email.parser import Parser
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import venv
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _python_in(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _metadata(artifact: Path) -> str:
    if artifact.suffix == ".whl":
        with zipfile.ZipFile(artifact) as wheel:
            metadata_name = next(name for name in wheel.namelist() if name.endswith(".dist-info/METADATA"))
            return wheel.read(metadata_name).decode("utf-8")

    with tarfile.open(artifact, "r:gz") as source:
        metadata_name = next(name for name in source.getnames() if name.endswith("/PKG-INFO"))
        member = source.extractfile(metadata_name)
        if member is None:
            raise RuntimeError(f"Missing package metadata in {artifact}")
        return member.read().decode("utf-8")


def _check_lockfile_fixtures(sdist: Path) -> None:
    fixtures = {
        "pdm": ("pdm.lock", "pyproject.toml"),
        "pipenv": ("Pipfile.lock", "Pipfile"),
        "poetry": ("poetry.lock", "pyproject.toml"),
        "uv": ("uv.lock", "pyproject.toml"),
    }
    prefix = f"{sdist.name.removesuffix('.tar.gz')}/tests/fixtures/lockfiles"
    with tarfile.open(sdist, "r:gz") as source:
        names = set(source.getnames())
    missing = [
        f"{kind}/{name}"
        for kind, files in fixtures.items()
        for name in files
        if f"{prefix}/{kind}/{name}" not in names
    ]
    if missing:
        raise RuntimeError(f"Source distribution is missing lockfile test fixtures: {', '.join(missing)}")


EXTRA_MARKER = re.compile(r"""extra\s*==\s*(['"])([^'"]+)\1""")


def _normalize_extra(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _check_requirements(artifact: Path, metadata, optional_dependencies: dict) -> None:
    """Allow only requirements gated solely on an extra declared in pyproject."""
    declared = {_normalize_extra(name) for name in optional_dependencies}
    provided = {_normalize_extra(name) for name in metadata.get_all("Provides-Extra", [])}
    if provided != declared:
        raise RuntimeError(
            f"{artifact.name}: expected Provides-Extra {sorted(declared)}, found {sorted(provided)}"
        )
    for requirement in metadata.get_all("Requires-Dist", []):
        _, separator, marker = requirement.partition(";")
        match = EXTRA_MARKER.fullmatch(marker.strip())
        if not separator or match is None or _normalize_extra(match[2]) not in declared:
            raise RuntimeError(
                f"{artifact.name} declares a runtime dependency outside a declared extra: {requirement}"
            )


def _check_metadata(artifact: Path) -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    metadata = Parser().parsestr(_metadata(artifact))
    for field, expected in (
        ("Name", project["name"]),
        ("Version", project["version"]),
        ("License-Expression", "MIT"),
        ("License-File", "LICENSE"),
    ):
        if metadata.get_all(field) != [expected]:
            raise RuntimeError(f"{artifact.name}: expected {field}: {expected}")
    _check_requirements(artifact, metadata, project.get("optional-dependencies", {}))

    if artifact.suffix == ".whl":
        with zipfile.ZipFile(artifact) as wheel:
            name = next(name for name in wheel.namelist() if name.endswith(".dist-info/METADATA"))
            license_text = wheel.read(name.removesuffix("METADATA") + "licenses/LICENSE")
    else:
        with tarfile.open(artifact, "r:gz") as source:
            name = f"{artifact.name.removesuffix('.tar.gz')}/LICENSE"
            member = source.extractfile(name)
            if member is None:
                raise RuntimeError(f"{artifact.name} is missing LICENSE")
            license_text = member.read()
    if license_text.decode("utf-8").replace("\r\n", "\n") != (ROOT / "LICENSE").read_text(encoding="utf-8"):
        raise RuntimeError(f"{artifact.name} contains an unexpected LICENSE")


def _artifacts(distributions: Path) -> tuple[Path, Path]:
    artifacts = sorted(distributions.iterdir())
    wheels = [path for path in artifacts if path.suffix == ".whl"]
    sdists = [path for path in artifacts if path.name.endswith(".tar.gz")]
    if len(artifacts) != 2 or len(wheels) != 1 or len(sdists) != 1:
        raise RuntimeError("Expected exactly one wheel and one sdist, with no other files")
    for artifact in artifacts:
        _check_metadata(artifact)
    return wheels[0], sdists[0]


def _isolated_environment():
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    environment["PYTHONNOUSERSITE"] = "1"
    return environment


CONSOLE_SCRIPTS = ("pycontainer", "pycontainer-build")


def _script_in(bin_dir: Path, name: str) -> Path:
    return bin_dir / f"{name}.exe" if os.name == "nt" else bin_dir / name


def _check_wheel_entry_points(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        name = next(item for item in archive.namelist() if item.endswith(".dist-info/entry_points.txt"))
        entry_points = archive.read(name).decode("utf-8")
    missing = [script for script in CONSOLE_SCRIPTS if f"{script} = pycontainer.cli:main" not in entry_points]
    if missing:
        raise RuntimeError(f"{wheel.name} is missing console scripts: {', '.join(missing)}")


def _check_uv_tool_install(wheel: Path, temp: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        print("SKIP: uv tool install check (uv not found on PATH)")
        return
    tool_dir = temp / "uv-tools"
    bin_dir = temp / "uv-bin"
    environment = _isolated_environment()
    environment["UV_TOOL_DIR"] = str(tool_dir)
    environment["UV_TOOL_BIN_DIR"] = str(bin_dir)
    subprocess.run(
        [uv, "tool", "install", "--python", sys.executable, str(wheel)],
        check=True,
        env=environment,
    )
    for script in CONSOLE_SCRIPTS:
        subprocess.run(
            [str(_script_in(bin_dir, script)), "--help"],
            check=True,
            stdout=subprocess.DEVNULL,
            env=environment,
        )
    print(f"PASS: uv tool install exposes {', '.join(CONSOLE_SCRIPTS)} ({wheel.name})")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, help="Smoke existing artifacts without rebuilding")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="pycontainer-package-smoke-") as temp_dir:
        temp = Path(temp_dir)
        distributions = args.dist_dir.resolve() if args.dist_dir is not None else temp / "dist"
        if args.dist_dir is None:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "build",
                    "--no-isolation",
                    "--outdir",
                    str(distributions),
                    str(ROOT),
                ],
                cwd=ROOT,
                check=True,
            )

        wheel, sdist = _artifacts(distributions)

        _check_lockfile_fixtures(sdist)
        _check_wheel_entry_points(wheel)

        for artifact in (wheel, sdist):
            environment = temp / artifact.name.replace(".", "-")
            venv.EnvBuilder(with_pip=True).create(environment)
            python = _python_in(environment)
            subprocess.run(
                [str(python), "-m", "pip", "install", "--no-deps", str(artifact)],
                check=True,
                env=_isolated_environment(),
            )
            module_path = subprocess.run(
                [
                    str(python),
                    "-c",
                    "import pycontainer; print(pycontainer.__file__)",
                ],
                check=True,
                capture_output=True,
                text=True,
                env=_isolated_environment(),
            ).stdout.strip()
            if environment.resolve() not in Path(module_path).resolve().parents:
                raise RuntimeError(f"{artifact.name} imported pycontainer outside its isolated environment")

            subprocess.run(
                [str(python), "-c", "from pycontainer.preview import preview_image"],
                check=True,
                env=_isolated_environment(),
            )
            bin_dir = environment / ("Scripts" if os.name == "nt" else "bin")
            executable = _script_in(bin_dir, "pycontainer")
            for script in CONSOLE_SCRIPTS:
                subprocess.run(
                    [str(_script_in(bin_dir, script)), "--help"],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    env=_isolated_environment(),
                )
            subprocess.run(
                [str(python), "-m", "pycontainer", "--help"],
                check=True,
                stdout=subprocess.DEVNULL,
                env=_isolated_environment(),
            )
            package_type = "wheel" if artifact.suffix == ".whl" else "sdist"
            for kind in ("kubernetes", "compose"):
                output = temp / f"{package_type}-{kind}"
                subprocess.run(
                    [
                        str(executable), "generate", kind,
                        "--image", "example/app:v1", "--port", "8000",
                        "--output", str(output),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    env=_isolated_environment(),
                )
                document = output / "service.yaml" if kind == "kubernetes" else output
                data = json.loads(document.read_text(encoding="utf-8"))
                if kind == "kubernetes":
                    valid = data["spec"]["ports"][0]["targetPort"] == 8000
                else:
                    valid = data["services"]["app"]["image"] == "example/app:v1"
                if not valid:
                    raise RuntimeError(f"{package_type} {kind} generation produced invalid output")
            print(f"PASS: deployment generators in isolated {package_type} install")

            sbom_output = temp / f"{package_type}-sbom.json"
            subprocess.run(
                [
                    str(python),
                    "-c",
                    (
                        "import sys; from importlib.metadata import version; "
                        "from pathlib import Path; "
                        "from pycontainer.sbom import generate_sbom; "
                        "output = Path(sys.argv[1]); "
                        "document = generate_sbom(output.parent, output, "
                        "format='cyclonedx', package_inventory=[]); "
                        "assert document['metadata']['tools'][0]['version'] "
                        "== version('pycontainer-build')"
                    ),
                    str(sbom_output),
                ],
                check=True,
                env=_isolated_environment(),
            )
            print(f"PASS: isolated {package_type} install ({artifact.name})")
            print(f"PASS: installed version in {package_type} SBOM metadata")

        _check_uv_tool_install(wheel, temp)


if __name__ == "__main__":
    main()
