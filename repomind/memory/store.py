"""SQLite memory store for RepoMind discovery snapshots (coexists with cs2_agent tables)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from repomind.core.config import settings
from repomind.discovery.models import ProjectDiscoveryResult


class MemoryStore:
    """Lightweight SQLite store for RepoMind discovery snapshots."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = Path(db_path or settings.database_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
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
                """
            )

    def save_discovery(self, result: ProjectDiscoveryResult) -> int:
        """Persist a ProjectDiscoveryResult snapshot and return its row ID."""
        primary_lang = result.languages[0].name if result.languages else ""
        profile = result.architecture.recommended_profile if result.architecture else "generic"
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
            return int(cur.lastrowid)

    def list_discoveries(self, repo: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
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
            row = conn.execute("SELECT * FROM sandbox_jobs WHERE job_id = ?", (job_id,)).fetchone()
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
            row = conn.execute("SELECT * FROM sandbox_jobs WHERE job_id = ?", (job_id,)).fetchone()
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

    def acquire_worker_lock(self, owner_id: str, ttl_seconds: float, now_ts: float | None = None) -> bool:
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
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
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
