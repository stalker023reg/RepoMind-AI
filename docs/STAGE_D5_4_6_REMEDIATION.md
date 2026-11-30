# Stage D5.4.6 — Sprites `ExecError` Handling Remediation

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Narrow fix in `repomind/sandbox/client.py` (`SpritesPyAdapter.run_command`), regression tests in `tests/test_d5_4_smoke_script.py` (Zero Sprites created, zero Network Policies changed, zero tokens requested, zero live executions).

---

## 1. Root Cause & Observed SDK Behavior (`sprites-py==0.7.2`)

Inspection of `sprites/async_exec.py` and `sprites/exceptions.py` in `sprites-py==0.7.2` confirmed:
1. `AsyncCmd.run()` returns `None` when the remote process exits `0`.
2. When the remote process exits with a non-zero status (`code != 0`), `AsyncCmd.run()` **raises `ExecError` (`ExitError`)**:
   ```python
   raise ExitError(f"exit status {code}", code, self._stdout_data, self._stderr_data)
   ```
3. Therefore, in the D5.4 live run, the egress probe **did** execute inside the Worker Sprite and exited with status `1` after emitting its marker, but `SpritesPyAdapter.run_command()` did not catch `ExecError`, causing `ExecError: exit status 1` to propagate out before `classify_egress_probe()` could inspect `stdout`/`stderr` (leaving `egress_status = "NOT_RUN"`).

---

## 2. Minimal Fix Implemented

In `repomind/sandbox/client.py` (`SpritesPyAdapter.run_command`):
- Narrowly catch `sprites.exceptions.ExecError` **only** when `exc.exit_code()` (or `exc.exit_code`) is a valid non-zero integer.
- Return `(exit_code, out_buf, err_buf)` using the already-bounded `BoundedStreamBuffer` streams (falling back to bounded writes from `exc.stdout` / `exc.stderr` only if the stream buffers are empty).
- All other SDK errors (`NetworkError`, `TimeoutError`, `AuthenticationError`, or `ExecError` with missing/zero exit code) continue to raise normally.
- Strict per-line marker validation, Linux `errno` `{101, 113}` checks, and `exit_code != 0` requirements in `classify_egress_probe()` remain completely unchanged.

---

## 3. Changed Files & Test Results

- **Changed Files:**
  - [repomind/sandbox/client.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/client.py)
  - [tests/test_d5_4_smoke_script.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_4_smoke_script.py)
  - [docs/STAGE_D5_4_6_REMEDIATION.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_6_REMEDIATION.md)
- **Test Verification:** Verified via `& "D:\Work\Vibe Code\CS2\.venv\Scripts\python.exe" -m pytest tests/` — **96 passed in 5.21s** (exit code `0`).
