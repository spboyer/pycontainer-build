# 🐍 pycontainer-build

> **Build OCI container images from Python projects — no Docker required**

[Website & searchable documentation](https://spboyer.github.io/pycontainer-build/)

A native, Docker-free container image builder for Python, inspired by .NET's `PublishContainer`. Create production-ready OCI images using pure Python, without Dockerfiles or Docker daemon.

---

## 🎯 Why This Exists

Today, containerizing Python applications requires:
- Writing and maintaining Dockerfiles
- Installing Docker Desktop or Docker Engine
- Understanding Docker-specific concepts and commands
- Managing multi-stage builds for dependencies

**pycontainer-build** provides a simpler path:

```bash
pycontainer build
```

That's it. No Dockerfile. No Docker daemon. Just pure Python creating OCI-compliant container images.

This mirrors the elegant developer experience that .NET provides with its SDK's native container publishing — now available for Python.

---

## 🚀 Quick Start

### Installation

Requires Python 3.11 or newer. Install a released version from PyPI:

```bash
pip install pycontainer-build
# Or install as an isolated CLI tool (--with pip is needed for --include-deps)
uv tool install --with pip pycontainer-build
```

For source development or an immutable Git install:

```bash
# From a repository checkout
python -m pip install --no-deps -e .

# Using uv (faster)
uv pip install --no-deps -e .

# Or run a pinned release with uvx (see docs/uv.md for all uv workflows)
uvx --with pip --from git+https://github.com/spboyer/pycontainer-build@v0.10.0 pycontainer build --tag myapp:latest
```

See [Run pycontainer-build with uv](docs/uv.md) for tool installs, project
dev dependencies and CI.

### Build Your First Image

For offline configuration checks before committing, use the optional
[pre-commit configuration-validation hook](docs/pre-commit.md).

```bash
# Simple build (auto-detects Python version and base image)
pycontainer build --tag myapp:latest

# Build with custom base image and dependencies
pycontainer build \
  --tag myapp:v1 \
  --base-image python:3.12-slim-bookworm \
  --include-deps

# Build FastAPI app (auto-detected, entrypoint configured)
pycontainer build --tag api:latest --context ./my-fastapi-app

# Build with SBOM for security compliance
pycontainer build \
  --tag myapp:v1 \
  --sbom spdx \
  --config pycontainer.toml

# Build and push to registry
pycontainer build --tag ghcr.io/user/myapp:v1 --push

# Opt in to Cosign keyless signing with an ambient OIDC identity
pycontainer build --tag ghcr.io/user/myapp:v1 --push --sign --sign-provider cosign \
  --sign-certificate-identity '<expected-identity>' \
  --sign-certificate-oidc-issuer '<expected-issuer>'

# Experimental opt-in vulnerability gate (requires Grype 0.122.1)
pycontainer build --tag ghcr.io/user/myapp:v1 --scan --push

# Build for different platform (e.g., amd64 from ARM Mac)
pycontainer build --tag myapp:latest --platform linux/amd64

# Dry-run to preview (verbose mode)
pycontainer build --tag test:latest --dry-run --verbose

# Preview resolved push targets without credentials, registry access or writes
pycontainer build --tag ghcr.io/user/myapp:v1 --push --dry-run

# Preview pruning old versions (dry run by default; --execute to delete)
pycontainer registry prune ghcr.io/user/myapp --keep 5

# Run container-structure-test checks against the built layout, offline
pycontainer test --config tests.json

# Explain a failing copy-only stage build (metadata only, nothing executed)
pycontainer build --tag myapp:latest --debug-stages
```

### Git-derived image tags

Use an exact Git tag on the build context's HEAD as the primary image version:

```bash
pycontainer build --tag ghcr.io/me/app --tag-from-git --semver-tags --latest
```

Git is required only for this opt-in. Untagged commits fail unless
`--git-fallback sha` is specified; dirty worktrees require `--allow-dirty`.
See [multiple tags](docs/multiple-tags.md#git-derived-versions) for configuration
and limitations.

### Output

Creates a complete OCI image layout at `dist/image/`:
```
dist/image/
  ├── index.json                  # OCI index (manifest list)
  ├── oci-layout                  # Version marker
  ├── blobs/sha256/
  │   ├── <manifest-digest>       # Manifest blob
  │   ├── <config-digest>         # Config blob
  │   └── <layer-digest>          # Application layer (tar)
  └── refs/tags/
      └── <tag-name>              # Tag reference
```

### Generate Deployment Artifacts

After publishing an image, generate Kubernetes resources and a matching Helm
chart, or a Compose service that references that image:

```bash
pycontainer generate kubernetes --image ghcr.io/example/myapp:v1 --port 8000 --name myapp --service-port 80 -o deploy
pycontainer generate compose --image ghcr.io/example/myapp:v1 --port 8000 --name myapp --host-port 8080 -o compose.yaml
```

Generation does not run a daemon or apply resources, and refuses existing
output. See the [deployment artifact guide](docs/deployment-artifacts.md) for
supported fields, output safety, versions, and optional validation.

### Testing Locally

**Important**: `pycontainer` creates OCI-compliant image layouts, not Docker-specific images. To test locally:

#### Option 1: Use Skopeo (Recommended)

```bash
# Install skopeo
brew install skopeo  # macOS
# OR: sudo apt-get install skopeo  (Ubuntu)

# Copy OCI layout to Docker
skopeo copy oci:dist/image docker-daemon:myapp:latest
docker run -p 8000:8000 myapp:latest
```

With several tags, select one explicitly, for example
`skopeo copy oci:dist/image:myapp:stable docker-daemon:myapp:stable`; see
[Multiple tags](docs/multiple-tags.md#output).

#### Option 2: Use Podman (Native OCI Support)

```bash
# Install Podman
brew install podman  # macOS

# Run directly from OCI layout
podman run --rm -p 8000:8000 oci:dist/image:myapp
```

#### Option 3: Push to Registry (Production)

```bash
# Build and push (works with any container runtime)
pycontainer build --tag ghcr.io/user/myapp:latest --push

# Pull and run with Docker or Podman
docker pull ghcr.io/user/myapp:latest
docker run -p 8000:8000 ghcr.io/user/myapp:latest
```

**See [Local Development Guide](docs/local-development.md) for detailed testing instructions.**

### Optional vulnerability gate

`--scan` uses an external **Grype 0.122.1** executable against the complete
selected OCI image, not the Python-only SBOM. It defaults to failing on
high/critical findings and unknown severity, and blocks registry publication
before authentication or uploads. Multi-platform indexes cannot be scanned;
build and scan each platform separately. Core runtime dependencies remain empty.

```bash
pycontainer build --scan --scan-report-format sarif --scan-report scan.sarif
pycontainer build --scan --scan-threshold critical --scan-unknown ignore
```

JSON/SARIF reports include image digest, scanner version, database content
digest/build time, policy and coverage limits, and are retained on findings
failures. Database freshness is enforced even offline. **The adapter is
experimental: `windows/amd64` scanner hosts are allowed for Linux image
layouts, not Windows container images; other Windows hosts are rejected.
Real Grype 0.122.1 acceptance on Linux/amd64 and Windows/amd64 with the same
controlled database is required before merge. Historical 0.119.0 Linux
acceptance and isolated 0.122.1 Windows research do not validate this revision;
macOS/arm64 scanner hosts remain unvalidated.**
See [Vulnerability scanning](docs/vulnerability-scanning.md) for prerequisites,
offline preparation, error behavior and the opt-in acceptance test.

---

## ✨ Features

### Current Capabilities (Phases 0-2, 4 ✅)

**Foundation & Registry** (Phases 0-1):
- ✅ **Zero Docker dependencies** — Pure Python implementation
- ✅ **Auto-detects Python project structure** — Finds `src/`, `app/`, entry points
- ✅ **Infers entrypoints** — Runs the first declared `pyproject.toml` module or
  `module:function` script, then falls back to `python -m app`
- ✅ **Creates OCI-compliant images** — Complete OCI image layout v1
- ✅ **Command-line interface** — Simple `pycontainer build` workflow
- ✅ **Programmatic API** — Use as a library in your tools
- ✅ **Registry push support** — Push to GHCR, ACR, Docker Hub via Registry v2 API
- **Experimental image signing** — Opt-in Cosign or Notation signing of a
  registry-published digest; see [signing prerequisites and status](docs/image-signing.md)
- **Experimental SLSA provenance** — Opt-in in-toto/SLSA v1 statement of
  observed base and installed-wheel evidence, optionally attested with cosign;
  unsigned statements are unauthenticated. See [provenance](docs/provenance.md)
- **Experimental generic OCI artifacts** — Python API for non-runnable OCI 1.1
  artifacts with an optional subject and referrers discovery; see
  [the artifact contract](docs/oci-artifacts.md)
- ✅ **Blob existence checks** — Skip uploading layers that already exist
- ✅ **Progress reporting** — Visual feedback during push operations
- ✅ **Registry cleanup** — `registry delete` by digest with confirmation and
  dry-run-by-default semver `registry prune` that never deletes digests shared
  with retained tags ([guide](docs/REGISTRY_CLEANUP.md))
- ✅ **Multi-provider authentication** — GitHub tokens, Docker config, Azure CLI, env vars
- ✅ **OAuth2 token exchange** — Automatic bearer token flow with Www-Authenticate
- ✅ **Credential auto-discovery** — Tries multiple auth sources automatically
- ✅ **Layer caching** — Content-addressable storage with LRU eviction
- ✅ **Cache invalidation** — Keys file contents, relative paths, hardlink
  relationships, workdir, and reproducibility settings
- ✅ **Fast incremental builds** — Reuses unchanged layers from cache

**Base Images & Dependencies** (Phase 2):
- ✅ **Smart base image detection** — Auto-selects Python base image from `requires-python` in pyproject.toml
- ✅ **Base image support** — Build on top of `python:3.11-slim`, `python:3.12-slim`, distroless, etc.
- ✅ **Layer merging** — Combines base image layers with application layers
- ✅ **Config inheritance** — Merges env vars, labels, working dir from base images
- ✅ **Dependency packaging** — Include pip packages from venv or requirements.txt
- ✅ **Copy-only multi-stage builds** — Copy files from digest-pinned image stages into a final image; see [multi-stage builds](docs/multi-stage.md)
- ✅ **Distroless detection** — Auto-handles shell-less base images

**Production Features** (Phase 4):
- ✅ **Framework auto-detection** — FastAPI, Flask, Django, Streamlit, Gradio, Jupyter, and Celery
- ✅ **Configuration files** — Load settings from `pycontainer.toml`
- ✅ **Configuration templates and wizard** — `pycontainer init` for FastAPI, Flask and generic apps
- ✅ **SBOM generation** — Create SPDX 2.3 or CycloneDX 1.4 security manifests
- ✅ **Runtime security fragments** — Opt-in Kubernetes `securityContext` and
  OCI runtime-spec fragments for capabilities, seccomp, AppArmor, SELinux and
  read-only root; applied by your runtime, not enforced by the image
  ([guide](docs/security-fragments.md))
- ✅ **Reproducible builds** — Deterministic layer creation with fixed timestamps
- ✅ **Cross-platform builds** — Build linux/amd64 from ARM, linux/arm64 from x86, etc.
- ✅ **Platform auto-selection** — Pulls correct architecture variant from multi-arch base images
- ✅ **Verbose logging** — Detailed build progress with `--verbose`
- ✅ **Dry-run mode** — Preview builds with `--dry-run`
- ✅ **Opt-in local history** — Inspect private build outcomes and phase timings
- ✅ **Layer inspection** — `pycontainer inspect` reports local image layer sizes, contents, and diffs without a daemon
- ✅ **Structure tests** — `pycontainer test` runs container-structure-test metadata, file existence and file content checks offline
- ✅ **Stage diagnostics** — `pycontainer build --debug-stages` reports copy-only stage resolution and copy matches without running anything ([guide](docs/multi-stage.md#debugging-stages))
- ✅ **Build preview** — `pycontainer preview` compares a planned build with a local or registry image before building
- ✅ **Deployment artifacts** — Generate Kubernetes, Helm, and Compose
  configuration for an existing image without applying it

### Coming Soon

- 🔜 **Toolchain integrations** — Poetry, Hatch, Azure Developer CLI (Phase 3)
- 🔜 **Full multi-arch builds** — Actual cross-compilation for ARM64, AMD64 (Phase 4+)

---

## 📖 How It Works

### Architecture Overview

```
cli.py (entry point)
  └─> builder.py (orchestrates build)
       ├─> config.py (build configuration)
       ├─> project.py (Python project introspection)
       ├─> oci.py (OCI spec structs)
       └─> fs_utils.py (file system helpers)
```

### Build Process

1. **Project Discovery** — Reads `pyproject.toml`, detects entry points and structure
2. **File Collection** — Gathers source files based on auto-detected or configured paths
3. **Layer Creation** — Packs files into tar archive with correct `/app/` prefixes
4. **OCI Generation** — Creates manifest and config JSON per OCI Image Spec v1
5. **Output** — Writes image layout to disk (registry push coming in Phase 1)

---

## 🧩 Programmatic Usage

Use as a library in your Python tools:

```python
from pycontainer.config import BuildConfig
from pycontainer.builder import ImageBuilder

config = BuildConfig(
    tag="myapp:latest",
    context_dir="/path/to/app",
    env={"ENV": "production"},
    include_paths=["src/", "pyproject.toml"]
)

builder = ImageBuilder(config)
builder.build()  # Creates dist/image/
```

Perfect for integration with:
- **Azure Developer CLI (azd)** — Custom build strategies ([docs](docs/azd-integration.md))
- **GitHub Actions** — Automated CI/CD workflows ([docs](docs/github-actions.md))
- **GitLab CI, Jenkins, CircleCI** — Standalone pipeline examples ([GitLab](docs/ci/gitlab.md), [Jenkins](docs/ci/jenkins.md), [CircleCI](docs/ci/circleci.md))
- **Poetry/Hatch** — Build plugins ([plugins](plugins/))
- **VS Code** — Extension for container builds ([plugin](plugins/vscode-pycontainer/))
- **AI agents** — Copilot, MCP servers, automated scaffolding

## 🔌 Integrations

pycontainer-build integrates seamlessly with popular Python tools:

The core is published on version tags via
[PyPI Trusted Publishing](docs/github-actions.md#package-releases).
Plugins are released separately; follow each plugin's README for source installs.

### Poetry Plugin

After the packages are published:

```bash
poetry self add poetry-pycontainer
poetry build-container --tag myapp:latest --push
```

[See full documentation →](plugins/poetry-pycontainer/)

### Hatch Plugin

After the packages are published:

```bash
pip install hatch hatch-pycontainer
hatch build  # Builds both wheel and container
```

[See full documentation →](plugins/hatch-pycontainer/)

### GitHub Actions

The safe workflow reads build settings from a numbered profile in
`.github/pycontainer-build.toml`:

```toml
schema = 1

[profiles.0]
python-version = "3.11"
tag = "ghcr.io/{caller_repository}:{caller_sha}"
base-image = "python:3.11-slim"
context = "."
push = true
dry-run = false
include-deps = true
sbom = "spdx"
```

```yaml
jobs:
  build:
    uses: spboyer/pycontainer-build/.github/workflows/pycontainer-build-safe-v0.6.0.yml@v0.6.0
    with:
      profile: 0
    permissions:
      contents: read
      packages: write
```

The safe workflow is the default. The older `pycontainer-build.yml` entry point
is legacy and unprotected: it does not provide the safe-log contract. See the
[workflow guide](docs/github-actions.md) for profiles and migration.

### Azure Developer CLI

```yaml
# azure.yaml
hooks:
  build:
    run: pycontainer build --tag ${SERVICE_IMAGE_NAME} --push
```

[See full documentation →](docs/azd-integration.md)

### Skaffold and Tilt

Use pycontainer as a custom builder for the Kubernetes inner loop. It builds
without a Docker daemon and pushes to a registry the cluster pulls from:

```yaml
# skaffold.yaml (build.local.push: true is required)
custom:
  buildCommand: python -m pycontainer.cli skaffold-build --no-progress
```

```python
# Tiltfile
custom_build('app', ['python', '-m', 'pycontainer.cli', 'tilt-build'],
             deps=['app'], skips_local_docker=True)
```

Local-daemon handoff (`PUSH_IMAGE=false`, `custom_build(tag=...)`) and
multi-platform requests are rejected. Plain HTTP requires per-host opt-in.
[See full documentation →](docs/skaffold-tilt.md)

### VS Code Extension

Install from VS Code Marketplace or command palette:
- "Build Container Image"
- "Build and Push Container Image"

[See full documentation →](plugins/vscode-pycontainer/)

### Other editors and task runners

Project-scoped PyCharm, Vim, Emacs, GNU Make, and Go Task examples are
available in the [integration examples](examples/editor-task-runners/).

---

## 🎓 Configuration

### Auto-Detection (Zero Config)

By default, `pycontainer` auto-detects:

- **Base image**: Python version from `requires-python` in `pyproject.toml` (e.g., `>=3.11` → `python:3.11-slim`)
- **Entry point**: A detected framework, then the first supported
  `[project.scripts]` entry. `module:function` targets use a standard-library
  launcher with console-script argument and exit semantics; module-only targets
  retain `python -m <module>` behavior. With no declared script, the fallback is
  `python -m app`.
  A configured `cmd` without an `entrypoint` keeps the base image's `Entrypoint`;
  explicit `entrypoint = []` and `cmd = []` clear the corresponding base values.
- **Include paths**: `src/`, `app/`, `package/`, root Python files, and project metadata; notebook files are included when Jupyter is declared
- **Working directory**: `/app/`
- **Architecture**: `amd64/linux`

[Framework detection](docs/framework-detection.md) documents commands,
precedence, ambiguous projects, explicit overrides, and Jupyter authentication.
Detection priority is FastAPI, Flask, Django, Streamlit, Gradio, Jupyter, then
Celery; Celery defaults to a worker with no exposed ports.
Detection does not install dependencies or execute application code. For a root
image user, the generated Jupyter command permits root; prefer a non-root user.

### Explicit Configuration

```bash
# Full configuration with all options
pycontainer build \
  --tag myapp:v1.2.3 \
  --context /my/project \
  --base-image python:3.11-slim-bookworm \
  --include-deps \
  --workdir /app \
  --env KEY=value \
  --env ANOTHER=value \
  --platform linux/amd64 \
  --sbom cyclonedx \
  --config pycontainer.toml \
  --verbose \
  --push \
  --no-cache

# Build for ARM64 (e.g., for AWS Graviton, Apple Silicon containers)
pycontainer build \
  --tag myapp:arm64 \
  --platform linux/arm64 \
  --push
```

**Base Image & Dependencies**:
- `--base-image IMAGE` — Base image to build on (auto-detected from `requires-python` if not specified, e.g., `python:3.11-slim`). Local, daemon-free sources are also accepted; see [Local base images](#local-base-images).
- `--include-deps` — Stage importable dependencies from a lockfile or
  requirements file as target-compatible binary wheels, or copy a verified
  pure-Python venv. Requirements files, including generated lock selections,
  are limited to 1 MiB; staging is limited to 300 seconds, 512 MiB, and 100,000 files;
  supported targets are `linux/amd64`, `linux/arm64` and `linux/arm/v7` with
  CPython (`linux/arm/v7` uses `armv7l` wheel tags; `linux/arm` without the
  `v7` variant is rejected). A venv
  must match the target Python minor version and contain only pure-Python
  packages. Dependencies are placed under `<workdir>/.python`, added to
  `PYTHONPATH`, and their console entrypoints are added to `PATH`; the Python
  interpreter running pycontainer must have `pip` available. Source
  distributions and cross-compilation are not supported.
  Pip runs without the host's `PYTHONPATH`, and pip configuration cannot disable
  target `Requires-Python` checks.
  Generated Linux console scripts use UTF-8 and LF line endings on every host,
  including Windows, and retain executable mode in the dependency layer.
  Copied application files are not normalized.
  Custom base images must set `PYTHON_IMPLEMENTATION=CPython`,
  `PYTHON_VERSION`, and `PYTHON_LIBC=glibc-2.N` (N 17-99) or
  `PYTHON_LIBC=musl-1.N` (N 1-99) in their image config so wheel tags can be
  validated. pip receives tags through the selected libc bound, newest first:
  `manylinux_2_N` down to `manylinux_2_17` plus the `manylinux2014` alias for
  glibc, or `musllinux_1_N` down to `musllinux_1_1` for musl. Official
  `python` tag-only registry pulls derive libc from the resolved tag (`alpine`
  tags use musl, others glibc). A codename token in such a tag raises the
  libc version to a conservative bound for that release:

  | Tag codename | Target libc |
  | --- | --- |
  | `jessie` / `stretch` / `buster` | glibc 2.17 / 2.19 / 2.24 |
  | `bullseye` / `bookworm` / `trixie` | glibc 2.28 / 2.31 / 2.36 |
  | `alpine3.0`-`alpine3.12` | musl 1.1 |
  | `alpine3.13`-`alpine3.24` | musl 1.2 |

  Each row is pinned to immutable sources (content-addressed Debian snapshots,
  official image declarations and Alpine `aports` commits) in
  [docs/libc-codename-mappings.md](docs/libc-codename-mappings.md).
  These bounds may reject wheels that a newer image could actually run.

  Codename-less tags such as `python:3.11-slim` or `python:3.11-alpine`,
  and unmapped releases, cannot establish a libc floor from their names: official
  `python:3.8.0-alpine` uses musl 1.1 and `python:3.4-wheezy` uses glibc 2.13,
  so the previous `musllinux_1_2` / `manylinux2014` fallbacks were unsafe.
  For verified official tag-only pulls, the builder instead reads the effective
  `libc6`/`musl` package record from digest-checked base layers. It applies
  whiteouts and rejects missing, linked, ambiguous, unsupported or wrong-architecture
  records. A foreign-database root link such as Debian's `lib -> usr/lib` is
  allowed only when its redirected database has no conflicting evidence;
  other foreign links and links on the active database path fail closed.
  Inspection is bounded (8 MiB metadata, 2 GiB decoded bytes and 100,000
  members per layer, 300 seconds overall) and never extracts base files.
  Thus the CLI's automatic selection, `BuildConfig`'s `python:3.11-slim`
  default, and Aspire's `python:3.12-slim --include-deps` invocation remain
  supported when the pulled image supplies valid package evidence.
  If evidence is unavailable, explicitly select a mapped release, for example
  `--base-image python:3.11-slim-bookworm`, or provide supported libc metadata
  in the base image config. Application `--env` values are not base metadata.
  Inferred `PYTHON_LIBC` is confined to a staging config copy, not added to
  the final image environment. No distribution is silently substituted.
  When both a codename and `PYTHON_LIBC` are present they must
  name the same family, and the lower version wins. All digest references, including
  `python:3.11-slim@sha256:...`, require supported `PYTHON_LIBC` metadata:
  the digest is fetched without verifying that it matches any supplied tag.
  Local image names/annotations also cannot establish libc. Adding a tag to a
  digest does not make it safe; use an image config with supported metadata
  or a tag-only registry pull. Unsupported metadata always fails, as does
  metadata conflicting with a verified tag-only pull.
  Digest and unverified local sources also require explicit
  `PYTHON_IMPLEMENTATION=CPython` and `PYTHON_VERSION`; claimed names do not
  establish the Python ABI. These metadata checks apply to lockfile,
  requirements and virtualenv staging alike.

  Environment markers in the requirements file and in transitive
  `Requires-Dist` metadata are evaluated for the target (`linux`, the target
  machine, CPython and the base image's Python version), not the build host.
  Markers on `platform_release` or `platform_version`, and on
  `python_full_version` or `implementation_version` when the base image does not declare a full
  `PYTHON_VERSION`, cannot be known in advance and fail the build. A virtualenv
  cannot be re-resolved, so its closure is verified for each target instead.
  Requirements-file and pyproject roots and installed `Requires-Dist` metadata
  are checked for missing packages, version mismatches, and requested extras;
  `Requires-Python` and requirements constraint files are also checked. Every
  installed `.dist-info` needs valid `METADATA` with a supported
  `Metadata-Version`. Direct URLs, egg distributions, unknown markers, and
  patch-dependent `Requires-Python` without a full `PYTHON_VERSION` fail.
  Virtualenvs do not record selected extras or groups. An extra or group
  counts as not requested only when it is missing a requirement that the
  venv's creator host provably would have installed. Only facts the venv
  establishes are used: CPython, the venv's Python minor version when known,
  and the OS family from the layout (`lib/pythonX.Y/site-packages` with a
  POSIX `pyvenv.cfg` `home` is non-Windows; MSYS2 CPython is Windows with that
  layout; `Lib/site-packages` is Windows). Markers on any other host value,
  such as `platform_machine` or a specific non-Windows `sys_platform`, are
  unknown rather than assumed, so a requirement like
  `fast; extra == "speed" and platform_machine != "armv7l"` cannot rule the
  extra out. Otherwise, if its target requirements are not satisfied,
  verification fails rather than guessing; install the extra into the venv or
  use a requirements file instead.
  Direct URL installation metadata is rejected because it can contain
  credentials. Host-only packages remain in the image, and loose modules
  without package metadata are copied unverified. `setup.py`, `setup.cfg`,
  `Pipfile`, file-based dynamic dependencies, and Poetry, PDM, Hatch,
  setuptools or Flit tables mentioning host markers fail, as do unreadable
  dynamic dependencies. Unmarked declarations in those unparsed sources are
  not verified. Use a requirements file when a virtualenv cannot be verified.

  Private indexes can authenticate through `PIP_INDEX_URL`, a pip config file,
  `.netrc`, keyring (`PIP_KEYRING_PROVIDER=import` or `subprocess`) or `${VAR}`
  placeholders in the requirements file, including in URL paths. Literal
  credentials in requirements files (URL userinfo, secret-like query values
  and recognized URL path tokens) are rejected, and host pip settings that
  could change target selection (for example `PIP_PLATFORM` or
  `PIP_NO_BINARY`) are ignored; see
  [Private package indexes](docs/AUTHENTICATION.md#private-package-indexes).
- `--requirements FILE` — Install this requirements file (`[build]
  requirements-file`). A requirements file that is not fully pinned with
  `==` versions and `--hash` values logs a warning that the dependency layer
  is not reproducible; generate one with `pip-compile --generate-hashes` or use
  a lockfile.
- `--lockfile FILE` — Stage dependencies from `poetry.lock`, `Pipfile.lock`,
  `pdm.lock`, or `uv.lock` (`[build] lockfile`). `--no-lockfile`
  (`use-lockfile = false`) ignores auto-detected lockfiles.
- `--extra NAME` — Also stage the project's `NAME` optional-dependency extra
  from `uv.lock` (`[build] root-extras = ["NAME"]`). Repeat it to select
  several extras; CLI values replace the TOML list, and `--no-extras` clears
  it. Requires `--include-deps`. See [root extras](#uv-root-extras).
- `--strip-type-stubs` — Opt in (`[build] strip-type-stubs = true`) to drop
  typing-only files from the dependency layer. Off by default; the default
  layer is unchanged. It deletes every staged `*.pyi` file and removes
  stub-only distributions (canonical names `types-*` or `*-stubs`) with their
  `.dist-info`, rewrites each affected `RECORD`, and leaves them out of the
  SBOM. A stub-named distribution is removed only if its `RECORD` lists
  nothing but `.pyi`, `py.typed`, `*-stubs/METADATA.toml` and its own
  metadata; one that also ships runtime code (for example `django-stubs`
  with its mypy plugin) is kept, minus its `.pyi` files. Files also listed by
  a retained distribution are preserved. A malformed `RECORD`, a stub
  distribution without a `RECORD`, or any `RECORD` path outside
  site-packages fails the build before anything is changed. The only outside
  entries accepted are virtualenv launchers in retained distributions,
  including stub-named packages with runtime files
  (`../../Scripts/<name>` or `../../../bin/<name>`, not `.pyi`); they are never
  deleted and stay byte-identical in the rewritten `RECORD`.
  Identical inputs still give
  identical layer digests. Leave it off if a dependency reads `.pyi` files
  at runtime; there are no per-package exceptions.
- **Conda**: name-only detection recognizes `environment.yml`, `environment.yaml`,
  `conda-lock.yml`, and `conda-meta/` directories in the context. With
  `--include-deps`, Conda-only inputs fail explicitly (also in dry-run); a
  selected lockfile or pip requirements file is used with a warning that
  Conda inputs and Conda-only packages are ignored. Without `--include-deps`,
  ordinary Conda projects still build application-only images. Host Conda
  prefixes are never copied, even with explicit includes or
  `--no-default-excludes`; a context inside a Conda prefix requires a source-only
  context instead. See the [export workaround](docs/local-development.md#conda-projects).
  Full Conda staging is deferred to [#187](https://github.com/spboyer/pycontainer-build/issues/187).

**Image signing:** `--sign --sign-provider cosign|notation` requires `--push`
and an independently configured signer. The registry must accept publication
by digest. The image manifest, or the top-level multi-platform image index, is
verified, signed, and its signature verified by the same provider and trust
configuration (`--sign-verify-key`, or the keyless certificate identity and
issuer, or a strict Notation trust policy) before tags are written. See the
[signing guide](docs/image-signing.md) for keys, OIDC, verification, limitations
and real-registry test prerequisites.

**Provenance:** `--provenance` writes `dist/image/provenance.intoto.json`;
`--provenance-require-complete` fails before tags are written if any evidence
is unavailable; `--attest-provenance` (with cosign signing) attaches and
verifies it before tags move. `pycontainer verify-provenance` checks it later.
See the [provenance guide](docs/provenance.md) for the trust model.

**Lockfiles**: With `--include-deps`, the dependency source is chosen in this
order: `--lockfile`, then `--requirements`, then a single lockfile at the
context root, then a venv, then `requirements.txt`. Explicit `--lockfile` and
`--requirements` are mutually exclusive. More than one root lockfile is an
error until you choose one. No locking tool is needed at build time, and none
is added as a dependency:

1. The lock is checked against its manifest (`pyproject.toml` or `Pipfile`):
   Poetry and PDM content hashes, the Pipfile hash, or uv's recorded
   requirements. A stale lock fails; run `poetry lock`, `pipenv lock`,
   `pdm lock`, or `uv lock` and rebuild.
2. Root and recorded transitive markers are evaluated for each target image,
   not the build host, so platform and Python forks select the container's
   dependencies. The base image must expose a full `PYTHON_VERSION=X.Y.Z`.
3. The exact locked versions and their recorded hashes are installed with
   `pip --no-deps --require-hashes` as target wheels and included in the SBOM.
   Pip does not resolve transitive dependencies in this mode: the lock must
   record the complete target graph and a matching wheel hash for each target.

PDM locks require `static_urls`. Each locked wheel must record a
plain HTTPS artifact URL and hash, so the builder installs that exact origin
rather than resolving the filename through one index. Credential-bearing URLs,
queries, fragments, placeholders and redirects are rejected. Private artifact
hosts that require injected credentials, headers or cookies are unsupported in
static-URL mode. Signed or expiring query URLs are also rejected; use a stable
public artifact URL. Filename-only PDM locks fail closed; the opt-out was removed in v0.6.0. Remove the former
`--allow-pdm-filename-only` option or `allow_pdm_filename_only` setting (even
when false), then relock with `pdm lock -S static_urls`.

The build context must be writable: temporary `.pycontainer-lockfile-*`
directories hold generated requirements, are excluded from images, and are
removed after staging.

The lockfile's project manifest must resolve inside the build context. Symlinks
to files within the context are supported; dangling or external links are
rejected. Path checks do not protect against concurrent filesystem changes.

`--dry-run` checks lockfile selection and locally verifiable freshness
without pulling the base image. Target markers (including uv marker
freshness), Python compatibility and wheel availability are checked during
the build, not the dry run. For history grouping, the dry run also checks
Git evidence; target-specific group assignments are made during the build.

Only the default/main dependencies are staged by default; dev groups and
project extras are not. Supported formats: Poetry lock-version 2.1+, Pipenv pipfile-spec 6,
PDM lock_version 4 with `inherit_metadata` (Python-only targets), and uv lock
version 1 for a single project. Git, path, URL, and editable packages, uv
workspaces, sources, overrides and constraints fail with
an explicit error rather than falling back to an unconstrained install.
PDM locks with the `static_urls` strategy install each selected package only
from a target-compatible wheel at its recorded URL (#59, partial support).
Every file entry must record exactly a `url` and `hash`; each URL must be
plain HTTPS whose last path segment is the artifact filename, with no
credentials, `${VARIABLE}` placeholders, query or fragment. The builder picks
the most specific wheel for the target's tags, downloads it without following
redirects or trying any other source, verifies the locked hash in host temp
space and installs it by name and version from that private wheelhouse with
`--isolated --no-deps --require-hashes --no-index`. `PIP_*` settings, pip
config files and other indexes cannot substitute an artifact. HTTP(S) proxy
environment variables are honored for the download because TLS and the
hash still verify the bytes. Unsupported and rejected:
authenticated or signed URLs, redirects, packages that record only sdists
(source builds), package-level `url` (direct references), `url` entries without
the `static_urls` strategy, and mixed locks that combine `url` and `file`
entries. These checks also apply to inactive groups. Diagnostics never echo a
URL. Static locks are dependency-layer cache eligible; their recorded artifact
URLs and hashes are part of the cache key (see below). Only synthetic
static locks have been tested; no real PDM-generated static fixture or
container runtime evidence exists for this path yet.

<a id="uv-root-extras"></a>
**uv root extras**: `--extra NAME` (or `[build] root-extras`) adds the
project's own `[project.optional-dependencies]` extras to a `uv.lock`
selection. Names are canonicalized per PEP 685 (`Web_API` selects `web-api`),
deduplicated and sorted. The selected extras' locked edges are followed for
each target image, evaluating root and transitive markers (including
`extra == ...` markers) for that target, and their manifest requirements are
added to the post-install metadata verification roots. The dependency-cache
key includes the selected extras; builds without extras keep their existing
keys. The following fail explicitly instead of installing a broader or
narrower set:

- extras with Poetry, Pipenv or PDM locks, or with a requirements-file,
  virtualenv or `requirements.txt` source (checked before the base image is
  pulled, including in `--dry-run`);
- an unknown extra (the error lists the declared extras), dynamic
  `optional-dependencies`, or two declared extras that canonicalize to the
  same name;
- a stale lock, or a lock in which a selected extra's own root edges do not
  lock a matching version (and the requested dependency extras) of each of
  that extra's requirements for the target. A matching package reached only
  through another dependency or another extra does not satisfy it.

Extras of dependencies are taken from the lock as recorded. Dependency groups,
`--all-extras`, build isolation ([#22](https://github.com/spboyer/pycontainer-build/issues/22))
and native compilation are not part of this option.
PDM and uv projects with dynamic dependencies are unsupported. Poetry dynamic
dependencies must be declared in `tool.poetry.dependencies`.
Poetry's Python and dependency ranges support PEP 440 constraints, exact
versions, wildcards, and single caret or tilde constraints; other
Poetry-specific combinations are rejected. Applicable Poetry root and
recorded transitive dependencies, including requested extras, must be present
at compatible locked versions. uv extras without recorded dependencies are
treated as empty, consistent with uv.
Pipenv roots and PDM roots and recorded edges must be present at compatible
locked versions. For all four formats, staged wheel dependency metadata is
checked for target-compatible transitive versions, markers and requested
extras before creating a layer. Each wheel needs valid metadata in its matching
`.dist-info` directory, limited to 1 MiB. This cannot detect dependencies
omitted from the wheels' own metadata.
uv registry URLs must match the current `[[tool.uv.index]]` declarations
or the implicit PyPI index; settings from `uv.toml` and legacy index options
are not supported. Limited-resolution uv locks are accepted only when their
recorded supported markers match the configured environments after supported
normalization and include the target; unverifiable marker equivalence and
unknown target marker values fail explicitly. Normalization supports
`python_version >= 'X.Y'` and `python_version < 'X.Y'` bounds; other
unrecognized equivalences are rejected even if they are logically equal.
Each package is installed only from the index its lock records, one pip run
per index with `--isolated` and every `PIP_*` variable and pip config file
ignored, so `PIP_INDEX_URL`, `pip.conf`, `--find-links` wheelhouses or another
index serving the same hash cannot substitute an artifact. Per-package sources
come from uv `source.registry`, Poetry `source` (none means PyPI, which must
then be an enabled Poetry source) and Pipenv `index` (unset means Pipenv's
first source; `install_search_all_sources` fails closed). PDM `static_urls`
locks record each artifact's URL, so recorded URLs are authoritative: PDM
sources, `pdm.toml` `[pypi]` settings and user or global PDM index settings
(`pdm config pypi.url`, `PDM_PYPI_URL`) do not select artifacts. To build
through a mirror, relock against the mirror so the lock records its URLs.
For the other lock formats, the recorded index is
trusted for the files its pages link to (PyPI serves them from
files.pythonhosted.org), and hashes verify the bytes. Recorded indexes must
use HTTPS; plain HTTP is accepted only for loopback hosts, because pip may
send netrc credentials. Index credentials must
be `${VARIABLE}` placeholders in the URL's credentials or query values (never
its host or path, which fix the source) over HTTPS, or netrc, never literal
secrets; proxy and CA bundle variables such as
`HTTPS_PROXY` and `SSL_CERT_FILE` still apply. Plain requirements files keep
normal pip behavior, including your pip configuration.

**Grouped dependency layers (experimental)**: The default remains one
dependency layer. With `--include-deps`, select `explicit` or `history` to
partition the target-selected installation into stable and frequent
layers, followed by the application layer:

```bash
pycontainer build --include-deps --dependency-layer-strategy explicit \
  --stable-dependency numpy --frequent-dependency my-package
```

```toml
[build]
include-deps = true
dependency-layer-strategy = "explicit"
stable-dependencies = ["numpy"]
frequent-dependencies = ["my-package"]
```

CLI assignments are repeatable and replace the corresponding TOML list.
Names are Python distribution names, normalized for comparison. In `explicit`
mode, unassigned packages, including shared transitive dependencies, belong to
the frequent group. Each installed distribution belongs to exactly one group.
Explicit assignments override history. A group with no packages produces no
layer.

The `history` strategy examines up to 20 first-parent commits that changed
the selected lockfile; `--dependency-history-ref REF` selects a commit or ref instead of
`HEAD`. It prints the resolved commit, evidence, and assignment reasons.
For each historical snapshot, the lock graph is evaluated for the target
environment, including markers and requested dependency extras. Packages with
changed or missing target versions are frequent; consistently present,
unchanged versions are stable. A snapshot that cannot identify a valid target
graph fails explicitly. Git must be available, the lock must be tracked and
unmodified without `assume-unchanged` or `skip-worktree` flags, the repository
must not be shallow or partial, and at least two distinct lock snapshots must
be available. Missing evidence is an error, not an inferred classification.

Explicit grouping supports uv, Poetry, Pipenv, PDM `static_urls`, requirements
and compatible pure-Python virtualenv installations. History supports all four
lock formats; Poetry, Pipenv and PDM additionally require clean, tracked
manifests, and validate each historical lock against its historical manifest.
Requirements and virtualenv history fail explicitly: their resolver inputs or
installed files do not establish a historical target closure. Filename-only
PDM locks remain unsupported. Grouping stages the selected graph
once, verifies distribution file ownership, and rejects collisions or unowned
files. The application cannot overwrite the reserved `<workdir>/.python`
directory. Namespace packages, console scripts, metadata and SBOM inventory
remain part of the selected installation. Virtualenvs must carry complete
wheel metadata and RECORD ownership; external launcher RECORD entries are
removed and console scripts regenerated, as for wheel staging.

A complete verified group-cache hit skips pip and package-index requests.
The cache keys include the full manifest roots and extras, target environment,
type-stub setting, grouping policy, and recorded artifact filenames, URLs and
hashes (including PDM `static_urls`); credentialed, query-bearing, and proxy sources remain
explicit cache misses. When the lock changes, the full selection is staged and
its wheel closure is verified again. An unchanged group may reuse its cached
layer when the full roots are unchanged, and an unchanged layer digest can
still reuse a registry blob. Requirements always stage once before partitioning;
hash-pinned inputs can reuse verified layer blobs after staging, but changing
requirements conservatively invalidates their local group keys. Virtualenvs
are restaged and are not dependency-cache eligible. No startup or network
transfer performance is implied by matching layer digests.
`--strip-type-stubs` applies before grouping, and
`--squash` can flatten the grouped and application layers, at the cost of
layer-level reuse. Grouping does not add build-time/dev dependency or
project-extra selection ([#25](https://github.com/spboyer/pycontainer-build/issues/25)).

### Local base images

`--base-image` (and `base_image` in `[build]`) can read a base image from disk
without a registry, credentials, or a Docker daemon:

```bash
# OCI image layout (for example `skopeo copy docker://python:3.11-slim oci:base:3.11-slim`)
pycontainer build --tag app:v1 --base-image oci:./base:3.11-slim
pycontainer build --tag app:v1 --base-image oci:./base@sha256:<manifest-digest>

# A previous pycontainer output is itself an OCI layout
pycontainer build --tag app:v2 --base-image oci:./dist/image:app:v1 --output ./dist/v2

# Uncompressed `docker save` archive (legacy and Docker 25+ formats)
pycontainer build --tag app:v1 --base-image docker-archive:./python.tar:python:3.11-slim
```

- `oci:<path>[:<ref>]` selects an index entry whose
  `org.opencontainers.image.ref.name` or `io.containerd.image.name` annotation
  exactly matches `<ref>` (or `@sha256:<digest>`). For a single-entry index,
  either annotation on the index itself can also identify the entry. The
  reference may be omitted when the layout holds one image, or a set of images
  that all carry platform metadata. Nested image indexes use the same exact
  OS/architecture/variant selection as registry pulls.
- `docker-archive:<path>[:<repo-tag>]` selects a `manifest.json` entry by
  `RepoTags`, normalized like registry references (`python:3.11-slim` matches
  `docker.io/library/python:3.11-slim`). The tag may be omitted when the archive
  holds one image.
- The path ends at the first `:` after an optional Windows drive prefix, so
  paths containing `:` are not supported. Relative paths resolve against the
  current directory, and the source must not overlap `--output`.
- Every blob is checked against its digest and size, and every base layer is
  checked against its config `rootfs.diff_ids` (`tar`, `tar+gzip`; `tar+zstd`
  needs Python 3.14+). Unknown layer media types, layers labeled as plain
  `tar` whose bytes are compressed or not a tar stream, unsafe or duplicate
  archive members, sparse members, symlinked OCI layout blobs, archive links
  that escape the archive, and
  more than 100,000 members, 1,000 layers or 16 MiB of metadata are rejected.
  Each OCI index, including nested indexes, is limited to 1,000 entries.
  Layers are limited to 64 GiB (including decompressed content); Docker archive
  member sizes are checked before any selected image blobs are staged.
- Compressed outer archives (`docker save | gzip`) and `oci-archive:` tarballs
  are not supported; extract or decompress them first.
- OCI annotations and Docker archive tags do not establish an image's Python
  ABI or libc. For `--include-deps`, local images must set
  `PYTHON_IMPLEMENTATION=CPython`, `PYTHON_VERSION`, and either
  `PYTHON_LIBC=glibc-2.N` (N 17-99) or `PYTHON_LIBC=musl-1.N` (N 1-99)
  in their image config,
  even if their name claims to be an official Python image. These settings are
  not required when dependency staging is disabled.

### Inspecting images

`pycontainer inspect` reads a local OCI layout or `docker save` archive without
a registry, credentials, or a Docker daemon and reports what each layer adds,
changes, and removes:

```bash
pycontainer inspect dist/image                         # pycontainer output
pycontainer inspect oci:./base:3.11-slim --files       # every layer's entries
pycontainer inspect oci:./base --platform linux/arm64 --layer 3
pycontainer inspect docker-archive:./app.tar --diff 2 5 # compare filesystem states
pycontainer inspect dist/image --json                   # machine-readable report
```

The report lists each layer's compressed and uncompressed size, member count and
added/modified/deleted paths, the final filesystem totals, and observations:
content shadowed by later deletions or replacements, duplicate files, Python
bytecode, pip and APT caches, VCS metadata, and the largest files. Observation
sizes are uncompressed tar-header sizes, not measured registry or disk savings.
Inspection verifies every layer's DiffID and fails with an explicit error,
never a partial report, on unsafe paths, entries beneath symlinks, malformed or
mislabeled layers, or an ambiguous multi-platform index without `--platform`.
It does not start the image; use the opt-in runtime check for that. See
[Image inspection](docs/inspection.md).

### Previewing a build

`pycontainer preview` compares the image a build *would* produce with an
existing image, without building, caching, or running anything. Name the
baseline explicitly; local baselines are read offline, and a registry image
requires the `docker://` prefix:

```bash
pycontainer preview --baseline dist/image                        # last local build
pycontainer preview --baseline docker-archive:./app.tar:app:v1 --json
pycontainer preview --baseline docker://ghcr.io/me/app:v1 --base-image python:3.12-slim
```

It accepts planning flags from `build`, including `--config`, `--build-arg`,
`--base-image`, `--context`, `--include`, `--exclude`, `--include-deps`,
`--squash`, and a single `--platform`; see `pycontainer preview --help`.
Python-version matrix configurations require a separate single-version
configuration for previewing each image.
The report compares the base, dependency and application components, files,
and image settings. Anything the evidence cannot establish is `unknown`,
never unchanged, and environment values are redacted. Squashed dependency
layers, mirrored registry bases, and bases with required trust policies cannot
be determined. File changes without exact provenance are marked `inferred`.
Baseline and project reads are size-bounded; see [Build preview](docs/preview.md)
for provenance, redaction and accuracy limits.

### Base image trust

Registry signature verification is **opt-in**. Configure
`[build.base_image_trust]` to require Cosign or the supported strict Notation
subset for one exact repository. Verification is bound to the resolved digest
before base-image config or layer downloads; a required policy rejects local
OCI and Docker archives. A dry run validates the policy's shape but does not
verify an image. The Notation subset supports single-signer COSE_Sign1 and
flattened JWS. Signature discovery uses pycontainer's registry credentials;
verifiers receive only an isolated local layout and never registry
credentials. Unsupported signature forms fail closed. No hosted private
registry or registry-hosted post-expiry signature has been exercised.

See [Base image trust](docs/base-image-trust.md) for configuration, verifier
and trust-material setup, limitations, and opt-in real-provider checks.

**Context Selection**:
- `--include PATH` — Include a context-root-relative file or directory; repeat to select multiple paths instead of automatic discovery
- `--exclude PATH` — Exclude a context-root-relative path or glob; repeat to add exclusions
- Default exclusions prune VCS metadata, virtual environments, generated output/cache directories, and test/fixture files and directories before scanning
- `--no-default-excludes` disables those defaults; use it only when those files are intentionally part of the image

The same options are available in `[build]` as `include-paths`, `exclude-paths`,
and `exclude-defaults`. Include paths are relative to the build context and
overlapping paths are deduplicated. For example:

```toml
[build]
include-paths = ["src", "pyproject.toml"]
exclude-paths = ["src/generated", "fixtures/**"]
exclude-defaults = true
```

Context traversal never follows directory symlinks or Windows junctions. A
linked include root (including auto-detected `src`, `app` or a virtualenv)
fails the build; nested directory links are skipped. A selected file symlink
must use a relative target that resolves to an existing file inside the
context and that is itself selected (exclusions win); it is stored as a link
with `/` separators. A target may climb with leading `..` components, but not
above the context root, and may not use `..` after descending into a directory.
Absolute, dangling, cyclic, out-of-context and unselected-target file links
fail the build. A context directory that is itself a symlink is still
supported. These checks are not a defense against the context changing during
a build, and they do not cover explicitly named inputs such as requirements or
manifest files.

**Caching Options**:
- `--no-cache` — Disable local caching and remote imports; exports remain enabled
- `--cache-dir PATH` — Custom cache directory (default: `~/.pycontainer/cache`)
- `--cache-from type=registry,ref=REGISTRY/REPO` — Import the application
  layer from a registry cache repository (disabled by `--no-cache`)
- `--cache-to type=registry,ref=REGISTRY/REPO` — Export the application layer
  to a registry cache repository

**Registry remote cache (experimental)**: only the application layer is
shared; the dependency layer and base image are not cached remotely. Records
are OCI artifacts tagged `app-<key>` in the cache repository, where the key is
a SHA-256 over the record schema, layer format, tar settings, builder Python
version, and the same file identity used by the local cache (file content,
relative paths, modes, hard-link topology, workdir, reproducibility and a
namespace for expanded configuration). Storage paths and unused build
arguments do not affect that namespace. Python-version matrix builds use the
same cache repository but retain a separate record for each version's resolved
configuration.
Remote caching requires reproducible builds. The same settings
are available in `[build]` as `cache-from` and `cache-to`; `ref` must not include
a tag or digest. Only
`type=registry` is supported; S3, Azure Blob and GCS backends are tracked in
#61 and #34.

Trust boundary: a digest proves that a blob was not altered in transit, not
who produced it. Every principal with push access to the cache repository is a
trusted writer whose layers are copied verbatim into your images. Use a
dedicated cache repository that only trusted CI jobs can push to, and give
pull-request or fork builds pull-only access. Records are not signed.

Cache authentication uses host-scoped Docker configuration, `GITHUB_TOKEN`
for GHCR, or Azure CLI credentials for ACR. It ignores `REGISTRY_TOKEN`,
`REGISTRY_USERNAME` and `REGISTRY_PASSWORD`, even when the cache and image
registry are the same, because these environment variables do not identify
their intended host. Image-push credentials and CLI username/password values
are not reused for caching. Configure the cache registry in
`~/.docker/config.json` or use its host-specific provider. Cache connections
also honor `--registry-ca-file` and exact-host `--insecure-registry` settings;
the latter warns and permits HTTP credentials only for loopback hosts.

Import is best-effort: a missing record is a quiet miss, and an invalid record,
integrity failure, auth or network error logs a warning and rebuilds the layer
locally. Export errors fail the build: missing or malformed records may be
replaced, but registry-read, size-limit and digest failures during the initial
record lookup abort before any registry writes. Manifests and configs are
size-bounded, layers are limited to 4 GiB and verified by digest and size,
credentials come from the cache registry's own provider, and control-plane
redirects strip `Authorization` across origins. Redirected blob storage
receives no registry credentials. A registry can direct credential exchange
to its advertised token service, so trust both the cache registry and its
token service. Every blob redirect hop must contain no URL credentials and
use HTTPS; the only exception is an exact-host `--insecure-registry`
redirecting over HTTP to its own origin.
When remote caching is enabled, generated and cached tars are checked against
the original source identity and sources are rechecked, including files
selected by active conditional rules; mismatched cached layers are rebuilt.
Export verifies
blob presence even when the tag is current, then uploads any missing blobs
before publishing a new tag. Identical concurrent writers produce identical
records; differing tag publications are last-write-wins. An interrupted export
leaves untagged blobs that readers never see. Some registries may reject the
custom artifact and config media types.

```bash
pycontainer build --tag myapp:ci --push \
  --cache-from type=registry,ref=ghcr.io/org/myapp-cache \
  --cache-to type=registry,ref=ghcr.io/org/myapp-cache
```

**Local Build History**:

```bash
pycontainer build --record-history
pycontainer history list
pycontainer history clear
```

History is disabled by default. It records only a random run ID, UTC start
time, outcome, and timings, never build configuration or error text. Use
`--history-dir PATH` to select a directory outside the build context and OCI
output; specifying a directory alone does not enable recording. For a build
configured with `record-history = true`, `--no-record-history` disables it.
See the [build history guide](docs/build-history.md) for retention, privacy,
error handling, and custom-directory inspection.

**Production Features**:
- `--config FILE` — Load settings from `pycontainer.toml`
- `--label KEY=VALUE` — Set an image-config label; repeat to add labels
- `--manifest-annotation KEY=VALUE` — Set an image-manifest annotation; repeat to add annotations
- `--index-annotation KEY=VALUE` — Set a local layout-index annotation; repeat to add annotations
- `--release-notes FILE` — Embed a UTF-8 release notes file (at most 8 KiB after
  line endings become LF) in the `io.github.spboyer.pycontainer.release-notes`
  label; `--release-notes-label KEY` selects another key
- `--sbom [FORMAT]` — Generate an SBOM (defaults to `spdx`; accepts `spdx` or `cyclonedx`)
- `--platform PLATFORM` — Target platform (`os/architecture[/variant]`, e.g.,
  `linux/arm64` or `linux/arm/v7`), or a comma-separated subset of
  `linux/amd64,linux/arm64,linux/arm/v7` to build an OCI image index.
  Windows targets (any `windows/...` case or architecture) are rejected; see
  [Current Limitations](README.md#-current-limitations)
- `--stop-signal SIGNAL` — Image `StopSignal`, as a canonical Linux name such
  as `SIGTERM`, `SIGINT` or `SIGRTMIN+3`
- `--volume PATH` — Declare an image volume (repeatable; absolute Linux path)
- `--image-user USER[:GROUP]` — Image `User` (see [Process identity](#process-identity));
  `--image-user ""` inherits the base value. `--user` remains an abbreviation
  of the registry `--username` option
- `--verbose` / `-v` — Detailed build progress
- `--dry-run` — Preview build without creating artifacts. With `--push`, print
  the resolved push targets (with configured values redacted) without
  requiring credentials or contacting a registry
- `--no-reproducible` — Disable deterministic builds
- `--analyze-layers` — Write `layer-analysis.json` with per-layer sizes,
  repeated content and predicted squash savings
- `--debug-stages[=on-failure|always]` — Report copy-only stage resolution,
  copy selection and final-layout milestones; the bare flag means
  `on-failure`. `--debug-dir PATH` writes `PATH/stage-report.json`. TTYs offer a
  metadata-only browser with no shell, execution, resume, or file contents; see
  [debugging stages](docs/multi-stage.md#debugging-stages)
- `--squash` — Opt in to merging the layers pycontainer creates (dependencies
  and application) into one layer; base-image layers are never squashed

The default layout is unchanged unless `--squash` is given. Squashing
preserves overlay semantics (whiteouts, opaque directories, links, metadata)
or fails explicitly, but it usually saves little space for pycontainer's own
layers and gives up layer-level cache reuse between the dependency and
application layers. See [Layer analysis and squashing](docs/layer-squashing.md)
before enabling it.

Labels inherit from the base image; their precedence is CLI, configuration
file, detected framework, then base image. Manifest and index annotations are
separate from labels and are not inherited from the base. For a single-image
build, index annotations are in the local `index.json`; registry pushes publish
the image manifest, not that layout index. Metadata is visible to image
consumers and registries: **do not put secrets in labels or annotations**.
See [metadata configuration and integration details](docs/metadata.md).

**Registry Transport** (see [docs/REGISTRY_PUSH.md](docs/REGISTRY_PUSH.md#insecure-http-registries-and-custom-cas)):
- `--insecure-registry HOST[:PORT]` — Use plain HTTP for exactly this registry
  (repeatable; `[build] insecure-registries = [...]`). Each build that uses
  one logs a warning. Credentials are sent over HTTP only to loopback hosts
  (`localhost`, `127.0.0.0/8`, `::1`); any other HTTP registry must be
  anonymous.
- `--registry-ca-file PATH` — Trust an additional PEM CA bundle for registry
  HTTPS (`[build] registry-ca-file`). Certificate verification always stays on;
  there is no option to skip it.
- `--registry-mirror UPSTREAM=MIRROR` — Pull base images through `MIRROR`
  before `UPSTREAM` (repeatable, tried in order; `[build.registry_mirrors]`).
  Pushes never use mirrors, and mirrors never receive upstream credentials.
  See [base-image registry mirrors](docs/REGISTRY_PUSH.md#base-image-registry-mirrors).

Registry connections are direct: environment/system proxy settings are ignored.
URLs containing embedded credentials are rejected; use the credential providers
or authentication flags instead.

SBOMs are sidecar files: their UTC timestamps and UUID document identifiers are
new for each generation, even when the OCI image build is reproducible. They do
not affect the image manifest digest. Inventory contains Python distributions
staged by pycontainer, not host packages, uninstalled requirements, or packages
inside the base image.

The cache automatically:
- Reuses unchanged layers across builds (content-addressable by SHA256)
- Invalidates when file contents, relative paths, permission bits, the
  workdir or reproducibility settings change (mtime is ignored for
  reproducible builds)
- Invalidates when hardlinks between selected files are added or removed;
  the key records context-relative link targets, not inode numbers
- Evicts old entries using LRU when size limit reached (default: 5GB)

**Dependency layer reuse.** A whole staged dependency layer is reused only when
its complete target closure is provably hash-pinned: a lockfile selection
(including PDM `static_urls` locks, whose recorded artifact URLs and hashes are
part of the key), or
requirements (including nested `-r`/`-c` files) where every requirement is
`==`-pinned with `--hash`. A hit runs no pip install and makes no index requests,
and yields the same layer digest, DiffID and SBOM inventory as a fresh build.
The key covers requirement/constraint/find-links content, target platform,
pip target/ABI/libc tags, the installer's target marker environment, locked
manifest roots and extras from the same snapshot used for package selection,
the backend used for closure verification, Python version and implementation,
workdir, type-stub stripping, pip version, the installer backend and sanitized index and find-links
identities, including their exact paths. Plain
requirements also key allowlisted ambient pip settings, read locally through
pip's configuration parser even on a hit; snapshots preserve file/environment
precedence with both pip 25's flat settings and pip 26's per-file settings.
Shadowed settings are still checked for unsafe sources. Locked installs are `--isolated`.
Index credentials and userinfo placeholders never enter cache metadata.
Anything that cannot be proven is
an explicit miss printed as
`Dependency layer cache miss: <reason>.`, including unpinned or unhashed
requirements, `-e`, `--no-deps`, direct-URL constraints, `file:` find-links,
virtualenv staging, `--no-reproducible`, unknown ambient pip settings, and any
index or find-links URL with userinfo, a credential-bearing path, query string
or fragment. Configured netrc credentials, client certificates and explicit
keyring providers also cause misses: authentication can route the same URL to
different feeds. Index URLs must use HTTP or HTTPS.
HTTP, HTTPS, all-protocol or system proxies also cause a miss unless
`NO_PROXY=*` bypasses them; a pip-configured proxy always causes a miss for
plain requirements. Proxies can route the same index to different feeds.
Plain requirements also miss for absolute includes, symlinked requirement
files, or local find-links paths that are absolute, symlinked, outside the
context, or contain directories or HTML. Local find-links from ambient pip
configuration, unsupported requirement encodings and ambiguous comments also
miss. Nonempty `PYTHON*` environment
variables such as `PYTHONPATH`, `PYTHONHOME` and `PYTHONUSERBASE` also cause
a miss for both lockfiles and plain requirements, except informational
Python-image version/bootstrap metadata; their values are never stored. Plain
requirements also miss when `PIP_CONFIG_FILE` is relative because pip runs in
the build context. On an eligible plain-requirements miss, the installer uses
private temporary copies of the keyed requirements, local find-links files,
pip settings and environment; the files are verified against the key before
use. Eligible locked installs also use the captured no-proxy environment.
Eligible installs disable netrc so credentials added after keying cannot change
their source.
Copies are limited to 512 MiB and 100,000 files, and failure to make or
verify them falls back to an uncached install. Temporary configuration can
contain credentials and is removed after staging. A hit reuses the artifacts
selected when the entry was stored. Avoid editing the build context while a
build runs: the snapshot protects cache identity, not all other image layers.

**Saving and restoring the cache (offline export/import):** the `--cache-dir`
directory (`index.json` plus `blobs/sha256/`) is self-contained and stores only
relative source paths, so it can be archived or saved by CI (for example with
`actions/cache`) and restored to a different absolute path and checkout
location. A restored cache produces cache hits and an identical OCI manifest,
config and layers. Partial restores are handled as follows:

- Blobs without `index.json`: a clean miss; the layer is rebuilt and indexed.
- `index.json` with missing or corrupt blobs: those entries are discarded and
  rebuilt.
- Malformed `index.json`: the build fails with `CacheIndexError`; delete the
  reported `index.json` (cached layers are rebuilt) or rerun with `--no-cache`.
- Concurrent builds may share a restored directory; index updates are locked.

Caches are portable between machines of the same OS, not across operating
systems: Windows reports source files as mode `0o666`, Linux checkouts as
`0o644`/`0o755`, and the mode is recorded in the layer, so a cache saved on
Windows misses on Linux (and vice versa) by design. Windows checkouts with
`core.autocrlf` also change file content. Key saved caches on the OS. Blobs
left without an index entry are not counted or evicted; delete the directory to
reclaim them. See [GitHub Actions](docs/github-actions.md#caching-application-layers).

### Python API

```python
from pycontainer.config import BuildConfig
from pycontainer.builder import ImageBuilder

config = BuildConfig(
    tag="myapp:latest",
    context_dir=".",
    base_image="python:3.11-slim",  # Optional: auto-detected if omitted
    include_deps=True,
    workdir="/app",
    env={"DEBUG": "false", "ENV": "production"},
    labels={"version": "1.0", "maintainer": "team@example.com"},
    manifest_annotations={"org.opencontainers.image.title": "myapp"},
    index_annotations={"org.opencontainers.image.description": "myapp layout"},
    include_paths=["src/", "lib/", "pyproject.toml"],
    exclude_paths=["src/generated", "fixtures/**"],
    entrypoint=["python", "-m", "myapp"],
    generate_sbom="spdx",  # or "cyclonedx"; True defaults to SPDX
    reproducible=True,
    verbose=True
)

builder = ImageBuilder(config)
builder.build()
```

### Configuration File (`pycontainer.toml`)

```toml
[build]
base_image = "python:3.11-slim"
workdir = "/app"
include_deps = true
reproducible = true
generate-sbom = "cyclonedx" # false disables; true or "spdx" selects SPDX
analyze-layers = false      # true writes layer-analysis.json
squash = false              # true merges builder-created layers only
release-notes-file = "CHANGELOG-1.0.0.md" # optional; relative to the context

[build.labels]
maintainer = "team@example.com"
version = "1.0.0"

[build.manifest_annotations]
"org.opencontainers.image.title" = "myapp"

[build.index_annotations]
"org.opencontainers.image.description" = "myapp layout"

[build.env]
PORT = "8080"
ENV = "production"
DEBUG = "false"

[registry]
url = "ghcr.io/myorg/myapp"
```

Explicit CLI options override `[build]` values; omitted options leave the file
values intact, and settings absent from both use `BuildConfig` defaults. Keys
in `[build]` may use hyphens or underscores. After overrides are applied,
unknown settings and values with the wrong TOML type are reported as
configuration errors.

#### Stop signal and volumes

`stop_signal` (`--stop-signal`) and `volumes` (`--volume`, repeatable) set the
OCI image config `StopSignal` and `Volumes` fields:

```toml
[build]
stop_signal = "SIGINT"
volumes = ["/data", "/var/cache/app"]
```

- When unset, the base image's `StopSignal` and `Volumes` are inherited
  unchanged. A configured `stop_signal` replaces the base value.
- Configured volumes are merged with the base volumes as a sorted,
  de-duplicated set, so the config digest is deterministic. Base volumes
  cannot be removed. `--volume` values replace (not extend) the file's list.
- Signals must be canonical Linux names (`SIGTERM`, not `term`, `15` or
  `sigterm`). Volume paths must be absolute, normalized Linux paths; `/`,
  relative paths, `.`/`..` segments, backslashes, trailing slashes and control
  characters are rejected.
- Volumes are image metadata only: pycontainer does not create mounts, and the
  container runtime decides how to back them. The stop signal is honored only by
  runtimes that read it, such as `docker stop`.
- These are config fields, not OCI labels; `labels` are unaffected.

#### Process identity

`user` (`--image-user`) sets the OCI image config `User` field:

```toml
[build]
user = "1000:1000"
```

- Accepted forms are the six OCI Linux forms: `user`, `uid`, `user:group`,
  `uid:gid`, `uid:group` and `user:gid`. Empty components, more than one `:`,
  surrounding whitespace and control or format characters are rejected before
  any cache, pull or output side effect. Error messages describe the defect
  without echoing the value.
- When `user` is unset or `""`, the base image's `User` is inherited verbatim
  (or omitted when the base has none). `--image-user` overrides the file value,
  and `--image-user ""` clears it so the base value is inherited.
- `--user` is still accepted as an abbreviation of the registry `--username`
  option; use `--image-user` for the image identity.
- Names are resolved by the container runtime inside the target image at run
  time (for example from `/etc/passwd`); pycontainer does not check that they
  exist. Specifying a group replaces the user's supplementary groups.
- This is image metadata only: pycontainer does not change file ownership,
  create users, enforce the identity or configure host/container UID or GID
  mappings. OCI `uidMappings`/`gidMappings` remain out of scope (#162, #51).

Opt-in runtime verification on Linux/WSL with Skopeo and a native
`linux/amd64` Docker daemon:
`PYTHONPATH=src timeout 600 python scripts/check_process_identity_runtime.py --evidence user-runtime.json`.
This builds and starts all six forms plus unset/empty inheritance against the
Debian Python base's `nobody`/`nogroup` accounts, checking actual process IDs
without a `docker run --user` override. It is not part of default pytest or
the release evidence gate; hermetic harness tests do not prove runtime behavior.
Same-repository pull requests also run it on the native `linux/amd64` runner in
`runtime-check.yml` and upload `process-identity-runtime-evidence`; `arm64` is
not exercised.

#### Health check (Docker metadata)

An optional `[build.healthcheck]` table (`[tool.pycontainer.healthcheck]` in
`pyproject.toml`) writes a Docker-compatible `Healthcheck` image-config object:

```toml
[build.healthcheck]
mode = "exec"                      # or "none" to disable an inherited check
command = ["/usr/local/bin/python", "/app/healthcheck.py"]
interval-ms = 30000                # optional; also timeout-ms, start-period-ms
retries = 3                        # optional
```

Without the table the base image's check is inherited unchanged; a configured
table replaces the base object entirely. Unspecified timings are omitted so the
runtime applies its defaults. The command runs without a shell and is not
interpolated. Invalid settings fail before any pull or output. This is Docker
Engine (Linux) metadata only; other runtimes and Kubernetes may ignore it. See
[health-check metadata](docs/health-checks.md).

`--config` also accepts a `pyproject.toml` whose settings live under
`[tool.pycontainer]` (with `[tool.pycontainer.env]` and
`[tool.pycontainer.labels]`), which is what `pycontainer import` generates.
The same keys, validation and CLI precedence apply. A file that defines both
`[build]` and `[tool.pycontainer]` is rejected rather than merged; keep exactly
one. A file passed explicitly that defines neither table (for example a
misspelled `[biuld]`) is an error, not a silent fall-back to defaults. Poetry-only keys such as `push` are reported as unknown by
`pycontainer build`; use `--push` instead. See
[Dockerfile import](docs/dockerfile-import.md).

```bash
pycontainer import Dockerfile --format toml > imported.toml
pycontainer import Dockerfile --strict --output pyproject.toml
```

TOML mode keeps the report on stderr. `--strict` rejects recorded warnings
before writing `--output`; it does not prove complete Dockerfile equivalence.

Optional `[build.security.kubernetes]` and `[build.security.oci]` tables
(`[tool.pycontainer.security.*]` in `pyproject.toml`) write deployment
fragments to `<output_dir>/security/` without changing the image. They are
not enforced by the image; see [runtime security
fragments](docs/security-fragments.md) for the schema, supported versions and
how to apply them.

Concurrent builds targeting the same output directory are rejected; use a
separate output directory or retry after the current build finishes.

### Python version matrix

`python -m pycontainer.cli build --python-version 3.11,3.12 --tag myapp:v1.2.3`
builds **separate images**, not an OCI index combining Python versions. Layouts
are written to `dist/image/py3.11` and `dist/image/py3.12`; `--output` changes
their parent directory. Each version can independently contain an architecture
index with `--platform linux/amd64,linux/arm64`.

Every explicit tag gets a `-pyX.Y` suffix. Unsuffixed explicit tags and aliases
from `--latest`/`--semver-tags` belong only to the first requested version, or
the version selected by `--default-python-version`. For example, the command
above gives both `v1.2.3-py3.11` and `v1.2.3-py3.12`, with `v1.2.3` on 3.11.
Version order is explicit; versions are not sorted or silently dropped.

Unpinned official `python:<minor>` bases are rewritten while preserving their
tag suffix (`python:3.11-slim` becomes `python:3.12-slim`). Custom, local,
digest-pinned and non-minor official bases require explicit mappings:

```toml
[build]
tag = "ghcr.io/myorg/myapp:v1.2.3"
python_versions = ["3.11", "3.12"]
default_python_version = "3.12"
platform = "linux/amd64,linux/arm64"
output_dir = "dist/image"
latest_tag = true
semver_tags = true

[build.python_matrix]
"3.11" = "ghcr.io/myorg/python-base:eleven"
"3.12" = "ghcr.io/myorg/python-base:twelve"
```

Each pulled base must provide the requested minor in `PYTHON_VERSION`; custom
bases must also declare `PYTHON_IMPLEMENTATION=CPython`. This is checked for
every architecture even without dependencies. Application environment
overrides and unverified tag names are not proof of the base's Python version.
Dependency staging retains the existing wheel-only/virtualenv compatibility
checks; a missing wheel fails that version rather than dropping it. Lockfile
markers and hashed wheels are selected independently for each Python version
and platform, using the base's full `PYTHON_VERSION`.

Matrix builds reject signing, provenance attestation and `build --validate`;
unsigned provenance (with single dependency layers) and separate `validate
image` checks work per layout.

With `--push`, **all versions build and pass integrity verification before any registry
publication**. Blobs and manifests/indexes publish by digest first, then all
version-specific tags, then default-version aliases. Generic registries cannot
atomically update multiple tags. A later failure may leave earlier tags moved
or uploaded untagged content behind; the command exits nonzero and reports
each operation as `confirmed`, `failed`, `unknown` or `unattempted`. A timeout
or ambiguous server outcome is not reported as success or unchanged. No tags
are deleted, rolled back, restored or automatically retry-overwritten, since
another writer may have changed them. Completed local version layouts may
remain after another version fails. Local output locks protect builds and
publication from other cooperating builders; remote tags are not locked.

### Validating configuration offline

`pycontainer validate config` resolves the effective build configuration the
same way `build` does (defaults, local Python detection, `[build]` or
`[tool.pycontainer]`, and CLI-over-file precedence) without building, pulling,
pushing, touching the cache or writing files:

```bash
pycontainer validate config                    # build defaults for the current directory
pycontainer validate config pycontainer.toml pyproject.toml --platform linux/arm64
pycontainer validate config -c pyproject.toml
```

It exits 0 when every configuration is valid and 2 for invalid settings,
missing files, files without a `[build]` or `[tool.pycontainer]` table,
conflicting tables or usage errors, and lists the registry,
dependency-resolution and runtime checks it did not perform. A passing
validation does not prove a build will succeed. See
[configuration validation](docs/validate-config.md).

### Validating images offline

`pycontainer validate image` verifies an existing OCI layout and reports
best-practice findings without a registry or container daemon. Use
`pycontainer build --validate --push` to run the same checks before publishing:

```bash
pycontainer validate image --output dist/image --format json
pycontainer validate image --tag myapp:latest --platform linux/arm64
pycontainer validate image --max-image-size-mb 500 --max-layer-size-mb 200
pycontainer build --config pycontainer.toml --validate --push
```

Each run reports the stored image size, largest layer and, during
`build --validate`, base versus application/dependency contributions. These
are stored blob sizes (base layers usually compressed, application layers
uncompressed tar), not network transfer or cache reuse. Optional thresholds, set with
the flags above or `max_image_size_mb` / `max_layer_size_mb` under
`[build.validate]`, warn as PCB006 and PCB007 only when exceeded.
CLI and TOML thresholds retain exact decimal precision; JSON reports them as
decimal strings (or `null` when unset), not rounded floats. Excessive precision
or magnitudes are rejected with exit 2; see the validation limits below.
`BuildConfig` JSON snapshots retain decimal thresholds as exact strings too;
an unoverridden TOML threshold must be a numeric literal, not a quoted string.

Validation exits 0 below the requested severity threshold, 1 for findings at or
above it, and 2 for usage, layout or integrity errors. Base-image provenance
is reported as unknown, not inferred from labels. See the
[image validation rules, suppression and limits](docs/validation.md).

`pycontainer build --write-listener-record listener.json` opts in to a
digest-bound JSON record of statically established listener claims (for
example a Gradio default or source-literal port, or an allowlisted port
environment variable name). Pass it explicitly to
`pycontainer validate image --listener-record listener.json` to compare the
claim with the exposed ports as advisory PCB014. A record is not
authenticated and is not proof that anything binds the port. With the flag, a
record path inside the build context is excluded from build inputs as that
one literal file, so the next build does not package it; see
[listener records](docs/validation.md#listener-records).

`pycontainer test --config tests.json` runs container-structure-test style
metadata, file existence and file content tests against the same OCI layout
offline; command tests are not supported. See
[structure tests](docs/structure-tests.md).

### Generating a configuration file

`pycontainer init` writes a `[build]` file offline from a template, or from an
explicitly invoked terminal wizard. It never prompts for credentials, never
contacts a registry or daemon, and never edits `pyproject.toml`:

```bash
pycontainer init --list-templates                       # fastapi, flask, generic
pycontainer init --template fastapi                     # writes pycontainer.toml
pycontainer init -t flask --app web:app --port 8080 -o deploy/flask.toml
pycontainer init --interactive                          # TTY only; never overwrites
pycontainer build --config pycontainer.toml
```

The result is validated with the same loader and resolver `build --config`
uses before it is published. An existing regular file is refused unless
`--force` is passed (templates only); links, directories and special files are
rejected. Cancellation never exposes a partial output file.
Creating without `--force` requires hard-link support for atomic no-clobber publication.
Templates write configuration only; they do not add application code or new
framework detection. See [configuration templates and wizard](docs/init-config.md).

### Build arguments

Declare inputs in either configuration table, then pass repeatable overrides:

```toml
[build]
tag = "myapp:${VERSION}"
workdir = "/app"
entrypoint = ["python", "-m", "app"]

[build.build-args]
VERSION = "1.0.0"                 # string default
ENVIRONMENT = {}                   # required, including an explicitly empty value
OPTION = { default = "" }          # optional default table

[build.labels]
version = "${VERSION}"
literal = "$${VERSION}"            # persists the literal ${VERSION}

[build.env]
APP_ENV = "${ENVIRONMENT}"         # explicit runtime persistence
```

```bash
pycontainer build --config pycontainer.toml --build-arg ENVIRONMENT=production --build-arg VERSION=1.2.3
```

For `pyproject.toml`, use `[tool.pycontainer.build-args]` instead.
The `skaffold-build` and `tilt-build` commands accept the same overrides
when using a configuration file.
Names match `[A-Za-z_][A-Za-z0-9_]*`; values are strings. Overrides split on
the first `=` (so `OPTION=a=b` is valid), and the last occurrence wins.
Ordinary explicit CLI settings override file settings before interpolation.
Malformed or undeclared arguments, missing required values, invalid/unclosed
references, and C0/C1/DEL control characters fail before building, including
in dry-run mode. Defaults are checked even when overridden.

`${NAME}` expands **once**, only in `tag`, `tags`, `base_image`, `context_dir`,
`workdir`, `entrypoint`, `cmd`, `user`, `include_paths`, `exclude_paths`,
`output_dir`, `cache_dir`, `requirements_file`, `platform`, `stop_signal`,
`volumes`, and the **values**
of `env` and `labels`. Hyphenated setting aliases work too. Dictionary keys,
SBOM formats, system-package declarations, `healthcheck` and other settings do not expand.
`$$` escapes one literal dollar; bare `$NAME` stays literal. Inserted values
are not rescanned, defaults do not reference other arguments, and no host
environment lookup, expression evaluation or shell execution occurs.
Direct `BuildConfig` callers opt into interpolation by supplying `build_args`;
without it, existing literal dollar expressions are preserved. Copying or
serializing a config does not re-interpolate already expanded or
framework-generated values, even if its arguments change. Unexpanded user
fields and changed values, including edits made after construction, expand once
on a copy with arguments; copies without arguments defer their expansion. List
entries are matched by value and count, preserving earlier matching entries.
An override identical to an existing value is indistinguishable from an
unchanged copy and remains literal. Construct a fresh config from unexpanded
values to re-interpolate it. The config remembers nonempty argument values when
it resolves them, redacts output, or is copied or serialized. An in-place value
inserted and removed before any of these observations cannot be recovered.
Serialized configs, including `dataclasses.asdict` and JSON snapshots, retain
observed values for diagnostic redaction even after arguments are cleared;
treat these snapshots as sensitive.

Arguments are **not secrets** and are not automatically runtime environment
variables. Only explicit interpolation into persisted image fields (including
labels, environment, command or workdir) stores a value in image metadata.
Configuration/source files selected for the app layer are still copied normally;
exclude files containing defaults if they should not be shipped.
Diagnostic output redacts known nonempty argument values even if a direct
caller later changes `build_args`. Cache metadata contains hashed resolved
configuration/target/backend identity, not argument values. When at least one
argument is supplied or a nonempty value is retained, newly stored and
successfully reused application and dependency entries omit source-path metadata.
Other existing entries are not scrubbed, and builds without arguments may
record paths in a shared cache.
Inspect or replace a restored cache before sharing if those paths are sensitive.
Unused argument changes do not invalidate the app-layer cache. The cache stores
actual layer contents, not encrypted data.
Dockerfile `import --build-arg` remains a separate, Dockerfile-scoped interface;
imported values escape dollars to preserve their runtime meaning when loaded.
Build arguments do not introduce stages; conditional file selection is limited
to the file rules below.

### Conditional file rules

`file-rules` add or remove application files based on declared build arguments
and the explicit target platform:

```toml
[build]
include-paths = ["src", "pyproject.toml"]

[build.build-args]
BUILD_MODE = "production"

[[build.file-rules]]
when = 'BUILD_MODE == "dev"'
include = ["debug_tools/**"]

[[build.file-rules]]
when = 'BUILD_MODE == "dev" and target.arch == "arm64"'
exclude = "debug_tools/x86_only"
```

```bash
pycontainer build --config pycontainer.toml --build-arg BUILD_MODE=dev --platform linux/arm64
```

Use `[[tool.pycontainer.file-rules]]` in `pyproject.toml`. File rules must be
a list of tables; an empty list leaves selection unchanged. Each rule has
exactly `when` plus one of `include` or `exclude` (a pattern or a non-empty
list). A condition is one or more `NAME == "value"` or `NAME != "value"`
comparisons joined by `and`; string values use double quotes and support only
`\"` and `\\` escapes. Names are declared build arguments, `target.os` and
`target.arch` (from `platform`, including a `--platform` override). The host
environment is never read and nothing is evaluated as code.
File rules currently require a single target platform; comma-separated target
lists are rejected until per-target selection and application layers are supported.
A Python-version matrix can use file rules with one target platform; the same
resolved rules apply to every Python version.
Unknown names, unknown keys, malformed expressions, and absolute, drive-qualified or `..`
patterns fail before building, even for inactive rules. Patterns are literal
(not `${}`-expanded), relative to the context, case-sensitive, and use `/` or
`\` interchangeably; a pattern matching a directory matches everything below it.
`validate config` checks these rules against the same resolved arguments and
platform as `build`, but does not select files or verify symlink targets.
When changing a `BuildConfig` platform or rules would change the active
patterns, create a new `BuildConfig`; builds reject a stale selection.

Active includes add to `include-paths`; **every exclusion wins** over every
include. That covers active exclude rules, `exclude-paths`, the default
exclusions (so a `tests/**` rule needs `--no-default-excludes`), and the output
and cache directories, which are always excluded. Conda environment prefixes
(directories containing `conda-meta/`) are also always pruned, including symlink
aliases to them. Ordinary includes skip these prefixes; a conditional rule
rooted inside one fails unless that root is already excluded. Host
Conda environments are never copied into the image. The selection is refreshed
once per build and shared by framework detection, `--dry-run` (which reports the count and,
with `-v`, each path), the app layer and the cache key; active rule sets are part
of the cache identity. With grouped dependency layers, conditional includes
cannot select files in the reserved `<workdir>/.python` tree.
Selected file symlinks must use a relative target and
resolve to another selected file inside the context; dangling, cyclic, absolute,
escaping or unselected targets are rejected. Directory links and Windows
junctions are never traversed; an include root through one is rejected unless
the root is already excluded. Automatic entrypoint discovery only reads a selected `pyproject.toml`.
Callable targets must resolve to one selected root or `src/` module or package;
excluded, missing and ambiguous local modules fail with a metadata diagnostic.
Their `src/` import root is prepended to the image `PYTHONPATH` after staged
dependencies and before inherited paths. Use an explicit entrypoint if the
intended module comes from elsewhere.

---

## 🗺️ Roadmap

### ✅ **Phase 0: Foundation** (COMPLETE)

- Core OCI image generation
- Basic CLI and Python API
- Project introspection and auto-detection
- File packing and layer creation

### ✅ **Phase 1: Registry & Caching** (COMPLETE)

- [x] Implement complete OCI image layout (index.json, refs/)
- [x] Push images to registries via Docker Registry v2 API
- [x] Support authentication (GHCR, ACR, Docker Hub, private registries)
- [x] Add layer caching and reuse logic
- [x] Digest verification and content-addressable storage

### ✅ **Phase 2: Base Images & Dependencies** (COMPLETE)

- [x] Pull and parse base image manifests
- [x] Layer Python app files on top of base images
- [x] Support slim, distroless, and custom base images
- [x] Package pip-installed dependencies into layers
- [x] Respect base image configuration (env, labels, user)

### ✅ **Phase 3: Toolchain Integrations** (COMPLETE)

- [x] Poetry plugin (`poetry build-container`)
- [x] Hatch build hook
- [x] Azure Developer CLI (azd) integration
- [x] GitHub Actions reusable workflow
- [x] VS Code extension

### ✅ **Phase 4: Polish & Production Readiness** (COMPLETE)

- [x] Framework auto-detection (FastAPI, Flask, Django, Streamlit, Gradio, Jupyter, Celery)
- [x] `pycontainer.toml` configuration schema
- [x] SBOM (Software Bill of Materials) generation
- [x] Reproducible builds (deterministic layer creation)
- [x] Platform configuration (metadata for multi-arch)
- [x] Verbose logging and diagnostics

---

## 🎯 Design Goals

### **1. Native Python Experience**
Container building should feel like a native Python operation, not a Docker side quest.

### **2. Zero External Dependencies**
No Docker daemon, CLI tools, or system packages required. Pure Python stdlib + OCI specs.

### **3. Language-Integrated**
Understand Python projects natively — entry points, modules, dependencies, project structure.

### **4. AI-Friendly API**
Simple, programmable interface for agentic workflows and Copilot-generated scaffolding.

### **5. Cross-Platform & Daemonless**
Works in GitHub Codespaces, Dev Box, locked-down environments — anywhere Python runs.

---

## 🤝 Why This Matters

### For Python Developers
- Simpler workflow than Dockerfiles
- No Docker Desktop licensing concerns
- Faster onboarding for containerization

### For Microsoft & Azure
- Unified multi-language container story (aligns with .NET, Java/Jib)
- Enables Dockerless Azure Developer CLI workflows
- First-class integration with Copilot and agentic systems
- Better dev experience in Codespaces and cloud dev environments

### For the Python Ecosystem
- A modern, standards-based approach to container builds
- Foundation for Poetry, Hatch, and other tool integrations
- Opens new possibilities for Python in cloud-native environments

---

## 🔬 Current Limitations

Known limitations and future enhancements:

- **Framework detection** — Static heuristics cannot infer every dynamic factory or entrypoint; configure ambiguous projects explicitly
- **SBOM scope** — Python distributions staged by pycontainer; does not scan host or base-image packages
- **System packages** — Verification is advisory; installing apt/apk packages
  is not available. See [system packages](docs/system-packages.md).
- **Registry access** — HTTPS by default; plain HTTP requires per-host opt-in. Docker `credsStore`/`credHelpers` are not read
- **Windows images** — Not supported. Any build target whose OS is `windows`
  (any case or architecture, alone or in a multi-platform list, from CLI,
  TOML, build arguments, dev-loop commands or a mutated `BuildConfig`) fails
  with `Windows image build targets are not supported` before cache, history,
  base pulls, output writes or push. Linux images can still be built on
  Windows hosts, and `pycontainer validate image` still inspects existing
  Windows layouts. See [#247](https://github.com/spboyer/pycontainer-build/issues/247),
  [#145](https://github.com/spboyer/pycontainer-build/issues/145) and
  [#47](https://github.com/spboyer/pycontainer-build/issues/47).

Multi-platform base images select an exact OS/architecture/variant match.
If the platform omits a variant, the image must have one unambiguous match;
otherwise specify it explicitly. Missing targets and inconsistent image
metadata fail before base layers are downloaded. Base-image references may
include a registry port or an immutable `@sha256:...` digest. Platform
selection writes target metadata; it does not cross-compile dependencies.

Multi-platform image indexes (`--platform linux/amd64,linux/arm64,linux/arm/v7`
or TOML `platform = "linux/amd64,linux/arm64"`) accept only `linux/amd64`,
`linux/arm64` and `linux/arm/v7`; other targets, including `linux/arm` without
a variant, are rejected. `linux/arm/v7` selects the exact `arm`/`v7` base
manifest (never v5 or v6) and records `variant: v7` in the image config and
index descriptor. Its dependencies install only as `armv7l` wheels
(`manylinux2014_armv7l` or `musllinux_1_2_armv7l`, the same libc floor as the
other targets). Many packages do not publish `armv7l` wheels; such builds fail
explicitly, and source builds or host binaries are never used as a fallback. Each
platform is built in isolation: it selects its own base manifest, stages its own
wheel-only dependency layer, and shares the byte-identical application layer.
The cache namespace includes the requested platform configuration; dependency
layers are never cached.
Virtualenv closure is verified separately against each target base. Explicit
dependencies and detected lockfiles take precedence over virtualenvs; otherwise,
exclude a virtualenv (for example, `--exclude .venv`) to select `requirements.txt`.
The output `index.json` and tag refs point at the image index only after
every platform manifest, config, platform field and DiffID has been verified;
a failed platform leaves earlier tags untouched. A local `oci:` base must
keep the same layout `index.json` for every platform and until publication;
a change fails the build instead of mixing base versions. A registry base tag
is read once: every platform selects from that first verified base index or
manifest snapshot and fetches its platform manifest by descriptor digest, so a
tag that moves mid-build cannot mix snapshots. The snapshot must match a
`sha256:` or `sha512:` `Docker-Content-Digest` header; a mismatch fails. An
unrecognized header algorithm cannot be verified: it is kept as an opaque
value, the first snapshot is still reused for every platform, and the tag is
not treated as verified provenance for libc or Python version inference. If a pinned
platform manifest can no longer be fetched, the build fails before the layout
`index.json` or refs are written (a reused output directory may still contain
an earlier build's index). Push uploads blobs, then
platform manifests and the index by digest, and moves tags last. Registry v2
has no atomic multi-tag update: tags are pushed one at a time, so if a later
tag fails, earlier tags in the same push may already point at the new index.
On a tag push error, the exception lists confirmed pushes, the failed or
unknown-outcome reference, and references not attempted, even with
`--no-progress`. `builder.pushed_refs` contains only confirmed successes from
the current index push; no rollback is attempted.
SBOM generation is not yet supported for index builds. A local single-platform
`docker-archive:` base cannot satisfy an index build. Lockfile, requirements and
transitive dependency markers are evaluated separately for each target, and
unknown target marker values fail the build. Hermetic layout and protocol
checks do not prove that images start. The optional
`scripts/check_runtime_image.py --multi-platform-index` check builds an index,
imports its native target with Skopeo, and starts it; see
[runtime testing](docs/TESTING.md).

---

## 🛠️ Development

### Prerequisites

- Python 3.11+ (uses `tomllib` for TOML parsing)
- No other dependencies — pure stdlib

### Install for Development

```bash
git clone https://github.com/spboyer/pycontainer-build.git
cd pycontainer-build
python -m pip install -e .
```

### Test a Build

Repository CI keeps the Linux/Windows x Python 3.11/3.15 matrix and native
amd64/arm64 runtime checks for code PRs and every main push. Documentation- or
website-only PRs skip core jobs while retaining the separate website checks.
Superseded same-PR/main tests runs are cancelled; manual and release-tag runs
stay independent. An always-running CI gate checks selected job results, and
main benchmarks skip documentation/website-only changes. See
[current CI behavior](docs/TESTING.md#current-executable-checks) for exact paths,
fork exceptions and runtime evidence requirements.

```bash
# Create a test project
mkdir test_app && cd test_app
echo 'print("Hello from container!")' > app.py
cat > pyproject.toml << EOF
[project]
name = "test-app"
version = "0.1.0"
EOF

# Build it
pycontainer build --tag test:latest --verbose

# Test with skopeo + Docker
skopeo copy oci:dist/image docker-daemon:test:latest
docker run test:latest

# Or test with Podman (native OCI support)
podman run oci:dist/image:test
```

### Code Style

This codebase uses **ultra-minimalist, compact Python**:
- Semicolons for simple multi-statement lines
- No docstrings on trivial functions
- Aggressive use of pathlib and comprehensions
- Dataclasses over dicts for structured data

This style is intentional for the experimental phase.

---

## 📚 Resources

### Documentation

- **[Local Development Guide](docs/local-development.md)** — Complete guide for using pycontainer-build locally
- **[Build History](docs/build-history.md)** — Opt-in timing, privacy, retention, and deletion
- **[Image inspection](docs/inspection.md)** — Daemon-free layer sizes, contents, diffs, and observations
- **[Build preview](docs/preview.md)** — Compare a planned build with an existing image before building
- **[Azure Developer CLI Integration](docs/azd-integration.md)** — Deploy to Azure with azd
- **[GitHub Actions Guide](docs/github-actions.md)** — Automate builds in CI/CD
- **[Layer Analysis and Squashing](docs/layer-squashing.md)** — Opt-in layer report and builder-layer squashing trade-offs
- **[SLSA Provenance](docs/provenance.md)** — Evidence, trust model and verification
- **[Skaffold and Tilt](docs/skaffold-tilt.md)** — Custom-builder contracts for the Kubernetes inner loop
- **[Registry Push Guide](docs/REGISTRY_PUSH.md)** — Pushing images, including [troubleshooting registry errors, rate limits and quotas](docs/REGISTRY_PUSH.md#registry-errors-rate-limits-and-quotas)
- **[Registry Cleanup Guide](docs/REGISTRY_CLEANUP.md)** — Deleting images and pruning old versions, shared-digest hazards and registry garbage collection

### External References

- **OCI Image Spec**: [opencontainers/image-spec](https://github.com/opencontainers/image-spec)
- **Docker Registry v2 API**: [Docker Registry HTTP API V2](https://docs.docker.com/registry/spec/api/)
- **.NET Native Containers**: [Announcing built-in container support](https://devblogs.microsoft.com/dotnet/announcing-builtin-container-support-for-the-dotnet-sdk/)
- **Project Tracking**: See the [dated maintenance plan](docs/plans/2026-11-19-maintenance-plan.md) and [roadmap #66](https://github.com/spboyer/pycontainer-build/issues/66)

---

## 📄 License

MIT License - See [LICENSE](LICENSE) for details

---

## 🙏 Acknowledgments

Inspired by:

- [.NET SDK's native container support](https://github.com/dotnet/sdk-container-builds)
- [Jib (Java)](https://github.com/GoogleContainerTools/jib) — Daemonless container builds
- [ko (Go)](https://github.com/ko-build/ko) — Simple container images for Go

---

Built with ❤️ by the Microsoft Python & Azure tooling teams
