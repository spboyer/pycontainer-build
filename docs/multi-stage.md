# Copy-only multi-stage configuration

**Status: configuration, validation and stage reader.** v0.5.0 configuration
support and the stage filesystem reader (`pycontainer.stages`) are landed here;
image build integration lands in the rest of the v0.5.0 stack. A real
`pycontainer build` with stages currently stops with an explicit "not
implemented yet" error rather than ignoring the copy declarations.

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
verify platform availability, a source match, symlink containment, copied type
conflicts, tar-layer integrity, or the final merged destination filesystem.
Those checks belong to the stage reader, described below, which runs at build
time.

Digest pinning makes the source identity stable. Until build integration lands,
validation success is not proof that a copy will succeed.

## Stage reader rules

The reader never runs stage content and never extracts it onto the host; it
streams layers from the verified blob store and spools only the selected
regular-file content to a private temporary directory.

- **Resolution.** The stage manifest is pulled by its pinned digest through the
  build's registry auth, mirror and CA settings. From an index, the reader picks
  the manifest for the build platform with the same exact `os/architecture/variant`
  matching used for base images; a missing platform fails with the stage name,
  digest and available platforms. When `base_image_trust` is configured, the
  pinned stage digest must pass the same verification as the base image. Stage
  resolution keeps its own state and never changes the base image.
- **Merged view.** Layers are applied in order and the last writer wins. OCI
  whiteouts (`.wh.<name>`) and opaque whiteouts (`.wh..wh..opq`) hide lower
  layers. Every layer's uncompressed digest must match the config `diff_ids`.
  `gzip` and uncompressed layers are supported; `zstd` layers need Python 3.14
  or newer.
- **Entry types.** Regular files, directories and symbolic links are copied.
  Character and block devices, FIFOs and other special members fail the build
  when selected. A hardlink to a regular file inside the copied source becomes a
  regular-file copy; a hardlink to anything outside it fails.
- **Symlinks.** Link targets, with absolute targets taken from the stage root,
  must resolve inside the copied source within 40 hops. Escaping, dangling and
  looping links fail. Copied links are rewritten relative to their destination.
  A `src` whose last component is itself a symlink is copied as a link, not
  followed. Symlinks in the ancestors of a member or of `src` are resolved inside
  the stage root before matching, so a symlinked directory cannot redirect where
  later members land.
- **Modes.** Setuid and setgid regular files fail unless `copy_from.mode` sets an
  explicit mode; setuid or setgid directories always fail.
- **Tar hardening.** Member names are normalized to canonical POSIX paths.
  Absolute names, `..` components, NUL or control characters, duplicate names in
  one layer, and sparse members fail. PAX `path` and `linkpath` overrides go
  through the same checks. Global PAX headers are ignored for member metadata.
  Extended attributes, POSIX ACLs and other PAX metadata are dropped.
- **Bounds.** A stage may contain at most 100,000 tar members across its layers,
  and one stage read may copy at most 2 GiB of regular-file content. Each
  layer may decompress to at most 64 GiB.
- **Conflicts.** Two entries that resolve to the same destination, or a copied
  non-directory that is a parent of another copied destination, fail.
