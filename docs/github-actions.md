# GitHub Actions Integration

This guide shows how to use pycontainer-build in GitHub Actions workflows to build and push container images without Docker.

## Safe reusable workflow (v0.6.0)

The documented default is the separate, versioned
`pycontainer-build-safe-v0.6.0.yml` workflow. It accepts only a bounded numeric
profile selector. Free-form build values stay in the caller checkout at the
fixed path `.github/pycontainer-build.toml`, so GitHub does not print them in
the reusable-workflow input preamble.

The existing `.github/workflows/pycontainer-build.yml` entry point is retained
unchanged for compatibility. It is legacy and does **not** provide this safe-log
contract: existing `@main` callers are not silently switched or protected.

### Basic usage

Create `.github/pycontainer-build.toml`:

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

Then call the versioned workflow:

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

Pin the `uses` reference to the `v0.6.0` release tag or its full commit SHA.
The workflow checks out and installs pycontainer-build from the immutable
`job.workflow_repository` and `job.workflow_sha` that serve the called
workflow. Pinned Node 24 actions require Actions Runner 2.327.1 or later; the
workflow's `ubuntu-latest` runner satisfies this requirement.

Profile `0` is required. Selectors are integers from `0` through `15`; they are
the only reusable-workflow input and are safe to expose in GitHub's native
input preamble. Each profile supports these settings:

| Setting | Default | Notes |
|---------|---------|-------|
| `python-version` | `"3.11"` | Canonical allowlisted CPython minor: `3.11`, `3.12`, `3.13`, or `3.14` |
| `tag` | required | Supports only `{caller_repository}`, `{caller_sha}`, and, on PR events, `{pull_request_number}` |
| `base-image` | `"python:3.11-slim"` | Passed to `--base-image` inside the private helper |
| `context` | `"."` | Relative caller-checkout path; absolute paths and `..` are rejected |
| `push` | `true` | Adds `--push` |
| `dry-run` | `false` | Adds `--dry-run` |
| `include-deps` | `true` | Adds `--include-deps` |
| `sbom` | `""` | Empty, `spdx`, or `cyclonedx` |

`registry` is not a safe-profile setting. The legacy workflow's ignored
`registry` input remains ignored and is not activated here. Use a fully
qualified image tag.

### Native log boundary

GitHub prints reusable-workflow inputs before any runner step. That is why the
safe workflow has no tag, base-image, context, Python-version, or SBOM string
inputs. Its first shell step, before checkout, registers the exact
runner-provided `GITHUB_WORKSPACE` paths and the native
`/github/workspace/.pycontainer-build` alias and root with GitHub's
[`::add-mask::` command](https://docs.github.com/actions/reference/workflows-and-actions/workflow-commands#masking-a-value-in-a-log).
Until exact-head hosted verification is complete, this is a candidate
mitigation for checkout and post-checkout path messages, including the pinned
checkout action's
[`Working directory is` line](https://github.com/actions/checkout/blob/3d3c42e5aac5ba805825da76410c181273ba90b1/src/git-source-provider.ts#L376).
The selected
Python version is validated against the fixed allowlist before it reaches
`actions/setup-python`.

The build helper constructs argv in-process and sends build stdout and stderr
to the null device. It does not retain or export that output. Logs contain only
allowlisted JSON events with caller repository, run ID, attempt, profile, and a
fresh per-job `build_id`. Start and terminal events use fixed phase, status,
and reason values; concurrent calls in one run receive different build IDs.
The subprocess exit code still controls the job result. A cancellation event is
best effort when a runner has started; the native job conclusion is
authoritative.

The caller checkout, selected build context, and all code and dependencies
executed during the build must be trusted. Suppressing subprocess stdout and
stderr limits log exposure; it does not sandbox or contain malicious code
running with the job's runner permissions.

Masking is defense in depth, not a sanitizer for arbitrary subprocess output.
The safe workflow suppresses that output instead of relying on regexes or
GitHub secret masking. Runner debug logging, caller jobs, caller-added steps,
and other workflows are outside this boundary. Do not send registry credentials
to untrusted pull requests.

Repository tests for malformed config, synthetic canaries, build failure,
cancellation, concurrency, and unavailable retrieval are simulations. They
verify helper and workflow contracts but do not prove GitHub's hosted runner,
checkout, setup, post-step, or downloaded whole-job log behavior.

### Retrieving one job log

Use the caller repository's **Actions** page, open the run attempt, and select
the called `Safe Container Build` job. Repository read access is required.
For a fine-grained token or app, grant repository Contents read and Actions
read. GitHub documents the UI, download, and CLI behavior in
[Using workflow run logs](https://docs.github.com/actions/how-tos/monitor-workflows/use-workflow-run-logs).
The workflow itself does not upload a second archive or claim that a separate
destination was saved.

With GitHub CLI:

```bash
gh run view RUN_ID --repo OWNER/REPOSITORY --attempt ATTEMPT
gh run view RUN_ID --repo OWNER/REPOSITORY --attempt ATTEMPT --job JOB_ID --log
```

Use `build_id` plus `caller_run_id` and `caller_run_attempt` to correlate the
structured start and terminal records. A partial rerun has separate attempt
logs; GitHub's downloaded run archive can contain only the jobs rerun in that
attempt, so retrieve earlier attempts separately when needed.

Log access can be unavailable because the reader is unauthorized, the workflow
or job never started, the run is still queued, logs were deleted or expired, or
GitHub Actions is unavailable. A cancellation before runner start produces no
job log. GitHub retains logs according to the caller repository's Actions
retention policy (`GITHUB_RETENTION_DAYS` while a job runs), and authorized
users can delete them earlier. Offline builds have no remote GitHub log. A CLI
or UI retrieval failure is not proof that logs were saved elsewhere.

The Squad workflows also pin checkout v7.0.1 and github-script v9. Checkout v7
blocks unsafe fork checkouts on `pull_request_target` and `workflow_run`; the
heartbeat intentionally checks out the base ref without a `ref` override.
GitHub-script v9 no longer supports `require('@actions/github')`: scripts use
the injected `github` client (or `getOctokit` for additional clients), while
Node built-ins such as `require('fs')` remain supported.

## Package releases

The MIT-licensed core is published on `v*.*.*` tags via PyPI Trusted Publishing,
starting with `v0.4.0`. The tag must exactly equal `v` plus `[project].version`;
a mismatch fails before building or publishing. Released installs use
`pip install pycontainer-build` or `uv tool install pycontainer-build`.
Plugin publication is separate.

The release workflow runs hermetic tests, builds wheel and sdist once, checks
their metadata with Twine, and smoke-installs those exact archives in clean
environments. Only the resulting `dist` artifact is downloaded for the GitHub
release and PyPI upload; the publishing job never rebuilds distributions.
Native amd64 and arm64 runtime evidence must pass and be re-verified for the
current commit, run and attempt before the GitHub release is created.

The locked build tools use Twine 7, which supports metadata 2.5 but rejects the
nonstandard metadata 2.0. Keep `twine check --strict` against the built archives;
publication still uses the Trusted Publishing action, not `twine upload`.
The locked Ruff 0.17 tool keeps the explicit rule selection and Python 3.11
target in `pyproject.toml`, rather than adopting its expanded default rule set.

The development-tool patch rollup locks Ruff 0.17.7, pip 26.3.1 and Poetry 2.5.3.
The VS Code extension uses typescript-eslint 8.75.0, `@types/node` 26.6.12 and
`@types/vscode` 1.150.0. Validate Python tooling with the lint/type baseline,
hermetic tests and Poetry plugin contracts; validate the extension with
`npm ci`, lint, compilation, command tests and VSIX packaging. These are
development dependencies, not new image runtime dependencies. Keep the
`@types/vscode` manifest range at `^1.80.0`, matching `engines.vscode`, while
locking the updated declarations: VSIX packaging rejects a declaration range
whose minimum exceeds the supported editor version. Keep API usage compatible
with that engine range; updating declarations must not silently raise it.

**Ordering:** GitHub release creation precedes PyPI publication. The final
`publish-pypi` job depends on tests, distribution smoke checks, the runtime gate
and the GitHub release, then waits for the protected `pypi` environment approval.
A GitHub release alone is not proof of PyPI availability: confirm that the
publishing job succeeded and both files and attestations appear on PyPI.
This keeps failures in GitHub release creation ahead of immutable PyPI uploads.

After both GitHub release creation and PyPI publication succeed, the release
workflow sends a best-effort `pycontainer-released` repository dispatch to
`spboyer/PyContainer.Aspire.Hosting`. The payload is:

```json
{
  "tag": "v0.6.0",
  "sha": "40-hex release commit",
  "version": "0.6.0"
}
```

`sha` is the commit named by the release tag, not the later tip of `main`.
Annotated tags are peeled to that commit. The final job is intentionally
non-blocking and is skipped when `DOWNSTREAM_DISPATCH_TOKEN` is absent or when
the release/PyPI prerequisites did not succeed. Dispatch delivery is not durable
deduplication: rerunning a completed release notification sends the event again,
and an old release tag still names its original commit. Downstream consumers must
tolerate those repeats and verify the payload against their own state.

The separate `notify-downstream.yml` path for relevant pushes to `main` remains a
`pycontainer-updated` event containing `sha`. A human-published GitHub release
also sends `pycontainer-released` after resolving the release tag through the
GitHub API. That path runs the notification script from the default branch,
so publishing an older tag does not require the script to exist in that tag.
Releases created by `github-actions[bot]` are skipped there because
the final release workflow job already handles automated releases and
`GITHUB_TOKEN`-created releases do not otherwise trigger `release.published`.

Configure the optional `DOWNSTREAM_DISPATCH_TOKEN` repository secret only if
automated downstream notifications are wanted. Use a least-privilege,
fine-grained token limited to `spboyer/PyContainer.Aspire.Hosting` with
Contents read/write permission, which GitHub requires to create a repository
dispatch. Missing credentials produce an explicit workflow skip; dispatch
failures are visible in the best-effort notification job but never invalidate a
successful GitHub/PyPI release.

The owner must register the PyPI pending trusted publisher with project
`pycontainer-build`, GitHub owner `spboyer`, repository `pycontainer-build`,
workflow filename `release.yml`, and environment `pypi` (case-sensitive).
The GitHub environment requires owner review and permits only `v*.*.*` tags.
No API token or `PYPI_API_TOKEN` secret is used. Only the publishing job receives
`id-token: write`; only the GitHub release job receives `contents: write`.
The pinned publisher action is v1.14.3 (including its certificate-security fix);
its Linux/composite-action requirements and PEP 740 attestation inputs were
reviewed against its [release notes](https://github.com/pypa/gh-action-pypi-publish/releases/tag/v1.14.3)
and action definition. Attestations are explicitly enabled.

**Recovery:** Never move a tag or blindly retry a PyPI upload. There is no
`skip-existing` bypass: an existing filename fails rather than concealing a
different artifact. If failure occurred before any PyPI upload, correct external
publisher/approval settings and re-run **all** jobs, not failed jobs alone, so
runtime evidence matches the new attempt. This also replays the final downstream
notification after publication; there is no hidden deduplication store. Build
artifacts replace the earlier
attempt's artifact. If any upload succeeded or its outcome is uncertain, inspect
PyPI's file list, SHA-256 digests and attestations against the downloaded `dist`
artifact first. Do not delete/re-upload files or replay the workflow. Preserve
the run and artifacts for investigation; an incomplete or incorrect upload
requires an owner-reviewed new patch version and new tag. If both files and
attestations are present but the job lost its response, record that verified
outcome rather than uploading again.

## Profile examples

### Build on every commit

Use profile `0` from the basic example and call only that number:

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

### Matrix builds

Keep the Python version, image tag, base image, and flags in TOML:

```toml
schema = 1

[profiles.0]
python-version = "3.11"
tag = "ghcr.io/{caller_repository}:py311-{caller_sha}"
base-image = "python:3.11-slim"
push = true
include-deps = true
sbom = "spdx"

[profiles.1]
python-version = "3.12"
tag = "ghcr.io/{caller_repository}:py312-{caller_sha}"
base-image = "python:3.12-slim"
push = true
include-deps = true
sbom = "spdx"

[profiles.2]
python-version = "3.13"
tag = "ghcr.io/{caller_repository}:py313-{caller_sha}"
base-image = "python:3.13-slim"
push = true
include-deps = true
sbom = "cyclonedx"
```

The workflow matrix passes only selectors:

```yaml
jobs:
  build:
    strategy:
      fail-fast: false
      matrix:
        profile: [0, 1, 2]
    uses: spboyer/pycontainer-build/.github/workflows/pycontainer-build-safe-v0.6.0.yml@v0.6.0
    with:
      profile: ${{ matrix.profile }}
    permissions:
      contents: read
      packages: write
```

### Pull-request preview

Use a fixed PR profile:

```toml
[profiles.3]
python-version = "3.11"
tag = "ghcr.io/{caller_repository}:pr-{pull_request_number}"
base-image = "python:3.11-slim"
context = "."
push = false
dry-run = false
include-deps = true
sbom = ""
```

```yaml
jobs:
  preview:
    uses: spboyer/pycontainer-build/.github/workflows/pycontainer-build-safe-v0.6.0.yml@v0.6.0
    with:
      profile: 3
    permissions:
      contents: read
```

`{pull_request_number}` is accepted only when the caller event contains a
positive integer pull-request number. Release names, branch names, arbitrary
expressions, and general string interpolation are intentionally unsupported.

## Custom Workflow (Direct Usage)

If you need more control, you can use pycontainer-build directly. This example
is outside the safe reusable workflow's log boundary: GitHub can print its
expressions, environment, command source, action inputs, and subprocess output.

```yaml
name: Custom Build

on:
  push:
    branches: [main]

jobs:
  build:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      packages: write
    
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false

      - name: Checkout a verified pycontainer-build source commit
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          repository: spboyer/pycontainer-build
          ref: d3ee7e0f5a1f342a42f9a43ad4efd335ec0497b7
          path: .pycontainer-build
          persist-credentials: false
      
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: '3.11'
      
      - name: Install pycontainer-build
        run: python -m pip install --no-deps ./.pycontainer-build
      
      - name: Build and push container
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
        run: |
          pycontainer build \
            --tag ghcr.io/${{ github.repository }}:${{ github.sha }} \
            --base-image python:3.11-slim \
            --include-deps \
            --sbom spdx \
            --push \
            --verbose
      
      - name: Run tests on container (optional)
        run: |
          # Example: pull and test the image
          # Note: Requires Docker for testing, but not for building
          docker pull ghcr.io/${{ github.repository }}:${{ github.sha }}
          docker run ghcr.io/${{ github.repository }}:${{ github.sha }} python -c "import myapp; print('OK')"
```

## Caching Application Layers

The `--cache-dir` directory is the supported offline cache export/import path:
save it with `actions/cache` (or any archive tool) and restore it in a later
job. No separate export command or archive format is involved.

```yaml
    env:
      # The pycontainer-build commit or release tag installed by this job.
      PYCONTAINER_REF: d3ee7e0f5a1f342a42f9a43ad4efd335ec0497b7
    steps:
      # ... check out, set up Python and install pycontainer-build at PYCONTAINER_REF ...
      - name: Restore the pycontainer layer cache
        uses: actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
        with:
          path: ${{ runner.temp }}/pycontainer-cache
          # Caches are not portable across operating systems, and the cache key
          # format may change between pycontainer-build versions.
          key: pycontainer-${{ runner.os }}-${{ env.PYCONTAINER_REF }}-${{ hashFiles('**/*.py', 'pyproject.toml', 'requirements.txt') }}
          restore-keys: |
            pycontainer-${{ runner.os }}-${{ env.PYCONTAINER_REF }}-

      - name: Build container
        run: pycontainer build --tag myapp:${{ github.sha }} --cache-dir "${{ runner.temp }}/pycontainer-cache"
```

What to expect after a restore:

- The cache stores relative source paths only, so a different runner
  workspace or cache path still hits and produces an identical OCI manifest,
  config and layers.
- A restore with blobs but no `index.json` is a clean miss. Entries whose
  blobs are missing or corrupt are discarded and rebuilt.
- A malformed `index.json` fails the build with `CacheIndexError`. Delete the
  reported file (the cached layers are rebuilt) or rerun with `--no-cache`.
- Parallel builds can share a restored directory; index updates are locked.
- Linux and Windows caches are not interchangeable. Source permission bits are
  part of the cache key and the layer (Windows reports `0o666`, Linux usually
  `0o644`), and Windows checkouts with `core.autocrlf` change file content, so
  a cross-OS restore misses and rebuilds. Keep `runner.os` in the key.
- A partial restore key (`restore-keys`) reuses unchanged layers; stale blobs
  that no longer have an index entry are not evicted, so let the cache key roll
  over periodically to keep the saved directory small.

## Authentication

### GitHub Container Registry (ghcr.io)

The workflow passes the native `GITHUB_TOKEN` secret directly to the private
build process. Grant `packages: write` when the selected profile pushes to
GHCR. The token is not accepted as a workflow input or config value.

### Other Registries

Put the full registry host in the profile's tag, then map credentials only
through reusable-workflow secrets:

```yaml
jobs:
  build:
    uses: spboyer/pycontainer-build/.github/workflows/pycontainer-build-safe-v0.6.0.yml@v0.6.0
    with:
      profile: 0
    secrets:
      REGISTRY_USERNAME: ${{ secrets.ACR_USERNAME }}
      REGISTRY_PASSWORD: ${{ secrets.ACR_PASSWORD }}
```

Do not put usernames, passwords, tokens, or credential placeholders in
`.github/pycontainer-build.toml`.

## Structured log events

The safe workflow emits compact JSON lines, not a step summary. The field
allowlist is:

- `schema`, fixed to `pycontainer.github-actions/v1`
- `event`, fixed to `pycontainer_build`
- `phase`, one of `configuration`, `build`, or `terminal`
- `status`, one of `started`, `success`, `failure`, or `cancelled`
- `reason`, a fixed workflow reason such as `build_completed`
- `caller_repository`, `caller_run_id`, and `caller_run_attempt`
- `build_id`, a fresh 32-character marker for this called job
- `profile`, the numeric selector

No image tag, base image, context, SBOM value, environment dump, argv, or
subprocess output is included.

## Troubleshooting

### The safe job reports `invalid_configuration`

Check the fixed TOML path, schema, selected profile, supported keys, canonical
Python version, relative context, placeholder availability, and SBOM enum.
The remote event deliberately does not echo the invalid value.

### The safe job reports `build_failed`

Check:

- the caller granted the permissions required by the selected profile
- native registry secrets are configured for the push target
- the profile uses a full image tag and an existing relative context
- dependencies are declared when `include-deps = true`

The remote workflow intentionally suppresses detailed build output. Reproduce
the selected profile locally with the equivalent `pycontainer build` flags in
a trusted terminal when detailed diagnostics are needed. Local output is not
uploaded by this workflow.

### The log cannot be retrieved

Confirm the repository, run ID, attempt, and job ID; authenticate an account
with repository and Actions read access; then check whether the job started and
whether the log is still within the repository retention period. An
unauthorized, missing, expired, deleted, queued, or pre-start-cancelled log is
reported by GitHub as unavailable. There is no fallback sink.

## Benefits Over Docker-Based Builds

1. **No Docker daemon required** - Works in any CI environment
2. **Faster builds** - No Docker layer caching overhead
3. **Simpler workflows** - No Docker setup or Docker-in-Docker
4. **Better security** - No privileged containers needed
5. **Cloud-native** - Works in GitHub Codespaces, Azure DevOps, etc.

## Next Steps

- See [example-build.yml.example](../.github/workflows/example-build.yml.example) for complete examples
- Read [Configuration](../README.md#configuration) for all build options
- Explore the [roadmap](https://github.com/spboyer/pycontainer-build/issues/66) for planned work
