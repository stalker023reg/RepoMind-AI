# Stage D5.2 — Clean Worker Checkpoint Design (Remediated)

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Status:** Remediated Design Specification (Zero Sprites/Checkpoints Created, Zero Packages Installed)  
**Predecessor:** `docs/STAGE_D5_2_FINAL_REVIEW.md`  
**Lockfile:** `scripts/requirements-worker.lock` (19 pinned packages with SHA-256 hashes for Linux `x86_64`, Python 3.13)

---

## 1. Purpose & Core Security Invariants

1. **Zero Repository Code & Dependencies:** Never contains `cs2-instant-alert` or any analyzed repository files/dependencies.
2. **Zero Credentials:** Contains no `GITHUB_TOKEN`, `GEMINI_API_KEY`, `FLY_API_TOKEN`, `SPRITES_API_TOKEN`, `.env*`, `~/.sprites`, `~/.fly`, `~/.ssh`, or `~/.git-credentials`.
3. **Token Limits (`max sprites = 1`, `repomind-worker-*`):**
   - Builder name must be `repomind-worker-builder-<id>`.
   - Pre-flight check must verify `list_sprites(prefix="repomind-worker-") == []` before creating Builder.
   - On ambiguous `create_sprite` error, **never** create a second Sprite; inspect by exact name and execute best-effort destroy + absence verification (`CLEANUP NOT CONFIRMED` if still present).
4. **Reproducible Dependencies:** Installed strictly via `pip install --require-hashes --no-deps -r /tmp/requirements-worker.lock` from official PyPI (`scripts/requirements-worker.lock`).

---

## 2. Remediated Builder Execution Sequence

```text
0. Pre-flight: list_sprites("repomind-worker-") == [] (enforce max sprites = 1)
1. create_sprite("repomind-worker-builder-<id>")  [single attempt only]
2. upload /tmp/requirements-worker.lock -> pip install --require-hashes --no-deps into /opt/repomind-tools
3. clean: rm -rf /tmp/* /var/tmp/* ~/.cache/pip ~/.cache/uv ~/.bash_history ~/.python_history /workspace/*
   + verify zero secrets in env/filesystem + verify /workspace has 0 files
4. apply deny-all: set_network_policy({"rules": [{"domain": "*", "action": "deny"}]})
5. verify deny-all: get_network_policy() == [{"domain": "*", "action": "deny"}]
   (ABORT & DESTROY immediately if mismatch; Checkpoint creation FORBIDDEN before this check!)
6. verify tools offline (under active deny-all): ruff/bandit/mypy/pytest --version + sha256sum
7. create_checkpoint (ONLY after step 5 & 6 succeed)
8. finally: destroy_sprite("repomind-worker-builder-<id>") + verify absence via list_sprites
```

---

## 3. Critical Architectural Finding: Checkpoint Portability Blocker

Direct inspection of official Fly.io Sprites documentation (`https://fly.io/sprites/checkpoint-restore/`) and `sprites-py==0.7.2` (`sprites/checkpoint.py`, `sprites/async_sprite.py`) establishes:
- `create_checkpoint` calls `POST /v1/sprites/{sprite_name}/checkpoint`.
- `restore_checkpoint` calls `POST /v1/sprites/{sprite_name}/checkpoints/{checkpoint_id}/restore` (**in-place on the same Sprite**).
- `create_sprite` has **no** `checkpoint_id` or `--from-checkpoint` parameter.
- **Result (`BLK-PORTABILITY`):** A Checkpoint created on `repomind-worker-builder-<id>` **cannot** be restored into a different, newly created `repomind-worker-{job_id}` Sprite, and destroying the Builder destroys its Checkpoints. Cross-sprite portability is **NOT supported** by the current SDK/API.
- Furthermore, `NetworkPolicy` is an external per-Sprite resource and is **not** guaranteed to be preserved by `restore_checkpoint`; `deny-all` must always be applied and verified via `get_network_policy()` after any create or restore.
