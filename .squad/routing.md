# Work Routing

How to decide who handles what in pycontainer-build.

Use `docs/features.md` to find feature guides and tests before routing,
implementing, or reviewing work.

## Routing Table

| Work Type | Route To | Examples |
|-----------|----------|----------|
| Architecture, scope, contracts | Mimir | CLI/config compatibility, cross-module design, triage, code review |
| Image build and OCI output | Brokkr | `builder.py`, `oci.py`, layers, squash, metadata, CLI and config implementation |
| Python dependencies and packaging | Sindri | lockfiles, venv closure, Python matrix, system packages, Dockerfile import |
| Registry, auth, supply chain | Heimdall | `registry_client.py`, `auth.py`, credentials, signing, SBOM, provenance, scanning |
| Performance, caching, dev loop | Hermod | `cache.py`, benchmarks, Skaffold/Tilt, cache portability |
| Tests and runtime verification | Verdandi | `tests/`, runtime check scripts, evidence verification, flaky tests |
| Technical docs and examples | Bragi | `README.md`, `docs/*.md`, example READMEs |
| Website and docs structure | Saga | `website/`, `site.config.mjs` allowlist, terminology, docs review |
| Plugins and deployment | Ullr | Hatch/Poetry plugins, VS Code extension, `deployment.py`, pre-commit |
| CI, release, toolchain, gardening | Njord | `.github/workflows/`, `pyproject.toml`, `uv.lock`, lint/type debt, flaky tests with Verdandi, dead suppressions, releases |
| Developer relations | Huginn | `marketing/` drafts, demos, community feedback |
| Product, growth, roadmap | Frigg | Growth PM, adoption signals, positioning, growth metrics, roadmap proposals, dogfood-finding prioritization |

## Issue Routing

| Label | Action | Who |
|-------|--------|-----|
| `squad` | Triage: analyze issue, assign `squad:{member}` label | Mimir |
| `squad:{name}` | Pick up issue and complete the work | Named member |
| `review-to-check` | Turn a repeated review comment into a lint rule, type or test; remove the prose rule it replaces | Njord |

### How Issue Assignment Works

1. When a GitHub issue gets the `squad` label, Mimir triages it — analyzing content, assigning the right `squad:{member}` label, and commenting with triage notes.
2. When a `squad:{member}` label is applied, that member picks up the issue in their next session.
3. Members can reassign by removing their label and adding another member's label.
4. The `squad` label is the inbox — untriaged issues waiting for triage.

## Review Gates

| Change | Default gate | Optional orthogonal gate |
|--------|--------------|--------------------------|
| Code | Mimir (code review) | Heimdall for credentials, untrusted input, or network permissions |
| Documentation or website | Saga | Owning specialist for technical accuracy |
| CI or release | Mimir | Heimdall for secrets or supply-chain risk |

Reviews follow `.squad/model-policy.md` (`mai-code-2`) and `.squad/governance.md`. No author approves their own work.

Route a recurring, automatable review comment to a lint rule or regression test
instead of repeating it. If it cannot be automated, record why and keep the
finding subject to review judgment. After a rejection, a different qualified
owner implements the check under the reviewer lockout.

## Verification Before Completion

Run the applicable checks before claiming work is done. Report the exact
commands or evidence, outcomes, skips, and any unverified behavior; if a check
cannot run, say why and do not claim it passed. Layout tests do not establish
runtime behavior.

## Documentation Impact

| Change | Update |
|--------|--------|
| CLI flag or command | `README.md` and the related `docs/` guide |
| Configuration key | `README.md`, `docs/init-config.md`, `docs/validate-config.md` |
| Registry or auth behavior | `docs/AUTHENTICATION.md`, `docs/REGISTRY_PUSH.md` |
| Plugin behavior | `plugins/*/README.md`, `docs/pre-commit.md` |
| Published docs page set | `website/site.config.mjs` allowlist |
| Test commands | `docs/TESTING.md` |
| User-visible feature added or changed | `docs/features.md` row linking its guide and test |

Saga decides whether a change needs documentation; Bragi writes it.

## Rules

1. **Smallest useful team** — spawn only agents whose output changes the result; see `.squad/governance.md`.
2. **Scribe runs** after substantial work, always as `mode: "background"`. Never blocks.
3. **Quick facts → coordinator answers directly.**
4. **When two agents could handle it**, pick the one whose domain is the primary concern.
5. **"Team, ..." → fan-out** to relevant agents in parallel as `mode: "background"`.
6. **Issue-labeled work** — route `squad:{member}` issues to that member; Mimir handles `squad` triage.
7. **Product priorities** — Verdandi runs dogfood and runtime verification; Frigg ranks the findings into backlog proposals; Mimir makes the final triage call.
