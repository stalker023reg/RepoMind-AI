# Stage D5.4.1 — Security Remediation Report

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Security remediation of `scripts/run_d5_4_live_smoke.py` and `tests/test_d5_4_smoke_script.py` prior to live execution (Zero Sprites created, zero Network Policies changed, zero files uploaded, zero tokens used or requested, Stage A/B and bots untouched).

---

## 1. Remediations Implemented

| ID | Issue | Fix Implemented |
| :--- | :--- | :--- |
| **HIGH-01** | `SPRITES_API_TOKEN` in `os.environ` before `subprocess.run` (`pip download`) | `download_and_verify_wheels()` runs **first** (asserting `"SPRITES_API_TOKEN" not in os.environ`). Token is requested via `getpass.getpass()` only immediately before `SpritesPyAdapter(token=token)` and is **never** written to `os.environ`. |
| **HIGH-02** | Partial remote `sha256sum` check could miss missing/extra/duplicate wheels | Added `verify_remote_sha256_output()` enforcing exact filename set equality (`expected_names == actual_names`), rejecting duplicates, malformed lines, missing files, extra files, and any digest mismatch. |
| **HIGH-03** | Any nonzero exit code from outbound probe treated as `PASS` | Added `classify_egress_probe()` distinguishing `BLOCKED_DNS_REFUSED` / `BLOCKED_CONNECT` vs `INCONCLUSIVE` (timeout, missing executable, syntax/command error) vs `CONNECTED` (`CRITICAL`). `INCONCLUSIVE` produces `PASS WITH CONDITIONS`, never `PASS`. |
| **MEDIUM-01** | Token `max_sprites=1` cannot be verified via `sprites-py==0.7.2` API | Confirmed `sprites-py==0.7.2` exposes no token-introspection endpoint. Documented as a manual precondition and enforced `confirm_operator_precondition()` (`[y/N]`) before `create_sprite`. |
| **MEDIUM-02** | Two independent 15s timeouts in `finally:` cleanup | Unified `destroy_sprite` and `list_sprites` verification under a single `cleanup_deadline = t0 + cfg.cleanup_timeout_seconds` (`15s` total). |
| **MEDIUM-03** | Cancellation & ambiguous `create_sprite` handling | Handled `asyncio.CancelledError` and `KeyboardInterrupt` cleanly with `asyncio.shield` bounded cleanup whenever `create_attempted` is `True`; zero retries on ambiguous `create_sprite`. OS `SIGKILL` / host crash still requires `OrphanSweeper`. |

---

## 2. Changed Files

- [scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)
- [tests/test_d5_4_smoke_script.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d5_4_smoke_script.py)
- [docs/STAGE_D5_4_1_REMEDIATION.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D5_4_1_REMEDIATION.md)

---

## 3. Remaining Risks

1. **OS `SIGKILL` / Host Crash During Live Run:** Python `finally:` cannot run if the host process receives `SIGKILL` or loses power; `OrphanSweeper` remains required to clean up any orphaned `repomind-worker-*` Sprite.
2. **Token Scope Reliance:** Because Sprites API exposes no token-scope introspection endpoint, enforcement of `prefix=repomind-worker-` and `max_sprites=1` relies on the operator's token provisioning + explicit pre-run confirmation.
3. **Live Staging Timings:** Actual `filesystem()` upload + offline `pip install` timings remain unmeasured until the operator executes `scripts/run_d5_4_live_smoke.py`.
