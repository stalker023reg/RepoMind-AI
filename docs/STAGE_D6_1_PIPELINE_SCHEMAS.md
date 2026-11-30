# RepoMind AI — Stage D6.1: Pipeline Data Schemas & Example Payloads (Revised D6.1.4)

**Date:** 2026-11-27  
**Revision:** D6.1.4 (Final Idempotency Semantics Remediation)  
**Status:** Design Specification Only (Zero code, tests, or migrations executed)

---

## 1. Stage 1 — Canonical Idempotency Fingerprint & Atomic SQLite Intake Contract

### Canonical `idempotency_key` Algorithm (UTF-8 Canonical JSON + SHA-256)
1. Validate request and resolve `requested_ref` -> immutable lowercase 40-hex `resolved_commit_sha` **before** opening SQLite `BEGIN IMMEDIATE`.
2. Normalize `user_instructions`: missing/`None` -> `""`; normalize line endings (`"\r\n"` / `"\r"` -> `"\n"`); enforce `<= 1000` chars while preserving meaningful text verbatim.
3. Canonicalize `task_config`: reject unknown, unsupported, or reserved keys rather than silently ignoring them; apply and materialize all documented defaults prior to hashing (`allow_tests: false`, `max_job_timeout_seconds: 180`, `use_ai_discovery: true`, `use_ai_synthesis: true`); exclude `force` from the fingerprint.
4. Build the canonical JSON object `{"repo": canonical_repo, "resolved_commit_sha": commit_sha, "task_profile": task_profile, "user_instructions": normalized_instructions, "task_config": canonical_task_config}`.
5. Serialize deterministically via `json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")` and hash with `hashlib.sha256(...).hexdigest()`.

#### Reproducible Reference Fingerprint Example
Canonical UTF-8 string for the Section 1.1 `AnalysisJobRequest` below (`allow_tests: false` materialized):
`{"repo":"pallets/click","resolved_commit_sha":"8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a","task_config":{"allow_tests":false,"max_job_timeout_seconds":180,"use_ai_discovery":true,"use_ai_synthesis":true},"task_profile":"full_audit","user_instructions":"Focus on CLI parsing safety and test health."}`
Computed `idempotency_key`: `18c3e46e5fe73c66922e804d03c700b872be93b97c345311584e6bd17bb1dc34`.

### Atomic `BEGIN IMMEDIATE` Intake & `force` Decision Contract
1. Validate request and resolve `resolved_commit_sha` outside SQLite write lock.
2. Compute canonical `idempotency_key`.
3. Open a SQLite **`BEGIN IMMEDIATE`** transaction.
4. Within that **same** transaction, inspect `analysis_jobs` for `idempotency_key`:
   - **`force=false`:**
     - Priority 1: if any active match exists (`CREATED..REPORTING`), return the **earliest-created active match** (`ORDER BY created_at ASC, job_id ASC LIMIT 1`, `DUPLICATE_IN_FLIGHT`) without inserting.
     - Priority 2: else if any eligible completed match exists (`COMPLETED | COMPLETED_WITH_WARNINGS`), return the **most recently completed match** (`ORDER BY COALESCE(finished_at, created_at) DESC, created_at DESC, job_id DESC LIMIT 1`) without inserting.
     - Priority 3: else (no matches, or only `FAILED` / `CANCELLED` rows exist), insert a new `AnalysisJob` (`CREATED`).
   - **`force=true`:** always insert a fresh `AnalysisJob` (`CREATED`) with new `job_id`/`worker_name`, **even when active or completed matches already exist** (Worker execution stays serialized by `max_concurrent_workers=1`).
5. `COMMIT` transaction (or `ROLLBACK` on any failure, leaving zero partial rows). Duplicate lookup and `INSERT` are NEVER separate transactions; `INDEX(idempotency_key)` stays non-unique.

### 1.1 `AnalysisJobRequest` (User-Controlled Input Only — Safe Default `allow_tests=false`)

```json
{
  "requested_url": "https://github.com/pallets/click",
  "requested_ref": "main",
  "task_profile": "full_audit",
  "user_instructions": "Focus on CLI parsing safety and test health.",
  "task_config": {
    "use_ai_discovery": true,
    "use_ai_synthesis": true,
    "allow_tests": false,
    "max_job_timeout_seconds": 180
  }
}
```
- **Strict Validation & Consent Rules:**
  - `requested_url` / `OWNER/REPO`: HTTPS `github.com` only (no credentials/ports/query/fragments); `OWNER` `1–39` chars `[A-Za-z0-9-]` (no leading/trailing `-`, no `--`); `REPO` `1–100` chars `[A-Za-z0-9_.-]` (not `.` or `..`).
  - Reject payloads containing server-reserved keys (`job_id`, `status`, `worker_name`, `resolved_commit_sha`, `idempotency_key`) or unknown `task_config` keys.
  - `task_config.allow_tests` defaults strictly to **`false`** when omitted; consent to run tests is **never** inferred from `task_profile="full_audit"` alone. Passing `"allow_tests": true` opts into test scheduling (still strictly gated on static freeze success).

### 1.2 `AnalysisJob` (Server-Generated Identity Persisted Only After Ref Pinning & In-Transaction Selection)

```json
{
  "job_id": "a94f3c12b801",
  "worker_name": "repomind-worker-a94f3c12b801",
  "repo": "pallets/click",
  "requested_ref": "main",
  "resolved_commit_sha": "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a",
  "task_profile": "full_audit",
  "user_instructions": "Focus on CLI parsing safety and test health.",
  "idempotency_key": "18c3e46e5fe73c66922e804d03c700b872be93b97c345311584e6bd17bb1dc34",
  "status": "CREATED",
  "snapshot_id": null,
  "plan_id": null,
  "static_evidence_frozen": false,
  "created_at": "2026-11-27T17:45:00+00:00",
  "updated_at": "2026-11-27T17:45:00+00:00"
}
```

### 1.3 `AnalysisJobResult` (Final Output Descriptor)

```json
{
  "job_id": "a94f3c12b801",
  "status": "COMPLETED_WITH_WARNINGS",
  "overall_verdict": "COMPLETED_WITH_WARNINGS",
  "report_id": "rpt_a94f3c12b801",
  "markdown_path": "reports/ANALYSIS_pallets__click_a94f3c12b801.md",
  "json_path": "reports/ANALYSIS_pallets__click_a94f3c12b801.json",
  "policy_config_verified": true,
  "worker_destroyed": true,
  "error_code": null,
  "error_summary": null,
  "finished_at": "2026-11-27T17:47:12+00:00"
}
```

---

## 2. Stage 2 — Repository Snapshot Manifest (`RepositorySnapshot`)

### Canonical `snapshot_sha256` Algorithm (Mode-Aware Reproducible Manifest)
1. **Archive scope:** include only sanitized regular files retained by `ArchiveSanitizer` (directories, symlinks, hardlinks, device nodes, traversal entries, all `.git/*` entries, and secrets are rejected/stripped).
2. **Path normalization:** normalize each retained path to relative POSIX UTF-8 (`PurePosixPath(rel).as_posix()`, no leading `/`, no trailing `/`, no `./`).
3. **Mode normalization:** map tar `member.mode` strictly to canonical Git-style regular mode strings: `"100755"` if `(member.mode & 0o111) != 0`, otherwise `"100644"` (`SanitizedArchive` is extended additively in D6.3 with `file_modes: dict[str, str]`; synthetic fixtures without modes default to `"100644"`).
4. **Ordering:** sort retained entries strictly in ascending UTF-8 byte order (`sorted(files.items(), key=lambda kv: kv[0].encode("utf-8"))`).
5. **Per-file digest & canonical serialization:** compute lowercase 64-hex `file_sha256 = sha256(file_bytes).hexdigest()` and serialize each entry as UTF-8 bytes `f"{norm_path}\x00{norm_mode}\x00{file_sha256}\n".encode("utf-8")`.
6. **Manifest hash & empty tree:** compute `snapshot_sha256 = sha256(b"".join(serialized_records)).hexdigest()`. If `file_count == 0` after sanitization, `snapshot_sha256` equals `sha256(b"")` (`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`) and Stage 2 fails closed as `EMPTY_SANITIZED_ARCHIVE`.

#### Reproducible Reference Fixture & Computed `RepositorySnapshot` Example
For the 3-file deterministic fixture (`extracted_bytes = 65`):
- `README.md` (`100644`): `b"# Example Repo\n"`
- `bin/run.sh` (`100755`): `b"#!/bin/sh\necho ok\n"`
- `src/app.py` (`100644`): `b"def main() -> int:\n    return 0\n"`

Computed manifest hash (`sha256` of sorted `\x00`/`\n` records): `9e25fa85ac578dcb3531f65a065702c2555301c25fcb2e42f055938d9bba35e6`.

```json
{
  "snapshot_id": "snap_8d4c7f3b9a1e",
  "repo": "example-org/sample-python-cli",
  "commit_sha": "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a",
  "snapshot_sha256": "9e25fa85ac578dcb3531f65a065702c2555301c25fcb2e42f055938d9bba35e6",
  "compressed_bytes": 148,
  "extracted_bytes": 65,
  "compression_ratio": 0.44,
  "file_count": 3,
  "file_modes": {
    "README.md": "100644",
    "bin/run.sh": "100755",
    "src/app.py": "100644"
  },
  "stripped_entries": [
    ".git/HEAD",
    ".git/config",
    ".github/workflows/.env.example"
  ],
  "sanitization_passed": true,
  "created_at": "2026-11-27T17:45:03+00:00"
}
```

---

## 3. Stage 3 & 4 — Deterministic Analysis Plan (`AnalysisPlan`)

### 3.1 Safe Default Plan (`allow_tests=false`, Even With `task_profile="full_audit"`)
When `task_config.allow_tests` is omitted or `false`, `python.pytest` is **not scheduled** in `test_phase_steps` (`[]`), creates **no** runtime `ToolExecution` or `ToolFailureRecord`, and is recorded cleanly in `skipped_tools`:

```json
{
  "plan_id": "plan_default_a94f3c12",
  "job_id": "a94f3c12b801",
  "repo": "pallets/click",
  "commit_sha": "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a",
  "task_profile": "full_audit",
  "allow_tests": false,
  "detected_profile": "python",
  "worker_toolchain_profile": "path_a_python_3_13_offline",
  "static_phase_steps": ["... (python.ruff, python.bandit, isolated python.mypy) ..."],
  "test_phase_steps": [],
  "skipped_tools": [
    {
      "tool_id": "python.pytest",
      "reason_code": "TEST_EXECUTION_DISABLED",
      "analysis_outcome": "NOT_APPLICABLE",
      "counts_as_tool_failure": false,
      "explanation": "Repository test execution skipped: task_config.allow_tests=false (never inferred from task_profile)."
    }
  ],
  "unavailable_tools": [
    {
      "tool_id": "general.semgrep",
      "execution_status": "UNAVAILABLE",
      "analysis_outcome": "NOT_APPLICABLE",
      "reason_code": "DEFERRED_UNPROVISIONED_TOOLCHAIN",
      "explanation": "No offline Worker bundle available in Path A Python wheel lockfile."
    }
  ]
}
```

### 3.2 Full Opt-In Plan Example (`allow_tests=true`, Explicitly Consented)
Only when the caller explicitly passes `"allow_tests": true` is `python.pytest` scheduled in `test_phase_steps` (and still executes **only** after Control Plane confirms the static freeze succeeded):

```json
{
  "plan_id": "plan_a94f3c12b801",
  "job_id": "a94f3c12b801",
  "repo": "pallets/click",
  "commit_sha": "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a",
  "task_profile": "full_audit",
  "allow_tests": true,
  "detected_profile": "python",
  "worker_toolchain_profile": "path_a_python_3_13_offline",
  "static_phase_steps": [
    {
      "tool_id": "python.ruff",
      "category": "linter",
      "command": ["ruff", "check", "--output-format=json", "."],
      "output_format": "json",
      "result_file": "/workspace/results/python_ruff.json",
      "timeout_seconds": 60,
      "max_ram_mb": 128,
      "ulimit_v_kb": 131072
    },
    {
      "tool_id": "python.bandit",
      "category": "security_scanner",
      "command": ["bandit", "-r", ".", "-f", "json"],
      "output_format": "json",
      "result_file": "/workspace/results/python_bandit.json",
      "timeout_seconds": 60,
      "max_ram_mb": 192,
      "ulimit_v_kb": 196608
    },
    {
      "tool_id": "python.mypy",
      "category": "type_checker",
      "command": ["mypy", "--config-file", "/tmp/.repomind-mypy.ini", "--no-incremental", "--no-error-summary", "."],
      "config_policy": "REPOMIND_CONTROLLED_NO_PLUGINS",
      "output_format": "text",
      "result_file": null,
      "timeout_seconds": 60,
      "max_ram_mb": 384,
      "ulimit_v_kb": 393216
    }
  ],
  "test_phase_steps": [
    {
      "tool_id": "python.pytest",
      "category": "test_runner",
      "command": ["pytest", "-q"],
      "requires_static_evidence_frozen": true,
      "requires_allow_tests_true": true,
      "output_format": "text",
      "result_file": null,
      "timeout_seconds": 60,
      "max_ram_mb": 256,
      "ulimit_v_kb": 262144
    }
  ],
  "skipped_tools": [],
  "unavailable_tools": [
    {
      "tool_id": "general.semgrep",
      "execution_status": "UNAVAILABLE",
      "analysis_outcome": "NOT_APPLICABLE",
      "reason_code": "DEFERRED_UNPROVISIONED_TOOLCHAIN",
      "explanation": "No offline Worker bundle available in Path A Python wheel lockfile."
    }
  ]
}
```

---

## 4. Stage 5 — Safety Gate Record (`SafetyGateDecision`)

```json
{
  "gate_phase": "PRE_UPLOAD",
  "job_id": "a94f3c12b801",
  "worker_name": "repomind-worker-a94f3c12b801",
  "passed": true,
  "checks": {
    "commit_sha_pinned": true,
    "archive_sanitized": true,
    "allowlist_commands_only": true,
    "mypy_no_repo_plugins": true,
    "worker_concurrency_lock_held": true,
    "orphan_workers_zero": true,
    "policy_config_verified": true,
    "zero_credentials_in_archive": true,
    "shared_deadline_remaining_s": 96.4
  },
  "denial_reasons": [],
  "checked_at": "2026-11-27T17:46:10+00:00"
}
```

---

## 5. Stage 8 — Separated Tool Execution, Evidence, Finding & ToolFailureRecord Schemas

Canonical 5-value epistemic taxonomy partitioned cleanly between **`Finding`** (`findings` table) and **`ToolFailureRecord`** (`tool_failures` table):
- **`Finding.epistemic_status` (`findings` table ONLY):** `CONFIRMED_FINDING | POTENTIAL_FINDING | INFORMATIONAL`
- **`ToolFailureRecord.epistemic_status` (`tool_failures` table ONLY):** `TOOL_FAILURE | INCONCLUSIVE`

Never store tool failures or inconclusive executions in `findings`, and never emit `execution_status="COMPLETED"` for an analyzer that was never executed.

### 5.1 `ToolExecution` Record (Ruff Exiting `1` with Findings = `COMPLETED` + `FINDINGS`)

```json
{
  "execution_id": "exec_ruff_a94f3c12b801",
  "job_id": "a94f3c12b801",
  "tool_id": "python.ruff",
  "tool_version": "0.17.6",
  "phase": "static",
  "execution_status": "COMPLETED",
  "analysis_outcome": "FINDINGS",
  "exit_code": 1,
  "duration_ms": 420,
  "stdout_truncated": false,
  "stderr_truncated": false,
  "artifact_path": "data/artifacts/a94f3c12b801/exec_ruff_a94f3c12b801_python_ruff.json",
  "artifact_sha256": "9a1c3e5f7b2d4a6c8e0f1a3b5c7d9e1f2a4b6c8d0e2f4a6b8c0d2e4f6a8b0c2d",
  "started_at": "2026-11-27T17:46:11+00:00",
  "finished_at": "2026-11-27T17:46:11+00:00"
}
```

### 5.2 `EvidenceRecord` & `Finding` (Grounded to `SanitizedArchive` & `ToolExecution`)

```json
{
  "evidence_id": "ev_0001_bandit_B101",
  "job_id": "a94f3c12b801",
  "execution_id": "exec_bandit_a94f3c12b801",
  "tool_id": "python.bandit",
  "file_path": "src/click/core.py",
  "line_start": 412,
  "line_end": 412,
  "raw_ref": "data/artifacts/a94f3c12b801/exec_bandit_a94f3c12b801_python_bandit.json#results[0]",
  "normalized_excerpt": "assert ctx is not None"
}
```

```json
{
  "finding_id": "fnd_0001_bandit_B101",
  "job_id": "a94f3c12b801",
  "evidence_id": "ev_0001_bandit_B101",
  "category": "security",
  "severity": "MEDIUM",
  "confidence": "HIGH",
  "epistemic_status": "CONFIRMED_FINDING",
  "title": "Use of assert detected (B101)",
  "description": "Assert statements are removed when Python runs with -O.",
  "file_path": "src/click/core.py",
  "line_start": 412,
  "line_end": 412,
  "tool_id": "python.bandit",
  "tool_version": "1.9.4",
  "rule_id": "B101"
}
```

### 5.3 `ToolFailureRecord` Examples (Never Mixed Into `findings`, `counts_as_clean=false`)

1. **Skipped `python.mypy` because repo plugin/config isolation failed (`execution_status="UNAVAILABLE"`):**
```json
{
  "failure_id": "fail_mypy_a94f3c12b801",
  "execution_id": "exec_mypy_a94f3c12b801",
  "job_id": "a94f3c12b801",
  "tool_id": "python.mypy",
  "tool_version": "2.4.1",
  "phase": "static",
  "execution_status": "UNAVAILABLE",
  "analysis_outcome": "INCONCLUSIVE",
  "exit_code": null,
  "epistemic_status": "INCONCLUSIVE",
  "duration_ms": 0,
  "failure_reason": "INCONCLUSIVE_UNSAFE_CONFIGURATION",
  "counts_as_clean": false
}
```

2. **Timed-out tool (`execution_status="TIMED_OUT"`, exit `124`):**
```json
{
  "failure_id": "fail_mypy_timeout_01",
  "execution_id": "exec_mypy_a94f3c12b801",
  "job_id": "a94f3c12b801",
  "tool_id": "python.mypy",
  "tool_version": "2.4.1",
  "phase": "static",
  "execution_status": "TIMED_OUT",
  "analysis_outcome": "INCONCLUSIVE",
  "exit_code": 124,
  "epistemic_status": "INCONCLUSIVE",
  "duration_ms": 60004,
  "failure_reason": "Per-tool guest timeout (60s) exceeded; type analysis incomplete.",
  "counts_as_clean": false
}
```

### 5.4 Static-Evidence Freeze Barrier Checkpoint (`StaticFreezeResult`)
- Freeze succeeds when every planned static step has a terminal `ToolExecution` (plus `ToolFailureRecord` where applicable), all available artifacts pass bounds/hash/`EvidenceValidator`, and SQLite commits the complete static record set (`freeze_succeeded=true`), even if an analyzer failed or was `UNAVAILABLE`.
- If `freeze_succeeded=false`, `pytest` MUST NOT start.

```json
{
  "job_id": "a94f3c12b801",
  "freeze_succeeded": true,
  "static_steps_total": 3,
  "static_steps_recorded": 3,
  "static_findings_count": 16,
  "static_tool_failures_count": 1,
  "artifact_sha256_manifest": {
    "exec_ruff_a94f3c12b801": "9a1c3e5f7b2d4a6c8e0f1a3b5c7d9e1f2a4b6c8d0e2f4a6b8c0d2e4f6a8b0c2d",
    "exec_bandit_a94f3c12b801": "7c2e4a6b8d0f1a3c5e7b9d1f3a5c7e9b1d3f5a7c9e1b3d5f7a9c1e3b5d7f9a1c"
  },
  "frozen_at": "2026-11-27T17:46:24+00:00"
}
```

---

## 6. Stage 9 — Gemini `SynthesisInput` & `SynthesisOutput` (Structured Citations)

```json
{
  "job_id": "a94f3c12b801",
  "repo": "pallets/click",
  "commit_sha": "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a",
  "tool_executions": [
    {"tool_id": "python.ruff", "execution_status": "COMPLETED", "analysis_outcome": "FINDINGS", "exit_code": 1, "findings_count": 14},
    {"tool_id": "python.bandit", "execution_status": "COMPLETED", "analysis_outcome": "FINDINGS", "exit_code": 1, "findings_count": 2},
    {"tool_id": "python.mypy", "execution_status": "UNAVAILABLE", "analysis_outcome": "INCONCLUSIVE", "exit_code": null, "findings_count": 0},
    {"tool_id": "python.pytest", "execution_status": "COMPLETED", "analysis_outcome": "CLEAN", "exit_code": 0, "findings_count": 0}
  ],
  "tool_failures": [
    {
      "failure_id": "fail_mypy_a94f3c12b801",
      "tool_id": "python.mypy",
      "execution_status": "UNAVAILABLE",
      "analysis_outcome": "INCONCLUSIVE",
      "exit_code": null,
      "epistemic_status": "INCONCLUSIVE",
      "failure_reason": "INCONCLUSIVE_UNSAFE_CONFIGURATION"
    }
  ],
  "top_findings": [
    {
      "finding_id": "fnd_0001_bandit_B101",
      "evidence_id": "ev_0001_bandit_B101",
      "tool_id": "python.bandit",
      "severity": "MEDIUM",
      "epistemic_status": "CONFIRMED_FINDING",
      "file_path": "src/click/core.py",
      "line_start": 412,
      "line_end": 412,
      "title": "Use of assert detected (B101)"
    }
  ]
}
```

```json
{
  "model_used": "gemini-3.5-flash-lite",
  "executive_summary": "Ruff and Bandit completed with 16 confirmed findings; Pytest passed; Mypy could not safely isolate configuration (INCONCLUSIVE_UNSAFE_CONFIGURATION) and Semgrep was unavailable.",
  "architecture_synthesis": "Single Python package rooted in src/click/ with Pytest suite.",
  "correlated_themes": [
    {
      "theme": "Assertion usage in runtime validation",
      "confidence": "CONFIRMED",
      "citations": [
        {
          "finding_id": "fnd_0001_bandit_B101",
          "evidence_id": "ev_0001_bandit_B101",
          "tool_id": "python.bandit",
          "file_path": "src/click/core.py",
          "line_start": 412,
          "line_end": 412
        }
      ],
      "recommendation": "Replace assertion at the cited location with explicit ValueError validation."
    }
  ],
  "hypotheses": [
    {
      "statement": "Custom mypy configuration plugins should be audited separately outside Path A automated execution.",
      "epistemic_status": "INCONCLUSIVE"
    }
  ],
  "citation_validation": {
    "total_citations": 1,
    "verified_citations": 1,
    "stripped_unverified_citations": 0,
    "free_text_unverified_path_warnings": 0
  }
}
```

---

## 7. Stage 10 — `EngineeringReport` Schema (Separated Findings, Failures & Test-Consent Representation)

*Note on `allow_tests` representation:* The JSON example below illustrates an explicitly consented opt-in run (`allow_tests=true`). When `allow_tests=false` (the default), `python.pytest` is omitted from `tool_executions` (never scheduled or run inside the Worker), creates **zero** `tool_failures` rows, appears under `skipped_tools` (`reason_code: "TEST_EXECUTION_DISABLED"`, `analysis_outcome: "NOT_APPLICABLE"`), and is documented in `8_test_results` (`"Test execution skipped by consent policy (allow_tests=false)"`) and `13_limitations_and_inconclusive`.

```json
{
  "report_id": "rpt_a94f3c12b801",
  "job_id": "a94f3c12b801",
  "schema_version": "1.1",
  "repo": "pallets/click",
  "commit_sha": "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a",
  "task_profile": "full_audit",
  "allow_tests": true,
  "overall_verdict": "COMPLETED_WITH_WARNINGS",
  "worker_destroyed": true,
  "policy_config_verified": true,
  "severity_counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 1, "LOW": 15, "INFO": 0},
  "finding_epistemic_counts": {
    "CONFIRMED_FINDING": 16,
    "POTENTIAL_FINDING": 0,
    "INFORMATIONAL": 4
  },
  "tool_failure_counts": {
    "TOOL_FAILURE": 0,
    "INCONCLUSIVE": 1
  },
  "tool_executions": [
    {"tool_id": "python.ruff", "execution_status": "COMPLETED", "analysis_outcome": "FINDINGS", "exit_code": 1},
    {"tool_id": "python.bandit", "execution_status": "COMPLETED", "analysis_outcome": "FINDINGS", "exit_code": 1},
    {"tool_id": "python.mypy", "execution_status": "UNAVAILABLE", "analysis_outcome": "INCONCLUSIVE", "exit_code": null},
    {"tool_id": "python.pytest", "execution_status": "COMPLETED", "analysis_outcome": "CLEAN", "exit_code": 0},
    {"tool_id": "general.semgrep", "execution_status": "UNAVAILABLE", "analysis_outcome": "NOT_APPLICABLE", "exit_code": null}
  ],
  "tool_failures": [
    {
      "failure_id": "fail_mypy_a94f3c12b801",
      "tool_id": "python.mypy",
      "epistemic_status": "INCONCLUSIVE",
      "failure_reason": "INCONCLUSIVE_UNSAFE_CONFIGURATION",
      "counts_as_clean": false
    }
  ],
  "sections": {
    "1_executive_summary": "...",
    "2_repository_overview": "...",
    "3_technology_stack": "...",
    "4_architecture_overview": "...",
    "5_dependency_analysis": "...",
    "6_static_analysis_results": "...",
    "7_security_findings": "...",
    "8_test_results": "...",
    "9_reliability_and_quality": "...",
    "10_technical_debt": "...",
    "11_recommended_actions": "...",
    "12_evidence_and_tool_versions": "...",
    "13_limitations_and_inconclusive": "..."
  },
  "generated_at": "2026-11-27T17:47:12+00:00"
}
```
