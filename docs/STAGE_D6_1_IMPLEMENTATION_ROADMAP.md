# RepoMind AI — Stage D6.1: Implementation Roadmap (Stages D6.1–D6.10)

**Date:** 2026-11-27  
**Revision:** D6.1.4 (Final Idempotency Semantics Remediation)  
**Status:** Planning Document Only (Zero D6.2+ implementation performed)

---

## Overview

Each stage below is independently reviewable, preserves zero regressions across `cs2_agent/`, Stage A (`discovery/`), Stage B (`tools/`), and Stage D (`sandbox/`), and requires explicit operator approval before proceeding to the next stage. All D6 stages run local unit/integration tests against `MockSpritesClient` and mocked gateway responses; **live Worker execution remains separately gated**.

| Stage | Name | Primary Deliverable |
|---|---|---|
| **D6.1** | Analysis Pipeline Architecture & Technical Design *(Current)* | Five Stage D6.1 design documents (`docs/STAGE_D6_1_*.md`) |
| **D6.2** | Job Models, SQLite Migrations & Pipeline Orchestrator Skeleton | `repomind/jobs/*`, `repomind/pipeline/safety_gate.py`, `repomind/pipeline/orchestrator.py`, canonical UTF-8 JSON `idempotency_key` (`user_instructions` + materialized `task_config`), atomic `BEGIN IMMEDIATE` intake tx + `force` rules, `schema_migrations` (`v1_pre_d6_baseline` -> `v2_d6_pipeline_tables`) |
| **D6.3** | Snapshot & Stage A Discovery Integration *(Implemented; Awaiting Independent Audit)* | `repomind/snapshots/*`, `GitHubConnectorClient` commit pinning & bounded tarball download, `MemoryStore` `v3_d6_3_snapshot_and_discovery` migration, Stage A `ProjectDiscoveryEngine` snapshot adapter & `verify-snapshot` CLI |
| **D6.4** | Deterministic Analysis Planner | `repomind/pipeline/planner.py` (Discovery + Worker offline capabilities + explicit `allow_tests=false` default -> `AnalysisPlan`, `mypy` isolated config policy) |
| **D6.5** | Static Analysis Integration | Phase-separated static execution in `SandboxToolExecutor`, isolated `--config-file /tmp/.repomind-mypy.ini` (or skipped `UNAVAILABLE`/`INCONCLUSIVE_UNSAFE_CONFIGURATION`), durable static-evidence freeze barrier |
| **D6.6** | Test Analysis Integration | Consent & freeze-gated `test_runner` policy (`allow_tests=true` AND static freeze confirmed -> `pytest`; failed freeze always blocks tests; exit `5` -> `NO_TESTS_COLLECTED`) |
| **D6.7** | Evidence Normalization & Validation | `repomind/evidence/*` (`ruff`, `bandit`, `mypy`, `pytest` normalizers + `Finding` (`findings` table) cleanly separated from `ToolFailureRecord` (`tool_failures` table) + raw artifact store) |
| **D6.8** | Gemini AI Synthesis | `repomind/reports/synthesizer.py` + `SynthesisOutputValidator` structured `FindingCitation` verification |
| **D6.9** | Engineering Report Generator & CLI | `repomind/reports/renderer.py`, 13-section JSON/MD `EngineeringReport` (`1.1`) + `AnalysisJobResult`, `repomind analyze`/`job-status`/`report` |
| **D6.10** | End-to-End Offline Integration & Hardening | Deterministic fixture repos, concurrency/idempotency/freeze/consent fault-injection & security regression suite, documentation sync |

---

## Stage Details

### Stage D6.1 — Analysis Pipeline Architecture & Technical Design *(Current)*
- **Scope:** Repository audit + 5 architecture/schema/security/roadmap/open-questions documents (updated cleanly in D6.1.4).
- **Files:** `docs/STAGE_D6_1_*.md`.
- **Dependencies:** Stages A–D5.5.9 complete.
- **Acceptance Criteria:** Full cross-document consistency, all 10 pipeline stages & 8 trust boundaries specified, all D6.1.1–D6.1.4 review findings resolved, zero code/test/DB modifications.
- **Explicitly Excluded:** Production code, test edits, migrations, live Sprites calls.

### Stage D6.2 — Job Models, Safety Gate & Pipeline Orchestrator Skeleton
- **Scope:**
  - Separated `AnalysisJobRequest` (`user_instructions`, `task_config` defaulting `allow_tests=false` and rejecting unsupported/reserved keys), `AnalysisJob`, `AnalysisJobResult`.
  - Strict GitHub URL & slug validation (`^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}$` excluding `.` / `..`).
  - Canonical UTF-8 JSON `idempotency_key` (`sha256` of `{"repo","resolved_commit_sha","task_profile","user_instructions","task_config"}` serialized with `sort_keys=True, separators=(",",":"), ensure_ascii=False`), where missing/`None` `user_instructions` -> `""`, `CRLF`/`CR` -> `LF`, meaningful text preserved verbatim, and omitted `task_config` defaults (`allow_tests: false`) materialized before hashing (`force` excluded).
  - **Atomic single-transaction SQLite `BEGIN IMMEDIATE` intake contract:**
    1. Validate request and resolve `requested_ref` -> `resolved_commit_sha` **before** opening SQLite `BEGIN IMMEDIATE`.
    2. Compute canonical UTF-8 JSON `idempotency_key`.
    3. Open SQLite `BEGIN IMMEDIATE` transaction.
    4. Within that **same** transaction (never separate transactions), apply deterministic `force` lookup/selection:
       - `force=false`: Priority 1 returns earliest active match (`CREATED..REPORTING`, `ORDER BY created_at ASC, job_id ASC`); Priority 2 returns most recently completed match (`COMPLETED | COMPLETED_WITH_WARNINGS`, `ORDER BY COALESCE(finished_at, created_at) DESC, created_at DESC, job_id DESC`); `FAILED` / `CANCELLED` rows are ignored; if neither Priority 1 nor Priority 2 exists, insert new `AnalysisJob` (`CREATED`).
       - `force=true`: always insert a new `AnalysisJob` (`CREATED`) even if active or completed matches already exist (non-unique `INDEX(idempotency_key)` intentionally retained; Worker execution remains serialized by `sandbox_locks` `max_concurrent_workers=1`).
    5. `COMMIT` (or `ROLLBACK` on any failure leaving zero partial rows).
  - `JobStatus` state machine, `schema_migrations` (`v1_pre_d6_baseline` -> `v2_d6_pipeline_tables` with separated `findings` and `tool_failures` tables), `PreExecutionSafetyGate`, and `AnalysisPipelineOrchestrator`.
- **Files to Create / Modify:** `repomind/jobs/{__init__,models,service}.py`, `repomind/pipeline/{__init__,safety_gate,orchestrator}.py`, `repomind/memory/store.py` (additive `schema_migrations` + `v2_d6_pipeline_tables` with `findings` and `tool_failures` separated).
- **Dependencies:** D6.1 / D6.1.4 approved.
- **Acceptance Criteria:** `idempotency_key` deterministically captures `user_instructions` and materialized `task_config`; duplicate lookup and `INSERT` execute atomically inside one `BEGIN IMMEDIATE` transaction; `force=false` never inserts duplicates over eligible active/completed jobs and deterministically chooses earliest active / latest completed while ignoring `FAILED`/`CANCELLED`; `force=true` always creates a new job without being blocked by a `UNIQUE(idempotency_key)` constraint; rollback leaves zero partial rows; `policy_config_verified` tracks API readback match without claiming packet proof; cleanup failure forces `FAILED`.
- **Required Tests:** Unit, canonicalization & SQLite concurrency/persistence tests (`tests/test_d6_2_jobs_and_state.py`) explicitly covering:
  1. *Instruction sensitivity:* identical `user_instructions` produce identical keys; different instructions produce different keys; missing/`None` vs explicit `""` produce identical keys; `CRLF`/`CR` vs `LF` produce identical keys while meaningful instruction text is preserved.
  2. *`task_config` canonicalization:* omitted `allow_tests` vs explicit `allow_tests=false` produce identical keys; different JSON object key ordering produces identical keys; different effective config values produce different keys; unsupported/reserved `task_config` keys are rejected.
  3. *Deterministic `force` & duplicate selection:* multiple historical forced reruns followed by `force=false` select earliest active or most recently completed job cleanly; multiple matching active jobs deterministically select `created_at ASC, job_id ASC`; `force=true` while another matching job is active inserts a new `CREATED` job; only `FAILED` / `CANCELLED` historical jobs with `force=false` insert a new `CREATED` job.
  4. *Concurrency & rollback atomicity:* concurrent `force=false` submissions with the same key produce **exactly one** persisted job and return duplicate/in-flight on the second; concurrent `force=true` submissions follow rerun policy producing distinct `job_id` rows cleanly under `BEGIN IMMEDIATE`; transaction rollback leaves zero partial rows.
  5. Slug validation, `v1_pre_d6_baseline` -> `v2_d6_pipeline_tables` migration preserving pre-D6 tables, `CHECK` separation between `findings` and `tool_failures`, and fail-closed `PreExecutionSafetyGate`.
- **Security Gates:** Reject credential-bearing URLs, invalid slugs, unknown config keys, or non-compliant `SandboxLimits` (default `max_ram_mb=1024` matching guest `ulimit -v 1048576`) before touching Sprites or opening a transaction.
- **Explicitly Excluded:** GitHub tarball downloads, Worker provisioning, Gemini synthesis.

### Stage D6.3 — Snapshot & Stage A Discovery Integration
- **Scope:** Stream-download GitHub tarball for the already-pinned `resolved_commit_sha` via `GitHubConnectorClient` bounded by `max_compressed_bytes` (`10 MB`); extend `SanitizedArchive` with `file_modes: dict[str, str]` (`"100755"` when `member.mode & 0o111` else `"100644"`); sanitize via `ArchiveSanitizer` (unconditionally stripping **all** `.git/*` entries per `repomind/sandbox/transfer.py:36`, superseding legacy selective notes in `docs/STAGE_C2_NETWORK_AND_WORKER_SECURITY.md`); compute canonical mode-aware `snapshot_sha256` over ascending UTF-8 paths serialized as `f"{norm_path}\x00{norm_mode}\x00{file_sha256}\n"`; pass pinned SHA/files into `ProjectDiscoveryEngine.discover()` without duplicating detectors.
- **Files to Create / Modify:** `repomind/connectors/github.py`, `repomind/sandbox/models.py` & `repomind/sandbox/transfer.py` (additive `file_modes`), `repomind/pipeline/snapshot.py`, `repomind/discovery/engine.py` (additive `commit_sha` pinning support).
- **Dependencies:** D6.2.
- **Acceptance Criteria:** Empty (`EMPTY_SANITIZED_ARCHIVE`), oversized, and tarbomb repos fail cleanly in `SNAPSHOTTING`; identical files + executable modes yield reproducible `snapshot_sha256` across platforms (verified against reproducible fixture hash `9e25fa85...`).
- **Required Tests:** Mocked gateway tarball/API fixtures covering `409` empty repo, traversal/symlink/secret/total-`.git/*` stripping, `100644` vs `100755` mode normalization sensitivity, and deterministic `snapshot_sha256` verification.
- **Security Gates:** Zero GitHub tokens passed downstream; `.git/*` and secret files stripped; hard Control-Plane streaming byte/ratio/count caps (`10 MB` / `50 MB` / `5000` files / `20x`) enforced.
- **Explicitly Excluded:** Private repo credential management, live GitHub network calls during tests.

### Stage D6.4 — Deterministic Analysis Planner
- **Scope:** Build `PipelinePlanner` integrating Stage B `ToolManager.plan_tools()` with the active Worker runtime profile (`path_a_python_3_13_offline`), strictly enforcing `task_config.allow_tests=false` default when omitted (never inferring test consent from `task_profile="full_audit"` alone; omitting `python.pytest` from `test_phase_steps` and recording `AnalysisPlan.skipped_tools` with `reason_code="TEST_EXECUTION_DISABLED"`, `analysis_outcome="NOT_APPLICABLE"`, and zero tool failures), splitting `static_phase_steps` strictly ahead of conditional `test_phase_steps` when `allow_tests=true`, mapping unprovisioned tools (TS/Solidity/Semgrep/Trivy) to `execution_status="UNAVAILABLE"` / `analysis_outcome="NOT_APPLICABLE"` (`DEFERRED_UNPROVISIONED_TOOLCHAIN`), detecting untrusted repository `mypy` plugin directives (scheduling controlled `--config-file /tmp/.repomind-mypy.ini` or skipping `python.mypy` with `execution_status="UNAVAILABLE"`, `analysis_outcome="INCONCLUSIVE"`, `exit_code=None`, `failure_reason="INCONCLUSIVE_UNSAFE_CONFIGURATION"`), and recording explicit resource budgets (guest `ulimit -v 1048576`, `ulimit -u 64`, `timeout --kill-after=5s 60`; Control-Plane `job_timeout_seconds=180`).
- **Files to Create / Modify:** `repomind/pipeline/planner.py`.
- **Dependencies:** D6.3, `repomind/tools/*`.
- **Acceptance Criteria:** Exact same discovery + config produces byte-identical `AnalysisPlan`; `full_audit` with omitted/`false` `allow_tests` never schedules `pytest`; `allow_tests=true` marks `pytest` gated by static freeze; untrusted `mypy` plugins cannot silently execute arbitrary Python.
- **Required Tests:** Deterministic planning tests on `python` (`allow_tests=false` default vs `allow_tests=true`), `typescript`, `solidity`, `mixed`, `unsafe_mypy_plugin`, and `empty` discovery fixtures; memory/tool limit overflow tests.
- **Security Gates:** Zero shell interpolation; commands originate strictly from `ToolCatalog` entries; no `npx` or runtime package installs allowed.
- **Explicitly Excluded:** Installing or bundling TS/Solidity/Rust toolchains.

### Stage D6.5 — Static Analysis Integration
- **Scope:** Wire `PreExecutionSafetyGate` + `SandboxLifecycleManager` + `WheelBundleManager` to run `static_phase_steps` (`python.ruff`, `python.bandit`, isolated `python.mypy`) inside isolated `MockSpritesClient` Workers under guest `ulimit -v 1048576` (`max_ram_mb * 1024`), guest `ulimit -u 64`, guest `timeout --kill-after=5s`, and Control-Plane bounded reads from `/workspace/results/`, followed by the **5-step static-evidence freeze barrier**.
  - Explicitly distinguish tool success from freeze success: the freeze succeeds when every planned static step has a terminal `ToolExecution` (plus explicit `ToolFailureRecord` for any failed, timed-out, malformed, or `UNAVAILABLE`/`INCONCLUSIVE_UNSAFE_CONFIGURATION` step) and all available artifacts are bounded, validated, SHA-256 hashed, and durably committed on Control Plane. If the freeze operation itself fails, tests MUST NOT start regardless of `allow_tests`.
- **Files to Create / Modify:** `repomind/sandbox/executor.py` (phase-filter hook + safe `mypy` config provisioning), `repomind/pipeline/orchestrator.py`, `repomind/pipeline/safety_gate.py`.
- **Dependencies:** D6.4.
- **Acceptance Criteria:** `policy_config_verified == False` aborts with zero uploaded workspace files; `execution_status` (`COMPLETED`/`TIMED_OUT`/`CRASHED`/`UNAVAILABLE`/`CANCELLED`) cleanly separated from `analysis_outcome` and nullable `exit_code`; unexecuted `mypy` strictly emits `UNAVAILABLE` + `INCONCLUSIVE` + `exit_code=None` + `INCONCLUSIVE_UNSAFE_CONFIGURATION`; complete static record set durably frozen on Control Plane before Stage 7 starts.
- **Required Tests:** Mocked Worker execution verifying static-before-test freeze barrier (succeeding even when one static tool fails if recorded cleanly, and blocking `pytest` even if `allow_tests=true` when freeze itself fails), isolated `--config-file /tmp/.repomind-mypy.ini` vs skipped `UNAVAILABLE` path, timeout `124` handling, guest `ulimit -v 1048576` emission, and bounded artifact capture.
- **Security Gates:** Platform deny-all policy config verified via API readback before transfer; untrusted repo `mypy` plugins blocked or marked `UNAVAILABLE`/`INCONCLUSIVE_UNSAFE_CONFIGURATION`; Worker destroyed unconditionally by Control Plane even on static tool or freeze failure.
- **Explicitly Excluded:** Test execution, Gemini synthesis, live Sprite execution.

### Stage D6.6 — Test Analysis Integration
- **Scope:** Execute validated `test_runner` phase (`python.pytest`) ONLY when **both** `task_config.allow_tests == true` AND Control Plane confirms static-evidence freeze succeeded; when `allow_tests == false` (default), skip Stage 7 completely without creating `ToolExecution` runtime failure or `ToolFailureRecord` rows; enforce safe test command policy, classify `execution_status=COMPLETED` + `exit_code=5` as `analysis_outcome=NO_TESTS_COLLECTED` (`ToolFailureRecord` with `epistemic_status=INCONCLUSIVE`), and honor profile skips (`static_analysis`, `security_audit`) cleanly as `NOT_APPLICABLE`.
- **Files to Create / Modify:** `repomind/pipeline/planner.py`, `repomind/sandbox/executor.py`, `repomind/pipeline/orchestrator.py`.
- **Dependencies:** D6.5.
- **Acceptance Criteria:** `allow_tests=false` (even on `full_audit`) never executes `pytest` and never emits `TOOL_FAILURE`; `allow_tests=true` executes `pytest` strictly after static freeze confirms commit; failed static freeze unconditionally aborts `pytest` regardless of `allow_tests`; `pytest` exit `5` maps to `NO_TESTS_COLLECTED` + `ToolFailureRecord(INCONCLUSIVE)`, never `CLEAN`; cleanup failure forces job `FAILED`.
- **Required Tests:** Mocked tests verifying `allow_tests=false` skips `pytest` cleanly (`0` `tool_failures`), `allow_tests=true` + failed static freeze still blocks `pytest`, `allow_tests=true` + freeze succeeded (even with partial static tool failure) runs `pytest`, arbitrary repo scripts (`Makefile`, `package.json`, `setup.py`, `README` bash) are never invoked, plus timeout/crash/missing-dep classification.
- **Security Gates:** Safe execution policy validator rejects any command outside registered `test_runner` templates; separates guest `ulimit`/`timeout` (acknowledging incomplete DoS coverage) from Control-Plane shared watchdog (`180s`) and forced cleanup.
- **Explicitly Excluded:** Executing uncatalogued test frameworks.

### Stage D6.7 — Evidence Normalization & Validation
- **Scope:** Implement `repomind/evidence/` normalizers for `ruff` (JSON), `bandit` (JSON), `mypy` (text diagnostics), and `pytest` (summary / JUnit XML), mapping raw results strictly into separated entities: `ToolExecution`, `EvidenceRecord`, `Finding` (`findings` table: `CONFIRMED_FINDING | POTENTIAL_FINDING | INFORMATIONAL` ONLY), and `ToolFailureRecord` (`tool_failures` table: `TOOL_FAILURE | INCONCLUSIVE` ONLY), verified against `SanitizedArchive.files`. Store Control-Plane bounded (`<= 2 MB`) raw artifacts in `data/artifacts/<job_id>/<execution_id>_<safe_tool_id>.<ext>` with retention/purge hooks and SHA-256 integrity checks.
- **Files to Create / Modify:** `repomind/evidence/{__init__,models,normalizers,validator,artifacts}.py`, `repomind/memory/store.py` (save/query `findings`, `tool_failures`, `evidence_items`, and artifact paths).
- **Dependencies:** D6.6.
- **Acceptance Criteria:** Path-hallucinated or truncated outputs cannot yield `CONFIRMED_FINDING`; malformed JSON marks `execution_status=COMPLETED`, `analysis_outcome=INCONCLUSIVE`, and inserts a `ToolFailureRecord` (`tool_failures`) with zero entries written to `findings`; deliberately skipped tests (`allow_tests=false`) never generate `ToolFailureRecord`; artifact path traversal rejected.
- **Required Tests:** Golden fixture parser tests (`tests/test_d6_7_evidence_normalizers.py`) covering empty output, valid findings, malformed/truncated JSON, strict separation of `findings` vs `tool_failures`, artifact `2 MB` size caps, retention cleanup, and path-traversal rejection inside tool output.
- **Security Gates:** Output paths normalized with `PurePosixPath`; paths outside `/workspace` or missing from `SanitizedArchive.files` rejected; raw artifact writes sandboxed inside `data/artifacts/<job_id>/`.
- **Explicitly Excluded:** AI generation of findings.

### Stage D6.8 — Gemini AI Synthesis
- **Scope:** Implement `GeminiReportSynthesizer` consuming bounded Stage 8 `EvidenceBundle` (separated `findings` and `tool_failures`, plus explicit `allow_tests` / `skipped_tools` context) + Stage 3 discovery summary via `GeminiConnectorClient`, plus `SynthesisOutputValidator` verifying every structured `FindingCitation` (`finding_id`, `evidence_id`, `tool_id`, `file_path`, `line_start`, `line_end`) against Stage 8 `findings` DB records.
- **Files to Create / Modify:** `repomind/reports/{__init__,models,synthesizer}.py`.
- **Dependencies:** D6.7.
- **Acceptance Criteria:** Ungrounded `FindingCitation` entries are stripped and downgraded cleanly using canonical `epistemic_status="INCONCLUSIVE"` (never inventing new finding rows or claiming tests passed when `allow_tests=false`); gateway failure degrades deterministically (`COMPLETED_WITH_WARNINGS`) without discarding verified static/test evidence.
- **Required Tests:** Mocked Gemini responses testing valid `FindingCitation` verification, prompt injection strings inside source/tool output, fabricated citations (`finding_id` / `line_start` mismatch), hallucinated test passes when `allow_tests=false`, and gateway timeout fallback.
- **Security Gates:** Strict anti-injection delimiters around repo/tool text; Gemini has zero tool/command execution permissions in synthesis stage.
- **Explicitly Excluded:** Autonomous shell execution or repository mutation by Gemini.

### Stage D6.9 — Engineering Report Generator & CLI
- **Scope:** Implement `ReportRenderer` producing canonical `EngineeringReport` (`schema_version = "1.1"`) JSON (with separated `finding_epistemic_counts`, `tool_failure_counts` / `tool_failures`, and `skipped_tools` / `allow_tests`) + 13-section Markdown reports under `reports/` (Control-Plane bounded UTF-8 byte safety + secret redaction) and `AnalysisJobResult` records, plus `repomind analyze` (with explicit `--allow-tests` flag defaulting to `false`), `repomind job-status`, and `repomind report` CLI commands.
- **Files to Create / Modify:** `repomind/reports/renderer.py`, `repomind/cli.py`, `repomind/memory/store.py`.
- **Dependencies:** D6.8.
- **Acceptance Criteria:** `tool_failures` always surface in Section 13 (`Limitations & Inconclusive Results`) and force `COMPLETED_WITH_WARNINGS` / `FAILED`; `allow_tests=false` skipped tests surface clearly in Section 8 & Section 13 as `NOT_APPLICABLE` / `TEST_EXECUTION_DISABLED` without being counted as `tool_failures`; `policy_config_verified` never renders as exhaustive network isolation proof; reports match schemas in `docs/STAGE_D6_1_PIPELINE_SCHEMAS.md`.
- **Required Tests:** Report schema `1.1`, `allow_tests=false` Section 8/13 wording, `finding_epistemic_counts` vs `tool_failure_counts` separation, partial/missing-tool wording, secret redaction, multibyte UTF-8 byte-limit truncation, and CLI `--allow-tests` default=`False` Click runner tests.
- **Security Gates:** Control-Plane secret scan (`_redact_text` / credential redaction) applied to all rendered report fields and bounded artifact previews.
- **Explicitly Excluded:** Live Worker deployment.

### Stage D6.10 — End-to-End Offline Integration & Hardening
- **Scope:** Build comprehensive offline E2E test harness with deterministic fixture repositories (`python_clean`, `python_findings`, `python_failing_tests`, `malicious_injection_and_tarbomb`, `mixed_python_ts`), failure-injection & concurrency/idempotency/consent regression suite, artifact retention verification, and documentation sync (`README.md` / CLI usage guide).
- **Files to Create / Modify:** `tests/test_d6_10_e2e_pipeline.py`, `tests/fixtures/` (non-executed synthetic repos), `README.md` (status update).
- **Dependencies:** D6.2–D6.9.
- **Acceptance Criteria:** Full existing + D6 test suite passes `100%` offline with exit code `0`; zero regressions in `cs2_agent` or D1–D5.5.9 security invariants.
- **Required Tests:** Complete regression & fault-injection suite (concurrent duplicate & `force=true` intake atomicity, `user_instructions` & `task_config` key sensitivity, `allow_tests=false` default even on `full_audit`, cleanup failure overrides passing tools, `MOCK_CONNECTED` probe blocks execution, partial static tool failure still freezes static records and proceeds when `allow_tests=true` while freeze failure aborts `pytest` regardless of `allow_tests`, unsafe `mypy` plugin emits `UNAVAILABLE`/`INCONCLUSIVE_UNSAFE_CONFIGURATION`, zero secret leaks).
- **Security Gates:** Independent security review before requesting separate authorization for any Stage D7 live pipeline pilot.
- **Explicitly Excluded:** Multi-worker parallelism and unapproved live infrastructure execution.
