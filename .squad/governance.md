# Governance

How the pycontainer-build Squad keeps work focused and reviewable.

## Ownership

- Every task has one accountable owner from `.squad/routing.md`.
- Supporting agents join only when their output changes the result.
- Agents never merge, tag, publish, or post without explicit authorization from the repository owner.

## Review Gates

- Select one default gate from `.squad/routing.md`. Add an orthogonal gate (for example Heimdall for credentials) only when a specific risk justifies it.
- No author approves their own work. A rejected artifact goes to a different member for revision.
- Reviews follow `.squad/model-policy.md`.

## Evidence

- Report exact commands and outcomes. Hermetic layout tests are not verified runtime behavior.
- State unexercised paths and remaining uncertainty instead of implying coverage.

## Executable Rules

- Express enforceable rules as lint, types or tests, not repeated prose.
- Keep docstrings and comments explaining why a real constraint exists; do not narrate code or disguise a workaround. Commented-out code fails Ruff ERA001.
- Every inline `noqa`, `type: ignore` or `pyright: ignore` needs specific rule codes, `--` followed by a written reason, and a linked GitHub issue. Blanket and unused suppressions fail CI.
- TODO/FIXME comments need an issue URL. Existing per-file lint exceptions and the basic type baseline are reviewed debt, not permission to add violations; reduce them when their issues are fixed.

## Agent Context

- `AGENTS.md` is minimized by measured ablation; do not expand it or add always-loaded instruction files without new evidence.
- Squad's coordinator prompt (`.github/agents/squad.agent.md`) and `.squad/` files are opt-in context, hash-pinned in `tests/fixtures/agent-context.json` (`squad_sources`). Re-review changed text before updating the pins.
