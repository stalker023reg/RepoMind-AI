"""Stage D6.5.4: Offline Control Plane artifact reconciliation and orphan cleanup service."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from repomind.jobs.models import JobStatus

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore

TERMINAL_JOB_STATUSES = frozenset({
    JobStatus.COMPLETED,
    JobStatus.COMPLETED_WITH_WARNINGS,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
})


@dataclass(frozen=True)
class OrphanReconciliationReport:
    """Detailed summary of artifact reconciliation scan and cleanup."""

    scanned_files_count: int = 0
    referenced_files_count: int = 0
    active_job_files_count: int = 0
    grace_period_files_count: int = 0
    symlinks_skipped: list[str] = field(default_factory=list)
    orphaned_files: list[str] = field(default_factory=list)
    deleted_files: list[str] = field(default_factory=list)
    directories_removed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False


class ArtifactReconciler:
    """
    MEDIUM-05 / HIGH-06 / HIGH-07: Periodic / on-demand orphan reconciliation service.
    - Compares Control Plane artifact files and sidecars with committed SQLite records.
    - Never follows symlinks during scanning or deletion; protects external targets (HIGH-06).
    - Fails closed immediately if active-job or committed-record queries fail (HIGH-07).
    - Never deletes files referenced by committed records.
    - Never deletes artifacts belonging to active / in-flight jobs.
    - Uses a configurable grace period for recently created files.
    - Supports dry-run mode for safe preview.
    """

    def __init__(
        self,
        *,
        artifacts_dir: Path | str,
        store: MemoryStore,
        grace_period_seconds: float = 3600.0,
    ) -> None:
        self.artifacts_dir = Path(artifacts_dir).resolve()
        self.store = store
        self.grace_period_seconds = max(0.0, float(grace_period_seconds))

    def reconcile(
        self,
        *,
        dry_run: bool = False,
        now: float | None = None,
    ) -> OrphanReconciliationReport:
        """Scan artifacts_dir, identify unreferenced orphans, and safely prune them."""
        current_time = time.time() if now is None else float(now)

        if not self.artifacts_dir.exists():
            return OrphanReconciliationReport(dry_run=dry_run)

        # 1. HIGH-07 / MEDIUM-07: Query active / in-flight jobs (strictly required; fail closed on ANY error)
        if not hasattr(self.store, "get_active_analysis_job_ids"):
            return OrphanReconciliationReport(
                dry_run=dry_run,
                errors=["STORE_METHOD_MISSING: MemoryStore must implement get_active_analysis_job_ids() for safe reconciliation"],
            )
        try:
            active_job_ids = self.store.get_active_analysis_job_ids()
        except Exception as exc:  # noqa: BLE001 - fail closed if active-job state cannot be proven
            return OrphanReconciliationReport(
                dry_run=dry_run,
                errors=[f"ACTIVE_JOB_QUERY_FAILED: Failed to determine active jobs: {exc}"],
            )

        # 2. HIGH-07: Query committed artifact paths from SQLite tool_executions (strictly required; fail closed on ANY error)
        if not hasattr(self.store, "get_committed_artifact_paths"):
            return OrphanReconciliationReport(
                dry_run=dry_run,
                errors=["STORE_METHOD_MISSING: MemoryStore must implement get_committed_artifact_paths() for safe reconciliation"],
            )
        committed_normalized_paths: set[str] = set()
        try:
            raw_paths = self.store.get_committed_artifact_paths()
            for raw_path in raw_paths:
                if raw_path:
                    p = Path(raw_path)
                    # Normalize string paths without following symlinks
                    committed_normalized_paths.add(str(p.absolute()).lower())
                    sidecar = p.with_name(f"{p.stem}.meta.json")
                    committed_normalized_paths.add(str(sidecar.absolute()).lower())
        except Exception as exc:  # noqa: BLE001 - fail closed if committed artifact state cannot be proven
            return OrphanReconciliationReport(
                dry_run=dry_run,
                errors=[f"COMMITTED_RECORD_QUERY_FAILED: Failed to determine committed artifact paths: {exc}"],
            )

        scanned_count = 0
        referenced_count = 0
        active_count = 0
        grace_count = 0
        symlinks_skipped: list[str] = []
        orphaned: list[str] = []
        deleted: list[str] = []
        errors: list[str] = []
        removed_dirs: list[str] = []

        # 3. HIGH-06: Walk directory tree strictly without following symlinks
        # os.walk with followlinks=False guarantees directory symlinks are never traversed
        for dirpath, dirnames, filenames in os.walk(self.artifacts_dir, followlinks=False):
            # Check directory symlinks in dirnames: do not traverse into them
            for d in list(dirnames):
                d_full = Path(dirpath) / d
                if d_full.is_symlink() or os.path.islink(d_full):
                    dirnames.remove(d)
                    symlinks_skipped.append(str(d_full))

            for f in sorted(filenames):
                file_path = Path(dirpath) / f

                # HIGH-06: Never follow symlinks; detect symlink files explicitly
                if file_path.is_symlink() or os.path.islink(file_path):
                    symlinks_skipped.append(str(file_path))
                    continue

                # Enforce containment strictly under artifacts_dir
                try:
                    if not file_path.is_relative_to(self.artifacts_dir):
                        errors.append(f"Escape detected: {file_path} is outside {self.artifacts_dir}")
                        continue
                except (ValueError, TypeError):
                    continue

                scanned_count += 1
                norm_str = str(file_path.absolute()).lower()

                # Rule 1: Never delete files referenced by committed records
                if norm_str in committed_normalized_paths:
                    referenced_count += 1
                    continue

                # Rule 2: Never delete artifacts belonging to active / in-flight jobs
                if file_path.parent.name in active_job_ids or any(j_id in file_path.name for j_id in active_job_ids):
                    active_count += 1
                    continue

                # Rule 3: Grace period for recently created or in-flight files
                try:
                    # Use lstat or stat without following symlinks
                    mtime = file_path.stat().st_mtime
                    if (current_time - mtime) < self.grace_period_seconds:
                        grace_count += 1
                        continue
                except OSError as err:
                    errors.append(f"Could not stat {file_path.name}: {err}")
                    continue

                # File is an unreferenced, stale orphan strictly inside artifacts_dir
                orphaned.append(str(file_path))
                if not dry_run:
                    try:
                        # HIGH-06: Delete file directly without calling resolve()
                        file_path.unlink()
                        deleted.append(str(file_path))
                    except Exception as exc:  # noqa: BLE001 - report cleanup failures without hiding them
                        errors.append(f"Could not delete orphan {file_path.name}: {exc}")

        # 4. Cleanup empty job directories for non-active jobs
        if not dry_run:
            for directory_path in sorted(self.artifacts_dir.iterdir()):
                # Do not rmdir if d is a symlink
                if directory_path.is_symlink() or os.path.islink(directory_path):
                    continue
                if directory_path.is_dir() and directory_path.name not in active_job_ids:
                    try:
                        if not any(directory_path.iterdir()):
                            directory_path.rmdir()
                            removed_dirs.append(directory_path.name)
                    except Exception as exc:  # noqa: BLE001 - preserve reconciliation diagnostics
                        errors.append(
                            f"Could not remove directory {directory_path.name}: {exc}"
                        )

        return OrphanReconciliationReport(
            scanned_files_count=scanned_count,
            referenced_files_count=referenced_count,
            active_job_files_count=active_count,
            grace_period_files_count=grace_count,
            symlinks_skipped=symlinks_skipped,
            orphaned_files=orphaned,
            deleted_files=deleted,
            directories_removed=removed_dirs,
            errors=errors,
            dry_run=dry_run,
        )
