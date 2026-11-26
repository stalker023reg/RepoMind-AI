# Stage D (Phases D1–D4) — Independent Security & Code Review

**Reviewer:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope Reviewed:** Direct inspection of `repomind/sandbox/*`, `repomind/core/config.py`, `repomind/memory/store.py`, `repomind/tools/*`, `tests/test_sandbox_d1..d4.py`, `docs/STAGE_D_IMPLEMENTATION_REPORT.md`, and `docs/STAGE_D_CHECKPOINT_PLAN.md`.  
**Constraints Respected:** Zero real Sprites created, zero Network Policies altered, zero tokens generated, zero deployments, and `cs2-instant-alert`, Discovery Engine, and Tool Catalog remain unmodified. No code was silently patched during this review.

---

## 1. Test Suite & Git Verification

### 1.1 Full Test Suite Execution
- **Command:** `& "D:\Work\Vibe Code\CS2\.venv\Scripts\python.exe" -m pytest tests/`
- **Exit Code:** `0`
- **Result:** **`67 passed in 3.40s`** (44 existing Stage A/B tests + 23 Stage D tests, 0 failures, 0 skipped).
- **Important Caveat:** All 23 Stage D tests run against `MockSpritesClient`. The real `sprites-py` package is not installed in the local test environment, so `SpritesPyAdapter` has not been executed against `api.sprites.dev`.

### 1.2 Git Status, History & Diff Audit
- **Stage D Commits:**
  - `8c1f123` (`feat(stage-d1): add sandbox models, sprites client adapter, config, and SQLite lock/job tables`)
  - `6d7fb2d` (`feat(stage-d2): implement ArchiveSanitizer, SpriteTransferManager, and security tests`)
  - `cf3728a` (`feat(stage-d3): implement fail-closed Sprite lifecycle, watchdog, and orphan sweeper`)
  - `1bdc029` (`feat(stage-d4): implement SandboxToolExecutor, evidence validation, and checkpoint plan`)
- **Diff Check (`git diff --stat df11b0f..HEAD`):**
  - 15 files changed (`+2051 / -1` lines), strictly confined to `repomind/sandbox/`, `repomind/core/config.py`, `repomind/memory/store.py`, `tests/test_sandbox_d*.py`, and `docs/STAGE_D_*.md`.
  - Confirmed zero modifications to `cs2_agent/`, `repomind/discovery/`, or `repomind/tools/`.

---

## 2. Critical Security Checklist Verification

| Security Requirement | Status | Direct Code Evidence & Notes |
| :--- | :---: | :--- |
| **Fail-closed on `deny-all` policy failure** | **PASS** | `lifecycle.py` aborts with `POLICY_ABORTED` if `set_network_policy` or `_verify_deny_all_policy` fails, skipping `upload_archive` and `executor_fn`, and destroys the Sprite in `finally:`. |
| **`SPRITES_API_TOKEN` in Control Plane only** | **PASS** | Token is held only in `RepoMindSettings.sprites_api_token` and `SpritesPyAdapter._token`; never passed to `write_file` or `run_command`. |
| **Network Policy via real Sprites API (not just mock)** | **CONDITION** | `SpritesPyAdapter` implements `update_network_policy`/`get_network_policy`, **but** `sprites-py` is not installed locally and live API verification is deferred to D5 gate. |
| **`ArchiveSanitizer` protections** | **PASS WITH MEDIUM FINDING** | Blocks traversal (`..`, `/`, `\`), symlinks/hardlinks/devices, tarbomb ratio, sizes/counts, and strips `.env*`, `.git/*`, keys. See **MEDIUM-02** for `tf.getmembers()` header-bomb & `.git`-only root edge case. |
| **Allowlisted commands only (no repo scripts)** | **PASS WITH HIGH FINDING** | `SandboxToolExecutor` executes only `ToolCatalog.planned_command_template` entries. However, `pytest` runs before `ruff`/`bandit` (**HIGH-03**). |
| **Output/RAM/timeout bounds cannot be bypassed** | **PASS WITH FINDINGS** | See **HIGH-01** (Control-Plane OOM risk on `read_bytes`/`capture_output`), **MEDIUM-01** (`256 KB` `stdout` cap breaks `2 MB` JSON check), and **LOW-01** (`ulimit -v` ignored). |
| **SQLite recovery of stuck `RUNNING` jobs** | **PASS** | `MemoryStore.recover_stuck_sandbox_jobs` transitions non-terminal jobs (`EXECUTING`, etc.) to `FAILED` / `RECOVERED_AFTER_RESTART` on restart. |
| **Cross-process `max_concurrent_workers=1` lock** | **PASS WITH MEDIUM FINDING** | `MemoryStore.acquire_worker_lock` uses atomic SQLite `BEGIN IMMEDIATE` lease. See **MEDIUM-03** for class-level `asyncio.Lock` & TTL validation. |
| **`OrphanSweeper` scoped to RepoMind Workers** | **PASS** | Filters strictly on `WORKER_NAME_PREFIX = "repomind-worker-"` and explicitly skips `cs2-intelligence-agent*`. |
| **Checkpoint isolation (no cross-job leakage)** | **PASS (DESIGN)** | `docs/STAGE_D_CHECKPOINT_PLAN.md` enforces clean builder Sprite, empty `/workspace`, cache purge, and per-job fresh Worker + `destroy()`. |
| **Cleanup on timeout, API error, disconnect** | **PASS WITH LOW FINDING** | `finally:` calls `destroy_sprite` on timeout, `ConnectionError`, and policy failures. See **LOW-01** for ambiguous `create_sprite` timeout. |

---

## 3. Identified Issues (Prioritized by Severity)

### HIGH-01 — Unbounded Control-Plane Memory Buffering in `SpritesPyAdapter`
- **Location:** `repomind/sandbox/client.py` (`read_file`, `run_command`)
- **Problem:** `await handle.read_bytes()` reads the entire remote file into Control-Plane memory before slicing `[:max_bytes]`. Similarly, `sprite.run(*command, capture_output=True)` buffers full `stdout`/`stderr` in memory before `executor.py` truncates it. A malicious or noisy repository tool emitting 500 MB could OOM the Control Plane.
- **Proposed Fix:** Pipe command output through `head -c <cap>` inside the Worker before returning to Control Plane, and enforce chunked/bounded reads in `SpritesPyAdapter.read_file`.

### HIGH-02 — Unverified `sprites-py` SDK Method Signatures Against Real Package
- **Location:** `repomind/sandbox/client.py` (`SpritesPyAdapter`)
- **Problem:** `SpritesPyAdapter` assumes exact method signatures on `AsyncSpritesClient` (`create_sprite`, `destroy_sprite`, `list_sprites`, `sprite.update_network_policy`, `sprite.filesystem("/").write_bytes`, `sprite.run(..., capture_output=True)`). Because `sprites-py` is not installed in the current `.venv`, these bindings are verified by documentation review only, not runtime execution.
- **Proposed Fix:** Install/pin `sprites-py` in the Control-Plane environment and run a single clean-image smoke check (`create -> deny-all -> verify -> destroy`, zero untrusted code) as the mandatory first gate of D5.

### HIGH-03 — `test_runner` Executes Before Static Analyzers in Same `/workspace`
- **Location:** `repomind/sandbox/executor.py` (`execute_plan`)
- **Problem:** In `ToolCatalog`, `python.pytest` has `default_priority=10` while `python.ruff` (`20`) and `python.bandit` (`25`) have higher numbers (lower priority). `SandboxToolExecutor` runs `selected_tools` in plan order inside the same `/workspace`. Untrusted test code in `pytest` executes *before* static analyzers and can modify `/workspace` source files to hide findings or plant fake JSON.
- **Proposed Fix:** Partition/sort execution inside `SandboxToolExecutor.execute_plan` so read-only static analyzers (`linter`, `security_scanner`, `type_checker`, `compiler`) **always** run before `test_runner` tools (`pytest`, `vitest`, `jest`, `forge`).

### MEDIUM-01 — `max_stdout_bytes` (256 KB) Truncates Before `max_result_json_bytes` (2 MB)
- **Location:** `repomind/sandbox/executor.py` (lines 173–185)
- **Problem:** `stdout` is truncated to `256 KB` *before* JSON parsing and *before* checking `len(raw_json_bytes) > max_result_json_bytes` (`2 MB`). Consequently, the `2 MB` limit is unreachable for `stdout`, and any valid JSON output between `256 KB` and `2 MB` is truncated into invalid JSON (`PARSE_ERROR`).
- **Proposed Fix:** For `json`/`sarif` tools, either cap `stdout` at `max_result_json_bytes` or redirect tool output to `/workspace/results/<tool_id>.json` and read via `SpriteTransferManager.collect_bounded_file`.

### MEDIUM-02 — `tf.getmembers()` Header-Bomb Risk & `.git`-Only Archive Edge Case
- **Location:** `repomind/sandbox/transfer.py` (`ArchiveSanitizer.sanitize_tarball`)
- **Problem:**
  1. `tf.getmembers()` loads all tar headers into memory before `max_files` is checked; a crafted tarball with hundreds of thousands of empty entries could spike Control-Plane RAM.
  2. If a crafted archive contains *only* `.git/...` entries, `strip_top_dir` strips `.git` as `common_root`, turning `.git/config` into `config` and bypassing `".git" in parts`.
- **Proposed Fix:** Stream headers (`for member in tf:`) with an early header-count abort (`max_files * 2`), and never treat `".git"` as a strippable `common_root`.

### MEDIUM-03 — Class-Level `asyncio.Lock` & Missing `lock_ttl > job_timeout` Validation
- **Location:** `repomind/sandbox/lifecycle.py` (`_process_lock`), `repomind/sandbox/models.py` (`SandboxJobRequest.validate`)
- **Problem:**
  1. `_process_lock` is a class-level attribute shared across unrelated `SandboxLifecycleManager` instances and potentially bound to a prior event loop.
  2. `SandboxJobRequest.validate()` does not verify `limits.lock_ttl_seconds > limits.job_timeout_seconds` or validate `repo` format (`owner/repo`).
- **Proposed Fix:** Remove the class-level shared lock (use instance lock + existing SQLite `BEGIN IMMEDIATE` cross-process lock) and enforce `lock_ttl_seconds > job_timeout_seconds` in `validate()`.

### LOW-01 — Ambiguous `create_sprite` Timeout Cleanup & Silent `ulimit -v` Fallback
- **Location:** `repomind/sandbox/lifecycle.py`, `repomind/sandbox/executor.py`
- **Problem:** If `create_sprite` times out *after* server-side creation, `worker_created` remains `False` and `finally:` skips `destroy_sprite` (relying on `OrphanSweeper`). Also, `ulimit -v ... || true` silently ignores failure and limits virtual address space rather than RSS.
- **Proposed Fix:** Attempt best-effort `destroy_sprite` on ambiguous `create_sprite` failures, and evaluate Sprites cgroup/resource limits during D5 staging.

---

## 4. Phase D4.1 Remediation Status

| Finding ID | Status | Remediation Summary & Evidence |
| :--- | :---: | :--- |
| **HIGH-01** | **FIXED** | Added `BoundedStreamBuffer` to `SpritesPyAdapter.run_command` (`sprite.command(...)`), `stat().size` + `head -c` bounded fallback in `SpritesPyAdapter.read_file`, and client-boundary caps in `MockSpritesClient`. |
| **HIGH-02** | **PARTIALLY FIXED** | Installed and pinned `sprites-py==0.7.2` in `pyproject.toml`; inspected `AsyncSpritesClient`, `list_all_sprites`, `write_bytes`, `command`, `NetworkPolicy`, and `PolicyRule` signatures and aligned `SpritesPyAdapter`. Live API smoke test against `api.sprites.dev` remains deferred to Phase D5 entry gate. |
| **HIGH-03** | **FIXED** | Added `_order_tools_static_first` in `SandboxToolExecutor.execute_plan` guaranteeing static analyzers run strictly before `test_runner` tools. |
| **MEDIUM-01** | **FIXED** | JSON/SARIF tools write to `/workspace/results/<tool>.json` collected via `collect_bounded_file(..., max_bytes=max_result_json_bytes)` (2 MB), with `stdout` fallback also aligned to `max_result_json_bytes`. |
| **MEDIUM-02** | **FIXED** | `ArchiveSanitizer` now streams `for member in tf:` with early `max_files * 2 + 64` header cap and explicitly forbids `common_root == ".git"`. |
| **MEDIUM-03** | **FIXED** | Replaced class-level `_process_lock` with per-instance `self._process_lock` while keeping SQLite `BEGIN IMMEDIATE` cross-process lock; added `lock_ttl_seconds > job_timeout_seconds` and `repo` format validation in `SandboxJobRequest.validate()`. |
| **LOW-01** | **FIXED** | Added `create_attempted` in `SandboxLifecycleManager` for best-effort `destroy_sprite` on ambiguous `create_sprite` failures; removed `2>/dev/null || true` from `ulimit -v` so memory-limit failure prevents execution. |

**Post-Remediation Test Verification:**
- **Command:** `& "D:\Work\Vibe Code\CS2\.venv\Scripts\python.exe" -m pytest tests/`
- **Exit Code:** `0`
- **Result:** **`74 passed in 4.20s`** (44 Stage A/B + 23 Stage D + 7 D4.1 regression tests).

---

## 5. Final Verdict: **`PASS WITH CONDITIONS`**

All code-level security findings (`HIGH-01`, `HIGH-03`, `MEDIUM-01`, `MEDIUM-02`, `MEDIUM-03`, `LOW-01`) are **FIXED** and verified by automated regression tests (`74 passed`, `exit code 0`). `HIGH-02` is **PARTIALLY FIXED** (SDK `sprites-py==0.7.2` installed, pinned, and aligned; live API smoke test remains gated on D5 authorization).

**Remaining Entry Gate for Phase D5:**
- Run one clean-image `create -> deny-all -> verify -> destroy` smoke test against `api.sprites.dev` (zero repository code) once D5 is authorized by the operator.
