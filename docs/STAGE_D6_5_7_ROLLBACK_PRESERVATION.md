# Stage D6.5.7: Rollback Preservation & Archive Manifest Completeness

## 1. Overview & Objective

Stage D6.5.7 resolves the independent audit findings from Stage D6.5.6:
1. **HIGH-10:** Fixed unsafe default and call sites in `_rollback_created_artifacts` to ensure already published raw artifacts (`dst`) and metadata sidecars are preserved during rollback on subsequent failure (sidecar write error, SQLite commit failure, cancellation, freeze barrier failure), enabling reconciliation by `ArtifactReconciler`. Only uncommitted temporary files (`.tmp_*`) are unlinked.
2. **MEDIUM-10:** Included `D6_5_7_manifest.sha256` directly inside `D6_5_7_audit.zip` using a strictly non-circular build order where the internal manifest contains checksums of all archive members (excluding itself).
3. **LOW-10:** Implemented a true cross-process concurrency test using Python `multiprocessing` with independent OS processes and a synchronization barrier, proving mutual exclusion and strict no-replace semantics.

---

## 2. HIGH-10: Rollback Preservation Architecture

### Problem Analysis
In D6.5.6, `safe_rollback_artifacts()` accepted `preserve_published: bool = True` as default, but the wrapper method `_rollback_created_artifacts()` in `StaticPhaseExecutor` defaulted to `preserve_published: bool = False`. All nine call sites in `StaticPhaseExecutor` called `self._rollback_created_artifacts(created_artifact_files, job_art_dir)` without passing `preserve_published=True`. Consequently, if a failure occurred after an artifact was published (such as a sidecar write failure, SQLite commit failure, cancellation token, or freeze barrier failure), rollback deleted already published artifacts, destroying data needed for reconciliation.

### Remediation & Guarantees
1. **Safe Default:** Changed `_rollback_created_artifacts` default parameter to `preserve_published: bool = True`.
2. **Preservation of Published Files:** Any file in `created_artifact_files` whose name does not start with `.tmp_` (including destination artifacts `*.json` and sidecars `*.meta.json`) is strictly preserved and never unlinked.
3. **Pruning of Temporary Files:** Uncommitted `.tmp_*` files created during in-flight writes are unlinked safely during rollback.
4. **Empty Directory Handling:** `job_art_dir` is only removed if it contains zero remaining files. If published artifacts or sidecars exist, `job_art_dir` is left completely intact.
5. **Fail-Closed Behavior:** All rollback error paths fail closed, returning `freeze_succeeded=False` or re-raising `asyncio.CancelledError`.
6. **No-Replace Integrity:** Pre-existing files and concurrent winner files are never deleted or modified.

### Analysis of All Nine Rollback Call Sites

| Call Site | Location | Trigger Condition | Rollback Action | Artifact Safety Guarantee |
| :--- | :--- | :--- | :--- | :--- |
| **1** | Line 917 | `cancellation_token.is_cancelled` in static loop | `_rollback_created_artifacts` | Preserves published artifacts from preceding steps; unlinks `.tmp_*`; re-raises `CancelledError`. |
| **2** | Line 1008 | `ARTIFACT_PATH_TRAVERSAL` in remote result path | `_rollback_created_artifacts` | Preserves published artifacts from preceding steps; unlinks `.tmp_*`; fails closed. |
| **3** | Line 1240 | Control Plane path traversal (Ruff/Bandit local path) | `_rollback_created_artifacts` | Preserves published artifacts from preceding steps; unlinks `.tmp_*`; fails closed. |
| **4** | Line 1285 | Write exception during raw or sidecar write (Ruff/Bandit) | `_rollback_created_artifacts` | Preserves published raw artifact; unlinks failed sidecar `.tmp_*`; fails closed. |
| **5** | Line 1483 | Control Plane path traversal (Mypy local path) | `_rollback_created_artifacts` | Preserves published artifacts from preceding steps; unlinks `.tmp_*`; fails closed. |
| **6** | Line 1528 | Write exception during raw output or sidecar write (Mypy) | `_rollback_created_artifacts` | Preserves published raw output; unlinks failed sidecar `.tmp_*`; fails closed. |
| **7** | Line 1672 | Freeze Step 2: Missing terminal execution record | `_rollback_created_artifacts` | Preserves published artifacts for reconciliation/forensics; unlinks `.tmp_*`; fails closed. |
| **8** | Line 1689 | Freeze Step 3: SHA-256 integrity mismatch | `_rollback_created_artifacts` | Preserves published artifacts for forensic analysis; unlinks `.tmp_*`; fails closed. |
| **9** | Line 1716 | Freeze Step 5: SQLite commit error | `_rollback_created_artifacts` | Preserves published artifacts on disk for `ArtifactReconciler`; unlinks `.tmp_*`; fails closed. |

---

## 3. MEDIUM-10: Manifest Inclusion & Deterministic Non-Circular Build Order

To resolve MEDIUM-10 without circular hashing paradoxes:
1. **Stage Deliverable Files Assembly:** Gather all 59 project source, test, and documentation files.
2. **Compute Internal Manifest:** Calculate SHA-256 digests for all 59 files and write `D6_5_7_manifest.sha256`. The manifest lists all 59 files but does not list itself.
3. **Package ZIP Archive:** Create `D6_5_7_audit.zip` containing all 59 files + `D6_5_7_manifest.sha256` (total 60 members).
4. **Compute Archive Digest:** Calculate SHA-256 of `D6_5_7_audit.zip`.
5. **Generate Final Report:** Write `D6_5_7_final_report.txt` recording all 59 member digests, the internal manifest digest, and the archive digest.
6. **External Companion Verification:** The external `D6_5_7_manifest.sha256` on disk matches the internal archive manifest, while the final report provides full cross-validation.

---

## 4. LOW-10: Cross-Process Concurrency Verification

A dedicated multiprocessing test `test_low10_cross_process_concurrency` verifies:
- Two independent OS processes spawned via Python `multiprocessing`.
- Two distinct source files (`proc1_source.json` and `proc2_source.json`).
- A shared destination path (`shared_mp_target.json`).
- Synchronized start using `multiprocessing.Barrier(2)`.
- Strict mutual exclusion: exactly one process succeeds (`SUCCESS`); the second process receives `FileExistsError`.
- Winner content is preserved byte-for-byte in the destination.
- Loser source file remains intact on disk.
