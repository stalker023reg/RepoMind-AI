# Stage D6.6: Controlled Test Execution Architecture & Specification

## 1. Executive Summary

Stage D6.6 integrates controlled, security-hardened repository test execution into the RepoMind AI pipeline. It operationalizes Stage 7 of the 10-stage architecture while enforcing the primary security invariant:

> **No repository test command may execute before the static evidence freeze has been durably committed on the Control Plane.**

Test execution is strictly gated behind an explicit authorization flag (`job.task_config.allow_tests is True`) and executes solely within an isolated, network-denied ephemeral Sprites Worker using a rigorously controlled command allowlist (`python.pytest`).

---

## 2. Security Threat Model & Protective Invariants

### 2.1 Worker Isolation & Control Plane Immunity
Repository test code is inherently untrusted and potentially malicious (capable of arbitrary code execution, filesystem manipulation, or lateral attacks).
- **Zero Host Subprocess Execution:** No repository test command, test runner script, or Python subprocess is ever launched on the Control Plane host.
- **Isolated Sprites Worker:** All test execution is confined to the ephemeral Linux Sprite Worker configured with Path A offline capabilities.
- **Strictly Offline Network Boundary:** The verified deny-all egress/ingress network policy (`[]`) is maintained. Test code cannot establish sockets, reach DNS, or communicate with external servers.

### 2.2 Mandatory Preconditions & Freeze Barrier
Before any Worker command or shell script is constructed or dispatched, `ControlledTestExecutor._validate_preconditions()` verifies all mandatory conditions:
1. **Explicit Authorization:** `job.task_config.allow_tests is True`. Never inferred from `full_audit`, user instructions, or project files. Default is `False`.
2. **Static Freeze Commitment:** `job.static_evidence_frozen is True` and `StaticFreezeResult.freeze_succeeded is True`.
3. **Database Freeze Persistence:** The SQLite store is queried (`store.get_analysis_job()`) to confirm that `static_evidence_frozen=True` was committed in the durable database transaction.
4. **Static Record Integrity:** The number of persisted static `tool_executions` rows in SQLite must strictly match `len(plan.static_phase_steps)`.
5. **Worker Network Policy Verification:** `job.policy_config_verified is True` in memory and in the database store.
6. **Worker Lifecycle Integrity:** Worker name is validated and confirmed not destroyed (`worker_destroyed=False`).
7. **Cooperative Cancellation:** `CancellationToken.is_cancelled` and `job.status == JobStatus.CANCELLED` are checked; cancelled jobs abort immediately before running any command.
8. **Plan Integrity:** Plan must contain approved test steps (`plan.test_phase_steps`).

### 2.3 Fail-Closed Snapshot Manifest Validation (HIGH-01)
Before executing test commands, `ControlledTestExecutor._extract_manifest_files()` strictly validates the repository snapshot manifest against current job state and D6.3 integrity rules:
1. **Fail-Closed Availability:** An absent snapshot (`SNAPSHOT_ABSENT`), missing manifest (`SNAPSHOT_MANIFEST_MISSING`), empty manifest containing 0 files (`SNAPSHOT_MANIFEST_EMPTY`), malformed manifest schema (`SNAPSHOT_MANIFEST_MALFORMED`), or database read error (`SNAPSHOT_DATABASE_ERROR`) immediately prevents test execution without dispatching any Worker commands.
2. **Zero Silently Swallowed Exceptions:** SQLite exceptions during snapshot lookup are caught and explicitly transformed into structured `UNAVAILABLE` / `INCONCLUSIVE` failures.
3. **Rigorous Identity Verification:**
   - `job_id`: Confirmed matching between job and persisted snapshot linkage.
   - `repository`: Confirmed matching `job.repo == manifest.repo`.
   - `resolved_commit_sha`: Confirmed matching `job.resolved_commit_sha == manifest.commit_sha`.
   - `snapshot_sha256`: Verified across `SnapshotOutput`, `SnapshotManifest`, and persisted SQLite records.
4. **Canonical Path Integrity & Traversal Rejection:**
   - Every file entry in `manifest.entries` is strictly validated as a canonical relative POSIX path via `_validate_canonical_rel_posix_path()`.
   - Invalid paths with leading slashes (`/`), backslashes (`\`), directory traversal (`..`), or Windows drive letters are rejected fail-closed without mutating, stripping, or weakening validation.
   - Manifest entry count must equal `manifest.file_count`, total bytes must equal `manifest.total_bytes`, and entries must be in canonical ascending UTF-8 sort order.
5. **Fail-Closed Step Target Validation:**
   - An empty set of manifest paths explicitly fails target validation (`MANIFEST_EMPTY_OR_UNAVAILABLE`) and is never treated as a bypass to skip path validation.
   - Targets specified in `PlannedToolStep.command` must resolve to an exact file or directory in the verified manifest (`PATH_OUTSIDE_MANIFEST`).

### 2.4 Strict Command Allowlist, Plugin Lockdown & conftest Policy (HIGH-02)
- **Single Tool MVP:** For the Python MVP, only `python.pytest` from the verified `ToolCatalog` is permitted. All other test runners (`npm test`, `jest`, `cargo test`, `make test`, custom shell scripts) are rejected fail-closed with `TOOL_NOT_ALLOWLISTED`.
- **Command Parameter Sanitization:** Command arguments are inspected for shell metacharacters (`;`, `&`, `|`, `` ` ``, `$`, `(`, `)`, `<`, `>`, `\n`, `\r`, `\x00`).
- **Configuration & Plugin Lockdown:**
  - `export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`: Explicitly set in the guest execution environment to disable automatic third-party pytest plugin discovery and entry point autoloading.
  - `-p no:cacheprovider`: Prevents writing `.pytest_cache` into repository directories.
  - `-o addopts=`: Overrides and suppresses repository-defined `addopts` in `pytest.ini` or `pyproject.toml`.
  - `-c /dev/null`: Disables automatic loading of arbitrary repository-controlled INI configuration files (`pytest.ini`, `setup.cfg`, `tox.ini`).
  - **Important Note:** `-c /dev/null` disables INI configuration files, but **does NOT prevent pytest from loading repository `conftest.py` files**.
- **Security Boundary & Policy for `conftest.py`:**
  - `conftest.py` is repository-controlled executable Python code capable of arbitrary side-effects during pytest collection.
  - **Zero Host Execution:** `conftest.py` is **never** imported, parsed via execution, or run on the Control Plane host.
  - **Gated Worker Execution:** It executes solely within the isolated Worker container, strictly after explicit authorization (`allow_tests=True`), durable static evidence freeze commitment in SQLite, and network policy verification.
  - **Pre-Execution Static Policy Inspection:** The executor statically inspects any `conftest.py` files in the snapshot before execution. If prohibited configurations (such as `pytest_plugins = [...]` declarations attempting to load external plugins) are detected, test execution is aborted with `UNAVAILABLE` / `INCONCLUSIVE` (`UNSUPPORTED_CONFTEST_CONFIGURATION`) before any Worker commands are dispatched.

### 2.5 Resource Limits & Accurate Reporting (MEDIUM-01)
- **Virtual Memory:** Enforced via `ulimit -v {step.ulimit_v_kb}` (ceiling 1,048,576 KiB = 1024 MB). Mandatory control; failure in wrapper immediately aborts command (fail-closed).
- **Process Count (`ulimit -u 64`):**
  - Errors from `ulimit -u 64` are no longer suppressed or silenced to `/dev/null`.
  - The shell wrapper explicitly captures whether limit modification succeeded:
    `(ulimit -u 64 && echo 'REPOMIND_ULIMIT_U:APPLIED' >&2 || echo 'REPOMIND_ULIMIT_U:UNSUPPORTED' >&2)`.
  - Status is accurately recorded in `TestExecution.resource_limits_applied["ulimit_u_status"]`:
    * `APPLIED`: Application confirmed by guest environment.
    * `UNSUPPORTED`: Limit modification rejected by unprivileged container or guest OS.
    * `BEST_EFFORT`: Application unconfirmed or mock environment without marker.
    * `FAILED`: Worker command or wrapper crashed before limit application.
- **Per-Step Timeout:** Wrapped in Linux `timeout --kill-after=5s {step.timeout_seconds}` (max 60s).
- **Overall Job Timeout:** Control Plane ceiling of 180 seconds.
- **Bounded Streams:** Stdout capped at 256 KB, Stderr capped at 128 KB.
- **Artifact File Size:** JUnit XML artifact capped at 2 MB (`MAX_TEST_ARTIFACT_BYTES = 2,097,152`). Files exceeding 2 MB are rejected fail-closed with `OVERSIZED_JUNIT_XML` and zero fabricated counts.

---

## 3. Architecture & Data Flow

```
[Control Plane Orchestrator]
       │
       ▼ (1. Static Freeze Verified)
[ControlledTestExecutor]
       │
       ├─► (2. Validate Preconditions & Test Consent)
       ├─► (3. Validate Tool & Target against Snapshot Manifest)
       ├─► (4. Construct Controlled Pytest Command)
       │
       ▼ (5. Run Command over Bounded Transport)
[Ephemeral Sprite Worker] (Network: DENY-ALL, Memory: <=1024MB)
       │
       ├─► pytest -p no:cacheprovider -q -o addopts= -c /dev/null --junitxml=...
       ▼
[Results /workspace/results/pytest_junit.xml]
       │
       ▼ (6. Bounded File Transfer <= 2MB)
[ControlledTestExecutor]
       │
       ├─► (7. Conservative XML Parsing & Finding Extraction)
       ├─► (8. Atomic No-Replace Artifact Write & SHA-256 Sidecar)
       ▼ (9. Single Transaction Commit)
[SQLite MemoryStore]
       ├── tool_executions (phase='test')
       ├── test_executions (detailed counts & metadata)
       ├── findings (assert failures / errors)
       └── tool_failures (timeouts / crashes / unavailables)
```

---

## 4. Epistemic Separation & Data Models

### 4.1 ExecutionStatus vs AnalysisOutcome
Runtime process state is cleanly decoupled from epistemic analysis outcome:

| Runtime State (`ExecutionStatus`) | Analysis Outcome (`AnalysisOutcome`) | Exit Code | Description |
|---|---|---|---|
| `COMPLETED` | `PASS` | `0` | All collected tests passed cleanly. |
| `COMPLETED` | `FAIL` | `1` | One or more test assertions failed or errored. |
| `COMPLETED` | `NO_TESTS_COLLECTED` | `5` | Pytest exited code 5 (no tests found). |
| `TIMED_OUT` | `INCONCLUSIVE` | `124` | Test execution exceeded configured step timeout. |
| `CRASHED` | `INCONCLUSIVE` | Nonzero / None | OOM, signal kill, or abnormal crash. |
| `UNAVAILABLE` | `INCONCLUSIVE` / `NOT_APPLICABLE` | `None` | Missing binary, invalid step, or unsupported plugin. |
| `CANCELLED` | `INCONCLUSIVE` | `None` | External or cooperative cancellation token triggered. |

### 4.2 Granular Data Persistence
- **`TestExecution`:** Persists test suite metrics (`tests_total`, `tests_passed`, `tests_failed`, `tests_skipped`, `tests_errors`), worker identity, `resolved_commit_sha`, durations, truncation flags, and resource limits applied.
- **`ToolExecution`:** Persists standardized operational tool execution record matching the Stage 6 schema.
- **`Finding`:** Each failed testcase in JUnit XML generates a structured `Finding` with `category="test_failure"`, `severity="HIGH"`, `confidence="HIGH"`, and `epistemic_status=FindingEpistemicStatus.CONFIRMED_FINDING`.
- **`ToolFailure`:** Generated on timeouts, crashes, oversized/malformed XML, or precondition rejections, ensuring failures are not conflated with test assertions.

---

## 5. Artifact Lifecycle & Atomic Persistence

1. **Remote Staging:** Test results are written to `/workspace/results/pytest_junit.xml`.
2. **Bounded Transfer:** Transferred using `SpriteTransferManager.collect_bounded_file()` with a strict 2 MB ceiling.
3. **Atomic Publication:** Written to Control Plane disk via exclusive temporary file (`.tmp_*`) and atomically renamed using strict no-replace semantics (`_atomic_write_artifact`).
4. **Sidecar Generation:** SHA-256 sidecar file (`.sha256`) is created alongside the raw XML.
5. **Rollback Invariant:** If the SQLite transaction fails to commit:
   - SQLite executes `ROLLBACK` (0 records retained in DB).
   - Published artifacts are preserved on disk (`preserve_published=True`) for out-of-band audit and `ArtifactReconciler` forensics.
   - Temporary uncommitted files (`.tmp_*`) are unlinked.

---

## 6. Worker Cleanup Guarantee

Worker destruction is unconditional and enforced by `AnalysisPipelineOrchestrator._ensure_cleanup()` inside shielded exception handling:
- Successful test execution -> Worker destroyed.
- Test assertion failure -> Worker destroyed.
- Test timeout -> Worker destroyed.
- External or cooperative cancellation -> Worker destroyed.
- Cleanup failure -> Job transitioned to `FAILED` with `CLEANUP_NOT_CONFIRMED`.
