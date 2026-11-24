"""SQLite Memory Store for CS2 Intelligence Agent."""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from cs2_agent.agent.evidence import EvidenceDossier, EvidenceItem
from cs2_agent.core.config import settings
from cs2_agent.core.logging import get_logger

logger = get_logger("memory")


class MemoryStore:
    """Local SQLite-backed persistent memory for investigations and findings."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or settings.database_path
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._init_schema()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        """Create tables if not existing."""
        with self._get_connection() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS investigations (
                    sha TEXT PRIMARY KEY,
                    commit_date TEXT,
                    patch_version TEXT,
                    client_version TEXT,
                    server_version TEXT,
                    summary TEXT,
                    model_used TEXT,
                    total_evidence_count INTEGER,
                    dossier_json TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS evidence_items (
                    evidence_hash TEXT PRIMARY KEY,
                    commit_sha TEXT,
                    category TEXT,
                    severity TEXT,
                    file_path TEXT,
                    finding TEXT,
                    impact_description TEXT,
                    diff_snippet TEXT,
                    FOREIGN KEY(commit_sha) REFERENCES investigations(sha)
                );

                CREATE TABLE IF NOT EXISTS compatibility_audits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    commit_sha TEXT,
                    bot_repo TEXT,
                    status TEXT,
                    breaking_issues TEXT,
                    patch_content TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)

    def save_dossier(self, dossier: EvidenceDossier) -> None:
        """Persist an investigation dossier and its individual evidence items."""
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO investigations (
                    sha, commit_date, patch_version, client_version, server_version,
                    summary, model_used, total_evidence_count, dossier_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dossier.commit_sha,
                    dossier.commit_date,
                    dossier.patch_version,
                    dossier.client_version,
                    dossier.server_version,
                    dossier.ai_summary,
                    dossier.model_used,
                    len(dossier.items),
                    json.dumps({
                        "commit_sha": dossier.commit_sha,
                        "patch_version": dossier.patch_version,
                        "items_count": len(dossier.items),
                    }),
                ),
            )

            for item in dossier.items:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO evidence_items (
                        evidence_hash, commit_sha, category, severity,
                        file_path, finding, impact_description, diff_snippet
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.evidence_hash,
                        item.commit_sha,
                        item.category.value,
                        item.severity.value,
                        item.file_path,
                        item.finding,
                        item.impact_description,
                        item.diff_snippet[:1000],
                    ),
                )
        logger.info("dossier_persisted", sha=dossier.commit_sha, evidence_count=len(dossier.items))

    def get_investigation(self, sha: str) -> dict[str, Any] | None:
        """Retrieve stored investigation by commit SHA."""
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM investigations WHERE sha = ?", (sha,)).fetchone()
            if not row:
                return None
            return dict(row)
