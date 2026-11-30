# RepoMind reliability implementation report

**Date:** 2026-11-30  
**Result:** Local implementation and regression suite complete. The full pytest suite passes. Repository-wide lint/format checks still report outstanding findings; these are listed without implying a clean lint release. No live service or target project was contacted.

## Findings and root causes

The initial code inspection confirmed that structured results were parsed as whole documents, Bandit schema errors could look like clean output, abnormal paths could lose partial diagnostics, identifiers were not replay-stable, integrity failure was not consistently reflected in Evidence eligibility, and synthesis could omit or return empty results without a reliable coverage contract. The prior audit’s operational numbers were not treated as a current live observation.

## Changes made

- Added `repomind/pipeline/output_parser.py`: bounded UTF-8 JSON extraction with exact source offsets, strict JSON decoding, multiple-document detection, explicit statuses, and parser diagnostics.
- Extended pipeline records with execution metadata and source commit/artifact provenance. Added SQLite migrations for execution metadata and finding provenance; retained compatibility with older records.
- Hardened static tool handling: Ruff/Bandit schema validation, separate bounded output streams, raw/partial artifact retention, parser and command metadata, deterministic finding/evidence IDs, and read-after-write SHA/size verification before records are committed.
- Persisted pytest output streams and execution metadata through the same atomic artifact checks.
- Hardened Evidence collection: validates artifact descriptors and source provenance; reports integrity failures, marks the execution failed, and excludes affected findings from verified Evidence and synthesis.
- Reworked Gemini synthesis input and output validation: bounded groups, source/evidence provenance, structured cited insights and recommendations, per-finding citation coverage, finite schema correction, request-size and total-time limits, and explicit empty/invalid/failed/skipped states.
- Added report synthesis metadata, tool/integrity diagnostics, and a dedicated `Analysis Limitations` section. JSON and Markdown remain cross-checked.
- Aligned the no-findings pipeline regression with the intended behavior: zero verified findings yields `NO_FINDINGS`, no Gemini request, and empty usage metadata.

No changes were made to Gemini Gateway transport, Gemini connector request behavior, Worker network policy, or business analysis policy as part of this phase.

## Required component comparison

| Component | Before | After | Verification |
|---|---|---|---|
| JSON parsing | Whole-buffer parsing failed on progress text and did not expose extraction boundaries or ambiguity. | Bounded strict parser preserves source artifact and reports status, boundaries, diagnostics, and errors. | Parser unit tests; synthetic Bandit fixture. |
| Bandit integration | Valid JSON behind progress output could become `PARSE_ERROR`; schema gaps risked appearing clean. | Extracts the JSON document, validates `results` and error structure, and marks bad schema inconclusive. | Synthetic 199-finding run plus malformed-schema regression. |
| Evidence storage | Durable successful artifacts existed, but stream/abnormal-path metadata and replay provenance were incomplete. | Separate bounded streams and metadata are stored; findings/evidence carry source commit and artifact hash. | SQLite and executor regressions in the full suite. |
| SHA256 verification | Stored artifacts were checked, but mismatch did not consistently invalidate affected Evidence. | Publication is read-back checked; collection records integrity failure and excludes affected Evidence. | Artifact-tamper regression confirms failed tool status, omitted Evidence, and report limitation. |
| Worker lifecycle | Worker policy/cleanup protections existed; aggregate evidence was collected only after cleanup. | Existing order is retained; required artifacts are atomically persisted and hash-checked before destroy, then collected/validated after confirmed destroy. | Full mock Worker suite; no remote Worker run. Crash recovery between remote execution and local publication remains limited. |
| Finding normalization | Random IDs allowed duplicates on replay and provenance was incomplete. | Deterministic IDs use repository/commit/tool/rule/path/location/content; source severity and artifact provenance persist. | Repeat-save/idempotency and synthetic findings tests. |
| Gemini synthesis | Findings could be truncated; an empty answer could pass for a nonempty set; recommendations lacked mandatory citations. | All findings are grouped; each result is structured and cited, with complete coverage required and bounded schema correction. | Mocked synthesis validation, retry, empty/invalid/timeout, grouping, and 199-findings regression. |
| Ruff execution | Exit 134 and partial output were not represented as complete durable diagnostics. | Exit, timeout, termination, truncation, stderr/stdout, and partial-result artifact are recorded; failed output cannot mean clean. | Synthetic exit-134 regression; no Ruff was run in a remote Worker. |
| Mypy execution | Unsafe plugin configuration could impede safe invocation and status reporting was incomplete. | Existing safety gate remains; untrusted plugins are not intentionally executed, and availability/failure limitations are reportable. | Mock/static planner regressions. No mypy run against a target repository. |
| Report generation | Tool/parser/integrity limitations and synthesis state were not consistently presented. | JSON/Markdown include synthesis status/coverage/usage and dedicated limitations diagnostics. | Renderer consistency and report regressions in the full suite. |

## Files changed for this phase

### New module and pipeline/evidence implementation

- `repomind/pipeline/output_parser.py`
- `repomind/pipeline/models.py`
- `repomind/pipeline/static_executor.py`
- `repomind/pipeline/test_executor.py`
- `repomind/pipeline/orchestrator.py`
- `repomind/evidence/collector.py`
- `repomind/reports/synthesizer.py`
- `repomind/reports/renderer.py`
- `repomind/memory/store.py`

### Regression suites

- `tests/test_tool_output_parser.py`
- `tests/test_d6_5_static_analysis.py`
- `tests/test_d6_6_test_execution.py`
- `tests/test_d6_7_9_evidence_reports.py`
- `tests/test_d6_2_sqlite_idempotency.py`
- `tests/test_d6_3_snapshot_and_discovery.py`
- `tests/test_d6_10_runtime.py`

### Audit documentation

- `docs/audits/RELIABILITY_DISCOVERY.md`
- `docs/audits/RELIABILITY_IMPLEMENTATION_REPORT.md`
- `docs/audits/EVIDENCE_PIPELINE.md`
- `docs/audits/GEMINI_SYNTHESIS.md`
- `docs/audits/REGRESSION_TEST_REPORT.md`

## Security regression result

Artifact path escape and descriptor validation remain fail-closed. A digest/size mismatch is retained as a diagnostic, marks the execution `EXECUTION_FAILED`, and removes its evidence/findings from verified synthesis input. Prompts remain bounded and treat repository/tool text as untrusted; citations are resolved only against current finding/evidence pairs. Worker policy checks and explicit test consent remain enforced. Tests use mocks, temporary paths, and synthetic payloads; no API credentials or live results are required.

## Remaining limitations

- There is no distributed transaction across remote tool execution, transfer, filesystem publication, and SQLite. If the orchestrator dies before a result reaches durable local storage, the Worker result cannot be guaranteed to replay. Watchdog/orphan cleanup is not a replay mechanism.
- Aggregate Evidence validation runs after confirmed Worker destruction. The design relies on each needed artifact having already been locally published, verified, and committed before cleanup.
- The 199-finding case is a synthetic fixture modeled on the historical report, not a rerun of that external job.
- No live GitHub repository, Sprite, Gemini, Semgrep, or Trivy behavior was tested. Optional unavailable tools remain explicit limitations.
- Repository-wide Ruff and formatter status is not clean; see `REGRESSION_TEST_REPORT.md` for exact output and scope.
