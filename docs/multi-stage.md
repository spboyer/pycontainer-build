# Copy-only multi-stage configuration

**Status: configuration and validation.** v0.5.0 configuration support is
landed here, while stage reading and image build integration land in the rest of
the v0.5.0 stack. A real `pycontainer build` with stages currently stops with an
explicit "not implemented yet" error rather than ignoring the copy declarations.

## Configuration

Declare digest-pinned source images under `stages` and copy selected paths into
the final target:

```toml
[tool.pycontainer]
target = "final"

[[tool.pycontainer.stages]]
name = "tools"
base = "ghcr.io/astral-sh/uv@sha256:<64 lowercase hex>"

[[tool.pycontainer.copy_from]]
stage = "tools"
src = "/uv"
dest = "/usr/local/bin/"
owner = "0:0"
mode = "0755"
```

The same `stages` and `copy_from` arrays of tables work under `[build]` in a
`pycontainer.toml` file and with an explicit `--config` path.

`target = "final"` is required when any stages are declared. `final` is the only
supported target in this slice. Stage names must match
`^[a-z][a-z0-9_-]{0,62}$`; `final` and duplicate names are not allowed.
Every `copy_from.stage` must name a declared stage. Declared but unused stages
produce a warning.

Stages are copy-only. `run`, `cmd`, `script`, `shell`, `entrypoint`, nested
`copy_from`, and all other undeclared stage or copy keys are rejected. Stage
bases must be valid image references ending in a `sha256` digest with 64
lowercase hexadecimal characters; a tag plus digest is accepted because the
digest is authoritative.

## Paths and mapping

`src` and `dest` are absolute, normalized POSIX paths. Backslashes, NUL
characters, `..` and `.` segments, and empty segments such as `//` are rejected. Destinations cannot be `/`, `/proc`, `/sys`, `/dev`, or
anything beneath those special trees.

Globs are supported in the last segment of `src` only; `**` is not supported.
Malformed bracket expressions are rejected. A globbed or trailing-slash source
requires a destination ending in `/`. The intended mapping rules are:

- a file copied to a directory destination lands at `<dest>/<basename>`;
- a file copied to another path lands exactly at that path;
- a directory without a trailing slash keeps its own basename;
- a directory with a trailing slash contributes its contents;
- each glob match contributes its basename under the destination directory.

Configuration validation rejects two single-path entries with the same
normalized destination, a glob whose pattern matches another entry's explicit
destination in the same directory, and a file destination that is a parent of
another destination, including a directory destination that equals it.
Repeating the same globbed or contents copy is rejected. Globbed and
trailing-slash (contents) sources may share a destination directory; whether their matches collide, and whether a source is a
file, directory or symlink, is determined while reading the stage image and is
therefore deferred to build time.

## Ownership and permissions

`owner`, when present, is `uid:gid`; both values must be decimal integers from
0 through 4294967295. Without `owner`, the copied source ownership is intended
to be preserved, but that is not guaranteed to match users defined in the final
image. Prefer an explicit numeric owner for predictable runtime permissions.

`mode` is a four-digit octal string from `0000` through `0777` and applies to
regular files. Setuid, setgid and sticky bits are intentionally unsupported.

## Safety limits

Configuration validation is offline and does not pull stage images. It cannot
yet verify platform availability, a source match, symlink containment, copied
type conflicts, tar-layer integrity, or the final merged destination
filesystem. Those checks belong to the stage reader and build integration in
the later PRs of the stack.

Digest pinning makes the source identity stable. Stage image content and copy
results remain unavailable until build support lands, so validation success is
not proof that a copy will succeed.

