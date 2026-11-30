# Remote Recovery and Cross-Audit Test Report

**Date:** 2026-11-30  
**Environment:** local Windows workspace, Python 3.11.15, offline dependency mode.

## Final results

- Full test suite: **492 passed** in 40.19 seconds (`uv run --offline pytest -q`).
- Focused recovery, identity, cross-audit, runtime, persistence, report, and sandbox regression set: **64 passed** in 5.69 seconds, with `RuntimeWarning` treated as an error.
- Ruff: **All checks passed** for the new recovery/cross-audit modules and their dedicated tests, plus the CLI, lifecycle, watchdog, runtime, orchestrator, and renderer integration modules.
- Ruff format check: passed for the new modules, lifecycle module, and dedicated recovery/identity/cross-audit tests.
- Python compilation: passed (`uv run --offline python -m compileall -q repomind`).
- CLI smoke: `repomind compare-audits --help` displays the explicit baseline/current and opt-in latest-compatible-baseline modes.

The repository-wide lint state is not asserted by this report. A broader Ruff invocation over older pipeline/store files reports existing project-wide style/type-rule findings and includes a missing `tests/test_executor.py` path; those unrelated findings were not mass-edited as part of this feature.

## Focused regression coverage

The local synthetic suite covers:

- journal persistence across reopening SQLite, legal transition validation, pre-submit abandonment, ambiguous submission without resubmission, manifest recovery, crash after local publication, and reconstruction from durable expected result paths;
- manifest traversal rejection, malformed/corrupt manifests, artifact hash mismatch, partial transfer, bounded retries, cleanup retry, cleanup gating, and OrphanSweeper protection;
- stable fingerprints across job/commit/artifact/line changes, per-execution instance identity, content/path/repository distinction, and legacy provenance absence;
- NEW, PERSISTING, RESOLVED, REAPPEARED, CHANGED and NEEDS_REVIEW, including severity/location/evidence changes, scanner failure, version mismatch, incomplete path coverage, duplicates, invalid report integrity and legacy rows;
- compatible baseline selection and equivalent canonical comparison payload in Markdown and JSON;
- migration upgrade and idempotent initialization with v6/v7 schema markers.

Tests use temporary directories, SQLite databases, an in-memory Sprite mock, and synthetic result files. No real Sprite, Fly.io, Gemini, or GitHub API calls were made.

## Limits of the test evidence

The tests validate the strongest recovery behavior possible through the inspected Sprite adapter. The adapter does not expose durable prior-command retrieval or a remote execution ID, so the suite cannot establish recovery of a command whose completion was never observed locally. Such records remain UNKNOWN, are not resubmitted, and protect the Worker from cleanup. The SDK also does not expose remote symlink/hardlink identity; remote bytes are restricted to allowlisted expected result paths and verified by local size/hash checks.
