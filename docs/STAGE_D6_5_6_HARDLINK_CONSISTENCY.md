# Stage D6.5.6 — Atomic Artifact Publication: Hardlink Failure Consistency & Report Integrity

## 1. Overview
Stage D6.5.6 is a corrective stage addressing:
- **HIGH-09**: Consistency of POSIX hardlink artifact publication when `os.link(src, dst)` succeeds but `os.unlink(src)` fails.
- **MEDIUM-08**: Ensuring consistency between atomic publication cleanup retry, rollback semantics, and `ArtifactReconciler`.
- **MEDIUM-09**: Establishing a non-self-referential cryptographic reporting and manifest verification procedure.

## 2. HIGH-09: Hardlink Publication Consistency

### Problem
In D6.5.5, `_posix_no_replace_publish(src, dst)` relied on POSIX fallback:
```python
os.link(src, dst)
os.unlink(src)
return
```
If `os.link(src, dst)` succeeded in creating `dst`, but `os.unlink(src)` failed (e.g. `PermissionError`), `_posix_no_replace_publish` raised an exception. Consequently:
1. `dst` already existed on disk with valid published data.
2. The outer `_atomic_write_artifact` treated publication as failed.
3. `dst` was not registered in `created_tracker`.
4. Rollback unlinked `src`, leaving `dst` as an untracked phantom orphan.

### Solution & Semantics
1. **Publication Success on `os.link()`**: Successful execution of `os.link(src, dst)` atomically creates `dst` without replacement. At this point, publication of `dst` is finalized.
2. **Cleanup as Warning**: Subsequent failure of `os.unlink(src)` is handled as a cleanup warning (`PUBLISH_CLEANUP_WARNING`), not a publication failure. It does not raise an exception.
3. **Artifact Registration**: `dst` is registered in `created_tracker` and `executions`, its metadata sidecar is written, and its status is committed to SQLite.
4. **Pending Cleanup Tracking**: Unlinked temporary sources (`.tmp_*`) are tracked in `pending_cleanup` for subsequent idempotent cleanup retry via `retry_cleanup_pending()` or `retry_cleanup_file()`.
5. **Reconciler Safety**: If temporary sources remain, `ArtifactReconciler` safely protects them during the active job and grace period, then safely cleans them up without touching published `dst`.
6. **Rollback Policy**: If rollback is requested after publication (`preserve_published=True`), rollback only deletes uncommitted temporary files and never deletes published artifacts (`dst`).

## 3. MEDIUM-08: Cleanup and Reconciliation Consistency
- `ArtifactReconciler` protects `dst` because `dst` is referenced in SQLite `tool_executions.artifact_path`.
- Leftover `.tmp_*` files are protected during active execution and grace period, then pruned as orphans.
- `retry_cleanup_file` and `retry_cleanup_pending` are strictly idempotent and refuse to touch non-temporary files.
- Fail-closed behavior is enforced: queries for active jobs and committed records never fall back to partial row-limited queries.
- Containment under `artifacts_dir` is enforced and directory/file symlinks are never traversed or deleted.

## 4. MEDIUM-09: Final Report & Manifest Integrity
- Solves self-referential checksum calculation by separating internal deliverables reporting from the final manifest `D6_5_6_manifest.sha256`.
- Procedure:
  1. Build all code, tests, docs, and `D6_5_6_audit.zip`.
  2. Compute SHA-256 and sizes for code, tests, docs, and archive.
  3. Write `D6_5_6_final_report.txt` containing computed digests.
  4. Write `D6_5_6_manifest.sha256` containing digests for all files including the archive and final report.
  5. Verify archive CRC and verify all hashes against manifest.
