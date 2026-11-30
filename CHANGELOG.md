# Changelog

## Unreleased — 2026-11-30

- Composed request-to-report pipeline and analyze CLI.
- Built and offline-verified the Linux x86_64 / CPython 3.13 worker bundle from hash-pinned lock.
- Added successful mock E2E with SQLite/report/status retrieval, cleanup and idempotent retry.
- Hardened evidence phase/provenance, Gemini schema/citations/timeout/redaction and JUnit XML parsing.
- Corrupt persisted resource limits now fail closed; selected exception paths log diagnostics.
- Added RepoMind Ruff/mypy gate and refreshed release/security/deployment/demo documentation.
- No live Sprite/Gateway, policy mutation, paid API or repository code execution.
- Routed RepoMind Gemini synthesis through the Fly.io Sprites Gateway using deployment-only `SPRITES_GEMINI_CONNECTOR_ID`; `GEMINI_MODEL` now defaults to `gemini-3.5-flash-lite`.
- Added bounded retries with jitter, `Retry-After` handling, safe error logging, JSON response mode, and normalized usage/model metadata persisted in report JSON.
- Added the opt-in `repomind gemini-smoke` command. It is documented but was not run because it makes a live request and may consume quota.

