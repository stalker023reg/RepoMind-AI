# Stage D5.3 — Path A Design: Fresh Ephemeral Worker + Offline Wheel Installation

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Status:** Local Implementation & Design Verified (Zero Sprites Created, Zero Packages Installed on Real Sprites)  
**Lockfile:** `scripts/requirements-worker.lock` (19 pinned wheels, Linux `x86_64`, Python `3.13`)

---

## 1. Technical Verification: Control-Plane Filesystem Transfer Under `deny-all`

Direct inspection of `sprites-py==0.7.2` (`sprites/async_filesystem.py` and `sprites/async_exec.py`) confirms:
1. `sprite.filesystem("/").write_bytes(...)` and `read_bytes(...)` communicate over the **Control-Plane Management REST API**:
   `https://api.sprites.dev/v1/sprites/{sprite_name}/fs{endpoint}` with `Authorization: Bearer <SPRITES_API_TOKEN>`.
2. `sprite.command(...)` communicates over the Control-Plane WebSocket management channel (`wss://api.sprites.dev/...`).
3. **Conclusion:** `filesystem()` transfers and `command()` execution are **Control-Plane management channels**, completely independent of Worker outbound internet egress. Applying `{"rules": [{"domain": "*", "action": "deny"}]}` blocks outbound connections *from inside* the Worker while leaving Control-Plane `write_file`, `read_file`, and `run_command` operational.

---

## 2. Verification of the 19 Wheel Dependencies (`scripts/requirements-worker.lock`)

Resolved via `pip install --dry-run --python-version 3.13 --platform manylinux2014_x86_64 --only-binary=:all:` against official PyPI (`pypi.org`):
- **Total Packages:** 19 (4 top-level: `ruff==0.17.6`, `bandit==1.9.4`, `mypy==2.4.1`, `pytest==9.2.0` + 15 transitive dependencies).
- **Platform Compatibility:** Every wheel is either `py3-none-any`/`py2.py3-none-any` or `cp313`/`cp39-abi3` `manylinux_2_17_x86_64`/`manylinux2014_x86_64`, 100% compatible with Fly Sprites Linux `x86_64` Python `3.13`.

---

## 3. End-to-End 14-Step Path A Workflow (`repomind/sandbox/wheels.py` + `lifecycle.py`)

```mermaid
sequenceDiagram
    autonumber
    participant CP as Control Plane (Trusted)
    participant PyPI as Official PyPI (Control Plane Only)
    participant API as Sprites Management API (api.sprites.dev)
    participant W as Ephemeral Worker (repomind-worker-{job_id})

    CP->>API: 1-2. list_sprites("repomind-worker-") == [] (enforce max_sprites=1)
    CP->>PyPI: 3-4. Download & verify SHA-256 of 19 wheels vs requirements-worker.lock
    CP->>API: 5. create_sprite("repomind-worker-{job_id}") [single attempt]
    CP->>API: 6-7. set_network_policy(deny-all) + get_network_policy() verify
    CP->>API: 8. filesystem() upload verified wheels (/home/sprite/.repomind-wheels) & sanitized repo (/workspace)
    CP->>API: 9. run_command: pip install --require-hashes --no-index --find-links /home/sprite/.repomind-wheels
    CP->>API: 10. run_command: /home/sprite/.repomind-tools/bin/{ruff,bandit,mypy,pytest} --version
    CP->>API: 11-12. Execute Stage B analyzers sequentially (PATH=/home/sprite/.repomind-tools/bin:$PATH) -> collect bounded JSON results
    CP->>API: 13-14. Bounded destroy_sprite() (15s cap) in finally: -> list_sprites() verify absence
```

---

## 4. Local Implementation & Tests

- **`repomind/sandbox/wheels.py`:** `parse_lockfile`, `WheelBundleManager.verify_local_wheels` (enforces completeness, no untrusted extra wheels, 100 MB cap, exact SHA-256 match), `upload_verified_wheels` (blocked if `not policy_verified`), `build_offline_install_command`, `build_offline_verify_command`.
- **`repomind/sandbox/lifecycle.py`:** `check_existing_workers=True` (`MAX_SPRITES_EXCEEDED` pre-check), `wheel_bundle` integration in Step 4/4b, unconditional `destroy_sprite` in `finally:`.
- **`tests/test_sandbox_path_a.py`:** Verifies real 19-entry lockfile, SHA-256 tamper/missing/extra/size rejection, upload block before `deny-all`, `max_sprites=1` pre-check, offline command strings, and full mocked Path A E2E cleanup.
