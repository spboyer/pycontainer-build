# uv-managed app

A minimal standard-library HTTP app managed by [uv](https://docs.astral.sh/uv/).
pycontainer-build is a pinned development dependency, so `uv run` installs
and runs the builder inside the project's environment. See the
[uv guide](../../docs/uv.md) for the other uv workflows.

## Files

- `pyproject.toml`: project metadata, the `dev` dependency group, a
  `[tool.uv.sources]` pin and the `[tool.pycontainer]` build settings.
- `app/main.py`: the application, started with `python -m app.main`.

The `[tool.uv.sources]` entry pins pycontainer-build to a verified commit.
For a released install, use a release tag such as
`{ git = "https://github.com/spboyer/pycontainer-build", tag = "v0.10.0" }`, or
the PyPI requirement `pycontainer-build==0.10.0` in the `dev` group.

## Build

From this directory:

```bash
uv run pycontainer build --config pyproject.toml --dry-run
```

The dry run prints the build plan without pulling the base image. Remove
`--dry-run` to write the OCI layout to `dist/image`. The `[tool.pycontainer]`
table applies only because `--config pyproject.toml` names it; command-line
flags override its values.

The app has no runtime dependencies, so `include_deps` stays off. uv creates
`.venv` and `uv.lock` on the first `uv run`; the default excludes keep `.venv`
out of the image.

## Grouped dependency layers

After adding runtime dependencies with `uv add`, use a builder version that
supports grouping (the historical builder pin above may need updating):

```bash
uv add httpx
uv run pycontainer build --config pyproject.toml --include-deps \
  --dependency-layer-strategy explicit --stable-dependency httpx
```

The selected httpx distribution goes into the stable layer; unassigned
transitives go into the frequent layer, followed by application code. Commit
the manifest and lock updates. After at least two distinct tracked lock
snapshots exist, history grouping can use a fixed commit:

```bash
uv run pycontainer build --config pyproject.toml --include-deps \
  --dependency-layer-strategy history --dependency-history-ref COMMIT_SHA
```

Missing or shallow history is an error. Explicit grouping also works with
Poetry, Pipenv, PDM static-URL locks, requirements and compatible pure-Python
virtualenvs; their ordinary source-selection and compatibility rules still
apply. See [dependency grouping](../../docs/local-development.md#grouping-dependencies)
for cache eligibility and ownership limitations. These commands do not verify
container startup.
