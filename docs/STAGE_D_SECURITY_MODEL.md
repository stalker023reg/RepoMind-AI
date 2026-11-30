# Stage D — Ephemeral Sprite Sandbox Security Model

**Author:** Gemini 4 Hydrogen (Lead Developer, RepoMind AI)  
**Date:** 2026-11-26  
**Status:** Security Design Specification (Zero Sprites Created, Zero Policies Altered)

---

## 1. Threat Model & Trust Boundaries

| Component | Trust Level | Credentials Held | Network Access |
| :--- | :---: | :--- | :--- |
| **Control Plane (`cs2-intelligence-agent`)** | **TRUSTED** | Gateway access to GitHub, Gemini, Fly Connectors; Control-Plane `SPRITES_API_TOKEN` | Outbound via Sprites Gateway & `api.sprites.dev` |
| **Worker Sprite (`repomind-worker-{job_id}`)** | **UNTRUSTED** | **ZERO** (No `.env`, no GitHub/Gemini/Fly/Sprites tokens) | **`DENY ALL`** (`{"domain": "*", "action": "deny"}`) |
| **Repository Input & Tool Output** | **UNTRUSTED BYTES** | N/A | Sanitized before upload; validated by `EvidenceValidator` after collection |

---

## 2. Mandatory Fail-Closed Execution Sequence

Every job must strictly follow this 7-step state machine. **No step may be skipped or reordered.**

1. **`CREATE`:** Create Sprite `repomind-worker-{job_id}` (empty environment; zero repo code).
2. **`APPLY_POLICY`:** Call `POST /v1/sprites/repomind-worker-{job_id}/policy/network` with:
   ```json
   {"rules": [{"domain": "*", "action": "deny"}]}
   ```
3. **`VERIFY_POLICY`:** Call `GET /v1/sprites/repomind-worker-{job_id}/policy/network` and assert exact match (`domain == "*"` and `action == "deny"`).
   - **Fail-Closed Rule:** Any exception, timeout, HTTP != 200, or policy mismatch at Steps 2 or 3 **must immediately abort the job**, skip Step 4–6 completely (zero source bytes transferred), and call `destroy_sprite()` in `finally:`.
4. **`TRANSFER`:** Upload sanitized source files into `/workspace` via Sprites Filesystem API.
5. **`EXECUTE`:** Run allowlisted Stage B `ToolPlan` commands sequentially under `ulimit` and `timeout`.
6. **`COLLECT`:** Read bounded outputs (`<= 2 MB` per tool) via Filesystem API + `stdout`/`stderr`.
7. **`DESTROY`:** Always execute `destroy_sprite(sprite_name)` in `finally:`, even on exception or timeout.

---

## 3. Connector & Credential Isolation

- **Sprites Gateway `name_prefix` Enforcement:**
  - Verified in Stage C1: GitHub (`PG2t1PXTaoAdIEnbSBHaAQ`), Gemini (`Q3NHNoKPcn0vTWT1bTy1zA`), and Fly (`xEP-PD7mAsSvF8QxdSHltA`) connectors all enforce `"access_policy": {"name_prefix": "cs2-intelligence-agent"}`.
  - Worker Sprites **must always** be named `repomind-worker-{job_id}` (validated by regex `^repomind-worker-[a-z0-9]{8,32}$`). Any name starting with `cs2-intelligence-agent` is rejected by `SandboxLifecycleManager` before calling `create_sprite`.
- **Zero Token Injection:**
  - `SPRITES_API_TOKEN` is read only by Control Plane `client.py` and never written to Worker files or environment variables.

---

## 4. Archive Sanitization & Secret Stripping (`ArchiveSanitizer`)

Before any repository tarball leaves the Control Plane:
1. **Commit Pinning:** Reject branch names (`main`, `HEAD`); require immutable 40-char hex `commit_sha`.
2. **Size & Bomb Guards:**
   - Compressed tarball `<= 10 MB`
   - Extracted total `<= 50 MB`
   - Total files `<= 5,000`
   - Compression ratio `<= 20.0x` (for archives > 1 MB)
3. **Path Traversal Guard:** Reject members with `..`, leading `/`, backslashes `\`, or null bytes `\x00`.
4. **Special File Rejection:** Drop/reject symlinks (`SYMTYPE`), hardlinks (`LNKTYPE`), FIFOs, and device nodes.
5. **Credential & Hook Stripping:** Strip all files matching:
   - `.env`, `.env.*` (except safe templates if explicitly allowed, default: strip all `.env*`)
   - `.git/config`, `.git/hooks/*`, `.git/credentials`
   - `.npmrc`, `.pypirc`, `.netrc`, `id_rsa*`, `id_ed25519*`, `*.pem`, `*.key`

---

## 5. Safe Tool Execution Rules (No Arbitrary Repo Scripts)

- **Allowlist Only:** Only commands constructed from verified Stage B `ToolCatalog` `planned_command_template` entries (e.g. `ruff check --output-format=json .`, `bandit -r . -f json`) are executed.
- **No Internet Dependency Installs:** Worker runs with `deny-all` egress; `pip install`, `npm install`, `curl`, `wget`, and `git clone` are **never** invoked inside the Worker.
- **No Implicit Repo Scripts:** Commands from `README.md`, `Makefile`, `setup.py`, `pyproject.toml` custom build backends, or `package.json` (`preinstall`/`postinstall`/`scripts`) are **never** executed automatically.
- **Resource & Heavy-Tool Guards:**
  - Sequential execution only (`1` tool at a time) under `ulimit -v` and `timeout --kill-after=5s`.
  - Tools with `metadata_status == "UNKNOWN"` (e.g., `general.trivy`) or `estimated_ram_mb > limits.max_ram_mb` are skipped with `SKIPPED_RESOURCE_LIMIT` rather than risking OOM.

---

## 6. Timeout, Watchdog & Orphan Cleanup Guarantees

- **Per-Tool Timeout:** `60s` (`asyncio` + in-VM `timeout -k 5s`).
- **Hard Job Timeout:** `180s` (`SandboxWatchdog`). On expiration, Control Plane immediately calls `destroy_sprite(sprite_name)` and marks the job `TIMED_OUT`.
- **Orphan Sweeper:** Runs on Control Plane startup and before each new job (`max_concurrent_workers = 1`). Lists `repomind-worker-*` Sprites; any Sprite without an active in-memory lock or older than `600s` is unconditionally destroyed.
- **Cost Fail-Safe:** Even if the Control Plane process crashes completely before `OrphanSweeper` runs, Fly Sprites automatically sleep after ~30 seconds of inactivity, dropping compute billing to `$0.00`.
