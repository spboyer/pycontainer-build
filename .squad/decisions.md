# Squad Decisions

## Active Decisions

### 2026-12-04: Squad team and model policy

- **Decision:** Adopt Squad 2.0.0 with an eleven-member Norse roster (Mimir, Brokkr, Sindri, Heimdall, Hermod, Verdandi, Bragi, Saga, Ullr, Njord, Huginn) plus built-in support agents.
- **Models:** Copilot Fusion (`hydrafusion`, `hydrafusion-max`) for specialists; `mai-code-2-flash` for Scribe and Ralph; `mai-code-2` for Rai, Fact Checker, and reviews. See `.squad/model-policy.md`.
- **Context:** Squad skills that the coordinator does not use, or that describe Squad's own repository conventions, are not installed, to keep ambient Copilot context minimal.
- **Requested by:** Shayne Boyer

### 2026-12-04: Add Frigg for Product & Growth

- **Decision:** Add Frigg (Product & Growth, `hydrafusion`) to own the Growth PM charter (adoption signals, positioning, roadmap proposals, growth metrics) and to prioritize product dogfood findings into backlog items.
- **Boundaries:** Verdandi still runs dogfood and runtime verification; Huginn still owns outreach and socialization; Mimir still owns architecture and final triage decisions.
- **Requested by:** Shayne Boyer

### 2026-12-08: Role-specific completion evidence gates

- **Decision:** Add a one-line evidence gate to the Completion Evidence section of the Fact Checker, Hermod, Verdandi, Mimir, Njord, Bragi, Saga, Huginn and Frigg charters, adapted from pstack skills (cursor/plugins@ecaecf2, MIT). Gates are plain rules; no skill dependencies or roster changes.
- **Context:** A pilot gate in the microsoft/waza weekly review automation filed only reproduced issues and held back unproven hypotheses.
- **Requested by:** Shayne Boyer

## Governance

- Document architectural decisions here
- Keep history focused on work, decisions focused on direction
