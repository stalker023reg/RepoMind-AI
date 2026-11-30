# RepoMind regression and verification report

**Date:** 2026-11-30  
**Environment:** local Windows workspace; Python 3.13 from `repomind-gemini-suite-validation-venv`.  
**External activity:** none. No real Gemini/Gateway/GitHub request, live Sprite connection, remote install, or target-repository analysis was performed.

## Test results

| Check | Result |
|---|---|
| Full pytest suite | **468 passed in 35.77s** |
| Focused reliability suites | **217 passed in 23.24s** (parser, static analysis, test execution, Evidence/reporting, SQLite idempotency, snapshot/discovery) |
| Python syntax compilation | **99 files compiled successfully** (`repomind/`, `tests/`, `scripts/`, in memory) |
| Focused Ruff-clean subset | **Passed** for `output_parser.py`, `evidence/collector.py`, `reports/synthesizer.py`, `reports/renderer.py`, `test_tool_output_parser.py`, and `test_d6_7_9_evidence_reports.py` |
| Ruff on 16 implementation/regression files | **Failed: 49 findings** across source/test files; see below |
| Ruff across workspace (`ruff check .`) | **Failed: 307 findings**, including unrelated workspace code and generated deployment-bundle files |
| Ruff format check on 16 scoped files | **Failed: 15 files would be reformatted; 1 already formatted**. No broad formatter rewrite was applied. |

The full pytest run was performed after correcting the no-findings integration expectation. It completed with zero failing tests. A previous full run exposed that test’s contradictory expectation (empty Ruff/Bandit findings but nonzero Gemini usage); the test now asserts the implemented `NO_FINDINGS` contract and zero model calls.

## Regression scenarios covered

- Noisy Bandit output (progress bar/prose before JSON), clean object/array, nested values, braces and escapes in strings, malformed/missing/multiple documents, invalid UTF-8, oversized input, and wrong root type.
- Synthetic Bandit response with **199 findings: 197 LOW, 2 MEDIUM, zero tool errors**. All 199 are normalized/stored, the original result bytes and SHA are retained, source commit/artifact metadata is attached, and Gemini mock input covers the complete finding set.
- Ruff abnormal exit **134**: preserves bounded stdout/stderr and partial output as diagnostics; the partial JSON is not promoted to verified findings or a clean result.
- Bandit schema mismatch: marked inconclusive/schema-invalid instead of treated as zero findings.
- SQLite additive migration and idempotent save/read behavior; metadata and source provenance persist.
- Artifact path/descriptor/hash/size checks, execution artifact integrity tampering, exclusion of invalid Evidence, visible report limitation, and consistency between Markdown/JSON.
- Structured Gemini response validation, citations, all-finding coverage, bounded groups/retries/time, redaction, failure/empty states, and no-findings skip.
- Worker mock lifecycle, policy readback and cleanup behavior; no real Worker was created.

These checks are unit/integration tests over synthetic repositories, temporary SQLite and artifact directories, fake Gemini/GitHub clients, and `MockSpritesClient`. They demonstrate local pipeline composition; they do not prove behavior against the historical external job or live infrastructure.

## Ruff findings and limits

The focused lint-clean subset passed. The broader 16-file check reported 49 rules including `BLE001`, `TRY004`, `PLR0402`, `PIE810`, and test style. The repository-wide command reported 307 findings: 86 in generated files under `artifacts/` and 221 elsewhere in the workspace. Formatter check reports 15 of the 16 explicitly scoped files as unformatted. This phase did not reformat large executor/store/test modules because that would produce broad unrelated diffs; these are outstanding quality-gate failures, not passing checks.

Mypy was not run. The repository configuration has a historical unsafe-plugin concern; invoking mypy could import configured project plugins. Its static safety gate remains in place, but a separate safe plugin-free type-check configuration would be needed before reporting a mypy result.

## Security and scope

- Existing deny-all Worker policy verification, transfer gates, command/resource caps, test-consent check, cleanup shielding, and report redaction were not relaxed.
- Tests use mocks and temporary local paths. No secret, `.env`, production database, external report, or Sprite state was read or modified for these tests.
- No live Gemini API test was repeated. The known prior successful real Gemini test is historical context only and is not counted as evidence in this report.

## Remaining work / risk

The 468-test suite passes, but release quality is not fully green because scoped and workspace Ruff/format checks remain outstanding. Distributed crash recovery between remote command completion and local artifact persistence is not guaranteed. Live infrastructure and target-repository integration remain unverified by design.
