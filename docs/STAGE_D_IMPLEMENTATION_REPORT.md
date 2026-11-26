# Stage D (Phases D1–D4) — Ephemeral Sprite Sandbox Implementation Report

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Phases D1–D4 implemented strictly with `MockSpritesClient` (Zero real Sprites created, zero Network Policies changed, zero tokens created, zero deployments; `cs2-instant-alert`, Discovery Engine, and Tool Catalog untouched).

---

## 1. Completed Phases & Commits

1. **Phase D1 (`8c1f123`) — Foundation, Client Adapter, Config & SQLite Migration:**
   - `repomind/sandbox/__init__.py`
   - `repomind/sandbox/models.py` (`WorkerState`, `SandboxLimits`, `SandboxJobRequest`, `WorkerHandle`, `ToolExecutionResult`, `SandboxResult`, `SanitizedArchive`)
   - `repomind/sandbox/client.py` (`SpritesClientProtocol`, `SpritesPyAdapter`, `MockSpritesClient`)
   - `repomind/core/config.py` (Stage D settings, `SPRITES_API_TOKEN` Control-Plane-only)
   - `repomind/memory/store.py` (`sandbox_jobs` crash recovery + `sandbox_locks` cross-process SQLite `BEGIN IMMEDIATE` lock)
   - `tests/test_sandbox_d1.py` (5 tests)
2. **Phase D2 (`6d7fb2d`) — Archive Sanitization & Credential-Free Transfer:**
   - `repomind/sandbox/transfer.py` (`ArchiveSanitizer`, `SpriteTransferManager`)
   - `tests/test_sandbox_d2.py` (11 tests: traversal, absolute paths, symlinks, hardlinks, device nodes, tarbomb, file count limit, `.env*`/`.git/config`/`.git/hooks`/`.key` stripping, policy-unverified upload block, bounded output read)
3. **Phase D3 (`cf3728a`) — Fail-Closed Lifecycle, Watchdog & Orphan Sweeper:**
   - `repomind/sandbox/lifecycle.py` (`SandboxLifecycleManager`)
   - `repomind/sandbox/watchdog.py` (`SandboxWatchdog`, `OrphanSweeper`)
   - `tests/test_sandbox_d3.py` (5 tests: happy-path ordering, `set_network_policy`/`get_network_policy` abort before transfer, hard timeout + connection drop cleanup, cross-process `LOCK_CONTENTION`, `OrphanSweeper` + restart recovery)
4. **Phase D4 — Sequential Tool Executor, Evidence Mapping & Checkpoint Plan:**
   - `repomind/sandbox/executor.py` (`SandboxToolExecutor`)
   - `repomind/sandbox/__init__.py` (exports)
   - `tests/test_sandbox_d4.py` (2 tests: real Stage B `ToolPlan` execution + fabricated path filtering, `UNKNOWN`/over-budget tool skipping + `stdout`/`stderr`/JSON truncation)
   - `docs/STAGE_D_CHECKPOINT_PLAN.md`

---

## 2. Test Verification (Full Suite)

- **Command:** `& "D:\Work\Vibe Code\CS2\.venv\Scripts\python.exe" -m pytest tests/`
- **Exit Code:** `0`
- **Result:** **`67 passed in 3.88s`** (44 existing Stage A/B tests + 23 new Stage D tests, 0 failures, 0 skipped).

---

## 3. Next Step (Blocked Pending Operator Confirmation)

**Phase D5** (CLI `--execute` integration, Golden Checkpoint creation per `docs/STAGE_D_CHECKPOINT_PLAN.md`, and live single-worker staging test) is **NOT started** and awaits explicit operator approval.
