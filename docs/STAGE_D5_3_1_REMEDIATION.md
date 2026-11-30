# Stage D5.3.1 — Path A Remediation Report

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Local code & unit tests only (Zero Sprites created, zero Network Policies altered, zero files uploaded to Fly.io, zero packages installed on real Sprites, `cs2-instant-alert` and Stage A/B untouched).

---

## 1. Remediations Implemented

### 1.1 User-Writable Directories for `uid=1001(sprite)`
- **Constants in `repomind/sandbox/models.py`:**
  - `WORKER_WHEELS_DIR = "/home/sprite/.repomind-wheels"`
  - `WORKER_TOOLS_VENV = "/home/sprite/.repomind-tools"`
  - `WORKER_TOOLS_BIN = "/home/sprite/.repomind-tools/bin"`
- **`repomind/sandbox/wheels.py`:** Updated `upload_verified_wheels`, `build_offline_install_command`, and `build_offline_verify_command` defaults to use `/home/sprite/.repomind-wheels` and `/home/sprite/.repomind-tools`.
- **`repomind/sandbox/executor.py`:** Prepends `export PATH=/home/sprite/.repomind-tools/bin:$PATH` inside `/workspace` before running allowlisted Stage B tools. Zero reliance on root privileges or `/opt`.

### 1.2 Shared Overall Deadline & Stage-Level Timeouts
`job_timeout_seconds = 180` is preserved (not silently increased) and now governs the **entire** lifecycle via a shared `job_deadline = time.monotonic() + job_timeout_seconds` in `repomind/sandbox/lifecycle.py`, combined with explicit per-stage caps in `SandboxLimits`:

| Lifecycle Stage | Stage Cap (`SandboxLimits`) | Estimated Real Duration *(Unverified Estimate)* | Notes |
| :--- | :---: | :---: | :--- |
| Pre-flight + `create_sprite` | `create_timeout_seconds = 20s` | ~2–5s *(est.)* | Single attempt only |
| Apply + verify `deny-all` | `policy_timeout_seconds = 15s` | ~1–3s *(est.)* | Fail-closed before upload |
| Upload 19 wheels + repo | `transfer_timeout_seconds = 60s` | ~15–40s *(est.)* | Depends on `api.sprites.dev/fs` throughput |
| Offline `pip install --require-hashes` | `install_timeout_seconds = 60s` | ~10–25s *(est.)* | Pure local wheel unpack |
| Offline tool `--version` verify | `verify_tools_timeout_seconds = 15s` | ~2–5s *(est.)* | Local binary check |
| Sequential Stage B execution + collect | Remaining `job_deadline` (`per_tool_timeout_seconds = 60s`) | ~15–45s *(est.)* | Total sum est. ~45–123s (< 180s) |
| Bounded `finally:` cleanup | `cleanup_timeout_seconds = 15s` | ~1–5s *(est.)* | Runs even after `job_deadline` expires |

- **Recommendation (Do Not Auto-Change):** Keep `180s` for initial staging; if live wheel upload + multi-tool execution exceeds ~140s on larger demos, increase `job_timeout_seconds` to `240s`–`300s` (with `lock_ttl_seconds = 360`) only after measuring live timings.

---

## 2. Tested Behavior vs Assumptions / Estimates

- **Tested Locally (Mocked Sprites API):** Exact `/home/sprite/.repomind-*` paths, `PATH` export, SHA-256 mismatch abort, upload failure cleanup, offline install failure cleanup, tool verification failure abort, shared overall deadline `TIMED_OUT` + bounded cleanup, destroy failure (`worker_destroyed=False` + lock release), ambiguous `create_sprite` (single attempt + cleanup), and `OrphanSweeper` isolation.
- **Assumptions / Estimates (Not Yet Measured Live):** Actual `api.sprites.dev/v1/sprites/{name}/fs` upload latency for 19 wheels and actual `python3 -m venv` + offline `pip install` duration inside a live Sprite.

---

## 3. Verdict: **`PASS WITH CONDITIONS`**

All code and local failure-handling remediations are complete and verified. Live execution remains gated on operator authorization for a single live Path A staging measurement to validate the 180s shared deadline against real `filesystem()` upload latency.
