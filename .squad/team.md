# Squad Team

> pycontainer-build — build OCI container images for Python projects without Docker

## Coordinator

| Name | Role | Notes |
|------|------|-------|
| Squad | Coordinator | Routes work, enforces handoffs and reviewer gates. |

## Members

| Name | Role | Charter | Status |
|------|------|---------|--------|
| Mimir | Lead / Architect | `.squad/agents/mimir/charter.md` | ✅ Active |
| Brokkr | Image Build & OCI Core | `.squad/agents/brokkr/charter.md` | ✅ Active |
| Sindri | Python Dependencies & Packaging | `.squad/agents/sindri/charter.md` | ✅ Active |
| Heimdall | Registry, Auth & Supply-Chain Security | `.squad/agents/heimdall/charter.md` | ✅ Active |
| Hermod | Performance, Caching & Dev Loop | `.squad/agents/hermod/charter.md` | ✅ Active |
| Verdandi | Test & Runtime Verification | `.squad/agents/verdandi/charter.md` | ✅ Active |
| Bragi | Technical Documentation & Examples | `.squad/agents/bragi/charter.md` | ✅ Active |
| Saga | Documentation Lead & Website | `.squad/agents/saga/charter.md` | ✅ Active |
| Ullr | Plugins & Deployment Integrations | `.squad/agents/ullr/charter.md` | ✅ Active |
| Njord | Release & Developer Infrastructure | `.squad/agents/njord/charter.md` | ✅ Active |
| Huginn | Developer Relations & Socialization | `.squad/agents/huginn/charter.md` | ✅ Active |
| Frigg | Product & Growth | `.squad/agents/frigg/charter.md` | ✅ Active |

## Built-in Support Agents

| Name | Role | Charter | Status |
|------|------|---------|--------|
| Scribe | Decision Merger | `.squad/agents/scribe/charter.md` | 📋 Silent |
| Ralph | Work Monitor | `.squad/agents/ralph/charter.md` | 🔄 Monitor |
| Rai | RAI Reviewer | `.squad/agents/rai/charter.md` | 🛡️ RAI |
| Fact Checker | Devil's Advocate & Verification Agent | `.squad/agents/fact-checker/charter.md` | 🔍 Verifier |

## Project Context

- **Project:** pycontainer-build
- **Owner:** Shayne Boyer (`spboyer`)
- **Stack:** Python 3.11+, uv, pytest, GitHub Actions, Astro website, Hatch/Poetry plugins, VS Code extension
- **Universe:** Norse mythology (custom)
- **Created:** 2026-12-04

## Membership

All members are AI agents. Work and decisions stay subject to the repository owner's review; agents never merge, tag, publish, or post without explicit authorization.

## Models

Copilot Fusion (`hydrafusion`, `hydrafusion-max`) is the default for specialists; MAI models handle bounded support work (`mai-code-2-flash`) and independent review (`mai-code-2`). See `.squad/model-policy.md` and `.squad/config.json`.

## Governance

See `.squad/governance.md` for review gates and `.squad/routing.md` for ownership and documentation impact.
