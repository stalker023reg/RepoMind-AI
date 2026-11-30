# Stage D5.3 — Path A Security Review

**Reviewer:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Path A design (`docs/STAGE_D5_3_PATH_A_DESIGN.md`), `repomind/sandbox/wheels.py`, `repomind/sandbox/lifecycle.py`, `scripts/requirements-worker.lock`, and `tests/test_sandbox_path_a.py`.

---

## 1. Security Invariants Audit

| Requirement | Status | Verification Basis |
| :--- | :---: | :--- |
| **Zero credentials in Worker** | **PASS** | Only sanitized repo files and verified `.whl` files are uploaded; `SPRITES_API_TOKEN` stays in Control-Plane memory. |
| **Worker never accesses PyPI / internet** | **PASS** | `deny-all` applied & verified *before* wheel/repo upload; install uses `--require-hashes --no-index --find-links /opt/wheels`. |
| **No arbitrary repo install/build scripts** | **PASS** | `pip` installs only `scripts/requirements-worker.lock` into `/opt/repomind-tools`; `SandboxToolExecutor` runs only `ToolCatalog` commands (static analyzers before `pytest`). |
| **`max sprites = 1` & no retry on ambiguous create** | **PASS** | `list_sprites("repomind-worker-")` pre-check aborts with `MAX_SPRITES_EXCEEDED` if any worker exists; `create_sprite` runs once with `create_attempted` best-effort cleanup. |
| **All transfers bounded** | **PASS** | `ArchiveSanitizer` bounds repo (`<= 10 MB` compressed / `<= 50 MB` extracted / `<= 5000` files); `WheelBundleManager` bounds wheel bundle (`<= 100 MB`). |
| **OrphanSweeper & log safety** | **PASS** | `OrphanSweeper` filters strictly on `repomind-worker-`; zero secret logging. |

---

## 2. Unresolved Risks (Must Be Verified in Live D5.3 Staging When Approved)

1. **Live `filesystem()` Latency & Payload Throughput for 19 Wheels:** Uploading ~15–25 MB of `.whl` files file-by-file over `api.sprites.dev/v1/sprites/{name}/fs` under `deny-all` has been verified in `sprites-py==0.7.2` source code and mocked tests, **not yet timed on live Sprites infrastructure**.
2. **User-Writable Paths (`uid=1001(sprite)`):** Remediated in D5.3.1 to `/home/sprite/.repomind-wheels`, `/home/sprite/.repomind-tools`, and `PATH=/home/sprite/.repomind-tools/bin:$PATH` (no `/opt` or root privileges required). Live `python3 -m venv` + wheel install timing must still be measured in staging.
3. **180s Shared Overall Deadline vs Live Provisioning + Wheel Install:** `job_timeout_seconds=180` now governs all stages (`create`, `policy`, `transfer`, `install`, `verify`, `execute`) with bounded `cleanup_timeout_seconds=15` in `finally:`. If live wheel upload + `pip install` + multi-tool execution approaches 180s, operator may adjust `job_timeout_seconds` to `240s–300s` (with `lock_ttl_seconds=360`) based on live measurements.

---

## 3. Final Verdict: **`PASS WITH CONDITIONS`**

D5.3.1 resolved both local code/path conditions (`85+` mocked/local tests passing). Remaining gate before production untrusted code execution:
1. Measure live `filesystem()` wheel upload + offline `pip install` latency against the 180s shared overall deadline during first authorized live Path A staging run.
