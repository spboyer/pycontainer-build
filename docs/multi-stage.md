# Copy-only multi-stage configuration

**Status: supported for copy-only image builds.** Builds (since v0.5.0, current in v0.7.0) resolve
digest-pinned stages and copy files, directories and symlinks into the final
image. Stages do not execute `RUN` steps.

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
- a directory with a trailing slash contributes its contents and still creates the
  destination directory when empty;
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
0 through 4294967295. Without `owner`, copied source ownership is preserved. That ownership may not
match users defined in the final image, so prefer an explicit numeric owner for
predictable runtime permissions. In reproducible builds owner names are cleared;
numeric IDs remain. An explicit owner always clears source user and group names.

`mode` is a four-digit octal string from `0000` through `0777` and applies to
regular files. Setuid, setgid and sticky bits are intentionally unsupported.

## Safety limits

Configuration validation is offline and does not pull stage images. It cannot
verify platform availability, a source match, symlink containment, copied type
conflicts, tar-layer integrity, or the final merged destination filesystem.
Those checks belong to the stage reader, described below, which runs at build
time.

Digest pinning makes the source identity stable, but validation success is not
proof that a copy will succeed.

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
  resolution keeps its own state and never changes the base image. Because one
  build trust policy names one repository, a stage from any other repository
  fails the build while trust is required rather than skipping verification.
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

## Build integration

All selected `copy_from` entries are written to one uncompressed, deterministic
layer. It is placed after dependency layers and before the application layer.
Declarations retain their order; members within a declaration are sorted by
source path. Missing destination parents are added as directories. A destination
whose lower-image ancestor is a symlink fails, as does a copy that changes the
type of an existing lower-image path.

The copy layer contributes one OCI history record that names every stage digest,
source and destination. Builder-layer DiffIDs are the digests of their
uncompressed tar bytes, and history is checked one-for-one against layers.
Squashing includes the copy layer and replaces all builder-layer history with
one squash record naming the copy sources.

Copy-layer caching is platform-specific and separate from application-layer
caching. Its key includes stage index and platform-manifest digests, normalized
copy specifications, owner, mode, reproducibility and compression type.

`--dry-run` and preview do not pull stage blobs, consult the cache, or write to a
registry. Their plans list stages and copy declarations in order. Preview marks
stage-copy provenance as not previewed while still comparing the final planned
application layer.

## Debugging stages

Copy-only builds can opt in to metadata diagnostics with:

```text
pycontainer build --debug-stages[=on-failure|always] [--debug-dir PATH]
```

The bare `--debug-stages` flag means `on-failure`: a report is emitted when
stage resolution, stage trust, copy selection, destination conflict handling,
or final layout writing fails. `always` emits the same report after a
successful build. Without the option, builds perform no additional inspection,
produce no report, and preserve their existing output. `--debug-dir` writes
`stage-report.json` to that directory. Each report replaces the previous one
atomically; an existing symlink at that name is replaced, never followed. If the
report cannot be written, a warning is printed and the build's exit status is
unchanged.

The text and JSON reports contain each reachable stage's name, base reference,
resolved digest and platform, every copy declaration's status, and the final
layout milestone. A no-match copy includes at most ten nearby existing paths.
Milestones that were not reached are labeled `not reached`. Failure messages
pass through the build's redaction; reports contain metadata only, never file
contents.

Python version matrix builds report each child separately. The JSON report keeps
the top-level `schemaVersion`, `mode`, `status` and `failure`, and lists one
`variants` entry per Python version with its own `python`, `status`, `failure`,
`stages` and `finalImage`. The failing child carries the failure; children that
finished keep their written final images, and later children stay `not reached`.
Single builds keep the unqualified shape without `variants`.

When both standard input and standard output are TTYs, a report also offers a
read-only browser:

```text
stages
use NAME|final
ls [PATH]
stat PATH
find GLOB
help
exit
```

In a Python version matrix, browser names are qualified by child:
`use py3.11/tools` selects stage `tools` for Python 3.11 and `use py3.12/final`
selects the Python 3.12 final image. Unqualified names apply only to single
builds.

`stat` prints only path, type, mode, uid, gid, size, link target, owning layer
(final view) and extended-attribute names. Extended-attribute values, digests and
timestamps are never shown, so values such as tokens stored in xattrs stay out
of diagnostics; `pycontainer inspect` output is unchanged.

The browser reads the stage views already used by `copy_from` and the merged
final-layer view. It does not provide file contents, a shell, command
execution, resume, or writes. CI and redirected use never prompt; leaving by
`exit` or EOF preserves the build's exit status, while Ctrl-C exits 130.

Diagnostics do not make extra layer copies. Stage metadata remains in memory
and selected regular-file content uses the existing private spool, which is
removed on every exit path. `--debug-dir` is used only for the JSON report.

Stage diagnostics cover the copy-only build phase. Push, post-build image
validation, and listener-record failures retain their existing output and are
not included. There are no `RUN` stages, shell execution, resume points, or
file-content commands to diagnose.
