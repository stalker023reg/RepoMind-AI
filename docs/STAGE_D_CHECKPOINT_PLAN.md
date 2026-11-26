# Stage D — Minimal Verified Worker Checkpoint Plan

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-26  
**Status:** Design Plan Only (Zero Sprites or Checkpoints Created)

---

## 1. Why a Dedicated Golden Checkpoint is Required

Under `deny-all` egress (`{"domain": "*", "action": "deny"}`), Worker Sprites cannot run `pip install` or `npm install` from the internet. At the same time, Stage B static analyzers (`ruff`, `bandit`, `pytest`, `mypy`, `semgrep`) must be available offline inside `/workspace` analysis runs.

## 2. Anti-Leakage Invariant (Zero Cross-Job Contamination)

To prevent data leakage between analysis jobs:
1. **Golden Checkpoint Contains ZERO Repository Data:** The golden checkpoint is created from a clean, empty Sprite (`repomind-golden-builder`) that has **never** received any repository archive, `.env`, or customer code.
2. **Per-Job Isolation:** Every job creates/restores from the clean golden state, uploads **only** the current job's sanitized archive into `/workspace`, and **destroys** the Worker Sprite in `finally:`.
3. **No Shared Persistent Volumes or Reused Workspaces:** A Worker Sprite is **never** reused for a second job.

## 3. Minimal Checkpoint Creation Procedure (For Future Phase D5 Operator Execution)

1. Create temporary builder Sprite `repomind-golden-builder` (never prefixed `cs2-intelligence-agent`).
2. Verify base OS, Python (`>=3.11`), and install minimal Stage B Python analyzers (`ruff`, `bandit`, `pytest`, `mypy`) using pinned versions.
3. Verify `/workspace` is completely empty and `/tmp` / pip caches are purged (`rm -rf ~/.cache/pip /tmp/*`).
4. Create immutable golden checkpoint (`sprite checkpoint create`) and record its `checkpoint_id` and installed tool versions.
5. Destroy `repomind-golden-builder` immediately after checkpoint verification.
