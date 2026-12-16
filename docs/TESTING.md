# Testing pycontainer-build

## Current executable checks

### Dependency grouping evidence (#33, 2026-12-16)

On Windows, CPython 3.14.4, uv 0.13.9 and pip 26.3, the grouped dependency
regressions exercise uv, Poetry, Pipenv, PDM static URLs, requirements and
pure-Python virtualenvs. They compare installed files and inventory, verify
layer/DiffID order, and reject malformed ownership records, corrupt blobs,
missing historical manifests and shallow history. Existing Python-matrix
restrictions, including grouped provenance rejection, remain unchanged.

A one-run **hermetic** measurement used the loopback wheel fixtures in
`tests/test_dependency_groups.py`, three tiny pure-Python distributions,
reproducible layers and a mocked empty base with Python metadata. These are
not representative application timings or live container results:

| Build | Wall seconds | Reused layers / 3 | New uncompressed layer bytes | Wheel HTTP payload bytes |
|-------|-------------:|------------------:|-----------------------------:|-------------------------:|
| Cold | 5.6460 | 0 | 40,960 | 3,782 |
| Unchanged warm | 0.2910 | 3 | 0 | 0 |
| Application-only change | 0.3689 | 2 | 10,240 | 0 |
| Frequent-dependency-only change | 3.5494 | 2 | 20,480 | 3,781 |

Reuse is relative to the preceding build. HTTP payload counts include wheel
bodies only, not index pages or headers. New layer bytes describe local OCI
blobs absent from the preceding image, **not measured registry transfer**.
The changed dependency build restaged the entire locked selection, then reused
the unchanged stable layer and app layer. These results do not claim the
broader incremental-build behavior tracked in #26.

**Runtime acceptance remains incomplete.** `docker version` reported client
29.10.1 but server error `Docker Desktop is unable to start`.
`Get-Command podman,nerdctl,containerd,ctr,runc,crun,wsl -ErrorAction SilentlyContinue`
found only WSL; `wsl --list --verbose` showed only the stopped
`docker-desktop` distribution. No suitable independent daemon-free runtime
was available, and no new daemon or runtime dependency was installed.
Real grouped-image startup, target-native imports and registry transfer
measurements still require a working Linux runtime and registry endpoint.
Host-Python imports of extracted pure-Python layers are not substitutes.

Local validation commands and observed results (selections overlap; do not
sum these as unique tests). Scratch directories were removed afterward:

```powershell
# Existing grouping regressions: 79 passed.
uv run --group test python -m pytest tests\test_dependency_groups.py --basetemp=.issue33-tests -q --maxfail=4

# Cache, PDM, documentation links and matrix compatibility: 297 passed.
.venv\Scripts\python.exe -m pytest tests\test_dependency_cache.py tests\test_pdm_static_urls.py tests\test_feature_map.py tests\test_python_matrix.py --basetemp=.issue33-cache-tests -q --maxfail=4

# Final new-format, history, integrity, CLI and policy regressions: 41 passed.
.venv\Scripts\python.exe -m pytest tests\test_dependency_groups.py tests\test_pdm_static_urls.py tests\test_cli_config.py tests\test_feature_map.py tests\test_analysis_policy.py -k 'supported_sources or virtualenv_once or other_lock_snapshots or group_partition_rejects or static_url_change or history_selects_pdm or grouped_lock_preserves or dependency_layer or feature_map or analysis_policy' --basetemp=.issue33-final-tests -q --maxfail=4

# Final cache-layout restoration and notebook hosting detection: 34 passed.
.venv\Scripts\python.exe -m pytest tests\test_dependency_groups.py tests\test_pdm_static_urls.py tests\test_framework_detection.py -k 'notebook_layout or grouped_static_lock_caches or jupyter' --basetemp=.issue33-notebook-tests -q --maxfail=3

ruff check src\pycontainer\builder.py src\pycontainer\dependencies.py src\pycontainer\dependency_cache.py src\pycontainer\dependency_groups.py src\pycontainer\dependency_history.py src\pycontainer\lockfiles.py tests\test_dependency_groups.py tests\test_pdm_static_urls.py
.issue33-py311\Scripts\python.exe scripts\check_type_baseline.py
git --no-pager diff --check
```

Ruff passed. The Python 3.11 type baseline passed with 360 existing diagnostics,
no new/stale entries; its fixture changed only to remove 60 resolved builder
diagnostics after typing the dependency-cache keyword mapping.

### Static analysis and comment policy

The required `Ruff and basic type baseline` job feeds `CI gate` for every
core-selected change. It runs lint across tracked project Python, checks basic
Pyright diagnostics in `src/pycontainer`, and checks Python comment tokens:

```shell
uv sync --python 3.11 --locked --group lint --group test
uv run --locked --group lint ruff check .
uv run --python 3.11 --locked --group lint --group test python scripts/check_type_baseline.py
uv run --locked --group test python -m pytest tests/test_analysis_policy.py -q
```

Ruff enables E/F/B/BLE, E722, PGH004, RUF100, practical PT rules, ERA001, FIX
and TID251 import boundaries. Long lines and pytest assertion/parametrization
style are excluded; TODO/FIXME issue links use the comment-token test instead
of FIX's unconditional ban. Docstrings and comments explaining real constraints
stay. Commented-out code and blanket/unused suppressions fail. An inline
suppression must name rule codes and use `-- reason; https://github.com/OWNER/REPO/issues/N`.
This applies to `noqa`, `type: ignore[...]` and `pyright: ignore[...]`.
Type suppressions are permitted only inside the Pyright-checked core; outside
that scope CI cannot prove they are necessary, so the token check rejects them.

The explicitly listed core integrations may import subprocess/socket/HTTP
APIs; tests and verification scripts may spawn tools and loopback servers.
This import boundary complements, rather than replaces, the offline runtime
audit in `test_core_boundaries.py`. No new runtime dependency is introduced.

Existing lint debt is recorded as file/rule exceptions with issue references
in `pyproject.toml`; avoid expanding these exceptions. The Pyright baseline
records file/rule/message/source fingerprints with multiplicity, not line
numbers: moved statements survive, changed/new errors fail, and resolved
entries fail as stale. It cannot baseline unused type suppressions.
Use the locked lint **and test** groups (pip types affect the report).
Run the type-baseline command on Python 3.11, matching its CI job; the checker
passes that interpreter explicitly to Pyright so optional standard-library
imports do not vary with the developer's default Python version.
After resolving errors, explicitly regenerate and review the deletion-only diff:

```shell
uv run --python 3.11 --locked --group lint --group test python scripts/check_type_baseline.py --write-baseline
```

Adding debt needs issue-backed review; never refresh a baseline just to turn CI
green. Static checks do not prove container startup or user-facing runtime
behavior. See issues #274-#278 for the initial gardening work.

To track that debt over time, print deterministic counts (suppressions,
skip/xfail markers, comment lines, per-file lint exceptions, type-baseline
size) and the 30-day revert rate, optionally with the delta from a saved report:

```shell
python scripts/gardening_report.py --json > gardening.json
python scripts/gardening_report.py --previous gardening.json
```

`tests/test_feature_map.py` checks that every row of `docs/features.md` links
an existing guide and test file.

### Documentation and runtime contracts

The instruction-source check in `tests/test_repository_docs.py` compares the
tracked instruction set and normalized text hashes with
`tests/fixtures/agent-context.json`, the selected zero-skills ablation result.
Changing or adding instructions requires updating that evidence explicitly;
the checksum detects drift, not instruction quality or experimental validity.
The always-running CI selection job executes the documentation checks with
`python tests/test_repository_docs.py`, including on documentation-only PRs.

The current pytest suite is under `tests/`. Real-registry tests carry the
`registry_integration` marker; real-scanner tests carry `scanner_integration`.
Both are excluded by default. See [scanner validation](vulnerability-scanning.md#validation)
for its separate opt-in prerequisites.

The SBOM schema regressions require the test-only `jsonschema` package. SPDX
2.3 and CycloneDX 1.4 schemas are checked-in fixtures; validation is offline.

`tests/test_core_boundaries.py` imports every core module and exercises both
module CLI entrypoints with isolated Python (`-I -S`), without site packages.
An audit hook rejects network connections and external processes during these
operations. This checks the dependency-free, offline import/help boundary;
dependency installation and runtime image startup are separate checks.

`tests/test_repository_docs.py` rejects byte-identical copies of nonempty tracked
Markdown documents. Keep one authoritative document and link to it. This checks
exact duplication, not semantic equivalence, stale claims or every link.

```shell
uv sync --locked --group test --group build
uv run --locked --group test python -m pytest --collect-only -q
uv run --locked --group test python -m pytest tests -q
```

The cache regressions cover same-size/same-mtime content edits, layer-affecting
settings, shared blobs, corruption, and concurrent process writers.

Run the marked tests only when network access is intended, and bound execution
time:

```shell
uv run --locked --group test python -m pytest tests -q -o addopts= -m registry_integration
```

The separately opt-in signing tests publish unique tags and signatures to a
disposable real registry and independently verify them with Cosign or
Notation. They require explicit registry, key, OIDC identity and trust-policy
configuration; see [image signing](image-signing.md#real-registry-tests).
They do not run in the default suite or automatically in CI. A separately gated
manual workflow dispatch can exercise Cosign keyless signing. The opt-in
provenance test attests and independently verifies a cosign SLSA attestation,
and checks that a wrong key is rejected; see
[provenance](provenance.md#real-registry-test).

The opt-in generic artifact test, `tests/test_artifact_integration.py`, pushes
a subject and a referring OCI 1.1 artifact to the repository named in
`PYCONTAINER_ARTIFACT_TEST_REPOSITORY`. It then pulls the referrer and lists
referrers. If `oras` is installed, it also checks the result with ORAS. Hermetic
coverage of the same flows, using a synthetic loopback registry, is in
`tests/test_artifact.py`. See [OCI artifacts](oci-artifacts.md#real-registry-tests).

Code pull requests and every main push check Linux and Windows on Python 3.11
and 3.15. New runs cancel superseded runs of the tests workflow for the same PR
or main ref, including their in-flight reusable runtime jobs. Manual runs and
release-tag runs remain independent; release runtime evidence is never reused
from a cancelled CI run.

The change-selection job reads the complete Git diff (both sides of renames).
Only PRs limited to `website/**`, root `README.md`/`AGENTS.md`, or `docs/**/*.md`
skip the Python matrix, packaging, plugin, cache-portability and runtime jobs.
The separate website build/check gate remains unchanged. Workflow changes,
unknown paths, and an empty or unavailable push baseline select all checks;
Git diff errors fail CI. Every main push runs full code/runtime gates even for
documentation changes, so superseding a code push cannot leave it unvalidated.
The always-running `CI gate` requires every selected gating job to succeed,
accepts only intentional skips, and preserves the existing fork-PR runtime
exception. A manually selected keyless preflight or signing matrix must also
succeed. Cache-portability jobs remain non-gating.

Main benchmark trends skip documentation/website-only changes; explicit manual
benchmark and registry-integration inputs retain their behavior. The pinned
setup-uv action already caches uv downloads on hosted PR/main runners; no second
pip cache or additional cache service is needed.
Test logs include the 20 slowest test phases to help
identify future savings without dropping coverage.
`uv run --locked --group build python scripts/smoke_distributions.py` builds
wheel and sdist packages using the pinned build backend, installs each in a
fresh virtual environment, and checks the installed CLI without installing
runtime dependencies. It also checks package name/version, PEP 639 MIT license
metadata and the LICENSE contents in both archives. `--dist-dir dist` tests
existing artifacts without rebuilding; the tag release workflow uploads only
these smoke-tested files.
`python -m pytest tests/test_downstream_dispatch.py -q` hermetically checks the
release notification payload, tag resolution and annotated-tag peeling,
workflow ordering, missing-token behavior, bot-release skip and repeat/rerun
semantics without contacting GitHub or dispatching an event.

Run `python benchmarks/run_build_benchmarks.py --repetitions 3` to write a JSON
trend report. It measures app-layer creation and full local OCI assembly for
cold, warm, unchanged, app-changed, and dependency-changed inputs using a
synthetic empty base. It also measures loopback registry blob upload/download
at multiple sizes against a local synthetic server. These transfer cases are
not external registry throughput; the report excludes real base-image pulls
and runtime startup. Per-sample peak RSS includes Python startup/imports;
`tracemalloc` reports Python-tracked allocations during builder construction,
build work, or the transfer. Compare only matching environments and fixture
settings; no timing threshold is enforced.

The `registry-network-*` cases run a separate-process loopback registry with
injected per-request delay (`--request-delay-ms`) and bandwidth
(`--bandwidth-mbit`, `0` for unlimited, shared or `--bandwidth-scope
per-connection`). For each `--layer-layouts` entry (`COUNTxMIB` or
`MIB+MIB+...`) and `--network-repetitions` sample, they time the real
sequential base pull, local build, cold push and repeat push, then interleave
benchmark-only `RegistryClient` probes with one and `--probe-workers` workers.
Every sample uses fresh repositories, so registry and local caches are cold;
the sequential and both probe variants pull byte-identical base blobs from
separate repositories. The projected saving is the paired 1-worker minus
N-worker probe transfer time, with its share taken against the product pull,
local build and push total. It is an estimate of concurrency headroom,
not a measured product speedup. The delay approximates one round trip per HTTP
request; real HTTPS without connection reuse pays several. Pass
`--layer-layouts` with no value to skip these cases.

Include client construction when comparing push lifecycles: TLS opener setup
can dominate small or already-present uploads. The blob opener is initialized
lazily under a per-client lock, so push-only clients avoid that setup while
concurrent first blob pulls still share one opener and one verifying TLS
context retained by the client. The product-path push
timings include client construction; the probe push timings reuse a client
constructed outside the timed region.

For a real OCI import and startup check on Linux/WSL, install Skopeo,
start a Docker daemon, and allow the builder to pull the selected registry base
image. The script imports the generated OCI layout into Docker and starts a container:

```shell
PYTHONPATH=src timeout 600 python scripts/check_runtime_image.py --base-image python:3.11-slim --platform linux/amd64 --evidence runtime-evidence/linux-amd64.json
```

This check is not part of default pytest. It uses a unique temporary image
tag and removes that tag after execution; registry pulls and image startup are
real runtime evidence, unlike the synthetic benchmark above. The target
platform must match the Docker daemon, so emulated runs fail instead of
producing evidence.

Add `--multi-platform-index` to build an amd64/arm64 index, import the native
target, verify its config digest and run the staged dependency. The tests
workflow runs this check on both native targets and uploads separate
`index-runtime-evidence-*` artifacts. These records are not release evidence;
each target is validated only when its index check actually succeeds.

The `Runtime image check` workflow runs it natively for `linux/amd64` and
`linux/arm64` on selected same-repository code pull requests, every push to main and release
tags. Its gate runs `scripts/verify_runtime_evidence.py`, which passes only
when every required target has exactly one passing full import/startup record
for the current commit, workflow run and attempt, and every startup job
succeeded. Missing (runner unavailable, skipped or cancelled), failed,
incomplete, emulated, dependency-layer-only, stale or duplicate evidence, or a
failed evidence download, fails the gate and is listed under "Not validated"
in the summary. Re-run all jobs rather than only failed jobs so every target
produces evidence in the same attempt. A release cannot be created unless the
gate passes and the release job re-verifies evidence for its own attempt. The
release notes include the validated targets.
The MIT-licensed core is published on version tags via Trusted Publishing after
these gates and GitHub release creation. See
[package releases](github-actions.md#package-releases) for publisher setup,
approval and immutable-upload recovery.

For opt-in lockfile startup evidence, choose `dependency_fixture: lockfile`
when manually dispatching `Runtime image check`, or add
`--dependency-fixture lockfile` to the command above. The committed
`tests/fixtures/runtime-lock` fixture contains offline wheels and a hashed
uv lock. The script checks each selected wheel archive against the lock before
staging; the started container separately checks distribution names and
versions, imports, and installed module and METADATA hashes derived from those
verified wheels. The platform-tagged wheels contain Python only and do not test
native binaries. The evidence records the fixture path, lock digest,
assertion-script digest, package hashes and the two checks separately. The lock
gate compares these with its committed fixture and requires the same commit,
run and attempt for both native targets. Manual lock runs do not replace the
default requirements release gate.
