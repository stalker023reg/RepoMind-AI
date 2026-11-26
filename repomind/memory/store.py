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
