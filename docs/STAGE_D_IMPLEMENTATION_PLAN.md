# Stage D — Ephemeral Sprite Sandbox Implementation Plan

**Author:** Gemini 4 Hydrogen (Lead Developer, RepoMind AI)  
**Date:** 2026-11-26  
**Status:** Design & Planning Only (Zero Sprites Created, Zero Tokens Generated, Zero Deployments)  
**Scope Guardrails:**
- Do **not** modify `cs2-instant-alert`.
- Do **not** modify `repomind/discovery/` or `repomind/tools/` catalog definitions without justification.
- Reuse existing `data/agent_memory.db` (`repomind/memory/store.py`).
- Strictly `max_concurrent_workers = 1`, zero permanent workers, zero extra paid services.

---

## 1. Phased Implementation Plan

### Phase D1 — Core Models, Client Adapter & DB Persistence
- **Files:**
  - `repomind/sandbox/__init__.py`
  - `repomind/sandbox/models.py` (`WorkerState`, `SandboxLimits`, `SandboxJobRequest`, `WorkerHandle`, `ToolExecutionResult`, `SandboxResult`)
  - `repomind/sandbox/client.py` (`SpritesClientProtocol`, `SpritesPyAdapter`, `MockSpritesClient`)
  - `repomind/core/config.py` (add `sandbox_max_concurrent_workers=1`, `sandbox_job_timeout_seconds=180`, `sandbox_max_ram_mb=1024`)
  - `repomind/memory/store.py` (add `sandbox_jobs` table + `save_sandbox_job` / `update_sandbox_job` / `list_sandbox_jobs`)
- **Verification:** Unit tests for state transitions, DB persistence, and `MockSpritesClient`.

### Phase D2 — Archive Sanitizer & Safe Transfer
- **Files:**
  - `repomind/sandbox/transfer.py` (`ArchiveSanitizer`, `SpriteTransferManager`)
- **Features:**
  - In-memory tarball validation (`commit_sha` pinning, 10 MB compressed / 50 MB extracted / 5,000 files / 20x ratio).
  - Path traversal, symlink/hardlink/device rejection, and `.env*` / `.git/config` / `.git/hooks` / private key stripping.
  - Filesystem API upload into `/workspace` and bounded output collection (`<= 2 MB`).
- **Verification:** Unit tests for tarbomb, traversal (`../`, `/etc/passwd`), symlinks, and `.env`/`.git/config` rejection.

### Phase D3 — Fail-Closed Lifecycle, Watchdog & Orphan Sweeper
- **Files:**
  - `repomind/sandbox/lifecycle.py` (`SandboxLifecycleManager`)
  - `repomind/sandbox/watchdog.py` (`SandboxWatchdog`, `OrphanSweeper`)
- **Features:**
  - Strict 7-step flow: `create -> deny-all -> verify -> transfer -> execute -> collect -> finally: destroy`.
  - Concurrency lock (`max_concurrent_workers = 1`).
  - Regex enforcement (`^repomind-worker-[a-z0-9]{8,32}$`) preventing `cs2-intelligence-agent*` naming collisions.
  - Timeout -> forced `destroy()` + `OrphanSweeper` for stale `repomind-worker-*` Sprites.
- **Verification:** Mocked unit tests proving:
  - `apply_policy` or `verify_policy` failure aborts **before** `write_file` / `run_command` and still calls `destroy_sprite`.
  - `TimeoutError`, API 500s, and connection drops **always** trigger `destroy_sprite`.
  - `OrphanSweeper` deletes leftover workers.

### Phase D4 — Sequential Tool Executor & Evidence Integration
- **Files:**
  - `repomind/sandbox/executor.py` (`SandboxToolExecutor`)
- **Features:**
  - Consumes Stage B `ToolPlan` sequentially.
  - Enforces `ulimit -v` and `timeout -k 5s`; rejects `UNKNOWN` RAM tools (`trivy`) or tools exceeding `limits.max_ram_mb`.
  - Runs only `ToolCatalog` `planned_command_template` commands (never README/Makefile/setup.py/package.json scripts).
  - Parses JSON/SARIF outputs and feeds findings through `EvidenceValidator` against pinned `commit_sha`.
- **Verification:** Unit tests with mocked tool outputs (`ruff`, `bandit`, `pytest`), OOM/resource-limit skip tests, and `EvidenceValidator` rejection of fabricated paths.

### Phase D5 — CLI Integration & Controlled Staging Gate
- **Files:**
  - `repomind/cli.py` (opt-in `--execute` on `repomind tools-plan` or new `repomind sandbox-run` command, gated by `settings.sandbox_available`)
- **Staging Validation (Only After Operator Approval & Token Provisioning):**
  - Run a single end-to-end audit on one small demo repository (`cs2-instant-alert`) and verify `destroy()` leaves 0 active worker Sprites.

---

## 2. Testing Strategy (Zero Real Workers During Design & Build)

All unit tests in `tests/test_sandbox.py` use `MockSpritesClient` (no real Sprites created, no network calls):
1. **Happy Path E2E (Mocked):** Verifies exact call order (`create` -> `set_network_policy` -> `get_network_policy` -> `write_file` -> `run_command` -> `read_file` -> `destroy_sprite`).
2. **Network Policy Failure Tests:** `set_network_policy` raises error OR `get_network_policy` returns non-deny-all -> asserts `write_file` and `run_command` are **never called** and `destroy_sprite` **is called**.
3. **Timeout & Connection Drop Tests:** `run_command` hangs or raises `ConnectionError` -> asserts `overall_status == "TIMED_OUT"` / `"FAILED"` and `destroy_sprite` **is called**.
4. **Orphan Sweeper Test:** Pre-populates `MockSpritesClient` with stale `repomind-worker-old123` -> asserts `destroy_sprite` cleans it up while ignoring `cs2-intelligence-agent`.
5. **Archive Security Tests:** Rejects `../evil`, `/abs/path`, symlinks, tarbomb (>20x ratio), >5000 files, and verifies `.env` and `.git/config` are stripped.
6. **Resource Guard Test:** Verifies `general.trivy` (`UNKNOWN` RAM) and over-budget tools are skipped with `SKIPPED_RESOURCE_LIMIT`.

---

## 3. Risks & Blockers

| ID | Risk / Blocker | Impact | Mitigation / Action Required |
| :--- | :--- | :--- | :--- |
| **BLK-D1** | **Control-Plane `SPRITES_API_TOKEN`** | `cs2-intelligence-agent` currently has Gateway connectors for GitHub, Gemini, and Fly Machines, but no Sprites Management token inside the Sprite. | Operator must either run the orchestrator locally (using authenticated `sprite` session / token) or provision a Sprites Management token/connector strictly for `cs2-intelligence-agent`. |
| **BLK-D2** | **Pre-installed Tool Availability in Fresh Worker Sprite** | A fresh Sprite has Python/Node/git, but Stage B tools like `ruff`, `bandit`, `slither`, `forge` may not be pre-installed, and `deny-all` blocks `pip install`. | Prepare one golden **Checkpoint** (`checkpoint-restore`) with pre-installed Stage B analyzers, OR limit Hacksgiving demo to tools present in the base image + verified pre-policy checkpoint. |
| **BLK-D3** | **Resource Policy (`ulimit -v`) Compatibility** | Some tools (Node.js/Go/JVM) reserve large virtual address space (`ulimit -v`), which can cause false allocation failures even when RSS < 1 GB. | Benchmark `ulimit -v` vs `resource` / cgroup limits during controlled D5 staging on a single test Sprite. |
| **RSK-D4** | **Filesystem API Payload Caps** | Uploading large repositories file-by-file via `fs` API could be slower than a single tarball upload. | Upload single sanitized `.tar.gz` via `write_file` (when supported) and extract with `tar --no-same-owner --no-same-permissions`. |
