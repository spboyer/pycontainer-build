# Changelog

All notable changes to this project are documented here.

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
