# RepoMind AI — Stage D6.2 / D6.2.1 / D6.2.2 / D6.2.3: Pipeline Models, SQLite Intake & Orchestrator Implementation Notes

**Date:** 2026-11-27  
**Baseline:** Approved Stage D6.1.4 Specification + D6.2.1 / D6.2.2 / D6.2.3 Audit Remediations  
**Scope:** Strictly Stage D6.2 / D6.2.3 (zero real tool execution, zero Fly Sprites API calls, zero network calls)

---

## 1. Implemented Components & Models

- **[repomind/jobs/models.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/jobs/models.py):**
  - Enums: `TaskProfile`, `JobStatus` (with `is_terminal()`, `is_active()`, `is_eligible_completed()`), `ExecutionStatus`, `AnalysisOutcome`, `FindingEpistemicStatus`, `ToolFailureEpistemicStatus`.
  - Strict Pydantic v2 models (`ConfigDict(extra="forbid", strict=True)`): `TaskConfig`, `AnalysisJobRequest`, `AnalysisJob`, `AnalysisJobResult`, `IntakeSubmissionResult`.
  - Helpers: `validate_and_canonicalize_repo()`, `normalize_user_instructions()`, `parse_str_enum()`.
- **[repomind/jobs/state_machine.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/jobs/state_machine.py):**
  - `ALLOWED_TRANSITIONS`, `TransitionContext`, `InvalidTransitionError`, `JobStateMachine`.
- **[repomind/jobs/service.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/jobs/service.py):**
  - `JobIntakeService`: pre-transaction validation & `RefResolverProtocol` SHA pinning followed by atomic SQLite `BEGIN IMMEDIATE` intake.
- **[repomind/pipeline/models.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/pipeline/models.py):**
  - `PlannedToolStep`, `SkippedToolEntry`, `UnavailableToolEntry`, `AnalysisPlan`, `SafetyGateDecision`, `ToolExecution`, `StaticFreezeResult`, `EvidenceItem`, `Finding`, `ToolFailure` (`ToolFailureRecord`), `AnalysisReport` (`EngineeringReport`).
- **[repomind/pipeline/interfaces.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/pipeline/interfaces.py):**
  - Typed extension protocols separating Worker provisioning & pre-upload gating (`RefResolverProtocol`, `SnapshotBuilderProtocol`, `DiscoveryProviderProtocol`, `AnalysisPlannerProtocol`, `SafetyGateProtocol`, `WorkerProvisionerProtocol`, `WorkspaceTransferProtocol`, `StaticExecutorProtocol`, `TestExecutorProtocol`, `EvidenceCollectorProtocol`, `SynthesisProviderProtocol`, `ReportRendererProtocol`, `WorkerCleanupProtocol`), `WorkerProvisionOutput`, and `CancellationToken`.
- **[repomind/pipeline/safety_gate.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/pipeline/safety_gate.py):**
  - `PreExecutionSafetyGate` (`verify_pre_create`, mandatory `verify_pre_upload`), `validate_sandbox_limits()` enforcing all Stage D hard ceilings (`max_ram_mb <= 1024`, `job_timeout_seconds <= 180`, `per_tool_timeout_seconds <= 60`, streaming limits), strict `ToolCatalog` matching (`HARDENED_MYPY_COMMAND`), and `SafetyGateError`.
- **[repomind/pipeline/orchestrator.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/pipeline/orchestrator.py):**
  - `AnalysisPipelineOrchestrator` & `CancellationRequestedError` (sets `worker_attempted=True` before provisioning; shields cleanup with `asyncio.create_task` + `asyncio.shield()` while distinguishing parent task cancellation from child `cleanup_task.cancelled()` so self-cancelled cleanup yields `FAILED` / `CLEANUP_NOT_CONFIRMED` with `worker_destroyed=False`, while repeated external parent cancellation completes cleanup once and re-raises `CancelledError`; runs `verify_pre_upload()` strictly before `WorkspaceTransferProtocol.install_and_upload()`; enforces `_validate_static_freeze_result()` before setting `static_evidence_frozen=True` or running `TestExecutor`; never marks `worker_destroyed=True` without explicit confirmation).
- **[repomind/memory/store.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/memory/store.py):**
  - Idempotent `schema_migrations` (`v1_pre_d6_baseline` -> `v2_d6_pipeline_tables`), `PRAGMA foreign_keys = ON` on every connection, `rowcount == 1` enforcement (`AnalysisJobNotFoundError`) in `update_analysis_job()`, `create_or_get_analysis_job_atomic()`, `get_analysis_job()`, `list_analysis_jobs()`, and `save_analysis_report()`.

---

## 2. `TaskConfig` Strict Validation Rules

- Only 4 keys permitted (`extra="forbid"`, reserved keys `job_id`, `status`, `worker_name`, `resolved_commit_sha`, `idempotency_key`, `force` explicitly rejected):
  - `allow_tests: bool = False` (strict bool; never implicitly enabled from `task_profile="full_audit"`)
  - `use_ai_discovery: bool = True` (strict bool)
  - `use_ai_synthesis: bool = True` (strict bool)
  - `max_job_timeout_seconds: int = 180` (strict int, `1 <= value <= SandboxLimits().job_timeout_seconds`)
- All defaults are materialized cleanly in `TaskConfig.canonical_dict()` prior to UTF-8 canonical JSON hashing (`json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")`).

---

## 3. State Machine Transitions & Guards

Active progression:
`CREATED -> SNAPSHOTTING -> DISCOVERING -> PLANNING -> SAFETY_CHECK -> QUEUED -> EXECUTING_STATIC -> [EXECUTING_TESTS ->] COLLECTING_EVIDENCE -> AI_SYNTHESIS -> REPORTING -> COMPLETED | COMPLETED_WITH_WARNINGS`

Guards enforced by `JobStateMachine`:
- Zero outgoing transitions from terminal states (`COMPLETED`, `COMPLETED_WITH_WARNINGS`, `FAILED`, `CANCELLED`).
- Skipping mandatory stages raises `InvalidTransitionError`.
- `EXECUTING_STATIC -> EXECUTING_TESTS` requires **both** `allow_tests=True` AND `static_evidence_frozen=True`.
- `EXECUTING_STATIC -> COLLECTING_EVIDENCE` requires `static_evidence_frozen=True`.
- `REPORTING -> COMPLETED | COMPLETED_WITH_WARNINGS` requires `worker_destroyed=True` whenever `worker_attempted=True` (failed cleanup forces `FAILED` / `CLEANUP_NOT_CONFIRMED`).

---

## 4. SQLite Coexistence Implementation Note (`pipeline_evidence_items`)

Because the shared database `data/agent_memory.db` already contains `cs2_agent`'s pre-existing `evidence_items` table (`evidence_hash`, `commit_sha`, ..., with no `job_id` column, verified by `tests/test_discovery.py::test_memory_store_coexists_with_cs2_agent_tables`), D6.2 names RepoMind's Stage 8 normalized evidence table `pipeline_evidence_items` (`idx_pipeline_evidence_items_job_path`) rather than colliding on `evidence_items`, while preserving `cs2_agent` 100% untouched.

---

## 5. Verification Summary

- **Focused D6.2 / D6.2.1 / D6.2.2 / D6.2.3 tests** (`tests/test_d6_2_models_and_config.py`, `tests/test_d6_2_state_and_orchestrator.py`, `tests/test_d6_2_sqlite_idempotency.py`): **79 passed** (`0` failed, `0` skipped, `0` warnings).
- **Full test suite** (`tests/`): **188 passed** (`0` failures, `0` skipped, `0` warnings; preserves `cs2_agent`, Discovery, Tools, and Sandbox Stages D1–D5.5.9).
- **CLI compatibility** (`python -m repomind.cli --help`) & standalone imports (`repomind.memory.store`, `repomind.jobs`, `repomind.pipeline`): exited cleanly (`0`).
- **Lint (`ruff check`) & Type check (`mypy --follow-imports=silent`):** zero errors across all D6.2 / D6.2.3 modules and test files. *(Note: unscoped mypy without `--follow-imports=silent` surfaces 4 pre-existing type errors in earlier untouched `repomind/sandbox/` modules.)*
