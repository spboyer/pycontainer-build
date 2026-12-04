# Model Policy

Project-owned policy for selecting models for pycontainer-build Squad spawns. The coordinator reads this file before every model selection.

## Defaults

| Work | Model | Members |
|------|-------|---------|
| Deliberate architecture, security, and performance analysis | `hydrafusion-max` (Copilot Fusion) | Mimir, Heimdall, Hermod |
| Implementation, tests, docs, integrations, release, writing, product | `hydrafusion` (Copilot Fusion) | Brokkr, Sindri, Verdandi, Bragi, Saga, Ullr, Njord, Huginn, Frigg |
| Bounded record keeping and monitoring | `mai-code-2-flash` | Scribe, Ralph |
| Independent review and verification | `mai-code-2` | Rai, Fact Checker, every review assignment |

`.squad/config.json` (`defaultModel`, `agentModelOverrides`) encodes these defaults. An explicit user override for a single spawn wins.

## Review Independence

- Every review assignment uses `mai-code-2`, whoever the reviewer is.
- Never review with the author's exact model. If the author used `mai-code-2`, review with `hydrafusion-max`.
- Copilot Fusion may route to any model family, so family independence between a Fusion author and an MAI reviewer is unproven. Say so in the review evidence.

## Fallbacks

When the selected model is unavailable:

1. Specialists: try the other Fusion ID (`hydrafusion` ↔ `hydrafusion-max`), then `mai-code-2`.
2. Support work: try `mai-code-2-flash`, then `mai-code-1.1-flash`.
3. Reviews: try `hydrafusion-max` unless it was the author's model; otherwise report that no independent review model is available.

Never substitute silently. Report the fallback in the spawn acknowledgment.
