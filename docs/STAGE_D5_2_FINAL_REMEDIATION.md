# Stage D5.2 — Final Remediation & Checkpoint Portability Report

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Status:** Remediation Complete (Zero Sprites/Checkpoints Created, Zero Packages Installed, Zero Network Policies Modified)

---

## 1. Remediation of Conditions from `STAGE_D5_2_FINAL_REVIEW.md`

| Condition | Status | Resolution |
| :--- | :---: | :--- |
| **1. Exact Versions & SHA-256 Lockfile** | **FIXED** | Generated `scripts/requirements-worker.lock` via `pip install --dry-run --report` for Linux `x86_64` Python 3.13 (official PyPI) with **19 pinned packages and SHA-256 hashes** (`ruff==0.17.6`, `bandit==1.9.4`, `mypy==2.4.1`, `pytest==9.2.0` + 15 transitive deps). Ready for `--require-hashes --no-deps`. |
| **2. `deny-all` Before `create_checkpoint`** | **FIXED** | Updated `STAGE_D5_2_CHECKPOINT_DESIGN.md` to enforce `create -> install -> clean -> apply deny-all -> verify deny-all -> verify tools offline -> create checkpoint -> destroy builder -> verify absence`. |
| **3. Checkpoint Portability Across Sprites** | **BLOCKER** | Official documentation (`fly.io/sprites/checkpoint-restore/`) and `sprites-py==0.7.2` (`sprites/checkpoint.py`) confirm `restore_checkpoint` operates **in-place on the same Sprite** (`POST /v1/sprites/{sprite}/checkpoints/{id}/restore`) and `create_sprite` has **no** `checkpoint_id` parameter. |
| **4. `max sprites = 1` & Ambiguous Create** | **FIXED IN DESIGN** | Pre-check `list_sprites("repomind-worker-") == []` required; single create attempt only; exact-name lookup + best-effort destroy + absence verification on any failure. |

---

## 2. Detailed Checkpoint Portability Analysis (`BLK-PORTABILITY`)

1. **SDK & API Evidence (`sprites-py==0.7.2`):**
   - `AsyncSpritesClient.create_sprite(name, config, url_settings, labels, wait_for_capacity, runtime)` does **not** accept a checkpoint ID.
   - `AsyncSprite.create_checkpoint(...)` hits `POST /v1/sprites/{sprite}/checkpoint`.
   - `AsyncSprite.restore_checkpoint(checkpoint_id)` hits `POST /v1/sprites/{sprite}/checkpoints/{checkpoint_id}/restore`.
2. **Official Fly.io Documentation:**
   - States that Checkpoint & Restore rolls back the writable filesystem overlay **in-place on the same Sprite** (preserving files/permissions/installed tools on disk, resetting running processes/RAM). There is no cross-Sprite fork/seed from another Sprite's checkpoint.
3. **Why This Blocks the Original D5.2 Plan:**
   - If `repomind-worker-builder-*` creates a checkpoint and is then destroyed to free the `max sprites = 1` slot, **its checkpoint is destroyed with it** and cannot be restored into a fresh `repomind-worker-{job_id}` Sprite.

### Viable Architectural Alternatives Requiring Operator Decision:
- **Path A (Recommended for True Ephemeral Isolation): Offline Wheel Upload to Fresh Worker**
  - Control Plane caches/downloads the 19 verified PyPI wheels from `scripts/requirements-worker.lock` (SHA-256 verified).
  - For each job: `create_sprite("repomind-worker-{job_id}")` -> `apply & verify deny-all` -> upload sanitized repo + `/opt/wheels` via `filesystem()` -> `pip install --require-hashes --no-index --find-links /opt/wheels` inside offline Worker -> execute tools -> `destroy_sprite()`.
  - Zero cross-sprite checkpoint needed; 100% ephemeral per job; `max sprites = 1` preserved.
- **Path B (Single Pool Worker with In-Place `restore_checkpoint`):**
  - Maintain one `repomind-worker-pool-01` Sprite, take a clean golden checkpoint on it, and restore it in-place (`restore_checkpoint` -> re-apply & verify `deny-all`) before/after every job. (Requires verifying `NetworkPolicy` behavior across `restore_checkpoint` and trades fresh-VM creation for in-place rollback).

---

## 3. Local Test Suite Verification

- **Command:** `& "D:\Work\Vibe Code\CS2\.venv\Scripts\python.exe" -m pytest tests/`
- **Exit Code:** `0`
- **Result:** **`81 passed in 3.81s`** (zero failures, Stage A/B and `cs2-instant-alert` untouched).

---

## 4. Final Verdict: **`BLOCKED`**

Proceeding directly to **"create `repomind-worker-builder-*` -> `create_checkpoint` -> destroy builder -> restore checkpoint in fresh `repomind-worker-{job_id}`"** is **`BLOCKED`** by **`BLK-PORTABILITY`** (Sprites checkpoints are in-place per Sprite and cannot be transferred across destroyed Sprites).

Awaiting operator decision to adopt **Path A (Fresh Ephemeral Sprite + Offline SHA-256 Wheel Bundle)** or **Path B (Single Pool Worker + In-Place `restore_checkpoint`)** before any real Sprite or Checkpoint is created.
