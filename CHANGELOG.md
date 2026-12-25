# Changelog

All notable changes to this project are documented here.

## Unreleased

## 0.10.0 - 2026-12-25

### Added

- Write opt-in, versioned JSON diagnostics with `pycontainer import
  --diagnostics-json PATH` ([#360](https://github.com/spboyer/pycontainer-build/pull/360)).
  Default output and strict-mode behavior are unchanged; a clean report does
  not prove Dockerfile equivalence.

### Documentation and verification

- Document and characterize where the OCI stage and inspection readers agree
  and differ, without changing either reader
  ([#361](https://github.com/spboyer/pycontainer-build/pull/361)).
- Publish a design contract for a possible single-platform BuildKit frontend
  ([#362](https://github.com/spboyer/pycontainer-build/pull/362)). No frontend,
  BuildKit-compatible result, or daemon dependency ships.

## 0.9.0 - 2026-12-23

Version 0.8.0 was [skipped](https://github.com/spboyer/pycontainer-build/issues/346).

### Added

- Add opt-in Cosign v3 bundle verification for registry base images (#335).
  `signature_format = "bundle"` uses OCI referrers or their fallback index tag
  and verifies the signer and digest, not signed repository provenance. The
  default legacy `.sig` policy retains its exact signed-repository check.

### Verification and maintenance

- Verify Windows file-lock retries and scanner timeout and termination with
  focused tests without changing either wait policy (#276).
- Require actionable reasons for pytest skips and expected failures, including
  optional imports, without running opt-in integration tests by default (#277).
- Run the cache portability script against the installed checkout and ratchet
  down the existing static-analysis baseline (#278).

## 0.7.1 - 2026-12-20

### Fixed

- Dependency staging from a `uv tool install` or `uvx` environment, which does
  not include pip, now stops with an actionable error instead of a Python
  traceback (#344). Before pulling the base image, `build` checks that the
  builder's Python can import pip using the same isolated interpreter flags as
  the real install. If it cannot, the CLI prints the fix (`uv tool install
  --with pip pycontainer-build`, `uvx --with pip ...`, or turn off
  `include_deps`) once on stderr and exits 2. Builds and dry runs that do not
  stage dependencies skip the check.

### Documentation

- The uv guide, README, quickstart and configuration templates guide show
  `--with pip` for uv tool and uvx installs that stage dependencies, including
  the `fastapi` and `flask` templates, which enable staging by default. The
  core package still has no runtime dependencies.

## 0.7.0 - 2026-12-18

### Added

- Add `pycontainer test` (#123), which runs container-structure-test (CST
  schema `2.0.0`) checks offline against an OCI layout, with no container
  runtime, daemon or registry. Every reachable blob is verified, the layers are
  merged once (whiteouts, opaque directories and hardlinks applied), and
  nothing is extracted to the host. Supported sections are `metadataTest`,
  `fileExistenceTests` and `fileContentTests`; `commandTests` and
  `licenseTests` are rejected with a config error, as are unknown keys.
  Configs are JSON, or YAML through the optional `pycontainer-build[yaml]`
  extra. Limits: 1 MiB per config file, 1,000 tests per config, 1,024-character
  regular expressions (Python `re`, not RE2) and 16 MiB of file content per
  test. Exit codes are 0 (all passed), 1 (a test failed) and 2 (usage, config,
  layout or integrity error). Output is text or `--format json`. See
  `docs/structure-tests.md`.
- Add `pycontainer build --debug-stages[=on-failure|always] [--debug-dir PATH]`
  (#168), inspect-only diagnostics for copy-only stage builds. The report on
  stderr covers each stage's base, resolved digest and platform, every
  `copy_from` status (a no-match lists up to ten nearby existing paths) and the
  final-layout milestone; `--debug-dir` also writes `stage-report.json`. When
  stdin and stdout are TTYs, a read-only browser (`stages`, `use`, `ls`,
  `stat`, `find`) shows metadata only: no file contents and extended-attribute
  names without values. There is no shell, command execution, resume or write.
  Python version matrix builds report each child separately. The build's exit
  status is unchanged, and builds without the flag do no extra work. See
  "Debugging stages" in `docs/multi-stage.md`.
- Add the optional `yaml` extra (`PyYAML>=6.0`) for YAML structure-test
  configs. The core package still has no runtime dependencies, and the
  distribution smoke check now allows only requirements gated on a declared
  extra.

### Changed

- Expose a shared `merge_layers`/`read_merged_file` seam in `layer_inspect`
  (#336), so `pycontainer inspect`, the builder's merged lower-image view and
  the new structure tests and final-image stage diagnostics share one
  layer-merge path. Merged file reads apply `..` after symlink expansion rather
  than lexically. Stage source views still use their own reader (#339).
- Move shared lockfile test fixtures into `tests/conftest.py` (#275).

### Known follow-ups

- Unify `stages._View` with `layer_inspect.Filesystem` (#339).

## 0.6.0 - 2026-12-16

### Removed

- **Breaking:** Remove the deprecated `--allow-pdm-filename-only` option and
  `allow_pdm_filename_only` setting (#323), as scheduled in 0.5.0. PDM locks
  must now use the `static_urls` strategy, and filename-only locks fail closed
  for both single and grouped dependency layers. Passing the option, or setting
  `allow_pdm_filename_only` in `[tool.pycontainer]` or `pycontainer.toml`'s
  `[build]` table (even to `false`), now fails with an actionable error. To
  migrate, remove the option or setting and relock with
  `pdm lock -S static_urls`. `static_urls` PDM locks remain supported unchanged.
  The Hatch plugin likewise rejects `allow-pdm-filename-only`, and the Poetry
  plugin rejects it in `[tool.pycontainer]`.

### Added

- Add opt-in listener records (#232). `build --write-listener-record PATH`
  atomically writes deterministic JSON bound to the built manifest, config,
  platform and image-index digests, with statically established listener
  claims (command ports, Gradio default or source-literal ports read from the
  emitted layers, or allowlisted port environment variable names, never
  values). It creates `PATH` or replaces an existing listener record there,
  never another file; a `PATH` inside the build context is excluded from
  build inputs as that one literal file, so the next build does not package
  it. `validate image --listener-record PATH` compares a
  matching record's claim with the exposed TCP ports as advisory PCB014.
  Records are never discovered implicitly, are not authenticated and do not
  prove a bind; PCB009 and PCB010 are unchanged, and nothing changes without
  these flags.
- Extend stable/frequent dependency layer grouping (#33). With
  `--dependency-layer-strategy explicit`, grouping now supports Poetry and
  Pipenv locks, requirements files and compatible pure-Python virtualenvs in
  addition to uv and PDM `static_urls` locks, partitioning the one verified
  installation without a second resolution. History-based grouping supports
  all four lock formats; Poetry, Pipenv and PDM require clean, tracked
  manifests and validate each historical lock against its historical manifest,
  while requirements and virtualenv history, and missing or shallow Git
  evidence, fail explicitly. Recorded PDM artifact URLs and hashes are now part
  of dependency cache identity. Requirements and virtualenv grouping still
  stage on every build, and virtualenvs are not dependency-cache eligible. The
  default `single` strategy is unchanged. Evidence is a hosted grouped-image runtime check and loopback-registry layer reuse; no external-network speedup is claimed.
- Add the versioned safe Actions workflow `.github/workflows/pycontainer-build-safe-v0.6.0.yml` (#167). It is now the documented default; `pycontainer-build.yml` is explicitly legacy and unprotected and should not be used for new setups.

### Fixed

- Recognize Jupyter `--LabApp.port` as a listener port during image validation (#122).
- When redirected output uses a legacy code page such as cp1252 on Windows,
  characters it cannot encode are now written as backslash escapes (for example
  `\u03a9`) instead of `?`, so `validate config` diagnostics name the source
  file losslessly (#313). This fixes a v0.5.0 bug.

### Changed

- Roll up Dependabot development and CI tooling updates (#314, #321).

## 0.5.0 - 2026-12-09

### Added

- Add copy-only multi-stage builds through `stages` and `copy_from` configuration. A stage is a digest-pinned image, `target = "final"` is required, and stage indexes resolve independently for each build platform. When `base_image_trust` is configured, stage verification uses the same trust policy and fails closed for repositories outside that policy.
- Merge all selected stage files, directories, and symlinks into one deterministic copy layer between dependency and application layers. Empty directory-contents copies still create their destination directory. The copy layer has its own platform-specific cache, and preview and `--dry-run` plans list declared stages and copies without pulling stage blobs.

`RUN` steps are not supported yet; issue #22 remains open for executable multi-stage steps.

### Changed

- The deprecated `allow_pdm_filename_only` opt-out (`--allow-pdm-filename-only`) is still accepted in 0.5.0. Its removal is now scheduled for v0.6.0, and the deprecation warning, CLI help, and docs say so.

## 0.4.2 - 2026-12-08

### Fixed

- The first declared `[project.scripts]` callable now receives standard
  console-script argument and exit semantics, with static root/`src/` module
  resolution and actionable metadata errors for invalid or unresolvable
  declarations (#285).
- `build --dry-run --push` now remains a no-mutation preview, reports resolved
  redacted push targets without requiring authentication, and no longer claims
  that an image was built, including Python version matrices (#286).

## 0.4.1 - 2026-12-05

### Fixed

- Locked grouped dependency builds now mark installed-wheel provenance
  incomplete, matching single-layer locked builds. Strict provenance validation
  therefore fails before layout or tag output is written for cold and cached
  grouped builds instead of claiming complete evidence (#270).
- Docker authentication config loading now treats missing, unreadable,
  malformed, invalid UTF-8, and non-object JSON config as no credentials.
  Unexpected errors propagate instead of being silently swallowed (#274).
- PDM locks that contain only filenames now fail closed by default. Relock with
  `pdm lock --strategy static_urls` so the selected wheel URLs and hashes are
  recorded, or use the temporary migration opt-out below (#59).
- Automated GitHub and PyPI releases now emit a best-effort
  `pycontainer-released` repository dispatch containing the tag, resolved
  release commit, and version. The optional
  `DOWNSTREAM_DISPATCH_TOKEN` secret is only used for this downstream
  notification and does not affect a successful release when absent (#253).

### Migration for PDM filename-only locks

`pdm.lock` files without the `static_urls` strategy are rejected unless
`--allow-pdm-filename-only` or `allow_pdm_filename_only = true` is explicitly
set in `[build]` or `[tool.pycontainer]`. The opt-out preserves the previous
single-index, filename-based install: hashes are still checked, but the lock
does not prove each artifact's source. It is unavailable for grouped dependency
layers, emits one deprecation warning per build, and is removed in v0.5.0.

Prefer relocking:

```bash
pdm lock --strategy static_urls
```

Static URLs require stable public HTTPS artifact locations. Credential-bearing,
query-bearing, signed, redirecting, and otherwise unstable URLs remain
unsupported; use the opt-out only while migrating an index that the existing
single-index authentication path can resolve.
