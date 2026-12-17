# FastAPI Demo Application

This is a sample FastAPI application demonstrating all pycontainer-build integrations.

## Quick Start

Automatic and codename-less official Python bases remain supported through
verified base-layer libc package metadata. Missing or unsupported evidence
fails closed; pin a mapped release or provide supported base `PYTHON_LIBC`.

### Build with pycontainer-build (CLI)

```bash
cd examples/fastapi-app
# Base image auto-detected from pyproject.toml (requires-python: ">=3.11")
pycontainer build --tag fastapi-demo:latest --include-deps

# Or with custom base image
pycontainer build --tag fastapi-demo:latest --base-image python:3.12-slim --include-deps
```

### Build with Poetry Plugin

```bash
cd examples/fastapi-app
poetry install
poetry self add poetry-pycontainer
poetry build-container --tag fastapi-demo:latest
```

### Build with Hatch Plugin

```bash
cd examples/fastapi-app
pip install hatch hatch-pycontainer
hatch build  # Builds both wheel and container
```

### Build with VS Code

1. Open this directory in VS Code
2. Open Command Palette (Ctrl+Shift+P / Cmd+Shift+P)
3. Type "pycontainer: Build Container Image"
4. Enter tag: `fastapi-demo:latest`

### Deploy with Azure Developer CLI

Create `azure.yaml`:

```yaml
name: fastapi-demo

services:
  api:
    project: ./
    language: python
    host: containerapp
    hooks:
      prebuild:
        run: python -m pip install 'pycontainer-build @ git+https://github.com/spboyer/pycontainer-build.git@d3ee7e0f5a1f342a42f9a43ad4efd335ec0497b7'
      build:
        run: |
          pycontainer build \
            --tag ${SERVICE_IMAGE_NAME}:${SERVICE_IMAGE_TAG} \
            --include-deps \
            --push
```

Then deploy:

```bash
azd up
```

### CI/CD with GitHub Actions

At the caller repository root, create `.github/pycontainer-build.toml`:

```toml
schema = 1

[profiles.0]
python-version = "3.11"
tag = "ghcr.io/{caller_repository}/fastapi-demo:{caller_sha}"
base-image = "python:3.11-slim"
context = "examples/fastapi-app"
push = true
dry-run = false
include-deps = true
sbom = ""
```

Then create `.github/workflows/build.yml`:

```yaml
name: Build Container

on:
  push:
    branches: [main]

jobs:
  build:
    uses: spboyer/pycontainer-build/.github/workflows/pycontainer-build-safe-v0.6.0.yml@v0.6.0
    with:
      profile: 0
    permissions:
      contents: read
      packages: write
```

The fixed config keeps free-form build values out of the reusable-workflow
input preamble. The legacy and unprotected `pycontainer-build.yml@main` entry point remains
available but does not provide the safe-log contract.

## Run Locally (Testing)

```bash
# Build the container
pycontainer build --tag fastapi-demo:latest --include-deps

# Run with Docker (for testing only)
docker run -p 8000:8000 fastapi-demo:latest

# Or directly with Python
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Visit http://localhost:8000 for the app and http://localhost:8000/docs for API documentation.

## Configuration

This example includes configuration for all integrations:

- **pycontainer CLI**: Uses `pyproject.toml` [project] section
- **Poetry plugin**: Uses `[tool.pycontainer]` section
- **Hatch plugin**: Uses `[tool.hatch.build.hooks.pycontainer]` section
- **GitHub Actions**: Example workflow provided above
- **Azure Developer CLI**: Example azure.yaml provided above

## Endpoints

- `GET /` - Welcome message
- `GET /health` - Health check
- `GET /info` - Application information
- `GET /docs` - Interactive API documentation (Swagger UI)
- `GET /redoc` - Alternative API documentation (ReDoc)

## Features Demonstrated

- ✅ **Base image auto-detection** - Python version detected from `requires-python` in pyproject.toml
- ✅ **Framework auto-detection** - FastAPI automatically configured with proper entrypoint
- ✅ **Entry point auto-detection** - Reads `[project.scripts]` from pyproject.toml
- ✅ **Dependency packaging** - Include pip packages with `--include-deps`
- ✅ **Environment variable configuration** - Custom env vars for production
- ✅ **OCI label metadata** - Maintainer, description, and custom labels
- ✅ **Multiple integration methods** - CLI, Poetry, Hatch, VS Code, GitHub Actions, azd

## Learn More

- [Poetry Plugin Documentation](../../plugins/poetry-pycontainer/)
- [Hatch Plugin Documentation](../../plugins/hatch-pycontainer/)
- [GitHub Actions Documentation](../../docs/github-actions.md)
- [Azure Developer CLI Documentation](../../docs/azd-integration.md)
- [VS Code Extension Documentation](../../plugins/vscode-pycontainer/)
