# Copy-only multi-stage uv example

This minimal app copies the `uv` binary from a digest-pinned upstream stage and
then runs it from the final Python image. It uses the pinned reference exercised
by `scripts/check_runtime_image.py --copy-stage`:

```text
ghcr.io/astral-sh/uv:0.9.17@sha256:5cb6b54d2bc3fe2eb9a8483db958a0b9eebf9edff68adedb369df8e7b98711a2
```

## Files

- `pycontainer.toml`: declares the final target, source stage, and copy mapping.
- `app.py`: verifies that the copied `/usr/local/bin/uv` binary is present, then
  prints a message.

## Preview

From this directory, inspect the plan without pulling stage blobs:

```bash
pycontainer build --config pycontainer.toml --dry-run --verbose
```

Remove `--dry-run` to write the OCI layout to `dist/image`. The build resolves
the stage manifest for each target platform, verifies its layer DiffIDs while
reading `/uv`, and places one deterministic copy layer between dependency and
application layers. The final application still runs as ordinary Python.

This release is copy-only: stages cannot execute `RUN`, `cmd`, `script`,
`shell`, or `entrypoint`. See the [multi-stage guide](../../docs/multi-stage.md).
