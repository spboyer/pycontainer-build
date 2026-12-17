# Images and dependencies

## A build is a set of layers

pycontainer selects a base image, stages optional Python dependencies, adds your
application, then writes an OCI manifest and image configuration. Existing base
layers remain intact. Registries and container runtimes consume the resulting
image; no build daemon is involved.

The design keeps builds usable where a container daemon is unavailable.
Detection supplies defaults for common Python projects; explicit settings remain
available when those defaults do not fit.

Image builds may pull from registries and download packages. "Daemon-free" does
not mean "offline". Configuration templates and offline validators need no
registry access.

## Choose a target

Supported image targets are `linux/amd64`, `linux/arm64` and `linux/arm/v7`.
Select one or build an index by supplying a comma-separated subset:

```bash
pycontainer build --tag myapp:latest --platform linux/amd64,linux/arm64 --include-deps
```

Each target gets its own base-image selection and dependency layer. The builder
can run on Windows, macOS or Linux, but target selection does not compile native
dependencies. Always verify startup in a native runtime for the target you ship.

## Stage Python dependencies

Use `--include-deps`. Dependency selection follows this order:

1. An explicit `--lockfile`.
2. An explicit `--requirements`.
3. One auto-detected root lockfile.
4. An existing virtualenv.
5. `requirements.txt`.

Explicit lockfile and requirements-file options are mutually exclusive.
Poetry, Pipenv, PDM and uv locks are read without running their respective tools.
Stale locks, unverifiable package sources or incompatible target selections fail
closed.
With a `uv.lock`, `--extra NAME` (repeatable, or `[build] root-extras`) also
stages selected project extras for each target; other sources reject extras.
See [uv root extras](../README.md#uv-root-extras).

Requirements and lockfile installs stage wheels only. A compatible wheel must
exist for the target Python version, architecture and libc. Source distributions
and cross-compilation are not supported. Virtualenv staging accepts pure-Python
packages only and requires the same Python minor version as the target.

See [configuration](../README.md#explicit-configuration) for supported selectors
and [private package indexes](AUTHENTICATION.md#private-package-indexes) for
credential handling.

PDM locks must be created with `pdm lock -S static_urls`. Those locks
record an HTTPS URL and hash for every artifact, so installation does not guess
the artifact origin from an index. Recorded URLs cannot contain credentials,
queries, fragments or placeholders, and redirects are rejected rather than
followed. The static-URL downloader does not inject credentials, headers,
cookies or query parameters. Private artifacts that require authentication are
therefore unsupported in this mode. Signed URLs are also unsupported because
query-bearing lock entries are rejected; use a stable public artifact URL.

Legacy PDM filename-only locks fail closed because they record filenames but not
where each artifact comes from. The opt-out was removed in v0.6.0. Remove the former `--allow-pdm-filename-only`
option or `allow_pdm_filename_only` setting, including when set to false, and
relock with `pdm lock -S static_urls`. The fail-closed check runs before any
dependency-cache lookup.

## Base-image metadata matters

Verified official Python tag-only pulls can derive Python/libc compatibility
from mapped releases or verified base-layer metadata. Custom, local or digest
references require supported explicit metadata. Application `--env` overrides
do not establish facts about the base image.

Use a mapped release such as `python:3.11-slim-bookworm` for a predictable first
build. Refer to [libc mappings](libc-codename-mappings.md) and
[local base images](../README.md#local-base-images) for details.

## Cache what can be verified

Application-layer caching is enabled by default under `~/.pycontainer/cache`.
Use `--cache-dir` to choose a location or `--no-cache` to disable it.
Keys include content and layer-affecting configuration, not just modification
times. Blobs are verified before reuse.

Opt into [stable/frequent dependency layers](local-development.md#grouping-dependencies)
with `--dependency-layer-strategy explicit` and repeatable
`--stable-dependency NAME` / `--frequent-dependency NAME` assignments. All
supported dependency sources use the same verified installation, partitioned
without another resolution. Stable layers precede frequent layers, then app
code; empty groups produce no layer. History-based grouping requires a
supported lockfile and complete, validated Git evidence. See the
[uv example](../examples/uv-app/README.md#grouped-dependency-layers) for commands.

Dependency layers are reused only when a hash-pinned closure and safe inputs can
be established. Unprovable settings produce an explicit cache miss and an
uncached install, not speculative reuse. Caches are portable between checkouts
on the same OS; Windows and Linux caches are not interchangeable.
Recorded PDM static artifact URLs and hashes are part of dependency cache
identity. Unchanged locked selections can reuse the complete verified bundle;
requirements and virtualenv grouping still stage once on every build.

## Inspect before publishing

[Validate configuration](validate-config.md) before a build and
[validate the OCI layout](validation.md) after it. Generate a Python package SBOM
with `--sbom spdx` or `--sbom cyclonedx`; an SBOM is an inventory, not a
vulnerability scan.

The optional [Grype gate](vulnerability-scanning.md) scans a selected image.
Multi-platform index scanning is rejected: build and scan targets separately.
System-package declarations currently report requirements and base-image
verification; they do not execute a package manager.

For digest-pinned, copy-only source images, see
[multi-stage configuration](multi-stage.md). Builds resolve the declared stages
and copy their files, directories and symlinks; stages do not execute `RUN` steps.
