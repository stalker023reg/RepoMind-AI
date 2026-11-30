"""Stage D6.2.1 SQLite migrations, atomic intake, rowcount, foreign keys, CASCADE & CHECK tests."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from repomind.jobs import (
    AnalysisJob,
    AnalysisJobRequest,
    JobIntakeService,
    JobStatus,
    TaskConfig,
    TaskProfile,
)
from repomind.memory.store import AnalysisJobNotFoundError, MemoryStore

SHA_A = "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a"
TS = "2026-11-27T18:00:00+00:00"


class _StubRefResolver:
    def __init__(self, sha: str = SHA_A) -> None:
        self.sha = sha

    async def resolve_commit_sha(self, repo: str, requested_ref: str) -> str:
        return self.sha


def test_sqlite_migrations_preserve_pre_d6_and_cs2_tables(tmp_path) -> None:
    db_path = tmp_path / "legacy_and_d6.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE cs2_agent_events (id INTEGER PRIMARY KEY, event TEXT NOT NULL);
            INSERT INTO cs2_agent_events (event) VALUES ('existing_cs2_row');
            CREATE TABLE discovery_snapshots (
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
            INSERT INTO discovery_snapshots (
                repo, branch, recommended_profile, layout_type, primary_language,
                total_files, model_used, result_json, discovered_at
            ) VALUES ('o/r', 'main', 'python', 'single', 'Python', 10, 'none', '{}', '2026-11-26T00:00:00Z');
            """
        )

    expected_migrations = [
        "v1_pre_d6_baseline",
        "v2_d6_pipeline_tables",
        "v3_d6_3_snapshot_and_discovery",
        "v4_execution_metadata",
        "v5_finding_provenance",
        "v6_remote_recovery",
        "v7_finding_identity",
    ]
    store = MemoryStore(db_path=str(db_path))
    assert store.list_schema_migrations() == expected_migrations
    assert len(store.list_discoveries("o/r")) == 1

    store2 = MemoryStore(db_path=str(db_path))
    assert store2.list_schema_migrations() == expected_migrations
    with store2._connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert [tuple(r) for r in conn.execute("SELECT event FROM cs2_agent_events").fetchall()] == [
            ("existing_cs2_row",)
        ]


def test_medium03_foreign_keys_check_constraint_and_cascade(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "fk_check.db"))
    req = AnalysisJobRequest(requested_url="pallets/click", user_instructions="fk-check")
    key = req.compute_idempotency_key(SHA_A)
    job = store.create_or_get_analysis_job_atomic(
        request=req,
        resolved_commit_sha=SHA_A,
        idempotency_key=key,
        force=False,
        now_iso=TS,
    ).job

    with store._connect() as conn:
        # 1. Verify PRAGMA foreign_keys is enabled on every MemoryStore._connect()
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

        # 2. Seed valid chain: analysis_jobs (created above) -> tool_executions -> pipeline_evidence_items
        conn.execute(
            """
            INSERT INTO tool_executions (
                execution_id, job_id, tool_id, tool_version, phase,
                execution_status, analysis_outcome, exit_code, duration_ms,
                started_at, finished_at
            ) VALUES ('exec_1', ?, 'python.ruff', '0.15.20', 'static', 'COMPLETED', 'FINDINGS', 1, 100, ?, ?)
            """,
            (job.job_id, TS, TS),
        )
        conn.execute(
            """
            INSERT INTO pipeline_evidence_items (
                evidence_id, job_id, execution_id, tool_id, file_path,
                line_start, line_end, raw_ref, normalized_json, created_at
            ) VALUES ('ev_1', ?, 'exec_1', 'python.ruff', 'src/app.py', 1, 1, 'ref#0', '{}', ?)
            """,
            (job.job_id, TS),
        )

        # 3. Valid finding succeeds
        conn.execute(
            """
            INSERT INTO findings (
                finding_id, job_id, evidence_id, category, severity, confidence,
                epistemic_status, title, description, file_path, rule_id, created_at
            ) VALUES ('f_ok', ?, 'ev_1', 'lint', 'LOW', 'HIGH', 'CONFIRMED_FINDING', 't', 'd', 'src/app.py', 'F401', ?)
            """,
            (job.job_id, TS),
        )

        # 4. CHECK constraint rejects TOOL_FAILURE inside findings even with valid job_id & evidence_id
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute(
                """
                INSERT INTO findings (
                    finding_id, job_id, evidence_id, category, severity, confidence,
                    epistemic_status, title, description, file_path, rule_id, created_at
                ) VALUES ('f_bad_check', ?, 'ev_1', 'sec', 'HIGH', 'HIGH', 'TOOL_FAILURE', 't', 'd', 'src/app.py', 'R', ?)
                """,
                (job.job_id, TS),
            )

        # 5. FOREIGN KEY rejects missing job_id and missing evidence_id
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
            conn.execute(
                """
                INSERT INTO findings (
                    finding_id, job_id, evidence_id, category, severity, confidence,
                    epistemic_status, title, description, file_path, rule_id, created_at
                ) VALUES ('f_bad_job', 'nonexistent_job', 'ev_1', 'lint', 'LOW', 'HIGH', 'CONFIRMED_FINDING', 't', 'd', 'src/app.py', 'F401', ?)
                """,
                (TS,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
            conn.execute(
                """
                INSERT INTO findings (
                    finding_id, job_id, evidence_id, category, severity, confidence,
                    epistemic_status, title, description, file_path, rule_id, created_at
                ) VALUES ('f_bad_ev', ?, 'nonexistent_ev', 'lint', 'LOW', 'HIGH', 'CONFIRMED_FINDING', 't', 'd', 'src/app.py', 'F401', ?)
                """,
                (job.job_id, TS),
            )

        # 6. Insert ToolFailure into tool_failures cleanly, then verify ON DELETE CASCADE from analysis_jobs
        conn.execute(
            """
            INSERT INTO tool_failures (
                failure_id, job_id, execution_id, tool_id, phase,
                execution_status, analysis_outcome, exit_code, epistemic_status,
                failure_reason, counts_as_clean, created_at
            ) VALUES ('tf_1', ?, 'exec_1', 'python.ruff', 'static', 'TIMED_OUT', 'INCONCLUSIVE', 124, 'INCONCLUSIVE', 'timeout', 0, ?)
            """,
            (job.job_id, TS),
        )
        conn.execute("DELETE FROM analysis_jobs WHERE job_id = ?", (job.job_id,))
        assert conn.execute("SELECT COUNT(*) FROM tool_executions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM pipeline_evidence_items").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tool_failures").fetchone()[0] == 0


def test_medium02_update_analysis_job_raises_on_missing_row(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "missing_update.db"))
    req = AnalysisJobRequest(requested_url="pallets/click")
    missing_job = AnalysisJob(
        job_id="missing12345",
        worker_name="repomind-worker-missing12345",
        repo="pallets/click",
        requested_ref="main",
        resolved_commit_sha=SHA_A,
        task_profile=TaskProfile.FULL_AUDIT,
        task_config=TaskConfig(),
        idempotency_key=req.compute_idempotency_key(SHA_A),
        status=JobStatus.FAILED,
        created_at=TS,
        updated_at=TS,
    )
    with pytest.raises(AnalysisJobNotFoundError, match="not found"):
        store.update_analysis_job(missing_job)


@pytest.mark.asyncio
async def test_force_false_priority_active_completed_and_failed_history(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "prio.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    req = AnalysisJobRequest(requested_url="pallets/click", user_instructions="prio-test")
    key = req.compute_idempotency_key(SHA_A)

    s1 = store.create_or_get_analysis_job_atomic(
        request=req,
        resolved_commit_sha=SHA_A,
        idempotency_key=key,
        force=False,
        now_iso="2026-11-27T10:00:00+00:00",
    )
    store.update_analysis_job(
        s1.job.model_copy(
            update={"status": JobStatus.FAILED, "finished_at": "2026-11-27T10:01:00+00:00"}
        )
    )
    s2 = await intake.submit(req, force=False)
    assert s2.created_new is True
    assert s2.outcome == "CREATED"
    assert s2.job.job_id != s1.job.job_id

    store.update_analysis_job(
        s2.job.model_copy(
            update={"status": JobStatus.CANCELLED, "finished_at": "2026-11-27T10:02:00+00:00"}
        )
    )

    comp_old = store.create_or_get_analysis_job_atomic(
        request=req,
        resolved_commit_sha=SHA_A,
        idempotency_key=key,
        force=True,
        now_iso="2026-11-27T10:05:00+00:00",
    ).job
    store.update_analysis_job(
        comp_old.model_copy(
            update={
                "status": JobStatus.COMPLETED,
                "finished_at": "2026-11-27T10:06:00+00:00",
                "overall_verdict": "COMPLETED",
            }
        )
    )

    comp_new = store.create_or_get_analysis_job_atomic(
        request=req,
        resolved_commit_sha=SHA_A,
        idempotency_key=key,
        force=True,
        now_iso="2026-11-27T10:07:00+00:00",
    ).job
    store.update_analysis_job(
        comp_new.model_copy(
            update={
                "status": JobStatus.COMPLETED_WITH_WARNINGS,
                "finished_at": "2026-11-27T10:09:00+00:00",
                "overall_verdict": "COMPLETED_WITH_WARNINGS",
            }
        )
    )

    cached = await intake.submit(req, force=False)
    assert cached.created_new is False
    assert cached.outcome == "CACHED_COMPLETED"
    assert cached.job.job_id == comp_new.job_id
    assert cached.cached_result is not None
    assert cached.cached_result.overall_verdict == "COMPLETED_WITH_WARNINGS"

    act_1 = store.create_or_get_analysis_job_atomic(
        request=req,
        resolved_commit_sha=SHA_A,
        idempotency_key=key,
        force=True,
        now_iso="2026-11-27T10:10:00+00:00",
    ).job
    act_2 = store.create_or_get_analysis_job_atomic(
        request=req,
        resolved_commit_sha=SHA_A,
        idempotency_key=key,
        force=True,
        now_iso="2026-11-27T10:11:00+00:00",
    ).job
    assert act_1.job_id != act_2.job_id

    dup = await intake.submit(req, force=False)
    assert dup.created_new is False
    assert dup.outcome == "DUPLICATE_IN_FLIGHT"
    assert dup.job.job_id == act_1.job_id


def test_concurrent_force_false_and_force_true_submissions(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "conc.db"))
    req = AnalysisJobRequest(requested_url="pallets/click", user_instructions="conc")
    key = req.compute_idempotency_key(SHA_A)

    def _submit_false(_: int):
        return store.create_or_get_analysis_job_atomic(
            request=req,
            resolved_commit_sha=SHA_A,
            idempotency_key=key,
            force=False,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_submit_false, range(6)))

    created = [r for r in results if r.created_new]
    dups = [r for r in results if not r.created_new]
    assert len(created) == 1
    assert len(dups) == 5
    assert all(
        d.outcome == "DUPLICATE_IN_FLIGHT" and d.job.job_id == created[0].job.job_id for d in dups
    )
    assert len(store.list_analysis_jobs(idempotency_key=key)) == 1

    def _submit_true(_: int):
        return store.create_or_get_analysis_job_atomic(
            request=req,
            resolved_commit_sha=SHA_A,
            idempotency_key=key,
            force=True,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        forced_results = list(pool.map(_submit_true, range(4)))

    assert all(r.created_new and r.outcome == "CREATED" for r in forced_results)
    all_jobs = store.list_analysis_jobs(idempotency_key=key)
    assert len(all_jobs) == 5
    assert len({j.job_id for j in all_jobs}) == 5


@pytest.mark.asyncio
async def test_transaction_rollback_leaves_zero_partial_jobs(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "rollback.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    req = AnalysisJobRequest(requested_url="pallets/click", user_instructions="rb")
    key = req.compute_idempotency_key(SHA_A)

    def _abort_after_insert(_conn: sqlite3.Connection) -> None:
        raise RuntimeError("Simulated mid-transaction crash")

    with pytest.raises(RuntimeError, match="Simulated mid-transaction crash"):
        await intake.submit(req, _after_insert_hook=_abort_after_insert)

    assert store.list_analysis_jobs(idempotency_key=key) == []
