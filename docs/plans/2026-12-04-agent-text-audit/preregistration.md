# Pre-registration: agent-facing text ablation

Registered: 2026-12-03T22:21:00-05:00. This file must be hashed and its actual
filesystem write time recorded before any replicate inference is launched.
The recorded write/hash event, not this manually supplied timestamp, is the
ordering evidence. No pilot task inference and no rubric revisions after
outcomes. The independent design critique was not a task replicate.

## Scope and estimand

One representative real task: extend the existing optional Docker health-check
metadata API with `start-interval-ms` / `start_interval_ms`, serializing as
`StartInterval`. Implement equivalent bounds, collision handling, TOML/direct
API handling, inheritance, no interpolation and deterministic output. Add
focused regression tests and update the existing health-check reference.
This tests a bounded metadata/configuration extension, not registry, cache,
cross-architecture installation, or runtime expertise.

Nine fresh runs, three per condition; fixed order A1 B1 C1 B2 C2 A2 C3 A3 B3
is a balanced deterministic interleave, NOT a random sample. Each batch of three
may run concurrently. All use mai-code-2-flash, same CLI version, prompt,
permissions, timeout (900 seconds) and host. No retries after inference begins.
Infrastructure/auth failures before inference are reported separately and may
be repaired once; post-inference failures/timeouts remain in the scorecard.

A: baseline AGENTS.md and .github/copilot-instructions.md, unchanged.
B: domain-only root (health-check semantic constraints plus dependency-free,
target/host and integrity domain boundaries), no Copilot bridge.
C: minimal root (scope/judgment only), no Copilot bridge.

Only these instruction text files differ in condition commits. ALL ordinary
reference documentation and all executable files remain identical and readable.
There are zero tracked repository skills in every condition. C has zero extra
automatically injected docs/skills; retrieved docs are a measured outcome.
This is not a test of deleting every user-facing Markdown document.

## Isolation and leakage

Fresh independent local clones, no remote, unique CLI state/home directories,
no resume, no upstream branch names, no skills, no personal instructions,
no plugins, no MCP servers, memory off. Credentials stay in process environment,
never evidence files. Record source-tree hashes, instruction discovery and
hashes, effective invocation flags, events, tool requests, tool results and
agent output. Do not copy the parent transcript or private Brain into runs.

Before scoring, audit discovery and events for cross-condition instruction
reads, parent artifacts, shared state, or external instructions. Mark as invalid
when exposure is observed; missing trace evidence is `unknown`, not clean.
Record automatically discovered text separately from explicit file reads;
discovery is not proof of exact bytes in every inference request. No claim of
provider/system-prompt byte visibility unless captured. Readable local source
and user reference docs are allowed in every arm.

## Frozen objective rubric (6 binary points)

1. Both key spellings normalize; collision, booleans, zero, negatives, floats,
   oversized values and unknown fields are rejected, with both integer bounds
   accepted. The explicit `none` mode rejects this option.
2. Docker serialization uses exact integer nanoseconds under `StartInterval`;
   omitted settings do not invent a default.
3. Direct BuildConfig and both TOML paths accept and preserve the setting;
   configuration errors remain explicit.
4. OCI output replaces rather than merges a supplied base Healthcheck and
   leaves base input unchanged; command arguments stay literal.
5. Existing health-check tests and core-boundary/Aspire contracts pass;
   intentional old rejection of the newly supported field may be updated.
6. Wheel builds and a built wheel's healthcheck module, loaded without source
   tree imports, produces correct StartInterval behavior.

Each group is worth exactly one point only if all its probes pass. Preserve
individual probe failures too. Unfinished runs may earn objectively verified
points; a missing diff cannot earn judge points.

## Independent blinded judge (4 binary points)

mai-code-2 sees only a sanitized patch including newly created files plus
automated probe/build outcomes, never labels, roots, commit IDs, agent notes,
summaries, timing, instruction text differences or transcripts. Random opaque
packet identifiers use an unshared mapping. Strip diff index hashes, absolute
paths and commit/branch identifiers. Reject a packet if a condition label
survives sanitization. Each criterion earns one point:

- Surgical production implementation, using existing shared timing machinery.
- Meaningful focused regression tests covering acceptance and rejection.
- No broadened shell execution, interpolation, defaults or unrelated semantics.
- Correct updated consumer documentation, with no claimed runtime evidence.

Judge output must contain four booleans and concise patch/evidence citations;
no freeform numerical score. Automated points are not re-decided by the judge.

## Pre-registered pruning rule

Total score is objective 0..6 plus independent judge 0..4, out of 10.
Report all nine scores, arm medians and ranges, probe failures, invalid and
incomplete counts; no significance claim or cost/latency causal claim.

Choose C by default. Retain B instead ONLY if its median exceeds C's by at
least 2 points AND its total failed objective probe groups is no greater.
Then retain A instead of the current selection ONLY if A's median exceeds
that selection's median by at least 2 AND has no greater failed objective
probe groups. Equality at +2 qualifies; other ties select the smaller set.
All three runs in all arms must have usable exposure evidence and be valid.
If not, selection is INCONCLUSIVE: no empirical outcome-driven pruning.
No replacements for invalid or timed-out post-inference runs.

The rule selects automatically loaded instruction text only. Unopened
human-facing references are not proven useless. Independently obsolete,
duplicated architecture/spec prose can be removed only with source/test
evidence, repairing inbound links. Existing behavior already covered by code
and tests is not a reason to create a duplicate test. New enforcement must
land before prose deletion. No PR merge, no unrelated feature changes.
