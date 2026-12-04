# Separate confirmation registration

Written 2026-12-03, before confirmation task inference. The registration JSON
records the actual UTC timestamp and hashes before the first confirmation run.

The coordinating Project authorized a separate nine-run confirmation after
the initial batch exposed three CLI built-in skill descriptions. The original
registration, harness, probe, trials and outputs remain unchanged. All initial
trials are invalid for zero-skills inference and must still be reported.
The original no-replacement rule stands for that batch. These are separately
registered confirmation trials, not silently substituted replacements.

No objective scores or independent judge scores have been computed or viewed
for either batch when this amendment was written. One initial trial's patch
arguments were observed while auditing tool requests. The task, source,
candidate texts, model, timeout, balanced ordering, rubric and pruning
threshold are unchanged; no outcome-based optimization is permitted.

## Only procedural correction

Disable the CLI built-ins `customize-cloud-agent`, `github-pr-media` and
`pr-stack` explicitly through each fresh CLI home's `disabledSkills` setting.
An independent non-inference preflight (`copilot skill list --json`) already
reports all three as `enabled: false`; preserve its JSON.

Repeat that non-inference check in every confirmation home before launching
ANY confirmation task inference. Abort before inference if any available
skill is enabled. Record the full discovery, not just a count.

The post-run audit must additionally inspect `session.skills_loaded` and the
recorded system-message snapshot for actual skill advertisements. If any skill
advertisement survives, any task opens a skill body/external instruction, any
condition instruction source is absent or wrong, or exposure trace coverage
is missing, mark that run invalid and the confirmation selection inconclusive.
No replacement trials or second confirmation batch.

Actual task runtime events identify CLI 1.0.115-5, whereas the parent wrapper's
version command reports 1.0.119-3. Use the actual runtime event version in the
report and require it to be identical across all confirmation task runs.

Apply the original frozen six automated points, four independent judge points
and median-plus-two / no-more-probe-failures rule ONLY to the nine valid
confirmation trials. Also grade and report the invalid original batch
separately, without pooling it into selection. Use the same frozen probe
bytes and the same blinded judge rubric. Preserve both raw scorecards and
leakage audits, with all invalid counts explicit.
