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
After v0.4.0 is published, replace it with a release tag, for example
`{ git = "https://github.com/spboyer/pycontainer-build", tag = "v0.4.0" }`, or
with the PyPI requirement `pycontainer-build==0.4.0` in the `dev` group.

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
