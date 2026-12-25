# Filesystem parity contract

pycontainer keeps two read-only readers of OCI layer stacks. `copy_from` and
the source-stage views in `--debug-stages` use the same stage view
(`stages._View`, exposed as `StageView`). [Image inspection](inspection.md),
[structure tests](structure-tests.md), the builder's merged lower filesystem,
and the final-image view in `--debug-stages` use `layer_inspect.Filesystem`.
This contract describes current behavior, not a shared implementation.

## Whiteouts and opaque directories

| Behavior | Stage copy | Inspection and structure tests | Classification |
| --- | --- | --- | --- |
| Ordinary whiteout in a directory | Removes the lower entry and its descendants. | Removes the lower entry and its descendants. | Agree |
| Opaque whiteout in a directory | Hides lower children, not entries added in the same layer. Ordinary whiteouts also run before same-layer entries. | Same ordering: both kinds of whiteout apply before the layer's additions. | Agree |

## Symlink parents during merge

**Differs, needs a compatibility decision.** A layer member below an existing
symlink parent is placed under the symlink's resolved target by the stage
reader. Ordinary and opaque whiteouts below that parent likewise act on the
target's contents. The inspection reader instead raises `LayerInspectionError`
while merging either kind of whiteout or the member. The
[2026-12-22 stop guard](https://github.com/spboyer/pycontainer-build/issues/339#issuecomment-7956092746)
records both results. This difference is about applying tar members, not
looking up paths after a successful merge.

The source-stage diagnostic view lists the affected paths at the resolved
target, just as the copy reader sees them. It is a metadata view, not a content
read or an alias-following lookup. In particular, `StageView.stat()` on the
member's alias path does not find the entry, even though `copy_from` can
follow a symlink in the source's parent path and copy the entry.

## Hardlinks

| Behavior | Stage copy | Inspection and structure tests | Classification |
| --- | --- | --- | --- |
| Valid link to an existing file | Binds to the file bytes at the point the hardlink is applied, even if the target path is later overwritten. | Binds to the same original bytes through the retained inode. | Agree |
| Selected link whose bound target path is outside the selection or has since been removed | Requires the target path to be in the same copy selection. A successful copy materializes the hardlink as a regular file. | Has no copy set and can still read the bytes after the target path is removed. | Intentional difference |
| Dangling hardlink at merge time | Keeps the entry in the view and raises `StageError` if it is selected. An unrelated copy can succeed. | Aborts the merge with `LayerInspectionError`, before an unrelated read can happen. | Differs, needs a compatibility decision |

The timing difference for a dangling hardlink is the second finding in the
[2026-12-22 stop guard](https://github.com/spboyer/pycontainer-build/issues/339#issuecomment-7956092746).

## Symlink lookup and dot-dot

| Behavior | Stage copy | Inspection and structure tests | Classification |
| --- | --- | --- | --- |
| Absolute and relative link targets | Starts absolute targets at the stage root and relative targets at the link's parent. | Content reads start at the image root or the link's parent, respectively. | Agree |
| `..` after following a symlink | When resolving a link target, applies `..` after expansion, not to the symlink's lexical parent. A configured `src` cannot contain `..`. | Applies `..` after expansion for content reads. | Agree |
| `..` at the root during link expansion | Stays at the stage root; a copied link must still pass containment checks. | Fails a content read that would traverse above the image root. | Differs, needs a compatibility decision |
| Final symlink | Treats a selected final symlink as a link, requires its destination and followed symlinks to be within the copy set, and rewrites it relative to its new location. | Metadata lookup does not follow the final symlink; a content read follows it without a copy-set restriction. | Intentional difference |

## Selection, limits, and errors

| Behavior | Stage copy | Inspection and structure tests | Classification |
| --- | --- | --- | --- |
| Selection | Selects files, directories or last-segment globs, maps them to destinations, and rejects no-match or conflicting destinations. | Merges the whole image; `read_merged_file()` reads one named file. It does not expand globs or map copy destinations. | Intentional difference |
| Limits | Bounds the total stage tar members and uncompressed layer bytes before selection. The copy-byte budget is cumulative across selected regular-file content. | Uses archive, image-member and merged-filesystem budgets. `read_merged_file()` also enforces a caller-supplied `max_bytes` for each read. | Intentional difference |
| Errors | Reader and selection failures use `StageError`; destination conflicts have their own subclass. | Filesystem and read failures use `LayerInspectionError`. An integrity check can raise `BlobIntegrityError` instead. | Intentional difference |

## Compatibility boundary

A future shared implementation would have to preserve each caller's accepted
inputs, selected paths, output mapping and bytes, limits, failure timing and
errors, including what stage diagnostics can show before a copy fails.
Changing symlink-parent handling, dangling-hardlink timing, root traversal,
selection, or limit and error behavior requires a separate compatibility
decision. No unification, error normalization, dependency or daemon is
introduced here.

The characterization tests exercise synthetic layers against the existing
readers. They do not run an image or prove native runtime behavior.
