# Publication and integration note

This is the historical audit report for commit `7c25b5f`, published as review
evidence. Its PR status, file counts and validation results describe that
snapshot, not the current PR head. Main was subsequently merged at the commit
recorded in [publication-manifest.json](publication-manifest.json); the sole
instruction conflict retained the exact evaluated C text. Both incoming
feature guides and all incoming implementation/tests were preserved.

After integration, 426 targeted tests passed, including preview and framework
detection. The experiment was not rerun or relabeled against the newer code.
The inventory, raw audits and evaluation harnesses are compressed archival data
in [evidence.zip](evidence.zip), avoiding megabytes of searchable instruction
restatements. Every original file and its exact hash is preserved.
Only report links and this publication note differ from the original report.
Raw trial transcripts, patches and wheels remain in the original Copilot
session files; they are not bundled in this repository snapshot.

---

# Agent-text audit: results and complete file disposition

## Result

The registered rule selects **C, minimal root instructions**. All nine valid
zero-skills confirmation runs scored **10/10**; the larger sets did not earn
the required two-point median advantage. Automatic instruction text fell from
34,930 to 230 Windows checkout bytes (99.34%); normalized LF text fell from
34,384 to 225 bytes. Root AGENTS alone was 33,767 checkout bytes.

Final commit: `7c25b5fb43ca17c7a5ba6933afee36d0e01ab43d`.
Branch: `spboyer-agent-text-audit-ablation`.
**PR state: no PR created; no push or merge performed.** Both implementation
commits use `7681382+spboyer@users.noreply.github.com`.
The earlier enforcement commit is `ed204cd0c0ff7ea38865d1da602f0822df5aee4a`.

## Registered experiment and scorecard

One real metadata-extension task: add optional healthcheck start-interval
through normalization, both TOML paths, BuildConfig, nanosecond OCI metadata,
inheritance/replacement, tests and user documentation. These trial feature
patches were **not** incorporated into the audit branch.

Each condition used three fresh isolated repositories and fresh task-agent
runs, with the same code and readable reference documents. Initial Git trees
were verified identical in path/mode/type/blob identity except the two
registered instruction paths. All nine Git directories and homes are distinct,
with no remotes or Git object alternates. A used full
instructions plus bridge; B used domain-only instructions; C used minimal
root instructions and no extra automatically injected documents or skills.
The agents were `mai-code-2-flash`; the independent blinded judge was
`mai-code-2`. Six frozen automated groups and four binary judge criteria
produce the ten-point score.

The rule was timestamped before inference: start at C, retain B only with a
median gain of at least two points and no more failed automated groups, then
apply the same test to A against the selected set. Ties prefer smaller text.

| Confirmation arm | Three scores | Median | Failed automated groups | Instruction bytes | Median CLI-reported system tokens |
|---|---|---:|---:|---:|---:|
| A | [10, 10, 10] | 10 | 0 | 34,930 | 15,306 |
| B | [10, 10, 10] | 10 | 0 | 799 | 7,741 |
| C | [10, 10, 10] | 10 | 0 | 230 | 7,641 |

The observed system-token median fell from 15,306 to 7,641 (50.1%).
These are CLI-reported final system-context metrics, **not billed tokens,
total conversation usage or a timing benchmark**.

The original nine runs are explicitly **invalid and excluded**, not pooled:
three built-in skill descriptions were advertised despite plugin isolation.
Original A/B/C scores were respectively `[10,10,9]`, `[9,9,10]`,
`[9,10,10]`; A2 also timed out. A separately timestamped, authorized
confirmation disabled the built-ins and preflighted every home before any
confirmation inference. No replacement confirmation was launched.

## Exposure, benefit and harm

Recorded system snapshots contain each intended instruction source verbatim,
with zero enabled/advertised skills in confirmation. Each judge read exactly
its nine anonymized patches/probe-artifact packets using only view/glob,
without mappings, source repositories, branches or transcripts.
One mistyped external view and one judge glob were denied; neither returned
content. Recorded execution CLI is 1.0.115-5, distinct from launcher 1.0.119-3.
Provider wire payloads were not captured.

The healthcheck guide was explicitly read in **9/9** runs. The placeholder
knowledge index was read in three runs, all A. Root instructions were
automatically exposed in all nine runs, but with their arm-specific texts;
the Copilot bridge was injected in A's three runs without an explicit file
read. Some other guides appeared only as partial content-search returns.

**No confirmation quality benefit or regression was detected from extra
text.** Its observed cost was more system context. Guide retrieval shows
task relevance, not causal necessity: reference availability was not
ablated. Perfect scores impose a ceiling; one task, n=3/arm and one model pair
cannot establish statistical significance, general safety, effects on other
tasks, or that even the minimal root sentences are necessary. Wheel probes
are not container-startup evidence.

There are 68 baseline paths with no explicit read mention
and 63 with no observed content exposure, after including
automatic injection and content-search returns. Exact lists and per-run
detail are in [file-disposition.json (archived)](evidence.zip) and [transcript-audit.json (archived)](evidence.zip).
The complete table below distinguishes all three exposure channels; counts
overlap and refer to logical paths across the nine runs, not identical text.
"Not observed opened" does not mean useless. There were **zero tracked skills
and zero tracked Cursor rules**, so no repository skill bodies were retained
or newly invented.

## Enforcement and pruning

Before pruning, the core import/help contract was committed: isolated Python
`-I -S` imports every core module and exercises both module entrypoints while
denying network connection/DNS and external process audit events. A temporary
module importing pytest made both cases fail; removal restored them.
Existing distribution smoke checks already reject Requires-Dist and check
both console entrypoints; no duplicate metadata policy test was added.

The new duplicate-Markdown check failed on the two architecture copies before
their removal. The evaluated-source hash/set check fails on instruction drift
and new recognized tracked instruction paths; a deliberate root mutation demonstrated
red, then restoration demonstrated green. Both documentation checks now run
in the always-running CI selection job, even when core jobs are skipped.
The evidence fixture records selection/provenance, not an arbitrary size cap
or unconditional ban on a future bridge. Checksums cannot establish quality.

Eight files were deleted: the Copilot bridge, both duplicate obsolete
architecture files, and five obsolete phase/implementation reports.
Useful design rationale moved to the current conceptual guide; stale
TESTING strategy prose was removed, surviving links repaired, and dated
audit/evidence plans retained unchanged. Historical content remains at the
frozen baseline commit. These static stale-reference removals are separate
from the measured automatic-instruction treatment, not attributed to it.

The final targeted suite passed **92 tests** on Python 3.14.4, using
`PYTHONPATH=src` and the worktree interpreter. The standalone CI documentation
command also passed. Website tests passed 3/3; the full website build checked
38 HTML pages, local links/assets/anchors and 35 searchable guides.
Missing website dependencies were restored from the existing lock without
manifest/lock changes. An initial pytest invocation omitted PYTHONPATH and
failed collection; the corrected CI-equivalent invocation passed.
An earlier broad core suite was stopped near 14%: **no full-suite pass is
claimed**. No real-registry or container-runtime test was run for this
documentation/check-only change.

## Inventory coverage and retained-reference policy

The immutable inventory accounts for all **72 Markdown files**, 763,059
Windows checkout bytes (744,036 Git-blob
bytes), and 5,180 substantive candidate claim spans: R=3,625, M=1,021, J=534.
**This is an exhaustive file/nonblank-span inventory, not an exhaustive
source-verified semantic audit.** Many labels are explicitly provisional;
compound lines are not guaranteed to be atomic claims. The inventory records
confidence, evidence and coverage gaps instead of concealing this limitation.

The final 64 retained Markdown files total 566,994 checkout bytes
(196,065 fewer). Of the original 72, eight are deleted, five changed
and 59 retained unchanged. Human usage/reference docs, examples, marketing,
fixture notes and dated evidence are not automatically injected instructions.
They were not deleted merely because a single task did not open them or a
heuristic classified a factual restatement. Broader semantic pruning remains
unproven; this audit must not be presented as complete causal proof for every
remaining document or sentence.

## Every baseline file: kept or pruned

Bytes are Windows checkout measurements. Exposure columns are automatic
injection / explicit-read mentions / partial content-search returns.
Per-claim classifications remain in the frozen inventory rather than being
silently replaced by these file-level dispositions.

| Baseline file | Final disposition | Bytes before -> after | Auto / read / search |
|---|---|---:|---:|
| `.github/copilot-instructions.md` | deleted: A failed retention rule | 1,163 -> 0 | 3 / 0 / 0 |
| `AGENTS.md` | rewritten: selected C | 33,767 -> 230 | 9 / 5 / 0 |
| `ARCHITECTURE.md` | deleted: obsolete design/report | 30,289 -> 0 | 0 / 0 / 0 |
| `README.md` | repaired roadmap link | 84,964 -> 85,064 | 0 / 3 / 4 |
| `docs/ARCHITECTURE.md` | deleted: obsolete design/report | 30,289 -> 0 | 0 / 0 / 0 |
| `docs/AUTHENTICATION.md` | kept unchanged | 19,180 -> 19,180 | 0 / 0 / 0 |
| `docs/REGISTRY_CLEANUP.md` | kept unchanged | 6,046 -> 6,046 | 0 / 0 / 1 |
| `docs/REGISTRY_PUSH.md` | kept unchanged | 16,317 -> 16,317 | 0 / 0 / 1 |
| `docs/TESTING.md` | trimmed stale strategy; documented checks | 35,544 -> 10,912 | 0 / 0 / 1 |
| `docs/azd-integration.md` | kept unchanged | 12,019 -> 12,019 | 0 / 0 / 0 |
| `docs/base-image-trust.md` | kept unchanged | 12,284 -> 12,284 | 0 / 0 / 0 |
| `docs/build-history.md` | kept unchanged | 4,935 -> 4,935 | 0 / 0 / 0 |
| `docs/ci/circleci.md` | kept unchanged | 3,358 -> 3,358 | 0 / 0 / 0 |
| `docs/ci/gitlab.md` | kept unchanged | 3,722 -> 3,722 | 0 / 0 / 0 |
| `docs/ci/jenkins.md` | kept unchanged | 3,789 -> 3,789 | 0 / 0 / 0 |
| `docs/deployment-artifacts.md` | kept unchanged | 6,066 -> 6,066 | 0 / 0 / 0 |
| `docs/dockerfile-import.md` | kept unchanged | 10,192 -> 10,192 | 0 / 0 / 0 |
| `docs/github-actions.md` | kept unchanged | 13,915 -> 13,915 | 0 / 0 / 0 |
| `docs/health-checks.md` | kept unchanged | 3,891 -> 3,891 | 0 / 9 / 7 |
| `docs/image-signing.md` | kept unchanged | 16,217 -> 16,217 | 0 / 0 / 0 |
| `docs/images-and-dependencies.md` | kept concise design rationale | 4,024 -> 4,224 | 0 / 0 / 0 |
| `docs/index.md` | kept unchanged | 353 -> 353 | 0 / 3 / 0 |
| `docs/init-config.md` | kept unchanged | 7,604 -> 7,604 | 0 / 0 / 0 |
| `docs/inspection.md` | kept unchanged | 6,188 -> 6,188 | 0 / 0 / 0 |
| `docs/layer-squashing.md` | kept unchanged | 10,259 -> 10,259 | 0 / 0 / 0 |
| `docs/libc-codename-mappings.md` | kept unchanged | 16,747 -> 16,747 | 0 / 0 / 0 |
| `docs/local-development.md` | repaired architecture links | 27,148 -> 27,158 | 0 / 0 / 0 |
| `docs/metadata.md` | kept unchanged | 7,119 -> 7,119 | 0 / 0 / 0 |
| `docs/multiple-tags.md` | kept unchanged | 6,916 -> 6,916 | 0 / 0 / 0 |
| `docs/oci-artifacts.md` | kept unchanged | 12,243 -> 12,243 | 0 / 0 / 0 |
| `docs/plans/2026-11-19-maintenance-plan.md` | kept unchanged | 7,647 -> 7,647 | 0 / 0 / 0 |
| `docs/plans/2026-11-19-performance-maintenance-design.md` | kept unchanged | 16,595 -> 16,595 | 0 / 0 / 1 |
| `docs/plans/2026-11-22-execution-backend-host-probe.md` | kept unchanged | 6,098 -> 6,098 | 0 / 0 / 0 |
| `docs/plans/2026-11-22-system-package-installation.md` | kept unchanged | 9,560 -> 9,560 | 0 / 0 / 0 |
| `docs/plans/2026-11-22-vulnerability-scanning-design.md` | kept unchanged | 2,636 -> 2,636 | 0 / 0 / 0 |
| `docs/plans/2026-11-23-private-signature-discovery-design.md` | kept unchanged | 5,383 -> 5,383 | 0 / 0 / 0 |
| `docs/plans/2026-11-24-pycontainer-website-design.md` | kept unchanged | 2,555 -> 2,555 | 0 / 0 / 0 |
| `docs/pre-commit.md` | kept unchanged | 5,201 -> 5,201 | 0 / 0 / 0 |
| `docs/provenance.md` | kept unchanged | 10,059 -> 10,059 | 0 / 0 / 0 |
| `docs/quickstart.md` | kept unchanged | 3,648 -> 3,648 | 0 / 0 / 0 |
| `docs/security-fragments.md` | kept unchanged | 10,720 -> 10,720 | 0 / 0 / 0 |
| `docs/skaffold-tilt.md` | kept unchanged | 7,262 -> 7,262 | 0 / 0 / 0 |
| `docs/system-packages.md` | kept unchanged | 4,419 -> 4,419 | 0 / 0 / 0 |
| `docs/uv.md` | kept unchanged | 4,966 -> 4,966 | 0 / 0 / 0 |
| `docs/validate-config.md` | kept unchanged | 4,554 -> 4,554 | 0 / 0 / 0 |
| `docs/validation.md` | kept unchanged | 14,280 -> 14,280 | 0 / 0 / 0 |
| `docs/vulnerability-scanning.md` | kept unchanged | 14,670 -> 14,670 | 0 / 0 / 0 |
| `examples/README.md` | kept unchanged | 4,976 -> 4,976 | 0 / 0 / 0 |
| `examples/cross-platform/README.md` | kept unchanged | 10,646 -> 10,646 | 0 / 0 / 0 |
| `examples/editor-task-runners/README.md` | kept unchanged | 7,972 -> 7,972 | 0 / 0 / 0 |
| `examples/fastapi-app/README.md` | kept unchanged | 4,329 -> 4,329 | 0 / 0 / 0 |
| `examples/skaffold/README.md` | kept unchanged | 1,184 -> 1,184 | 0 / 0 / 0 |
| `examples/tilt/README.md` | kept unchanged | 1,194 -> 1,194 | 0 / 0 / 0 |
| `examples/uv-app/README.md` | kept unchanged | 1,379 -> 1,379 | 0 / 0 / 0 |
| `marketing/social-media/CHECKLIST.md` | kept unchanged | 4,144 -> 4,144 | 0 / 0 / 0 |
| `marketing/social-media/README.md` | kept unchanged | 2,406 -> 2,406 | 0 / 0 / 0 |
| `marketing/social-media/devto-blog-post.md` | kept unchanged | 14,478 -> 14,478 | 0 / 0 / 0 |
| `marketing/social-media/launch-guide.md` | kept unchanged | 12,322 -> 12,322 | 0 / 0 / 0 |
| `marketing/social-media/linkedin-post.md` | kept unchanged | 2,628 -> 2,628 | 0 / 0 / 0 |
| `marketing/social-media/twitter-post.md` | kept unchanged | 3,392 -> 3,392 | 0 / 0 / 0 |
| `plan/IMPLEMENTATION_PLAN.md` | deleted: obsolete design/report | 33,166 -> 0 | 0 / 0 / 0 |
| `plan/PHASE2_COMPLETE.md` | deleted: obsolete design/report | 5,676 -> 0 | 0 / 0 / 0 |
| `plan/PHASE3_COMPLETE.md` | deleted: obsolete design/report | 15,228 -> 0 | 0 / 0 / 0 |
| `plan/PHASE3_SUMMARY.md` | deleted: obsolete design/report | 14,477 -> 0 | 0 / 0 / 0 |
| `plan/PHASE4_COMPLETE.md` | deleted: obsolete design/report | 7,918 -> 0 | 0 / 0 / 0 |
| `plugins/README.md` | kept unchanged | 6,451 -> 6,451 | 0 / 0 / 0 |
| `plugins/hatch-pycontainer/README.md` | kept unchanged | 9,208 -> 9,208 | 0 / 0 / 0 |
| `plugins/poetry-pycontainer/README.md` | kept unchanged | 9,018 -> 9,018 | 0 / 0 / 0 |
| `plugins/vscode-pycontainer/README.md` | kept unchanged | 7,752 -> 7,752 | 0 / 0 / 0 |
| `tests/fixtures/lockfiles/README.md` | kept unchanged | 1,101 -> 1,101 | 0 / 0 / 0 |
| `tests/schemas/README.md` | kept unchanged | 2,370 -> 2,370 | 0 / 0 / 0 |
| `website/README.md` | kept unchanged | 2,843 -> 2,843 | 0 / 0 / 0 |

## Preserved evidence

- [inventory.json (archived)](evidence.zip)
- [inventory.md (archived)](evidence.zip)
- [preregistration.md](preregistration.md)
- [confirmation-preregistration.md](confirmation-preregistration.md)
- [scorecard.json](scorecard.json)
- [scorecard.md (archived)](evidence.zip)
- [transcript-audit.json (archived)](evidence.zip)
- [manual-exposure-audit.md (archived)](evidence.zip)
- [judge-blinding-audit.json (archived)](evidence.zip)
- [file-disposition.json (archived)](evidence.zip)
- [cleanup-actions.json (archived)](evidence.zip)
- [initial-repository-isolation.json (archived)](evidence.zip)
- [ablation.py (archived)](evidence.zip)
- [confirmation.py (archived)](evidence.zip)
- [probe.py (archived)](evidence.zip)
- [audit-validation.md (archived)](evidence.zip)


The frozen cleanup record describes its worker's earlier intermediate
validation state; the successful website and final 92-test results above
supersede that temporary dependency blocker, without altering the record.
Raw trial transcripts, patches and built wheels remain in their experiment/
and confirmation/ run directories. Both preregistrations, the original
harness/probes and frozen inventory hashes were reverified when this report
was generated.

Proposed Brain highlight, **not applied**: record this bounded instruction
audit and its evidence links, including the built-in-skill isolation gotcha
and the distinction between injected text and observed file reads. No Brain
write, new cross-session rule or broad generalization is authorized by the
one-task result.
