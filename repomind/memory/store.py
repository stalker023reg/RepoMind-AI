"""SQLite memory store for RepoMind discovery snapshots (coexists with cs2_agent tables)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from repomind.core.config import settings
from repomind.core.logging import get_logger
from repomind.jobs.models import (
    ACTIVE_JOB_STATUSES,
    ELIGIBLE_COMPLETED_JOB_STATUSES,
    AnalysisJob,
    AnalysisJobRequest,
    AnalysisJobResult,
    IntakeSubmissionResult,
    JobStatus,
    TaskConfig,
    TaskProfile,
)

if TYPE_CHECKING:
    from repomind.discovery.models import ProjectDiscoveryResult
    from repomind.pipeline.models import (
        AnalysisReport,
        EvidenceItem,
        Finding,
        TestExecution,
        ToolExecution,
        ToolFailure,
    )
    from repomind.snapshots.models import RepositorySnapshot


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


logger = get_logger("memory_store")


def _rollback_after_failure(conn: sqlite3.Connection) -> None:
    """Attempt rollback without hiding the original transaction error."""
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as rollback_error:
        logger.warning(
            "sqlite_rollback_failed", error_type=type(rollback_error).__name__
        )


class AnalysisJobNotFoundError(ValueError):
    """Raised when updating an AnalysisJob row that does not exist or updated != 1 row."""


class MemoryStore:
    """Lightweight SQLite store for RepoMind discovery snapshots."""

    def __init__(
        self,
        db_path: str | None = None,
        *,
        _v3_migration_fault_hook: Callable[[str, sqlite3.Connection], None]
        | None = None,
    ) -> None:
        self.db_path = Path(db_path or settings.database_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema(_v3_migration_fault_hook=_v3_migration_fault_hook)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(
        self,
        *,
        _v3_migration_fault_hook: Callable[[str, sqlite3.Connection], None]
        | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS discovery_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    recommended_profile TEXT NOT NULL,
                    layout_type TEXT NOT NULL,
                    primary_language TEXT,
                    total_files INTEGER NOT NULL,
                    model_used TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    discovered_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_discovery_repo ON discovery_snapshots(repo);

                CREATE TABLE IF NOT EXISTS sandbox_jobs (
                    job_id TEXT PRIMARY KEY,
                    sprite_name TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    commit_sha TEXT NOT NULL,
                    state TEXT NOT NULL,
                    overall_status TEXT,
                    policy_verified INTEGER NOT NULL DEFAULT 0,
                    worker_destroyed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT,
                    result_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_sandbox_jobs_state ON sandbox_jobs(state);

                CREATE TABLE IF NOT EXISTS sandbox_locks (
                    lock_name TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    acquired_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                """
            )
            now = _utc_now_iso()
            conn.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at)
                VALUES ('v1_pre_d6_baseline', ?)
                """,
                (now,),
            )
            existing_v2 = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 'v2_d6_pipeline_tables'"
            ).fetchone()
            if existing_v2 is None:
                conn.executescript(
                    """
                    PRAGMA foreign_keys = ON;

                    CREATE TABLE IF NOT EXISTS analysis_jobs (
                        job_id TEXT PRIMARY KEY,
                        worker_name TEXT NOT NULL,
                        repo TEXT NOT NULL,
                        requested_ref TEXT NOT NULL,
                        resolved_commit_sha TEXT NOT NULL,
                        task_profile TEXT NOT NULL,
                        user_instructions TEXT NOT NULL,
                        task_config_json TEXT NOT NULL,
                        status TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL,
                        snapshot_id TEXT,
                        plan_id TEXT,
                        sandbox_job_id TEXT,
                        static_evidence_frozen INTEGER NOT NULL DEFAULT 0,
                        overall_verdict TEXT,
                        policy_config_verified INTEGER NOT NULL DEFAULT 0,
                        worker_destroyed INTEGER NOT NULL DEFAULT 0,
                        error_code TEXT,
                        error_summary TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        started_at TEXT,
                        finished_at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_analysis_jobs_status
                        ON analysis_jobs(status);
                    CREATE INDEX IF NOT EXISTS idx_analysis_jobs_repo_commit
                        ON analysis_jobs(repo, resolved_commit_sha);
                    CREATE INDEX IF NOT EXISTS idx_analysis_jobs_idempotency
                        ON analysis_jobs(idempotency_key);

                    CREATE TABLE IF NOT EXISTS repository_snapshots (
                        snapshot_id TEXT PRIMARY KEY,
                        repo TEXT NOT NULL,
                        commit_sha TEXT NOT NULL,
                        snapshot_sha256 TEXT NOT NULL,
                        compressed_bytes INTEGER NOT NULL,
                        extracted_bytes INTEGER NOT NULL,
                        file_count INTEGER NOT NULL,
                        stripped_count INTEGER NOT NULL,
                        manifest_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE(repo, commit_sha, snapshot_sha256)
                    );

                    CREATE TABLE IF NOT EXISTS analysis_plans (
                        plan_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL UNIQUE REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                        discovery_snapshot_id INTEGER,
                        task_profile TEXT NOT NULL,
                        plan_json TEXT NOT NULL,
                        static_tool_count INTEGER NOT NULL,
                        test_tool_count INTEGER NOT NULL,
                        unavailable_count INTEGER NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS tool_executions (
                        execution_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                        tool_id TEXT NOT NULL,
                        tool_version TEXT NOT NULL,
                        phase TEXT NOT NULL CHECK(phase IN ('static', 'test')),
                        execution_status TEXT NOT NULL,
                        analysis_outcome TEXT NOT NULL,
                        exit_code INTEGER,
                        duration_ms INTEGER NOT NULL,
                        stdout_truncated INTEGER NOT NULL DEFAULT 0,
                        stderr_truncated INTEGER NOT NULL DEFAULT 0,
                        artifact_path TEXT,
                        artifact_sha256 TEXT,
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_tool_executions_job_phase
                        ON tool_executions(job_id, phase);

                    CREATE TABLE IF NOT EXISTS pipeline_evidence_items (
                        evidence_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                        execution_id TEXT NOT NULL REFERENCES tool_executions(execution_id) ON DELETE CASCADE,
                        tool_id TEXT NOT NULL,
                        file_path TEXT NOT NULL,
                        line_start INTEGER,
                        line_end INTEGER,
                        raw_ref TEXT NOT NULL,
                        normalized_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_pipeline_evidence_items_job_path
                        ON pipeline_evidence_items(job_id, file_path);

                    CREATE TABLE IF NOT EXISTS findings (
                        finding_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                        evidence_id TEXT NOT NULL REFERENCES pipeline_evidence_items(evidence_id) ON DELETE CASCADE,
                        category TEXT NOT NULL,
                        severity TEXT NOT NULL,
                        confidence TEXT NOT NULL,
                        epistemic_status TEXT NOT NULL CHECK(
                            epistemic_status IN ('CONFIRMED_FINDING', 'POTENTIAL_FINDING', 'INFORMATIONAL')
                        ),
                        title TEXT NOT NULL,
                        description TEXT NOT NULL,
                        file_path TEXT NOT NULL,
                        line_start INTEGER,
                        line_end INTEGER,
                        rule_id TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_findings_job_severity
                        ON findings(job_id, severity);
                    CREATE INDEX IF NOT EXISTS idx_findings_job_epistemic
                        ON findings(job_id, epistemic_status);

                    CREATE TABLE IF NOT EXISTS tool_failures (
                        failure_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                        execution_id TEXT NOT NULL UNIQUE REFERENCES tool_executions(execution_id) ON DELETE CASCADE,
                        tool_id TEXT NOT NULL,
                        phase TEXT NOT NULL CHECK(phase IN ('static', 'test')),
                        execution_status TEXT NOT NULL,
                        analysis_outcome TEXT NOT NULL,
                        exit_code INTEGER,
                        epistemic_status TEXT NOT NULL CHECK(
                            epistemic_status IN ('TOOL_FAILURE', 'INCONCLUSIVE')
                        ),
                        failure_reason TEXT NOT NULL,
                        counts_as_clean INTEGER NOT NULL DEFAULT 0 CHECK(counts_as_clean = 0),
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_tool_failures_job_epistemic
                        ON tool_failures(job_id, epistemic_status);

                    CREATE TABLE IF NOT EXISTS analysis_reports (
                        report_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL UNIQUE REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                        overall_verdict TEXT NOT NULL,
                        report_json TEXT NOT NULL,
                        markdown_path TEXT NOT NULL,
                        json_path TEXT NOT NULL,
                        synthesis_model TEXT NOT NULL,
                        report_sha256 TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS test_executions (
                        test_execution_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                        execution_id TEXT NOT NULL UNIQUE REFERENCES tool_executions(execution_id) ON DELETE CASCADE,
                        tool_id TEXT NOT NULL,
                        tool_version TEXT NOT NULL,
                        worker_name TEXT NOT NULL,
                        resolved_commit_sha TEXT NOT NULL,
                        execution_status TEXT NOT NULL,
                        analysis_outcome TEXT NOT NULL,
                        exit_code INTEGER,
                        tests_total INTEGER NOT NULL DEFAULT 0,
                        tests_passed INTEGER NOT NULL DEFAULT 0,
                        tests_failed INTEGER NOT NULL DEFAULT 0,
                        tests_skipped INTEGER NOT NULL DEFAULT 0,
                        tests_errors INTEGER NOT NULL DEFAULT 0,
                        duration_ms INTEGER NOT NULL DEFAULT 0,
                        stdout_truncated INTEGER NOT NULL DEFAULT 0,
                        stderr_truncated INTEGER NOT NULL DEFAULT 0,
                        artifact_path TEXT,
                        artifact_sha256 TEXT,
                        resource_limits_json TEXT NOT NULL DEFAULT '{}',
                        test_summary TEXT NOT NULL DEFAULT '',
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_test_executions_job
                        ON test_executions(job_id);
                    """
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO schema_migrations (version, applied_at)
                    VALUES ('v2_d6_pipeline_tables', ?)
                    """,
                    (now,),
                )

        self._apply_v3_migration_atomic(
            now=now,
            _fault_hook=_v3_migration_fault_hook,
        )
        self._apply_v4_execution_metadata_migration(now=now)
        self._apply_v5_finding_provenance_migration(now=now)
        self._apply_v6_remote_recovery_migration(now=now)
        self._apply_v7_finding_identity_migration(now=now)

    def _apply_v6_remote_recovery_migration(self, *, now: str) -> None:
        """Create the durable execution journal and remote artifact manifest tables."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 'v6_remote_recovery'"
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS remote_execution_journal (
                    execution_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    commit_sha TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    tool_version TEXT NOT NULL DEFAULT '',
                    command_fingerprint TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    last_reconciled_at TEXT,
                    status TEXT NOT NULL CHECK (status IN (
                        'CREATED','SUBMITTING','SUBMITTED','RUNNING',
                        'REMOTE_COMPLETED','COLLECTING','ARTIFACTS_PUBLISHED',
                        'VERIFIED','FAILED','UNKNOWN','EXPIRED','CANCELLED',
                        'CLEANUP_PENDING','CLEANED'
                    )),
                    recovery_attempts INTEGER NOT NULL DEFAULT 0 CHECK (recovery_attempts >= 0),
                    artifact_manifest_id TEXT,
                    last_error TEXT,
                    remote_exit_code INTEGER,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_remote_execution_status "
                "ON remote_execution_journal(status, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_remote_execution_worker "
                "ON remote_execution_journal(worker_id, status)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS remote_recovery_locks (
                    execution_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS remote_execution_transitions (
                    transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    execution_id TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_remote_transitions_execution "
                "ON remote_execution_transitions(execution_id, transition_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS remote_artifact_manifests (
                    manifest_id TEXT PRIMARY KEY,
                    execution_id TEXT NOT NULL UNIQUE,
                    job_id TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    commit_sha TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    remote_manifest_path TEXT NOT NULL,
                    manifest_sha256 TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    remote_status TEXT NOT NULL DEFAULT 'PENDING',
                    local_publication_status TEXT NOT NULL DEFAULT 'PENDING',
                    verification_status TEXT NOT NULL DEFAULT 'PENDING',
                    acknowledged_at TEXT,
                    last_error TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS remote_artifact_entries (
                    entry_id TEXT PRIMARY KEY,
                    manifest_id TEXT NOT NULL,
                    execution_id TEXT NOT NULL,
                    artifact_name TEXT NOT NULL,
                    remote_artifact_path TEXT NOT NULL,
                    artifact_size INTEGER NOT NULL CHECK (artifact_size >= 0),
                    artifact_sha256 TEXT NOT NULL,
                    artifact_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    remote_status TEXT NOT NULL DEFAULT 'PENDING',
                    local_publication_status TEXT NOT NULL DEFAULT 'PENDING',
                    verification_status TEXT NOT NULL DEFAULT 'PENDING',
                    local_path TEXT,
                    UNIQUE(manifest_id, artifact_name)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_remote_artifact_execution "
                "ON remote_artifact_entries(execution_id, verification_status)"
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                ("v6_remote_recovery", now),
            )
            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def _apply_v7_finding_identity_migration(self, *, now: str) -> None:
        """Add stable cross-audit fingerprints without rewriting historical IDs."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 'v7_finding_identity'"
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'findings'"
            ).fetchone()
            if table_exists is not None:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(findings)")}
                if "finding_fingerprint" not in columns:
                    conn.execute(
                        "ALTER TABLE findings ADD COLUMN finding_fingerprint TEXT NOT NULL DEFAULT ''"
                    )
                if "finding_instance_id" not in columns:
                    conn.execute(
                        "ALTER TABLE findings ADD COLUMN finding_instance_id TEXT NOT NULL DEFAULT ''"
                    )
                evidence_exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'pipeline_evidence_items'"
                ).fetchone()
                jobs_exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'analysis_jobs'"
                ).fetchone()
                if evidence_exists is not None and jobs_exists is not None:
                    from repomind.analysis.identity import (
                        finding_fingerprint,
                        finding_instance_id,
                    )

                    legacy_rows = conn.execute(
                        """SELECT f.finding_id, f.job_id, f.category, f.rule_id,
                                  f.file_path, f.line_start, f.line_end, f.title,
                                  f.description, f.source_commit_sha,
                                  f.source_artifact_sha256, f.finding_fingerprint,
                                  f.finding_instance_id, e.tool_id, e.execution_id,
                                  j.repo
                           FROM findings f
                           JOIN pipeline_evidence_items e
                             ON e.evidence_id = f.evidence_id AND e.job_id = f.job_id
                           JOIN analysis_jobs j ON j.job_id = f.job_id
                           WHERE f.finding_fingerprint = ''"""
                    ).fetchall()
                    for row in legacy_rows:
                        item = dict(row)
                        if (
                            not item["source_commit_sha"]
                            or len(str(item["source_artifact_sha256"])) != 64
                            or not item["execution_id"]
                        ):
                            continue
                        fingerprint = finding_fingerprint(
                            {
                                **item,
                                "tool_id": item["tool_id"],
                            },
                            repository_id=str(item["repo"]),
                        )
                        if not fingerprint:
                            continue
                        instance_id = finding_instance_id(
                            item,
                            fingerprint=fingerprint,
                            execution_id=str(item["execution_id"]),
                            source_artifact_sha256=str(
                                item["source_artifact_sha256"]
                            ),
                        )
                        if instance_id:
                            conn.execute(
                                """UPDATE findings
                                   SET finding_fingerprint = ?, finding_instance_id = ?
                                   WHERE finding_id = ? AND finding_fingerprint = ''""",
                                (fingerprint, instance_id, item["finding_id"]),
                            )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                ("v7_finding_identity", now),
            )
            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def _apply_v4_execution_metadata_migration(self, *, now: str) -> None:
        """Add durable per-execution diagnostics without rewriting existing records."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 'v4_execution_metadata'"
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tool_executions'"
            ).fetchone()
            if table_exists is None:
                # Some pre-D6.2 legacy databases carry migration markers but never
                # received pipeline tables; keep their upgrade path readable.
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    ("v4_execution_metadata", now),
                )
                conn.execute("COMMIT")
                return
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(tool_executions)")
            }
            if "execution_metadata_json" not in columns:
                conn.execute(
                    "ALTER TABLE tool_executions ADD COLUMN "
                    "execution_metadata_json TEXT NOT NULL DEFAULT '{}'"
                )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                ("v4_execution_metadata", now),
            )
            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def _apply_v5_finding_provenance_migration(self, *, now: str) -> None:
        """Add source commit and artifact identity to normalized findings."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 'v5_finding_provenance'"
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'findings'"
            ).fetchone()
            if table_exists is None:
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    ("v5_finding_provenance", now),
                )
                conn.execute("COMMIT")
                return
            columns = {row[1] for row in conn.execute("PRAGMA table_info(findings)")}
            for column in (
                "source_severity",
                "source_commit_sha",
                "source_artifact_sha256",
            ):
                if column not in columns:
                    conn.execute(
                        f"ALTER TABLE findings ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                ("v5_finding_provenance", now),
            )
            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def _apply_v3_migration_atomic(
        self,
        *,
        now: str,
        _fault_hook: Callable[[str, sqlite3.Connection], None] | None = None,
    ) -> None:
        """
        Execute v3_d6_3_snapshot_and_discovery migration inside ONE explicit BEGIN IMMEDIATE
        transaction without executescript(), preserving transactional DDL rollback safety.
        """
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")

            existing_v3 = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 'v3_d6_3_snapshot_and_discovery'"
            ).fetchone()
            if existing_v3 is not None:
                conn.execute("COMMIT")
                return

            conn.execute("DROP TABLE IF EXISTS repository_snapshots_v3")
            conn.execute(
                """
                CREATE TABLE repository_snapshots_v3 (
                    snapshot_id TEXT PRIMARY KEY,
                    job_id TEXT REFERENCES analysis_jobs(job_id) ON DELETE SET NULL,
                    repo TEXT NOT NULL,
                    commit_sha TEXT NOT NULL CHECK(length(commit_sha) = 40),
                    snapshot_sha256 TEXT NOT NULL CHECK(length(snapshot_sha256) = 64),
                    compressed_bytes INTEGER NOT NULL CHECK(compressed_bytes >= 0),
                    extracted_bytes INTEGER NOT NULL CHECK(extracted_bytes >= 0),
                    file_count INTEGER NOT NULL CHECK(file_count > 0),
                    stripped_count INTEGER NOT NULL CHECK(stripped_count >= 0),
                    sanitization_passed INTEGER NOT NULL DEFAULT 1 CHECK(sanitization_passed IN (0, 1)),
                    manifest_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(repo, commit_sha, snapshot_sha256)
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO repository_snapshots_v3 (
                    snapshot_id, job_id, repo, commit_sha, snapshot_sha256,
                    compressed_bytes, extracted_bytes, file_count, stripped_count,
                    sanitization_passed, manifest_json, created_at
                )
                SELECT
                    snapshot_id, NULL, repo, commit_sha, snapshot_sha256,
                    compressed_bytes, extracted_bytes,
                    CASE WHEN file_count > 0 THEN file_count ELSE 1 END,
                    stripped_count, 1, manifest_json, created_at
                FROM repository_snapshots
                WHERE length(commit_sha) = 40 AND length(snapshot_sha256) = 64
                """
            )
            if _fault_hook is not None:
                _fault_hook("after_copy", conn)

            conn.execute("DROP TABLE repository_snapshots")
            if _fault_hook is not None:
                _fault_hook("after_drop_old", conn)

            conn.execute(
                "ALTER TABLE repository_snapshots_v3 RENAME TO repository_snapshots"
            )
            if _fault_hook is not None:
                _fault_hook("after_rename", conn)

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_repository_snapshots_job_id
                    ON repository_snapshots(job_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_repository_snapshots_repo_commit
                    ON repository_snapshots(repo, commit_sha)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS analysis_job_snapshots (
                    job_id TEXT PRIMARY KEY REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                    snapshot_id TEXT NOT NULL REFERENCES repository_snapshots(snapshot_id) ON DELETE CASCADE,
                    repo TEXT NOT NULL,
                    commit_sha TEXT NOT NULL CHECK(length(commit_sha) = 40),
                    snapshot_sha256 TEXT NOT NULL CHECK(length(snapshot_sha256) = 64),
                    linked_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_analysis_job_snapshots_snapshot_id
                    ON analysis_job_snapshots(snapshot_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_analysis_job_snapshots_repo_commit
                    ON analysis_job_snapshots(repo, commit_sha)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS analysis_job_discoveries (
                    job_id TEXT PRIMARY KEY REFERENCES analysis_jobs(job_id) ON DELETE CASCADE,
                    discovery_snapshot_id INTEGER NOT NULL REFERENCES discovery_snapshots(id) ON DELETE CASCADE,
                    snapshot_id TEXT NOT NULL REFERENCES repository_snapshots(snapshot_id) ON DELETE CASCADE,
                    repo TEXT NOT NULL,
                    commit_sha TEXT NOT NULL CHECK(length(commit_sha) = 40),
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_analysis_job_discoveries_snapshot
                    ON analysis_job_discoveries(snapshot_id)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_analysis_job_discoveries_repo_commit
                    ON analysis_job_discoveries(repo, commit_sha)
                """
            )
            conn.execute(
                """
                INSERT INTO schema_migrations (version, applied_at)
                VALUES ('v3_d6_3_snapshot_and_discovery', ?)
                """,
                (now,),
            )
            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def save_discovery(self, result: ProjectDiscoveryResult) -> int:
        """Persist a ProjectDiscoveryResult snapshot and return its row ID."""
        primary_lang = result.languages[0].name if result.languages else ""
        profile = (
            result.architecture.recommended_profile
            if result.architecture
            else "generic"
        )
        layout = result.architecture.layout_type if result.architecture else "unknown"

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO discovery_snapshots (
                    repo, branch, recommended_profile, layout_type,
                    primary_language, total_files, model_used, result_json, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.repo,
                    result.branch,
                    profile,
                    layout,
                    primary_lang,
                    result.total_files,
                    result.model_used,
                    json.dumps(result.to_dict(), ensure_ascii=False),
                    result.discovered_at,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_discoveries(
        self, repo: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """List stored discovery snapshots ordered newest-first."""
        with self._connect() as conn:
            if repo:
                rows = conn.execute(
                    """
                    SELECT id, repo, branch, recommended_profile, layout_type,
                           primary_language, total_files, model_used, discovered_at
                    FROM discovery_snapshots
                    WHERE repo = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (repo, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, repo, branch, recommended_profile, layout_type,
                           primary_language, total_files, model_used, discovered_at
                    FROM discovery_snapshots
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_latest_discovery(self, repo: str) -> dict[str, Any] | None:
        """Return full parsed JSON snapshot for the most recent discovery of a repo."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, result_json, discovered_at
                FROM discovery_snapshots
                WHERE repo = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (repo,),
            ).fetchone()
            if not row:
                return None
            payload = json.loads(row["result_json"])
            payload["snapshot_id"] = row["id"]
            return payload

    # --- Stage D: Ephemeral Sprite Sandbox Jobs & Cross-Process Worker Lock ---

    def save_sandbox_job(
        self,
        *,
        job_id: str,
        sprite_name: str,
        repo: str,
        commit_sha: str,
        state: str,
        created_at: str,
    ) -> None:
        """Insert a new Stage D sandbox job record."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sandbox_jobs (
                    job_id, sprite_name, repo, commit_sha, state,
                    policy_verified, worker_destroyed, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (job_id, sprite_name, repo, commit_sha, state, created_at, created_at),
            )

    def update_sandbox_job(
        self,
        job_id: str,
        *,
        state: str,
        updated_at: str,
        overall_status: str | None = None,
        policy_verified: bool | None = None,
        worker_destroyed: bool | None = None,
        finished_at: str | None = None,
        result_json: str | None = None,
    ) -> None:
        """Update state and completion fields for a sandbox job."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sandbox_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if not row:
                return
            conn.execute(
                """
                UPDATE sandbox_jobs
                SET state = ?,
                    overall_status = COALESCE(?, overall_status),
                    policy_verified = COALESCE(?, policy_verified),
                    worker_destroyed = COALESCE(?, worker_destroyed),
                    updated_at = ?,
                    finished_at = COALESCE(?, finished_at),
                    result_json = COALESCE(?, result_json)
                WHERE job_id = ?
                """,
                (
                    state,
                    overall_status,
                    int(policy_verified) if policy_verified is not None else None,
                    int(worker_destroyed) if worker_destroyed is not None else None,
                    updated_at,
                    finished_at,
                    result_json,
                    job_id,
                ),
            )

    def get_sandbox_job(self, job_id: str) -> dict[str, Any] | None:
        """Fetch a single sandbox job row by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sandbox_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_incomplete_sandbox_jobs(self) -> list[dict[str, Any]]:
        """List jobs left in non-terminal states (e.g. after Control-Plane restart)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sandbox_jobs
                WHERE state NOT IN ('DESTROYED', 'FAILED')
                ORDER BY created_at ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def recover_stuck_sandbox_jobs(self, recovered_at: str) -> list[dict[str, Any]]:
        """Mark stuck non-terminal jobs as FAILED/ORPHAN_RECOVERED after restart and return them."""
        stuck = self.list_incomplete_sandbox_jobs()
        if not stuck:
            return []
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sandbox_jobs
                SET state = 'FAILED',
                    overall_status = COALESCE(overall_status, 'RECOVERED_AFTER_RESTART'),
                    updated_at = ?,
                    finished_at = COALESCE(finished_at, ?)
                WHERE state NOT IN ('DESTROYED', 'FAILED')
                """,
                (recovered_at, recovered_at),
            )
        return stuck

    def acquire_worker_lock(
        self, owner_id: str, ttl_seconds: float, now_ts: float | None = None
    ) -> bool:
        """Acquire the cross-process max_concurrent_workers=1 lock atomically via SQLite BEGIN IMMEDIATE."""
        import time

        now = now_ts if now_ts is not None else time.time()
        expires_at = now + ttl_seconds
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM sandbox_locks WHERE expires_at <= ?", (now,))
            existing = conn.execute(
                "SELECT owner_id FROM sandbox_locks WHERE lock_name = 'repomind_worker'"
            ).fetchone()
            if existing is not None and existing[0] != owner_id:
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                """
                INSERT INTO sandbox_locks (lock_name, owner_id, acquired_at, expires_at)
                VALUES ('repomind_worker', ?, ?, ?)
                ON CONFLICT(lock_name) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    acquired_at = excluded.acquired_at,
                    expires_at = excluded.expires_at
                """,
                (owner_id, now, expires_at),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def release_worker_lock(self, owner_id: str) -> None:
        """Release the cross-process worker lock if held by owner_id."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM sandbox_locks WHERE lock_name = 'repomind_worker' AND owner_id = ?",
                (owner_id,),
            )

    # --- Stage D6.2: AnalysisJob Atomic Intake, Migrations & Persistence ---

    def list_schema_migrations(self) -> list[str]:
        """Return applied schema migration versions in insertion order."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY rowid ASC"
            ).fetchall()
            return [str(r["version"]) for r in rows]

    @staticmethod
    def _decode_remote_execution_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            data["metadata"] = json.loads(data.pop("metadata_json") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("Stored remote execution metadata is malformed") from exc
        return data

    def create_remote_execution(
        self,
        *,
        execution_id: str,
        job_id: str,
        worker_id: str,
        repository_id: str,
        commit_sha: str,
        tool_name: str,
        tool_version: str,
        command_fingerprint: str,
        created_at: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist CREATED before remote submission; repeated identical calls are idempotent."""
        import re

        if not re.fullmatch(r"exec_[A-Za-z0-9_-]{8,80}", execution_id):
            raise ValueError("Invalid local execution ID")
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
            raise ValueError("Invalid execution commit SHA")
        if not re.fullmatch(r"[0-9a-f]{64}", command_fingerprint):
            raise ValueError("Invalid command fingerprint")
        if not worker_id.startswith("repomind-worker-") or worker_id.startswith(
            "cs2-intelligence-agent"
        ):
            raise ValueError("Invalid RepoMind worker ID")
        encoded_metadata = json.dumps(
            metadata or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        if len(encoded_metadata.encode("utf-8")) > 32_768:
            raise ValueError("Remote execution metadata exceeds 32 KB")
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM remote_execution_journal WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            identity = (
                job_id,
                worker_id,
                repository_id,
                commit_sha,
                tool_name,
                tool_version,
                command_fingerprint,
            )
            if existing is not None:
                existing_identity = tuple(
                    existing[key]
                    for key in (
                        "job_id",
                        "worker_id",
                        "repository_id",
                        "commit_sha",
                        "tool_name",
                        "tool_version",
                        "command_fingerprint",
                    )
                )
                if existing_identity != identity:
                    raise ValueError("Execution ID is already bound to different work")
                conn.execute("COMMIT")
                return self._decode_remote_execution_row(existing)
            conn.execute(
                """
                INSERT INTO remote_execution_journal (
                    execution_id, job_id, worker_id, repository_id, commit_sha,
                    tool_name, tool_version, command_fingerprint, created_at,
                    status, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', ?)
                """,
                (
                    execution_id,
                    job_id,
                    worker_id,
                    repository_id,
                    commit_sha,
                    tool_name,
                    tool_version,
                    command_fingerprint,
                    created_at,
                    encoded_metadata,
                ),
            )
            conn.execute(
                """
                INSERT INTO remote_execution_transitions (
                    execution_id, from_status, to_status, occurred_at, details_json
                ) VALUES (?, NULL, 'CREATED', ?, '{}')
                """,
                (execution_id, created_at),
            )
            row = conn.execute(
                "SELECT * FROM remote_execution_journal WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            conn.execute("COMMIT")
            if row is None:
                raise RuntimeError("Remote execution journal insert disappeared")
            return self._decode_remote_execution_row(row)
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def transition_remote_execution(
        self,
        execution_id: str,
        target_status: str,
        *,
        occurred_at: str,
        details: dict[str, Any] | None = None,
        last_error: str | None = None,
        remote_exit_code: int | None = None,
        artifact_manifest_id: str | None = None,
        reconciled: bool = False,
    ) -> dict[str, Any]:
        """Atomically validate, journal, and apply one remote execution transition."""
        from repomind.sandbox.recovery import (
            ALLOWED_REMOTE_EXECUTION_TRANSITIONS,
            RemoteExecutionStatus,
        )

        target = RemoteExecutionStatus(target_status)
        details_json = json.dumps(
            details or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        if len(details_json.encode("utf-8")) > 16_384:
            raise ValueError("Remote transition details exceed 16 KB")
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM remote_execution_journal WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Remote execution {execution_id!r} does not exist")
            current = RemoteExecutionStatus(row["status"])
            if current == target:
                if last_error is not None or remote_exit_code is not None or reconciled:
                    conn.execute(
                        """UPDATE remote_execution_journal SET
                           last_error = COALESCE(?, last_error),
                           remote_exit_code = COALESCE(?, remote_exit_code),
                           last_reconciled_at = CASE WHEN ? THEN ? ELSE last_reconciled_at END,
                           recovery_attempts = recovery_attempts + ?
                           WHERE execution_id = ?""",
                        (
                            last_error,
                            remote_exit_code,
                            int(reconciled),
                            occurred_at,
                            int(reconciled),
                            execution_id,
                        ),
                    )
                updated = conn.execute(
                    "SELECT * FROM remote_execution_journal WHERE execution_id = ?",
                    (execution_id,),
                ).fetchone()
                conn.execute("COMMIT")
                if updated is None:
                    raise RuntimeError("Remote execution journal row disappeared")
                return self._decode_remote_execution_row(updated)
            if target not in ALLOWED_REMOTE_EXECUTION_TRANSITIONS[current]:
                raise ValueError(
                    f"Illegal remote execution transition {current.value} -> {target.value}"
                )
            started_at = row["started_at"]
            completed_at = row["completed_at"]
            if target in {RemoteExecutionStatus.SUBMITTING, RemoteExecutionStatus.SUBMITTED}:
                started_at = started_at or occurred_at
            if target in {
                RemoteExecutionStatus.REMOTE_COMPLETED,
                RemoteExecutionStatus.FAILED,
                RemoteExecutionStatus.CANCELLED,
                RemoteExecutionStatus.EXPIRED,
                RemoteExecutionStatus.CLEANED,
            }:
                completed_at = completed_at or occurred_at
            conn.execute(
                """UPDATE remote_execution_journal SET
                   status = ?, started_at = ?, completed_at = ?,
                   last_reconciled_at = CASE WHEN ? THEN ? ELSE last_reconciled_at END,
                   last_error = ?, remote_exit_code = COALESCE(?, remote_exit_code),
                   artifact_manifest_id = COALESCE(?, artifact_manifest_id),
                   recovery_attempts = recovery_attempts + ?
                   WHERE execution_id = ?""",
                (
                    target.value,
                    started_at,
                    completed_at,
                    int(reconciled),
                    occurred_at,
                    last_error,
                    remote_exit_code,
                    artifact_manifest_id,
                    int(reconciled),
                    execution_id,
                ),
            )
            conn.execute(
                """INSERT INTO remote_execution_transitions (
                   execution_id, from_status, to_status, occurred_at, details_json
                   ) VALUES (?, ?, ?, ?, ?)""",
                (execution_id, current.value, target.value, occurred_at, details_json),
            )
            updated = conn.execute(
                "SELECT * FROM remote_execution_journal WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            conn.execute("COMMIT")
            if updated is None:
                raise RuntimeError("Remote execution journal row disappeared")
            return self._decode_remote_execution_row(updated)
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def get_remote_execution(self, execution_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM remote_execution_journal WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            return self._decode_remote_execution_row(row) if row else None

    def list_remote_executions(
        self,
        *,
        statuses: set[str] | None = None,
        job_id: str | None = None,
        worker_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if statuses is not None:
            if not statuses:
                return []
            values = sorted(statuses)
            clauses.append(f"status IN ({','.join('?' for _ in values)})")
            params.extend(values)
        if job_id is not None:
            clauses.append("job_id = ?")
            params.append(job_id)
        if worker_id is not None:
            clauses.append("worker_id = ?")
            params.append(worker_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM remote_execution_journal {where} ORDER BY created_at, execution_id",
                params,
            ).fetchall()
            return [self._decode_remote_execution_row(row) for row in rows]

    def record_remote_artifact_manifest(
        self,
        *,
        manifest_id: str,
        execution_id: str,
        job_id: str,
        worker_id: str,
        repository_id: str,
        commit_sha: str,
        tool_name: str,
        remote_manifest_path: str,
        manifest_sha256: str,
        manifest_json: str,
        created_at: str,
        entries: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Store an immutable manifest and entries before local artifact publication."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            execution = conn.execute(
                "SELECT job_id, worker_id, repository_id, commit_sha, tool_name "
                "FROM remote_execution_journal WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if execution is None:
                raise KeyError(f"Remote execution {execution_id!r} does not exist")
            if tuple(execution) != (job_id, worker_id, repository_id, commit_sha, tool_name):
                raise ValueError("Artifact manifest identity does not match execution journal")
            existing = conn.execute(
                "SELECT manifest_sha256, manifest_json FROM remote_artifact_manifests "
                "WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if existing is not None:
                if existing[0] != manifest_sha256 or existing[1] != manifest_json:
                    raise ValueError("Immutable artifact manifest conflicts with prior record")
                row = conn.execute(
                    "SELECT * FROM remote_artifact_manifests WHERE execution_id = ?",
                    (execution_id,),
                ).fetchone()
                conn.execute("COMMIT")
                return dict(row) if row else {}
            conn.execute(
                """INSERT INTO remote_artifact_manifests (
                   manifest_id, execution_id, job_id, worker_id, repository_id,
                   commit_sha, tool_name, remote_manifest_path, manifest_sha256,
                   manifest_json, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    manifest_id,
                    execution_id,
                    job_id,
                    worker_id,
                    repository_id,
                    commit_sha,
                    tool_name,
                    remote_manifest_path,
                    manifest_sha256,
                    manifest_json,
                    created_at,
                ),
            )
            for entry in entries:
                conn.execute(
                    """INSERT INTO remote_artifact_entries (
                       entry_id, manifest_id, execution_id, artifact_name,
                       remote_artifact_path, artifact_size, artifact_sha256,
                    artifact_type, created_at, local_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        entry["entry_id"],
                        manifest_id,
                        execution_id,
                        entry["artifact_name"],
                        entry["remote_artifact_path"],
                        entry["artifact_size"],
                        entry["artifact_sha256"],
                        entry["artifact_type"],
                        entry["created_at"],
                        entry.get("local_path") or None,
                    ),
                )
            conn.execute(
                "UPDATE remote_execution_journal SET artifact_manifest_id = ? "
                "WHERE execution_id = ?",
                (manifest_id, execution_id),
            )
            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM remote_artifact_manifests WHERE manifest_id = ?",
                (manifest_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("Artifact manifest insert disappeared")
            return dict(row)

    def get_remote_artifact_manifest(
        self, execution_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM remote_artifact_manifests WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["entries"] = [
                dict(entry)
                for entry in conn.execute(
                    "SELECT * FROM remote_artifact_entries WHERE execution_id = ? "
                    "ORDER BY artifact_name",
                    (execution_id,),
                ).fetchall()
            ]
            return result

    def update_remote_artifact_state(
        self,
        execution_id: str,
        *,
        remote_status: str | None = None,
        local_publication_status: str | None = None,
        verification_status: str | None = None,
        acknowledged_at: str | None = None,
        last_error: str | None = None,
    ) -> None:
        """Advance manifest state without allowing mutation after VERIFIED."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT verification_status FROM remote_artifact_manifests "
                "WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Artifact manifest for {execution_id!r} does not exist")
            if row[0] == "VERIFIED" and verification_status not in (None, "VERIFIED"):
                raise ValueError("A verified artifact manifest is immutable")
            conn.execute(
                """UPDATE remote_artifact_manifests SET
                   remote_status = COALESCE(?, remote_status),
                   local_publication_status = COALESCE(?, local_publication_status),
                   verification_status = COALESCE(?, verification_status),
                   acknowledged_at = COALESCE(?, acknowledged_at),
                   last_error = COALESCE(?, last_error)
                   WHERE execution_id = ?""",
                (
                    remote_status,
                    local_publication_status,
                    verification_status,
                    acknowledged_at,
                    last_error,
                    execution_id,
                ),
            )
            if local_publication_status is not None or verification_status is not None:
                conn.execute(
                    """UPDATE remote_artifact_entries SET
                       local_publication_status = COALESCE(?, local_publication_status),
                       verification_status = COALESCE(?, verification_status)
                       WHERE execution_id = ?""",
                    (local_publication_status, verification_status, execution_id),
                )
            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def list_recoverable_worker_ids(self) -> set[str]:
        """Return Workers protected from orphan cleanup by unfinished remote executions."""
        # EXPIRED means automatic recovery stopped, not that remote bytes are safe to destroy.
        terminal = ("VERIFIED", "FAILED", "CANCELLED", "CLEANED")
        placeholders = ",".join("?" for _ in terminal)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT worker_id FROM remote_execution_journal "
                f"WHERE status NOT IN ({placeholders})",
                terminal,
            ).fetchall()
            return {str(row[0]) for row in rows if row[0]}

    def acquire_remote_recovery_lock(
        self,
        execution_id: str,
        *,
        owner_id: str,
        now_ts: float,
        ttl_seconds: float,
    ) -> bool:
        if ttl_seconds <= 0:
            raise ValueError("Recovery lock TTL must be positive")
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM remote_recovery_locks WHERE expires_at <= ?", (now_ts,)
            )
            row = conn.execute(
                "SELECT owner_id FROM remote_recovery_locks WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is not None and row[0] != owner_id:
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                """INSERT INTO remote_recovery_locks (execution_id, owner_id, expires_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(execution_id) DO UPDATE SET
                       owner_id = excluded.owner_id,
                       expires_at = excluded.expires_at""",
                (execution_id, owner_id, now_ts + ttl_seconds),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def release_remote_recovery_lock(
        self, execution_id: str, *, owner_id: str
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM remote_recovery_locks WHERE execution_id = ? AND owner_id = ?",
                (execution_id, owner_id),
            )

    @staticmethod
    def _row_to_analysis_job(row: sqlite3.Row) -> AnalysisJob:
        return AnalysisJob(
            job_id=str(row["job_id"]),
            worker_name=str(row["worker_name"]),
            repo=str(row["repo"]),
            requested_ref=str(row["requested_ref"]),
            resolved_commit_sha=str(row["resolved_commit_sha"]),
            task_profile=TaskProfile(str(row["task_profile"])),
            user_instructions=str(row["user_instructions"]),
            task_config=TaskConfig.model_validate(
                json.loads(str(row["task_config_json"]))
            ),
            idempotency_key=str(row["idempotency_key"]),
            status=JobStatus(str(row["status"])),
            snapshot_id=row["snapshot_id"],
            plan_id=row["plan_id"],
            sandbox_job_id=row["sandbox_job_id"],
            static_evidence_frozen=bool(row["static_evidence_frozen"]),
            overall_verdict=row["overall_verdict"],
            policy_config_verified=bool(row["policy_config_verified"]),
            worker_destroyed=bool(row["worker_destroyed"]),
            error_code=row["error_code"],
            error_summary=row["error_summary"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    def create_or_get_analysis_job_atomic(
        self,
        *,
        request: AnalysisJobRequest,
        resolved_commit_sha: str,
        idempotency_key: str,
        force: bool = False,
        now_iso: str | None = None,
        _after_insert_hook: Callable[[sqlite3.Connection], None] | None = None,
    ) -> IntakeSubmissionResult:
        """
        Execute D6.1.4 single-transaction BEGIN IMMEDIATE intake lookup and creation.

        - force=False:
          Priority 1: earliest-created active job (created_at ASC, job_id ASC) -> DUPLICATE_IN_FLIGHT
          Priority 2: most recent completed job (COALESCE(finished_at, created_at) DESC, created_at DESC, job_id DESC)
          Priority 3: insert fresh AnalysisJob in CREATED (FAILED/CANCELLED history ignored)
        - force=True:
          Always insert a fresh AnalysisJob in CREATED even when active/completed jobs exist.
        """
        if not isinstance(force, bool):
            raise ValueError("force must be strictly a bool")

        active_values = tuple(sorted(s.value for s in ACTIVE_JOB_STATUSES))
        completed_values = tuple(
            sorted(s.value for s in ELIGIBLE_COMPLETED_JOB_STATUSES)
        )
        active_placeholders = ",".join("?" for _ in active_values)
        completed_placeholders = ",".join("?" for _ in completed_values)

        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")

            if not force:
                active_row = conn.execute(
                    f"""
                    SELECT * FROM analysis_jobs
                    WHERE idempotency_key = ?
                      AND status IN ({active_placeholders})
                    ORDER BY created_at ASC, job_id ASC
                    LIMIT 1
                    """,
                    (idempotency_key, *active_values),
                ).fetchone()
                if active_row is not None:
                    job = self._row_to_analysis_job(active_row)
                    conn.execute("COMMIT")
                    return IntakeSubmissionResult(
                        outcome="DUPLICATE_IN_FLIGHT",
                        job=job,
                        created_new=False,
                    )

                completed_row = conn.execute(
                    f"""
                    SELECT * FROM analysis_jobs
                    WHERE idempotency_key = ?
                      AND status IN ({completed_placeholders})
                    ORDER BY COALESCE(finished_at, created_at) DESC, created_at DESC, job_id DESC
                    LIMIT 1
                    """,
                    (idempotency_key, *completed_values),
                ).fetchone()
                if completed_row is not None:
                    job = self._row_to_analysis_job(completed_row)
                    rep_row = conn.execute(
                        """
                        SELECT report_id, overall_verdict, markdown_path, json_path
                        FROM analysis_reports
                        WHERE job_id = ?
                        """,
                        (job.job_id,),
                    ).fetchone()
                    cached_result = AnalysisJobResult(
                        job_id=job.job_id,
                        status=job.status,
                        overall_verdict=str(
                            (rep_row["overall_verdict"] if rep_row else None)
                            or job.overall_verdict
                            or job.status.value
                        ),
                        report_id=str(rep_row["report_id"]) if rep_row else None,
                        markdown_path=str(rep_row["markdown_path"])
                        if rep_row
                        else None,
                        json_path=str(rep_row["json_path"]) if rep_row else None,
                        policy_config_verified=job.policy_config_verified,
                        worker_destroyed=job.worker_destroyed,
                        error_code=job.error_code,
                        error_summary=job.error_summary,
                        finished_at=job.finished_at,
                    )
                    conn.execute("COMMIT")
                    return IntakeSubmissionResult(
                        outcome="CACHED_COMPLETED",
                        job=job,
                        created_new=False,
                        cached_result=cached_result,
                    )

            ts = now_iso or _utc_now_iso()
            job_id = uuid.uuid4().hex[:12]
            job = AnalysisJob(
                job_id=job_id,
                worker_name=f"repomind-worker-{job_id}",
                repo=request.canonical_repo,
                requested_ref=request.requested_ref,
                resolved_commit_sha=resolved_commit_sha,
                task_profile=request.task_profile,
                user_instructions=request.user_instructions,
                task_config=request.task_config,
                idempotency_key=idempotency_key,
                status=JobStatus.CREATED,
                created_at=ts,
                updated_at=ts,
            )
            conn.execute(
                """
                INSERT INTO analysis_jobs (
                    job_id, worker_name, repo, requested_ref, resolved_commit_sha,
                    task_profile, user_instructions, task_config_json, status,
                    idempotency_key, snapshot_id, plan_id, sandbox_job_id,
                    static_evidence_frozen, overall_verdict, policy_config_verified,
                    worker_destroyed, error_code, error_summary,
                    created_at, updated_at, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.worker_name,
                    job.repo,
                    job.requested_ref,
                    job.resolved_commit_sha,
                    job.task_profile.value,
                    job.user_instructions,
                    json.dumps(
                        job.task_config.canonical_dict(),
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    job.status.value,
                    job.idempotency_key,
                    job.snapshot_id,
                    job.plan_id,
                    job.sandbox_job_id,
                    int(job.static_evidence_frozen),
                    job.overall_verdict,
                    int(job.policy_config_verified),
                    int(job.worker_destroyed),
                    job.error_code,
                    job.error_summary,
                    job.created_at,
                    job.updated_at,
                    job.started_at,
                    job.finished_at,
                ),
            )
            if _after_insert_hook is not None:
                _after_insert_hook(conn)
            conn.execute("COMMIT")
            return IntakeSubmissionResult(
                outcome="CREATED",
                job=job,
                created_new=True,
            )
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def get_analysis_job(self, job_id: str) -> AnalysisJob | None:
        """Fetch an AnalysisJob by ID, returning None if absent."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM analysis_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return self._row_to_analysis_job(row) if row is not None else None

    def insert_analysis_job_direct(self, job: AnalysisJob) -> None:
        """Directly insert an AnalysisJob into analysis_jobs (for testing and orchestrator initialization)."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO analysis_jobs (
                    job_id, worker_name, repo, requested_ref, resolved_commit_sha,
                    task_profile, user_instructions, task_config_json, idempotency_key,
                    status, snapshot_id, plan_id, sandbox_job_id, static_evidence_frozen,
                    overall_verdict, policy_config_verified, worker_destroyed,
                    error_code, error_summary, created_at, updated_at, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    status = excluded.status,
                    static_evidence_frozen = excluded.static_evidence_frozen,
                    updated_at = excluded.updated_at
                """,
                (
                    job.job_id,
                    job.worker_name,
                    job.repo,
                    job.requested_ref,
                    job.resolved_commit_sha,
                    job.task_profile.value,
                    job.user_instructions,
                    json.dumps(job.task_config.model_dump(), ensure_ascii=False),
                    job.idempotency_key,
                    job.status.value,
                    job.snapshot_id,
                    job.plan_id,
                    job.sandbox_job_id,
                    1 if job.static_evidence_frozen else 0,
                    job.overall_verdict,
                    1 if job.policy_config_verified else 0,
                    1 if job.worker_destroyed else 0,
                    job.error_code,
                    job.error_summary,
                    job.created_at,
                    job.updated_at,
                    job.started_at,
                    job.finished_at,
                ),
            )

    def update_analysis_job(self, job: AnalysisJob) -> None:
        """Persist updated validated AnalysisJob state; raise explicitly if rowcount != 1."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE analysis_jobs
                SET status = ?,
                    snapshot_id = ?,
                    plan_id = ?,
                    sandbox_job_id = ?,
                    static_evidence_frozen = ?,
                    overall_verdict = ?,
                    policy_config_verified = ?,
                    worker_destroyed = ?,
                    error_code = ?,
                    error_summary = ?,
                    updated_at = ?,
                    started_at = ?,
                    finished_at = ?
                WHERE job_id = ?
                """,
                (
                    job.status.value,
                    job.snapshot_id,
                    job.plan_id,
                    job.sandbox_job_id,
                    int(job.static_evidence_frozen),
                    job.overall_verdict,
                    int(job.policy_config_verified),
                    int(job.worker_destroyed),
                    job.error_code,
                    job.error_summary,
                    job.updated_at,
                    job.started_at,
                    job.finished_at,
                    job.job_id,
                ),
            )
            if cur.rowcount != 1:
                raise AnalysisJobNotFoundError(
                    f"AnalysisJob {job.job_id!r} not found or not uniquely updated (rowcount={cur.rowcount})"
                )

    def list_analysis_jobs(
        self,
        *,
        idempotency_key: str | None = None,
        limit: int = 50,
    ) -> list[AnalysisJob]:
        """List AnalysisJob records ordered newest-first."""
        with self._connect() as conn:
            if idempotency_key is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM analysis_jobs
                    WHERE idempotency_key = ?
                    ORDER BY created_at DESC, job_id DESC
                    LIMIT ?
                    """,
                    (idempotency_key, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM analysis_jobs
                    ORDER BY created_at DESC, job_id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._row_to_analysis_job(r) for r in rows]

    def get_active_analysis_job_ids(self) -> set[str]:
        """Fetch all job_id strings for active / non-terminal AnalysisJobs."""
        from repomind.jobs.models import JobStatus

        terminal_statuses = (
            JobStatus.COMPLETED.value,
            JobStatus.COMPLETED_WITH_WARNINGS.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
        )
        placeholders = ",".join("?" for _ in terminal_statuses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT job_id FROM analysis_jobs WHERE status NOT IN ({placeholders})",
                terminal_statuses,
            ).fetchall()
            return {row[0] for row in rows if row and row[0]}

    def get_committed_artifact_paths(self) -> set[str]:
        """Return every artifact referenced by committed execution records."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT artifact_path, execution_metadata_json FROM tool_executions"
            ).fetchall()
        paths: set[str] = set()
        for row in rows:
            if row[0]:
                paths.add(str(row[0]))
            try:
                metadata = json.loads(row[1] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(metadata, dict):
                continue
            for artifact in metadata.get("artifacts", []):
                if isinstance(artifact, dict) and artifact.get("path"):
                    paths.add(str(artifact["path"]))
        return paths

    def save_analysis_report(
        self,
        report: AnalysisReport,
        *,
        markdown_path: str,
        json_path: str,
    ) -> None:
        """Persist a Stage 10 AnalysisReport metadata row inside analysis_reports."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO analysis_reports (
                    report_id, job_id, overall_verdict, report_json,
                    markdown_path, json_path, synthesis_model, report_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    report_id = excluded.report_id,
                    overall_verdict = excluded.overall_verdict,
                    report_json = excluded.report_json,
                    markdown_path = excluded.markdown_path,
                    json_path = excluded.json_path,
                    synthesis_model = excluded.synthesis_model,
                    report_sha256 = excluded.report_sha256
                """,
                (
                    report.report_id,
                    report.job_id,
                    report.overall_verdict,
                    report.model_dump_json(),
                    markdown_path,
                    json_path,
                    report.synthesis_model,
                    report.report_sha256,
                    report.generated_at,
                ),
            )

    def get_analysis_report(self, job_id: str) -> dict[str, Any] | None:
        """Fetch a persisted report summary and its local Markdown/JSON paths."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT report_id, job_id, overall_verdict, report_json,
                          markdown_path, json_path, synthesis_model, report_sha256, created_at
                   FROM analysis_reports WHERE job_id = ?""",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["report"] = json.loads(str(result.pop("report_json")))
            return result

    # --- Stage D6.3: Snapshot & Discovery Job Persistence ---

    def save_repository_snapshot(
        self,
        *,
        job_id: str,
        snapshot: RepositorySnapshot,
        _after_insert_hook: Callable[[sqlite3.Connection], None] | None = None,
    ) -> str:
        """
        Persist canonical deduplicated RepositorySnapshot and bind it strictly to job_id.

        Uses one atomic BEGIN IMMEDIATE transaction with active FK enforcement and rollback.
        Returns canonical persisted snapshot_id.
        """
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")

            job_row = conn.execute(
                "SELECT job_id, repo, resolved_commit_sha FROM analysis_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job_row is None:
                raise AnalysisJobNotFoundError(
                    f"Cannot persist snapshot for missing AnalysisJob {job_id!r}"
                )
            if (
                str(job_row["repo"]) != snapshot.repo
                or str(job_row["resolved_commit_sha"]) != snapshot.commit_sha
            ):
                raise ValueError(
                    f"Snapshot identity ({snapshot.repo}@{snapshot.commit_sha}) diverges from "
                    f"job ({job_row['repo']}@{job_row['resolved_commit_sha']})"
                )

            existing = conn.execute(
                """
                SELECT snapshot_id FROM repository_snapshots
                WHERE repo = ? AND commit_sha = ? AND snapshot_sha256 = ?
                """,
                (snapshot.repo, snapshot.commit_sha, snapshot.snapshot_sha256),
            ).fetchone()

            if existing is not None:
                canonical_snapshot_id = str(existing["snapshot_id"])
            else:
                canonical_snapshot_id = snapshot.snapshot_id
                conn.execute(
                    """
                    INSERT INTO repository_snapshots (
                        snapshot_id, job_id, repo, commit_sha, snapshot_sha256,
                        compressed_bytes, extracted_bytes, file_count, stripped_count,
                        sanitization_passed, manifest_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_snapshot_id,
                        job_id,
                        snapshot.repo,
                        snapshot.commit_sha,
                        snapshot.snapshot_sha256,
                        snapshot.compressed_bytes,
                        snapshot.extracted_bytes,
                        snapshot.file_count,
                        snapshot.stripped_count,
                        int(snapshot.sanitization_passed),
                        snapshot.manifest.to_canonical_json(),
                        snapshot.created_at,
                    ),
                )

            conn.execute(
                """
                INSERT INTO analysis_job_snapshots (
                    job_id, snapshot_id, repo, commit_sha, snapshot_sha256, linked_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    snapshot_id = excluded.snapshot_id,
                    repo = excluded.repo,
                    commit_sha = excluded.commit_sha,
                    snapshot_sha256 = excluded.snapshot_sha256,
                    linked_at = excluded.linked_at
                """,
                (
                    job_id,
                    canonical_snapshot_id,
                    snapshot.repo,
                    snapshot.commit_sha,
                    snapshot.snapshot_sha256,
                    snapshot.created_at,
                ),
            )
            conn.execute(
                """
                UPDATE analysis_jobs
                SET snapshot_id = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (canonical_snapshot_id, _utc_now_iso(), job_id),
            )

            if _after_insert_hook is not None:
                _after_insert_hook(conn)
            conn.execute("COMMIT")
            return canonical_snapshot_id
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def get_snapshot_for_job(self, job_id: str) -> dict[str, Any] | None:
        """Fetch persisted snapshot metadata & manifest strictly linked to job_id."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    l.job_id AS job_id,
                    s.snapshot_id AS snapshot_id,
                    s.repo AS repo,
                    s.commit_sha AS commit_sha,
                    s.snapshot_sha256 AS snapshot_sha256,
                    s.compressed_bytes AS compressed_bytes,
                    s.extracted_bytes AS extracted_bytes,
                    s.file_count AS file_count,
                    s.stripped_count AS stripped_count,
                    s.sanitization_passed AS sanitization_passed,
                    s.manifest_json AS manifest_json,
                    s.created_at AS created_at,
                    l.linked_at AS linked_at
                FROM analysis_job_snapshots l
                JOIN repository_snapshots s ON s.snapshot_id = l.snapshot_id
                WHERE l.job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            payload = dict(row)
            payload["sanitization_passed"] = bool(payload["sanitization_passed"])
            payload["manifest"] = json.loads(str(payload.pop("manifest_json")))
            return payload

    def get_snapshot_by_id(self, snapshot_id: str) -> dict[str, Any] | None:
        """Fetch canonical persisted snapshot metadata & manifest by snapshot_id."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM repository_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            if row is None:
                return None
            payload = dict(row)
            payload["sanitization_passed"] = bool(payload["sanitization_passed"])
            payload["manifest"] = json.loads(str(payload.pop("manifest_json")))
            return payload

    def save_job_discovery(
        self,
        *,
        job_id: str,
        snapshot_id: str,
        result: ProjectDiscoveryResult,
        expected_snapshot_sha256: str | None = None,
        _after_insert_hook: Callable[[sqlite3.Connection], None] | None = None,
    ) -> int:
        """
        Atomically persist Stage A discovery result linked to job_id and snapshot_id.

        Verifies job existence, strict job<->snapshot binding via analysis_job_snapshots,
        repository & commit SHA agreement across job/snapshot/result, and digest consistency
        inside BEGIN IMMEDIATE BEFORE any INSERT.
        """
        from repomind.snapshots.models import SnapshotPersistenceError

        commit_sha = result.commit_sha or ""
        if len(commit_sha) != 40:
            raise SnapshotPersistenceError(
                f"Discovery result missing immutable 40-hex commit_sha: {commit_sha!r}",
                error_code="COMMIT_SHA_MISMATCH",
            )

        primary_lang = result.languages[0].name if result.languages else ""
        profile = (
            result.architecture.recommended_profile
            if result.architecture
            else "generic"
        )
        layout = result.architecture.layout_type if result.architecture else "unknown"
        result_json = json.dumps(result.to_dict(), ensure_ascii=False)

        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")

            job_row = conn.execute(
                """
                SELECT job_id, repo, resolved_commit_sha, snapshot_id
                FROM analysis_jobs
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if job_row is None:
                raise AnalysisJobNotFoundError(
                    f"Cannot persist discovery for missing AnalysisJob {job_id!r}"
                )

            job_repo = str(job_row["repo"])
            job_commit = str(job_row["resolved_commit_sha"])
            job_snapshot_id = job_row["snapshot_id"]

            link_row = conn.execute(
                """
                SELECT
                    l.job_id AS link_job_id,
                    l.snapshot_id AS link_snapshot_id,
                    l.repo AS link_repo,
                    l.commit_sha AS link_commit_sha,
                    l.snapshot_sha256 AS link_sha256,
                    s.snapshot_id AS snap_id,
                    s.repo AS snap_repo,
                    s.commit_sha AS snap_commit_sha,
                    s.snapshot_sha256 AS snap_sha256,
                    s.sanitization_passed AS sanitization_passed
                FROM analysis_job_snapshots l
                JOIN repository_snapshots s ON s.snapshot_id = l.snapshot_id
                WHERE l.job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if link_row is None:
                raise SnapshotPersistenceError(
                    f"Job {job_id!r} has no bound snapshot in analysis_job_snapshots",
                    error_code="SNAPSHOT_NOT_FOUND",
                )
            if str(link_row["link_snapshot_id"]) != snapshot_id or (
                job_snapshot_id is not None and str(job_snapshot_id) != snapshot_id
            ):
                raise SnapshotPersistenceError(
                    f"Snapshot {snapshot_id!r} is not bound to job {job_id!r}",
                    error_code="SNAPSHOT_JOB_MISMATCH",
                )
            if not bool(link_row["sanitization_passed"]):
                raise SnapshotPersistenceError(
                    f"Bound snapshot {snapshot_id!r} failed sanitization",
                    error_code="DISCOVERY_UNSANITIZED_SNAPSHOT",
                )
            if (
                str(link_row["link_repo"]) != job_repo
                or str(link_row["snap_repo"]) != job_repo
            ):
                raise SnapshotPersistenceError(
                    f"Snapshot repo mismatch for job {job_id!r}: expected {job_repo!r}, "
                    f"got {link_row['snap_repo']!r}",
                    error_code="SNAPSHOT_REPO_MISMATCH",
                )
            if (
                str(link_row["link_commit_sha"]) != job_commit
                or str(link_row["snap_commit_sha"]) != job_commit
            ):
                raise SnapshotPersistenceError(
                    f"Snapshot commit SHA mismatch for job {job_id!r}",
                    error_code="COMMIT_SHA_MISMATCH",
                )
            link_sha = str(link_row["link_sha256"])
            snap_sha = str(link_row["snap_sha256"])
            if link_sha != snap_sha or len(snap_sha) != 64:
                raise SnapshotPersistenceError(
                    f"Persisted snapshot digest mismatch for job {job_id!r}",
                    error_code="SNAPSHOT_PERSISTENCE_MISMATCH",
                )
            if (
                expected_snapshot_sha256 is not None
                and expected_snapshot_sha256 != snap_sha
            ):
                raise SnapshotPersistenceError(
                    f"Expected snapshot digest {expected_snapshot_sha256!r} != {snap_sha!r}",
                    error_code="SNAPSHOT_PERSISTENCE_MISMATCH",
                )
            if result.repo != job_repo:
                raise SnapshotPersistenceError(
                    f"Discovery result repo {result.repo!r} != job repo {job_repo!r}",
                    error_code="DISCOVERY_REPO_MISMATCH",
                )
            if commit_sha != job_commit:
                raise SnapshotPersistenceError(
                    f"Discovery result commit {commit_sha!r} != job resolved commit {job_commit!r}",
                    error_code="COMMIT_SHA_MISMATCH",
                )

            cur = conn.execute(
                """
                INSERT INTO discovery_snapshots (
                    repo, branch, recommended_profile, layout_type,
                    primary_language, total_files, model_used, result_json, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.repo,
                    commit_sha,
                    profile,
                    layout,
                    primary_lang,
                    result.total_files,
                    result.model_used,
                    result_json,
                    result.discovered_at,
                ),
            )
            discovery_snapshot_id = int(cur.lastrowid or 0)

            conn.execute(
                """
                INSERT INTO analysis_job_discoveries (
                    job_id, discovery_snapshot_id, snapshot_id, repo, commit_sha, result_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    discovery_snapshot_id = excluded.discovery_snapshot_id,
                    snapshot_id = excluded.snapshot_id,
                    repo = excluded.repo,
                    commit_sha = excluded.commit_sha,
                    result_json = excluded.result_json,
                    created_at = excluded.created_at
                """,
                (
                    job_id,
                    discovery_snapshot_id,
                    snapshot_id,
                    result.repo,
                    commit_sha,
                    result_json,
                    result.discovered_at,
                ),
            )

            if _after_insert_hook is not None:
                _after_insert_hook(conn)
            conn.execute("COMMIT")
            return discovery_snapshot_id
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def get_discovery_for_job(self, job_id: str) -> dict[str, Any] | None:
        """Fetch persisted Stage A discovery record linked strictly to job_id."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT job_id, discovery_snapshot_id, snapshot_id, repo, commit_sha, result_json, created_at
                FROM analysis_job_discoveries
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            payload = dict(row)
            payload["result"] = json.loads(str(payload.pop("result_json")))
            return payload

    # --- Stage D6.5: Static Execution Batch Persistence & Freeze Checkpoint ---

    def save_static_execution_batch(
        self,
        *,
        job_id: str,
        executions: list[ToolExecution],
        evidence_items: list[EvidenceItem] | None = None,
        findings: list[Finding] | None = None,
        failures: list[ToolFailure] | None = None,
        _after_insert_hook: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        """Atomically persist complete static-phase execution batch into SQLite."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")

            job_row = conn.execute(
                "SELECT job_id FROM analysis_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job_row is None:
                raise ValueError(f"AnalysisJob {job_id!r} not found")

            # 1. Insert tool executions
            for exe in executions:
                if exe.job_id != job_id:
                    raise ValueError(
                        f"ToolExecution job_id {exe.job_id!r} != {job_id!r}"
                    )
                status_val = (
                    exe.execution_status.value
                    if hasattr(exe.execution_status, "value")
                    else str(exe.execution_status)
                )
                outcome_val = (
                    exe.analysis_outcome.value
                    if hasattr(exe.analysis_outcome, "value")
                    else str(exe.analysis_outcome)
                )
                conn.execute(
                    """
                    INSERT INTO tool_executions (
                        execution_id, job_id, tool_id, tool_version, phase,
                        execution_status, analysis_outcome, exit_code, duration_ms,
                        stdout_truncated, stderr_truncated, artifact_path, artifact_sha256,
                        execution_metadata_json, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(execution_id) DO UPDATE SET
                        execution_status = excluded.execution_status,
                        analysis_outcome = excluded.analysis_outcome,
                        exit_code = excluded.exit_code,
                        duration_ms = excluded.duration_ms,
                        stdout_truncated = excluded.stdout_truncated,
                        stderr_truncated = excluded.stderr_truncated,
                        artifact_path = excluded.artifact_path,
                        artifact_sha256 = excluded.artifact_sha256,
                        execution_metadata_json = excluded.execution_metadata_json,
                        started_at = excluded.started_at,
                        finished_at = excluded.finished_at
                    """,
                    (
                        exe.execution_id,
                        exe.job_id,
                        exe.tool_id,
                        exe.tool_version,
                        exe.phase,
                        status_val,
                        outcome_val,
                        exe.exit_code,
                        exe.duration_ms,
                        1 if exe.stdout_truncated else 0,
                        1 if exe.stderr_truncated else 0,
                        exe.artifact_path,
                        exe.artifact_sha256,
                        json.dumps(exe.execution_metadata, ensure_ascii=False, sort_keys=True),
                        exe.started_at,
                        exe.finished_at,
                    ),
                )

            # 2. Insert pipeline evidence items
            if evidence_items:
                for ev in evidence_items:
                    if ev.job_id != job_id:
                        raise ValueError(
                            f"EvidenceItem job_id {ev.job_id!r} != {job_id!r}"
                        )
                    conn.execute(
                        """
                        INSERT INTO pipeline_evidence_items (
                            evidence_id, job_id, execution_id, tool_id, file_path,
                            line_start, line_end, raw_ref, normalized_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(evidence_id) DO UPDATE SET
                            execution_id = excluded.execution_id,
                            tool_id = excluded.tool_id,
                            file_path = excluded.file_path,
                            line_start = excluded.line_start,
                            line_end = excluded.line_end,
                            raw_ref = excluded.raw_ref,
                            normalized_json = excluded.normalized_json,
                            created_at = excluded.created_at
                        """,
                        (
                            ev.evidence_id,
                            ev.job_id,
                            ev.execution_id,
                            ev.tool_id,
                            ev.file_path,
                            ev.line_start,
                            ev.line_end,
                            ev.raw_ref,
                            json.dumps(
                                {
                                    "excerpt": ev.normalized_excerpt,
                                    "source_commit_sha": ev.source_commit_sha,
                                    "source_artifact_sha256": ev.source_artifact_sha256,
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            ev.created_at,
                        ),
                    )

            # 3. Insert findings
            if findings:
                for f in findings:
                    if f.job_id != job_id:
                        raise ValueError(f"Finding job_id {f.job_id!r} != {job_id!r}")
                    epistemic_val = (
                        f.epistemic_status.value
                        if hasattr(f.epistemic_status, "value")
                        else str(f.epistemic_status)
                    )
                    conn.execute(
                        """
                        INSERT INTO findings (
                            finding_id, job_id, evidence_id, category, severity,
                            confidence, epistemic_status, title, description,
                            file_path, line_start, line_end, rule_id,
                            finding_fingerprint, finding_instance_id,
                            source_severity, source_commit_sha, source_artifact_sha256,
                            created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(finding_id) DO UPDATE SET
                            evidence_id = excluded.evidence_id,
                            category = excluded.category,
                            severity = excluded.severity,
                            confidence = excluded.confidence,
                            epistemic_status = excluded.epistemic_status,
                            title = excluded.title,
                            description = excluded.description,
                            file_path = excluded.file_path,
                            line_start = excluded.line_start,
                            line_end = excluded.line_end,
                            rule_id = excluded.rule_id,
                            finding_fingerprint = excluded.finding_fingerprint,
                            finding_instance_id = excluded.finding_instance_id,
                            source_severity = excluded.source_severity,
                            source_commit_sha = excluded.source_commit_sha,
                            source_artifact_sha256 = excluded.source_artifact_sha256,
                            created_at = excluded.created_at
                        """,
                        (
                            f.finding_id,
                            f.job_id,
                            f.evidence_id,
                            f.category,
                            f.severity,
                            f.confidence,
                            epistemic_val,
                            f.title,
                            f.description,
                            f.file_path,
                            f.line_start,
                            f.line_end,
                            f.rule_id,
                            f.finding_fingerprint,
                            f.finding_instance_id,
                            f.source_severity,
                            f.source_commit_sha,
                            f.source_artifact_sha256,
                            f.created_at,
                        ),
                    )

            # 4. Insert tool failures
            if failures:
                for fl in failures:
                    if fl.job_id != job_id:
                        raise ValueError(
                            f"ToolFailure job_id {fl.job_id!r} != {job_id!r}"
                        )
                    status_val = (
                        fl.execution_status.value
                        if hasattr(fl.execution_status, "value")
                        else str(fl.execution_status)
                    )
                    outcome_val = (
                        fl.analysis_outcome.value
                        if hasattr(fl.analysis_outcome, "value")
                        else str(fl.analysis_outcome)
                    )
                    epistemic_val = (
                        fl.epistemic_status.value
                        if hasattr(fl.epistemic_status, "value")
                        else str(fl.epistemic_status)
                    )
                    conn.execute(
                        """
                        INSERT INTO tool_failures (
                            failure_id, job_id, execution_id, tool_id, phase,
                            execution_status, analysis_outcome, exit_code,
                            epistemic_status, failure_reason, counts_as_clean, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(failure_id) DO UPDATE SET
                            execution_status = excluded.execution_status,
                            analysis_outcome = excluded.analysis_outcome,
                            exit_code = excluded.exit_code,
                            epistemic_status = excluded.epistemic_status,
                            failure_reason = excluded.failure_reason,
                            counts_as_clean = excluded.counts_as_clean,
                            created_at = excluded.created_at
                        """,
                        (
                            fl.failure_id,
                            fl.job_id,
                            fl.execution_id,
                            fl.tool_id,
                            fl.phase,
                            status_val,
                            outcome_val,
                            fl.exit_code,
                            epistemic_val,
                            fl.failure_reason,
                            0,
                            fl.created_at,
                        ),
                    )

            if _after_insert_hook is not None:
                _after_insert_hook(conn)

            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def list_tool_executions(
        self, job_id: str, phase: str | None = None
    ) -> list[ToolExecution]:
        """Fetch persisted ToolExecution records for job_id, ordered by insertion."""
        from repomind.pipeline.models import ToolExecution

        with self._connect() as conn:
            if phase:
                rows = conn.execute(
                    """
                    SELECT execution_id, job_id, tool_id, tool_version, phase,
                           execution_status, analysis_outcome, exit_code, duration_ms,
                           stdout_truncated, stderr_truncated, artifact_path, artifact_sha256,
                           execution_metadata_json, started_at, finished_at
                    FROM tool_executions
                    WHERE job_id = ? AND phase = ?
                    ORDER BY rowid ASC
                    """,
                    (job_id, phase),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT execution_id, job_id, tool_id, tool_version, phase,
                           execution_status, analysis_outcome, exit_code, duration_ms,
                           stdout_truncated, stderr_truncated, artifact_path, artifact_sha256,
                           execution_metadata_json, started_at, finished_at
                    FROM tool_executions
                    WHERE job_id = ?
                    ORDER BY rowid ASC
                    """,
                    (job_id,),
                ).fetchall()

            result: list[ToolExecution] = []
            for r in rows:
                data = dict(r)
                data["stdout_truncated"] = bool(data["stdout_truncated"])
                data["stderr_truncated"] = bool(data["stderr_truncated"])
                try:
                    data["execution_metadata"] = json.loads(
                        data.pop("execution_metadata_json") or "{}"
                    )
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        "Stored tool execution metadata is malformed"
                    ) from exc
                result.append(ToolExecution.model_validate(data))
            return result

    def list_pipeline_evidence_items(self, job_id: str) -> list[EvidenceItem]:
        """Fetch persisted EvidenceItem records for job_id, ordered by insertion."""
        from repomind.pipeline.models import EvidenceItem

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT evidence_id, job_id, execution_id, tool_id, file_path,
                       line_start, line_end, raw_ref, normalized_json, created_at
                FROM pipeline_evidence_items
                WHERE job_id = ?
                ORDER BY rowid ASC
                """,
                (job_id,),
            ).fetchall()

            result: list[EvidenceItem] = []
            for r in rows:
                data = dict(r)
                raw_normalized = data.pop("normalized_json")
                try:
                    normalized = json.loads(raw_normalized)
                except (json.JSONDecodeError, TypeError):
                    normalized = raw_normalized
                if isinstance(normalized, dict):
                    data["normalized_excerpt"] = normalized.get("excerpt", "")
                    data["source_commit_sha"] = normalized.get("source_commit_sha", "")
                    data["source_artifact_sha256"] = normalized.get(
                        "source_artifact_sha256", ""
                    )
                else:
                    data["normalized_excerpt"] = normalized
                result.append(EvidenceItem.model_validate(data))
            return result

    def list_findings(self, job_id: str) -> list[Finding]:
        """Fetch persisted Finding records for job_id, ordered by insertion."""
        from repomind.pipeline.models import Finding

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT f.finding_id, f.job_id, f.evidence_id, f.category, f.severity,
                       f.confidence, f.epistemic_status, f.title, f.description,
                       f.file_path, f.line_start, f.line_end, f.rule_id,
                       f.finding_fingerprint, f.finding_instance_id,
                       f.source_severity, f.source_commit_sha,
                       f.source_artifact_sha256, f.created_at,
                       e.tool_id
                FROM findings f
                JOIN pipeline_evidence_items e ON f.evidence_id = e.evidence_id
                WHERE f.job_id = ?
                ORDER BY f.rowid ASC
                """,
                (job_id,),
            ).fetchall()
            return [Finding.model_validate(dict(r)) for r in rows]

    def list_tool_failures(
        self, job_id: str, phase: str | None = None
    ) -> list[ToolFailure]:
        """Fetch persisted ToolFailure records for job_id, ordered by insertion."""
        from repomind.pipeline.models import ToolFailure

        with self._connect() as conn:
            if phase:
                rows = conn.execute(
                    """
                    SELECT failure_id, job_id, execution_id, tool_id, phase,
                           execution_status, analysis_outcome, exit_code,
                           epistemic_status, failure_reason, counts_as_clean, created_at
                    FROM tool_failures
                    WHERE job_id = ? AND phase = ?
                    ORDER BY rowid ASC
                    """,
                    (job_id, phase),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT failure_id, job_id, execution_id, tool_id, phase,
                           execution_status, analysis_outcome, exit_code,
                           epistemic_status, failure_reason, counts_as_clean, created_at
                    FROM tool_failures
                    WHERE job_id = ?
                    ORDER BY rowid ASC
                    """,
                    (job_id,),
                ).fetchall()

            result: list[ToolFailure] = []
            for r in rows:
                data = dict(r)
                data["counts_as_clean"] = bool(data["counts_as_clean"])
                result.append(ToolFailure.model_validate(data))
            return result

    def save_test_execution_batch(
        self,
        *,
        job_id: str,
        executions: list[ToolExecution],
        test_executions: list[TestExecution] | None = None,
        evidence_items: list[EvidenceItem] | None = None,
        findings: list[Finding] | None = None,
        failures: list[ToolFailure] | None = None,
        _after_insert_hook: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        """Atomically persist test-phase execution batch into SQLite."""
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("BEGIN IMMEDIATE")

            job_row = conn.execute(
                "SELECT job_id FROM analysis_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job_row is None:
                raise ValueError(f"AnalysisJob {job_id!r} not found")

            # 1. Insert tool executions
            for exe in executions:
                if exe.job_id != job_id:
                    raise ValueError(
                        f"ToolExecution job_id {exe.job_id!r} != {job_id!r}"
                    )
                status_val = (
                    exe.execution_status.value
                    if hasattr(exe.execution_status, "value")
                    else str(exe.execution_status)
                )
                outcome_val = (
                    exe.analysis_outcome.value
                    if hasattr(exe.analysis_outcome, "value")
                    else str(exe.analysis_outcome)
                )
                conn.execute(
                    """
                    INSERT INTO tool_executions (
                        execution_id, job_id, tool_id, tool_version, phase,
                        execution_status, analysis_outcome, exit_code, duration_ms,
                        stdout_truncated, stderr_truncated, artifact_path, artifact_sha256,
                        execution_metadata_json, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(execution_id) DO UPDATE SET
                        execution_status = excluded.execution_status,
                        analysis_outcome = excluded.analysis_outcome,
                        exit_code = excluded.exit_code,
                        duration_ms = excluded.duration_ms,
                        stdout_truncated = excluded.stdout_truncated,
                        stderr_truncated = excluded.stderr_truncated,
                        artifact_path = excluded.artifact_path,
                        artifact_sha256 = excluded.artifact_sha256,
                        execution_metadata_json = excluded.execution_metadata_json,
                        started_at = excluded.started_at,
                        finished_at = excluded.finished_at
                    """,
                    (
                        exe.execution_id,
                        exe.job_id,
                        exe.tool_id,
                        exe.tool_version,
                        exe.phase,
                        status_val,
                        outcome_val,
                        exe.exit_code,
                        exe.duration_ms,
                        1 if exe.stdout_truncated else 0,
                        1 if exe.stderr_truncated else 0,
                        exe.artifact_path,
                        exe.artifact_sha256,
                        json.dumps(exe.execution_metadata, ensure_ascii=False, sort_keys=True),
                        exe.started_at,
                        exe.finished_at,
                    ),
                )

            # 2. Insert test executions
            if test_executions:
                for te in test_executions:
                    if te.job_id != job_id:
                        raise ValueError(
                            f"TestExecution job_id {te.job_id!r} != {job_id!r}"
                        )
                    status_val = (
                        te.execution_status.value
                        if hasattr(te.execution_status, "value")
                        else str(te.execution_status)
                    )
                    outcome_val = (
                        te.analysis_outcome.value
                        if hasattr(te.analysis_outcome, "value")
                        else str(te.analysis_outcome)
                    )
                    conn.execute(
                        """
                        INSERT INTO test_executions (
                            test_execution_id, job_id, execution_id, tool_id, tool_version,
                            worker_name, resolved_commit_sha, execution_status, analysis_outcome,
                            exit_code, tests_total, tests_passed, tests_failed, tests_skipped,
                            tests_errors, duration_ms, stdout_truncated, stderr_truncated,
                            artifact_path, artifact_sha256, resource_limits_json, test_summary,
                            started_at, finished_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(test_execution_id) DO UPDATE SET
                            execution_status = excluded.execution_status,
                            analysis_outcome = excluded.analysis_outcome,
                            exit_code = excluded.exit_code,
                            tests_total = excluded.tests_total,
                            tests_passed = excluded.tests_passed,
                            tests_failed = excluded.tests_failed,
                            tests_skipped = excluded.tests_skipped,
                            tests_errors = excluded.tests_errors,
                            duration_ms = excluded.duration_ms,
                            stdout_truncated = excluded.stdout_truncated,
                            stderr_truncated = excluded.stderr_truncated,
                            artifact_path = excluded.artifact_path,
                            artifact_sha256 = excluded.artifact_sha256,
                            resource_limits_json = excluded.resource_limits_json,
                            test_summary = excluded.test_summary,
                            started_at = excluded.started_at,
                            finished_at = excluded.finished_at
                        """,
                        (
                            te.test_execution_id,
                            te.job_id,
                            te.execution_id,
                            te.tool_id,
                            te.tool_version,
                            te.worker_name,
                            te.resolved_commit_sha,
                            status_val,
                            outcome_val,
                            te.exit_code,
                            te.tests_total,
                            te.tests_passed,
                            te.tests_failed,
                            te.tests_skipped,
                            te.tests_errors,
                            te.duration_ms,
                            1 if te.stdout_truncated else 0,
                            1 if te.stderr_truncated else 0,
                            te.artifact_path,
                            te.artifact_sha256,
                            json.dumps(te.resource_limits_applied),
                            te.test_summary,
                            te.started_at,
                            te.finished_at,
                        ),
                    )

            # 3. Insert pipeline evidence items
            if evidence_items:
                for ev in evidence_items:
                    if ev.job_id != job_id:
                        raise ValueError(
                            f"EvidenceItem job_id {ev.job_id!r} != {job_id!r}"
                        )
                    conn.execute(
                        """
                        INSERT INTO pipeline_evidence_items (
                            evidence_id, job_id, execution_id, tool_id, file_path,
                            line_start, line_end, raw_ref, normalized_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(evidence_id) DO UPDATE SET
                            execution_id = excluded.execution_id,
                            tool_id = excluded.tool_id,
                            file_path = excluded.file_path,
                            line_start = excluded.line_start,
                            line_end = excluded.line_end,
                            raw_ref = excluded.raw_ref,
                            normalized_json = excluded.normalized_json,
                            created_at = excluded.created_at
                        """,
                        (
                            ev.evidence_id,
                            ev.job_id,
                            ev.execution_id,
                            ev.tool_id,
                            ev.file_path,
                            ev.line_start,
                            ev.line_end,
                            ev.raw_ref,
                            json.dumps(
                                {
                                    "excerpt": ev.normalized_excerpt,
                                    "source_commit_sha": ev.source_commit_sha,
                                    "source_artifact_sha256": ev.source_artifact_sha256,
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            ev.created_at,
                        ),
                    )

            # 4. Insert findings
            if findings:
                for f in findings:
                    if f.job_id != job_id:
                        raise ValueError(f"Finding job_id {f.job_id!r} != {job_id!r}")
                    epistemic_val = (
                        f.epistemic_status.value
                        if hasattr(f.epistemic_status, "value")
                        else str(f.epistemic_status)
                    )
                    conn.execute(
                        """
                        INSERT INTO findings (
                            finding_id, job_id, evidence_id, category, severity,
                            confidence, epistemic_status, title, description,
                            file_path, line_start, line_end, rule_id,
                            finding_fingerprint, finding_instance_id,
                            source_severity, source_commit_sha, source_artifact_sha256,
                            created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(finding_id) DO UPDATE SET
                            evidence_id = excluded.evidence_id,
                            category = excluded.category,
                            severity = excluded.severity,
                            confidence = excluded.confidence,
                            epistemic_status = excluded.epistemic_status,
                            title = excluded.title,
                            description = excluded.description,
                            file_path = excluded.file_path,
                            line_start = excluded.line_start,
                            line_end = excluded.line_end,
                            rule_id = excluded.rule_id,
                            finding_fingerprint = excluded.finding_fingerprint,
                            finding_instance_id = excluded.finding_instance_id,
                            source_severity = excluded.source_severity,
                            source_commit_sha = excluded.source_commit_sha,
                            source_artifact_sha256 = excluded.source_artifact_sha256,
                            created_at = excluded.created_at
                        """,
                        (
                            f.finding_id,
                            f.job_id,
                            f.evidence_id,
                            f.category,
                            f.severity,
                            f.confidence,
                            epistemic_val,
                            f.title,
                            f.description,
                            f.file_path,
                            f.line_start,
                            f.line_end,
                            f.rule_id,
                            f.finding_fingerprint,
                            f.finding_instance_id,
                            f.source_severity,
                            f.source_commit_sha,
                            f.source_artifact_sha256,
                            f.created_at,
                        ),
                    )

            # 5. Insert tool failures
            if failures:
                for fl in failures:
                    if fl.job_id != job_id:
                        raise ValueError(
                            f"ToolFailure job_id {fl.job_id!r} != {job_id!r}"
                        )
                    status_val = (
                        fl.execution_status.value
                        if hasattr(fl.execution_status, "value")
                        else str(fl.execution_status)
                    )
                    outcome_val = (
                        fl.analysis_outcome.value
                        if hasattr(fl.analysis_outcome, "value")
                        else str(fl.analysis_outcome)
                    )
                    epistemic_val = (
                        fl.epistemic_status.value
                        if hasattr(fl.epistemic_status, "value")
                        else str(fl.epistemic_status)
                    )
                    conn.execute(
                        """
                        INSERT INTO tool_failures (
                            failure_id, job_id, execution_id, tool_id, phase,
                            execution_status, analysis_outcome, exit_code,
                            epistemic_status, failure_reason, counts_as_clean, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(failure_id) DO UPDATE SET
                            execution_status = excluded.execution_status,
                            analysis_outcome = excluded.analysis_outcome,
                            exit_code = excluded.exit_code,
                            epistemic_status = excluded.epistemic_status,
                            failure_reason = excluded.failure_reason,
                            counts_as_clean = excluded.counts_as_clean,
                            created_at = excluded.created_at
                        """,
                        (
                            fl.failure_id,
                            fl.job_id,
                            fl.execution_id,
                            fl.tool_id,
                            fl.phase,
                            status_val,
                            outcome_val,
                            fl.exit_code,
                            epistemic_val,
                            fl.failure_reason,
                            0,
                            fl.created_at,
                        ),
                    )

            if _after_insert_hook is not None:
                _after_insert_hook(conn)

            conn.execute("COMMIT")
        except Exception:
            _rollback_after_failure(conn)
            raise
        finally:
            conn.close()

    def list_test_executions(self, job_id: str) -> list[TestExecution]:
        """Fetch persisted TestExecution records for job_id, ordered by insertion."""
        from repomind.pipeline.models import TestExecution

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT test_execution_id, job_id, execution_id, tool_id, tool_version,
                       worker_name, resolved_commit_sha, execution_status, analysis_outcome,
                       exit_code, tests_total, tests_passed, tests_failed, tests_skipped,
                       tests_errors, duration_ms, stdout_truncated, stderr_truncated,
                       artifact_path, artifact_sha256, resource_limits_json, test_summary,
                       started_at, finished_at
                FROM test_executions
                WHERE job_id = ?
                ORDER BY rowid ASC
                """,
                (job_id,),
            ).fetchall()

            result: list[TestExecution] = []
            for r in rows:
                data = dict(r)
                data["stdout_truncated"] = bool(data["stdout_truncated"])
                data["stderr_truncated"] = bool(data["stderr_truncated"])
                raw_limits = data.pop("resource_limits_json", "{}")
                data["resource_limits_applied"] = (
                    json.loads(raw_limits) if raw_limits else {}
                )
                result.append(TestExecution.model_validate(data))
            return result
