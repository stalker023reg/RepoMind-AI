# Stage D5.2 — Final Pre-Build Review (Clean Worker Checkpoint)

**Reviewer:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Scope:** Direct audit of `docs/STAGE_D5_2_CHECKPOINT_DESIGN.md`, `docs/STAGE_D5_2_CHECKPOINT_MANIFEST.md`, `repomind/sandbox/`, `scripts/run_d5_1_smoke.py`, and `sprites-py==0.7.2` checkpoint signatures.  
**Constraints:** Zero Sprites created, zero Checkpoints created, zero Network Policies changed, zero packages installed, zero infrastructure modified.

---

## 1. Builder Readiness (`repomind-worker-builder-*`)

- **Token Prefix Compliance:** `repomind-worker-builder-<id>` starts with `repomind-worker-`, matches `WORKER_NAME_PATTERN` (`^repomind-worker-[a-z0-9][a-z0-9_-]{3,47}$`), and never collides with `cs2-intelligence-agent*`.
- **`max sprites = 1` Constraint:** The Control-Plane token is capped at `max sprites = 1`. Before creating the Builder, the build script **must** call `list_sprites(prefix="repomind-worker-")` and abort if any existing worker Sprite is present.
- **Ambiguous `create_sprite` Handling:** `STAGE_D5_2_CHECKPOINT_DESIGN.md` does not yet specify an executable builder script. Any builder script **must** reuse the exact `run_d5_1_smoke.py` / `SandboxLifecycleManager` invariant: `create_attempted = True`, **never** create a second Sprite on timeout/ambiguous error, inspect by exact name via `list_sprites`, run best-effort `destroy_sprite`, and verify absence (`CLEANUP NOT CONFIRMED` if still present).

---

## 2. Network Access & `deny-all` Timing

- **Internet Access Window:** Upon `create_sprite("repomind-worker-builder-<id>")`, the Builder has default outbound internet access strictly to install verified PyPI packages (`ruff`, `bandit`, `mypy`, `pytest`) into `/opt/repomind-tools`.
- **Gap Found in Current Design (`STAGE_D5_2_CHECKPOINT_DESIGN.md` Section 4):**
  - The current 6-step plan only applies `deny-all` in Step 6 (on a separate test Worker) *after* `create_checkpoint` in Step 5.
  - **Required Fix:** Apply `set_network_policy({"rules": [{"domain": "*", "action": "deny"}]})` and independently verify it via `get_network_policy()` on the Builder **before** `create_checkpoint` is called (and verify offline `--version` checks *after* `deny-all` is active).

---

## 3. Checkpoint & Network Policy Persistence (Critical Platform Check)

- **Does Checkpoint Preserve Network Policy?** **NO / NOT GUARANTEED.**
  - Fly.io Sprites Checkpoints snapshot the **filesystem (rootfs/ext4)** state. Network Policies are an **external infrastructure control** bound per Sprite via `/v1/sprites/{id}/policy/network`.
- **Important `sprites-py==0.7.2` SDK Finding (`AsyncSprite.create_checkpoint` / `restore_checkpoint`):**
  - Direct inspection of `sprites-py==0.7.2` shows:
    - `create_sprite(name, config, url_settings, labels, wait_for_capacity, runtime)` has **no** `checkpoint_id` parameter.
    - `restore_checkpoint(checkpoint_id, *, timeout=300.0)` is a method on an **existing** `AsyncSprite` instance.
  - **Consequences:**
    1. Every newly created Worker Sprite (`repomind-worker-{job_id}`) **must** have `deny-all` applied and verified via `get_network_policy()` **before** `restore_checkpoint` (if cross-sprite restore is supported) and **before** `upload_archive`, and re-verified via `get_network_policy()` after restore.
    2. **Cross-Sprite Checkpoint Scope Unverified:** Whether a checkpoint created on `repomind-worker-builder-<id>` can be restored onto a *different* `repomind-worker-{job_id}` Sprite (or whether checkpoints in Sprites are scoped strictly to the same Sprite instance) is **not yet empirically verified** against `api.sprites.dev`. If checkpoints are per-Sprite only, an alternative (such as pre-installed tools in the base Sprite image or a dedicated provisioning script) must be used without exceeding `max sprites = 1`.

---

## 4. Dependency Pinning & Reproducibility

- **Gap Found in Current Design (`STAGE_D5_2_CHECKPOINT_DESIGN.md` & `MANIFEST.md`):**
  - Both documents currently contain placeholder `<version>` / `<sha256sum>` entries without a pre-build pinned lockfile (`==` versions and `--require-hashes` SHA-256 wheel hashes).
  - Running unpinned `pip install ruff bandit mypy pytest` is **not** reproducible across builds.
- **Required Fix:** Generate/freeze exact pinned versions (`ruff==...`, `bandit==...`, `mypy==...`, `pytest==...`) and SHA-256 hashes (or explicit pinned versions from PyPI) before running the Builder, and verify binary `--version` and `sha256sum` after installation.

---

## 5. Cleanliness & Secret-Absence Verification

- `STAGE_D5_2_CHECKPOINT_DESIGN.md` properly specifies purging `/tmp/*`, `/var/tmp/*`, `~/.cache/pip`, `~/.cache/uv`, `~/.bash_history`, `~/.python_history`, verifying `/workspace` has `0` files, checking `env` for `TOKEN|KEY|SECRET|PASS|CREDENTIAL|AUTH`, and checking absence of `~/.sprites`, `~/.fly`, `~/.ssh`, `~/.git-credentials`, `~/.netrc`, `.env*`.
- **Minor Addition:** Also ensure any temporary `requirements-worker.txt` uploaded to the Builder is deleted from `/tmp` prior to `create_checkpoint`.

---

## 6. Stage B Tool Catalog Compatibility

- **Verified:** `general.git`, `python.ruff`, `python.bandit`, `python.mypy`, and `python.pytest` match `repomind/tools/catalog.py` tool IDs, offline capability, and `<= 1024 MB` sequential RAM budget.
- **Scope Clarity:** Design accurately reflects that Hacksgiving MVP supports **Python** (`cs2-instant-alert` / Python repos), while TypeScript (`ts.*`), Solidity (`solidity.*`), `semgrep`, and `trivy` are excluded/deferred.

---

## 7. Final Verdict: **`PASS WITH CONDITIONS`**

The D5.2 architecture is sound in principle, **but creating the real Checkpoint is gated on resolving 4 mandatory conditions**:

1. **Pin Exact Package Versions / Hashes (Condition 1):** Replace unpinned `pip install` with exact pinned versions (and SHA-256 hashes where feasible) before running the Builder.
2. **Apply & Verify `deny-all` Before `create_checkpoint` (Condition 2):** Update the build sequence so `set_network_policy(deny-all)` + `get_network_policy()` verification runs on the Builder **before** `create_checkpoint`, and offline `--version` checks run *after* `deny-all` is active.
3. **Verify Cross-Sprite Checkpoint Restore vs Per-Sprite Scoping (Condition 3):** Account for the `sprites-py==0.7.2` finding that `create_sprite` has no `checkpoint_id` parameter and `restore_checkpoint` operates on an existing `Sprite`; confirm whether checkpoints are shareable across `repomind-worker-*` Sprites or scoped to one Sprite ID.
4. **Enforce `max sprites = 1` Pre-Check & Ambiguous-Create Cleanup (Condition 4):** Ensure the builder script checks `list_sprites("repomind-worker-")` is empty (`0`) before starting and implements the exact `run_d5_1_smoke.py` single-attempt + `CLEANUP NOT CONFIRMED` safeguards.

*No Checkpoint or Sprite was created. Awaiting operator confirmation before proceeding.*
