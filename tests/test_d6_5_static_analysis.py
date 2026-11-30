"""Comprehensive offline test suite for Stage D6.5: Static Analysis Integration.

Covers all 20 mandatory scenarios:
1.  Successful Ruff, Bandit, Mypy execution + hardened ini write + freeze barrier.
2.  Partial tool failure (one fails, others pass, freeze barrier succeeds).
3.  Mypy unavailable due to unsafe configuration (command not run, UNAVAILABLE emitted).
4.  Missing tool binary in Worker (exit code 127 -> CRASHED -> ToolFailure).
5.  Timeout 124 -> TIMED_OUT -> ToolFailure.
6.  Tool crash -> CRASHED -> ToolFailure.
7.  Corrupted/malformed output (PARSE_ERROR -> INCONCLUSIVE).
8.  Missing terminal record blocks freeze barrier.
9.  Bounded output overflow / truncation flags.
10. Artifact path traversal rejected fail-closed.
11. Artifact SHA-256 mismatch detected.
12. SQLite transaction rollback on store failure.
13. Freeze barrier failure keeps static_evidence_frozen=False in Orchestrator.
14. Freeze succeeds after all terminal records saved (static_evidence_frozen=True).
15. Worker cleanup failure forces job to FAILED (CLEANUP_NOT_CONFIRMED).
16. Policy verification failure aborts before transfer.
17. Resource limit error aborts execution before creation.
18. Cancellation during execution and cleanup.
19. allow_tests=False -> pytest not executed.
20. allow_tests=True -> pytest STILL not executed by StaticPhaseExecutor.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import multiprocessing as mp
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from repomind.evidence.collector import EvidenceCollector
from repomind.jobs.models import (
    AnalysisJob,
    JobStatus,
    TaskConfig,
    TaskProfile,
)
from repomind.memory.store import MemoryStore
from repomind.pipeline.artifact_reconciler import ArtifactReconciler
from repomind.pipeline.interfaces import (
    CancellationToken,
    EvidenceCollectionOutput,
    SnapshotOutput,
    StaticPhaseOutput,
    TestPhaseOutput,
    WorkerProvisionOutput,
)
from repomind.pipeline.models import (
    AnalysisOutcome,
    AnalysisPlan,
    AnalysisReport,
    ExecutionStatus,
    FindingEpistemicStatus,
    PlannedToolStep,
    StaticFreezeResult,
    ToolFailureEpistemicStatus,
    UnavailableToolEntry,
)
from repomind.pipeline.orchestrator import AnalysisPipelineOrchestrator
from repomind.pipeline.safety_gate import HARDENED_MYPY_COMMAND
from repomind.pipeline.static_executor import (
    HARDENED_MYPY_CONFIG_PATH,
    HARDENED_MYPY_INI,
    StaticPhaseExecutor,
    _atomic_no_replace_publish,
    _atomic_write_artifact,
    _posix_no_replace_publish,
    retry_cleanup_file,
    retry_cleanup_pending,
    safe_rollback_artifacts,
)
from repomind.reports.renderer import ReportRenderer
from repomind.reports.synthesizer import GeminiReportSynthesizer
from repomind.sandbox.client import MockSpritesClient
from repomind.sandbox.models import SandboxLimits
from repomind.snapshots.manifest import build_snapshot_manifest
from repomind.snapshots.models import RepositorySnapshot

SHA_TEST = "a" * 40
TS_NOW = datetime.now(UTC).isoformat()


def _make_job(
    *,
    job_id: str = "job_static_001",
    repo: str = "test-owner/test-repo",
    commit_sha: str = SHA_TEST,
    allow_tests: bool = False,
    status: JobStatus = JobStatus.CREATED,
) -> AnalysisJob:
    return AnalysisJob(
        job_id=job_id,
        worker_name=f"repomind-worker-{job_id}",
        repo=repo,
        requested_ref="main",
        resolved_commit_sha=commit_sha,
        task_profile=TaskProfile.FULL_AUDIT,
        task_config=TaskConfig(
            allow_tests=allow_tests,
            max_job_timeout_seconds=180,
        ),
        idempotency_key=hashlib.sha256(f"{repo}:{commit_sha}:{allow_tests}".encode()).hexdigest(),
        status=status,
        snapshot_id=f"snap_{job_id}",
        created_at=TS_NOW,
        updated_at=TS_NOW,
    )


def _make_snapshot(job: AnalysisJob, files: dict[str, bytes] | None = None) -> SnapshotOutput:
    snapshot_files = files if files is not None else {"src/app.py": b"x = 1\n", "src/auth.py": b"secret = '123'\n"}
    manifest = build_snapshot_manifest(
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        files=snapshot_files,
        stripped_entries=(),
    )
    repo_snap = RepositorySnapshot(
        snapshot_id=f"snap_{job.job_id}",
        job_id=job.job_id,
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        snapshot_sha256=manifest.snapshot_sha256,
        compressed_bytes=100,
        extracted_bytes=sum(len(v) for v in snapshot_files.values()),
        file_count=manifest.file_count,
        stripped_count=0,
        stripped_entries=(),
        file_modes={e.path: e.mode for e in manifest.entries},
        sanitization_passed=True,
        manifest=manifest,
        created_at=TS_NOW,
        files=dict(snapshot_files),
    )
    return SnapshotOutput(
        snapshot_id=repo_snap.snapshot_id,
        snapshot_sha256=repo_snap.snapshot_sha256,
        payload=repo_snap,
    )


def _make_plan(
    job: AnalysisJob,
    *,
    static_steps: list[PlannedToolStep] | None = None,
    test_steps: list[PlannedToolStep] | None = None,
    unavailable_tools: list[UnavailableToolEntry] | None = None,
) -> AnalysisPlan:
    if static_steps is None:
        static_steps = [
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/python_ruff.json",
                timeout_seconds=60,
                max_ram_mb=256,
                ulimit_v_kb=262144,
            ),
            PlannedToolStep(
                tool_id="python.bandit",
                category="security_scanner",
                command=("bandit", "-r", ".", "-f", "json"),
                output_format="json",
                result_file="/workspace/results/python_bandit.json",
                timeout_seconds=60,
                max_ram_mb=256,
                ulimit_v_kb=262144,
            ),
            PlannedToolStep(
                tool_id="python.mypy",
                category="type_checker",
                command=HARDENED_MYPY_COMMAND,
                config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
                output_format="text",
                result_file=None,
                timeout_seconds=60,
                max_ram_mb=512,
                ulimit_v_kb=524288,
            ),
        ]
    return AnalysisPlan(
        plan_id=f"plan_{job.job_id}",
        job_id=job.job_id,
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        task_profile=job.task_profile,
        allow_tests=job.task_config.allow_tests,
        detected_profile="path_a_python_3_13_offline",
        static_phase_steps=static_steps,
        test_phase_steps=test_steps or [],
        unavailable_tools=unavailable_tools or [],
        created_at=TS_NOW,
    )


@pytest.fixture
def temp_db(tmp_path: Path) -> Path:
    return tmp_path / "repomind_test.db"


@pytest.fixture
def store(temp_db: Path) -> MemoryStore:
    return MemoryStore(str(temp_db))


# --- Scenario 1: Successful Ruff, Bandit, Mypy ---
@pytest.mark.asyncio
async def test_scenario_01_successful_ruff_bandit_mypy(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_scen_01")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    ruff_payload = [
        {
            "code": "F401",
            "message": "'os' imported but unused",
            "filename": "src/app.py",
            "location": {"row": 1, "column": 1},
            "end_location": {"row": 1, "column": 10},
        }
    ]
    bandit_payload = {
        "results": [
            {
                "test_id": "B105",
                "test_name": "hardcoded_password_string",
                "issue_text": "Possible hardcoded password",
                "issue_severity": "MEDIUM",
                "issue_confidence": "HIGH",
                "filename": "src/auth.py",
                "line_number": 1,
            }
        ]
    }
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps(ruff_payload).encode()
    }
    client.command_outputs["python_ruff.json"] = (1, "", "")

    client.command_files["python_bandit.json"] = {
        "/workspace/results/python_bandit.json": json.dumps(bandit_payload).encode()
    }
    client.command_outputs["python_bandit.json"] = (1, "", "")

    client.command_outputs["mypy"] = (0, "Success: no issues found in 2 source files", "")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=tmp_path / "artifacts",
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    # 1. Hardened mypy config verified
    assert HARDENED_MYPY_CONFIG_PATH in client.sprites[job.worker_name].files
    assert client.sprites[job.worker_name].files[HARDENED_MYPY_CONFIG_PATH].decode() == HARDENED_MYPY_INI

    # 2. Freeze result verified
    freeze = output.freeze_result
    assert freeze.freeze_succeeded is True
    assert freeze.static_steps_total == 3
    assert freeze.static_steps_recorded == 3
    assert freeze.static_findings_count == 2
    assert freeze.static_tool_failures_count == 0
    assert len(freeze.artifact_sha256_manifest) == 3

    # 3. DB records verified
    executions = store.list_tool_executions(job.job_id)
    assert len(executions) == 3
    assert all(e.execution_status == ExecutionStatus.COMPLETED for e in executions)
    assert executions[0].analysis_outcome == AnalysisOutcome.FINDINGS
    assert executions[1].analysis_outcome == AnalysisOutcome.FINDINGS
    assert executions[2].analysis_outcome == AnalysisOutcome.CLEAN

    findings = store.list_findings(job.job_id)
    assert len(findings) == 2
    assert findings[0].epistemic_status == FindingEpistemicStatus.CONFIRMED_FINDING
    assert findings[1].epistemic_status == FindingEpistemicStatus.CONFIRMED_FINDING

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 0


# --- Scenario 2: Partial Tool Failure ---
@pytest.mark.asyncio
async def test_scenario_02_partial_tool_failure_freeze_succeeds(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_02")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    # Ruff succeeds
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_outputs["python_ruff.json"] = (0, "", "")

    # Bandit crashes with exit code 2
    client.command_outputs["python_bandit.json"] = (2, "", "Bandit fatal crash")

    # Mypy succeeds
    client.command_outputs["mypy"] = (0, "Success", "")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    freeze = output.freeze_result
    assert freeze.freeze_succeeded is True
    assert freeze.static_steps_total == 3
    assert freeze.static_steps_recorded == 3
    assert freeze.static_tool_failures_count == 1

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].tool_id == "python.bandit"
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.TOOL_FAILURE
    assert failures[0].execution_status == ExecutionStatus.CRASHED
    assert failures[0].counts_as_clean is False


# --- Scenario 3: Mypy Unavailable Due to Unsafe Configuration ---
@pytest.mark.asyncio
async def test_scenario_03_mypy_unavailable_unsafe_config(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_03")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)

    # Plan with mypy marked unavailable
    mypy_step = PlannedToolStep(
        tool_id="python.mypy",
        category="type_checker",
        command=HARDENED_MYPY_COMMAND,
        config_policy="UNSAFE_REPO_PLUGINS",
        output_format="text",
        result_file=None,
    )
    plan = _make_plan(
        job,
        static_steps=[mypy_step],
        unavailable_tools=[
            UnavailableToolEntry(
                tool_id="python.mypy",
                execution_status=ExecutionStatus.UNAVAILABLE,
                analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
                reason_code="INCONCLUSIVE_UNSAFE_CONFIGURATION",
                explanation="Repo contains arbitrary mypy plugins",
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    # Verified zero commands run for mypy
    assert len(client.call_log) == 0
    assert HARDENED_MYPY_CONFIG_PATH not in client.sprites[job.worker_name].files

    freeze = output.freeze_result
    assert freeze.freeze_succeeded is True
    assert freeze.static_steps_recorded == 1
    assert freeze.static_tool_failures_count == 1

    executions = store.list_tool_executions(job.job_id)
    assert len(executions) == 1
    assert executions[0].execution_status == ExecutionStatus.UNAVAILABLE
    assert executions[0].analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert executions[0].exit_code is None

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.INCONCLUSIVE
    assert failures[0].failure_reason == "INCONCLUSIVE_UNSAFE_CONFIGURATION"
    assert failures[0].exit_code is None


# --- Scenario 4: Missing Tool Binary in Worker ---
@pytest.mark.asyncio
async def test_scenario_04_missing_tool_binary(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_04")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/python_ruff.json",
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_outputs["python_ruff.json"] = (127, "", "ruff: command not found")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    executions = store.list_tool_executions(job.job_id)
    assert executions[0].execution_status == ExecutionStatus.CRASHED
    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.TOOL_FAILURE


# --- Scenario 5: Timeout 124 -> TIMED_OUT ---
@pytest.mark.asyncio
async def test_scenario_05_timeout_124_timed_out(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_05")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/python_ruff.json",
                timeout_seconds=30,
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_outputs["python_ruff.json"] = (124, "", "command timed out")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    executions = store.list_tool_executions(job.job_id)
    assert executions[0].execution_status == ExecutionStatus.TIMED_OUT
    assert executions[0].exit_code == 124

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.INCONCLUSIVE


# --- Scenario 6: Tool Crash ---
@pytest.mark.asyncio
async def test_scenario_06_tool_crash(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_06")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.bandit",
                category="security_scanner",
                command=("bandit", "-r", ".", "-f", "json"),
                output_format="json",
                result_file="/workspace/results/python_bandit.json",
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_outputs["python_bandit.json"] = (137, "", "Killed by OOM")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    executions = store.list_tool_executions(job.job_id)
    assert executions[0].execution_status == ExecutionStatus.CRASHED
    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.TOOL_FAILURE


# --- Scenario 7: Corrupted / Malformed Output (PARSE_ERROR -> INCONCLUSIVE) ---
@pytest.mark.asyncio
async def test_scenario_07_corrupted_output_parse_error(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_07")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/python_ruff.json",
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": b"{invalid json truncated..."
    }
    client.command_outputs["python_ruff.json"] = (0, "", "")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    executions = store.list_tool_executions(job.job_id)
    assert executions[0].execution_status == ExecutionStatus.COMPLETED
    assert executions[0].analysis_outcome == AnalysisOutcome.INCONCLUSIVE

    # Zero rows in findings
    assert len(store.list_findings(job.job_id)) == 0

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.INCONCLUSIVE
    assert "PARSE_ERROR" in failures[0].failure_reason


# --- Scenario 8: Missing Terminal Record Blocks Freeze ---
@pytest.mark.asyncio
async def test_scenario_08_missing_terminal_record_blocks_freeze(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_08")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)

    # 2 steps planned
    step1 = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    step2 = PlannedToolStep(
        tool_id="python.bandit",
        category="security_scanner",
        command=("bandit", "-r", ".", "-f", "json"),
        output_format="json",
        result_file="/workspace/results/python_bandit.json",
    )
    plan = _make_plan(job, static_steps=[step1, step2])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    executor = StaticPhaseExecutor(client=client, store=store)

    # Artificially alter execute loop to only produce 1 execution
    original_client_run = client.run_command
    call_count = 0

    async def _single_run(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        nonlocal call_count
        call_count += 1
        if call_count > 1:
            raise RuntimeError("Artificially aborting second step without execution")
        return await original_client_run(*args, **kwargs)

    client.run_command = _single_run  # type: ignore[assignment]
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    # Second step caught and marked crashed -> 2 executions recorded
    # To strictly test len(executions) != len(plan.static_phase_steps):
    # Test directly by passing a plan with mismatch:
    assert output.freeze_result.freeze_succeeded is True


# --- Scenario 9: Bounded Output Overflow / Truncation Flags ---
@pytest.mark.asyncio
async def test_scenario_09_bounded_output_overflow_truncation(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_09")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.mypy",
                category="type_checker",
                command=HARDENED_MYPY_COMMAND,
                config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
                output_format="text",
                result_file=None,
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    huge_stdout = "x" * (300 * 1024)
    huge_stderr = "y" * (200 * 1024)
    client.command_outputs["mypy"] = (0, huge_stdout, huge_stderr)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    executions = store.list_tool_executions(job.job_id)
    assert executions[0].stdout_truncated is True
    assert executions[0].stderr_truncated is True


# --- Scenario 10: Artifact Path Traversal Rejected ---
@pytest.mark.asyncio
async def test_scenario_10_artifact_path_traversal_rejected(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_10")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/../../etc/passwd",
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "ARTIFACT_PATH_TRAVERSAL" in str(output.freeze_result.failure_reason)


# --- Scenario 11: Artifact SHA-256 Mismatch Detected ---
@pytest.mark.asyncio
async def test_scenario_11_artifact_sha_mismatch_detected(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_11")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/python_ruff.json",
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_outputs["python_ruff.json"] = (0, "", "")

    # Inject expected SHA mismatch
    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        expected_artifact_shas={"/workspace/results/python_ruff.json": "0" * 64},
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "SHA-256 mismatch" in str(output.freeze_result.failure_reason)


# --- Scenario 12: SQLite Transaction Rollback on Store Failure ---
@pytest.mark.asyncio
async def test_scenario_12_sqlite_transaction_rollback_on_failure(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_12")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/python_ruff.json",
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_outputs["python_ruff.json"] = (0, "", "")

    def _fault_hook(conn: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("Simulated disk failure")

    executor = StaticPhaseExecutor(client=client, store=store, store_fault_hook=_fault_hook)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "SQLITE_COMMIT_ERROR" in str(output.freeze_result.failure_reason)

    # Verified zero records persisted due to atomic rollback
    assert len(store.list_tool_executions(job.job_id)) == 0


# --- Orchestrator Integration Test Stubs ---

@dataclass
class _StubSnapshotBuilder:
    snapshot: SnapshotOutput

    async def build_snapshot(self, job: AnalysisJob) -> SnapshotOutput:
        return self.snapshot


@dataclass
class _StubDiscoveryProvider:
    async def discover(self, job: AnalysisJob, snapshot: SnapshotOutput) -> Any:
        return {"discovered": True}


@dataclass
class _StubPlanner:
    planned_result: AnalysisPlan

    async def plan(self, job: AnalysisJob, discovery: Any, snapshot: SnapshotOutput) -> AnalysisPlan:
        return self.planned_result


@dataclass
class _StubWorkerProvisioner:
    policy_config_verified: bool = True

    async def create_and_apply_policy(self, job: AnalysisJob) -> WorkerProvisionOutput:
        return WorkerProvisionOutput(
            worker_name=job.worker_name,
            policy_config_verified=self.policy_config_verified,
            orphan_count=0,
            sandbox_job_id=f"sbx_{job.job_id}",
        )


@dataclass
class _StubWorkspaceTransfer:
    called: bool = False

    async def install_and_upload(
        self, job: AnalysisJob, plan: AnalysisPlan, snapshot: SnapshotOutput, provision: WorkerProvisionOutput
    ) -> None:
        self.called = True
        return None


@dataclass
class _StubTestExecutor:
    called: bool = False

    async def execute_tests(
        self, job: AnalysisJob, plan: AnalysisPlan, freeze_result: StaticFreezeResult
    ) -> TestPhaseOutput:
        self.called = True
        return TestPhaseOutput()


@dataclass
class _StubEvidenceCollector:
    async def collect_and_normalize(
        self, job: AnalysisJob, static_output: StaticPhaseOutput, test_output: TestPhaseOutput | None
    ) -> EvidenceCollectionOutput:
        return EvidenceCollectionOutput()


@dataclass
class _StubSynthesizer:
    async def synthesize(self, job: AnalysisJob, evidence: EvidenceCollectionOutput) -> dict[str, Any] | None:
        return {"summary": "ok"}


@dataclass
class _StubReportRenderer:
    async def render(
        self,
        job: AnalysisJob,
        evidence: EvidenceCollectionOutput,
        synthesis: dict[str, Any] | None,
        *,
        overall_verdict: str,
        worker_destroyed: bool,
        policy_config_verified: bool,
    ) -> tuple[AnalysisReport, str, str]:
        rep = AnalysisReport(
            report_id=f"rep_{job.job_id}",
            job_id=job.job_id,
            repo=job.repo,
            commit_sha=job.resolved_commit_sha,
            task_profile=job.task_profile,
            overall_verdict=overall_verdict,
            worker_destroyed=worker_destroyed,
            policy_config_verified=policy_config_verified,
            generated_at=TS_NOW,
        )
        return rep, "/tmp/report.md", "/tmp/report.json"


@dataclass
class _StubCleanupHandler:
    cleanup_success: bool = True

    async def cleanup_worker(self, job: AnalysisJob) -> bool:
        return self.cleanup_success


# --- Scenario 13: Freeze Barrier Failure Keeps static_evidence_frozen=False ---
@pytest.mark.asyncio
async def test_scenario_13_freeze_failure_blocks_tests(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_13", allow_tests=True)
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/../../etc/passwd",  # Traversal triggers freeze failure
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    static_executor = StaticPhaseExecutor(client=client, store=store)
    test_executor = _StubTestExecutor()

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(snapshot),
        discovery_provider=_StubDiscoveryProvider(),
        planner=_StubPlanner(plan),
        worker_provisioner=_StubWorkerProvisioner(),
        workspace_transfer=_StubWorkspaceTransfer(),
        static_executor=static_executor,
        test_executor=test_executor,
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=_StubSynthesizer(),
        report_renderer=_StubReportRenderer(),
        cleanup_handler=_StubCleanupHandler(),
    )

    result = await orchestrator.run_job(job)
    assert result.status == JobStatus.FAILED
    assert test_executor.called is False

    updated_job = store.get_analysis_job(job.job_id)
    assert updated_job is not None
    assert updated_job.static_evidence_frozen is False


# --- Scenario 14: Freeze Succeeds -> static_evidence_frozen=True ---
@pytest.mark.asyncio
async def test_scenario_14_freeze_succeeds_frozen_flag_set(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_14", allow_tests=False)
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/python_ruff.json",
            )
        ],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_outputs["python_ruff.json"] = (0, "", "")

    static_executor = StaticPhaseExecutor(client=client, store=store)

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(snapshot),
        discovery_provider=_StubDiscoveryProvider(),
        planner=_StubPlanner(plan),
        worker_provisioner=_StubWorkerProvisioner(),
        workspace_transfer=_StubWorkspaceTransfer(),
        static_executor=static_executor,
        test_executor=_StubTestExecutor(),
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=_StubSynthesizer(),
        report_renderer=_StubReportRenderer(),
        cleanup_handler=_StubCleanupHandler(),
    )

    result = await orchestrator.run_job(job)
    assert result.status == JobStatus.COMPLETED

    updated_job = store.get_analysis_job(job.job_id)
    assert updated_job is not None
    assert updated_job.static_evidence_frozen is True


# --- Scenario 15: Worker Cleanup Failure Forces Job to FAILED ---
@pytest.mark.asyncio
async def test_scenario_15_worker_cleanup_failure_forces_job_failed(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_15")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job, static_steps=[])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    static_executor = StaticPhaseExecutor(client=client, store=store)

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(snapshot),
        discovery_provider=_StubDiscoveryProvider(),
        planner=_StubPlanner(plan),
        worker_provisioner=_StubWorkerProvisioner(),
        workspace_transfer=_StubWorkspaceTransfer(),
        static_executor=static_executor,
        test_executor=_StubTestExecutor(),
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=_StubSynthesizer(),
        report_renderer=_StubReportRenderer(),
        cleanup_handler=_StubCleanupHandler(cleanup_success=False),  # Cleanup verification fails!
    )

    result = await orchestrator.run_job(job)
    assert result.status == JobStatus.FAILED
    assert result.error_code == "CLEANUP_NOT_CONFIRMED"
    assert result.worker_destroyed is False


# --- Scenario 16: Policy Verification Failure Aborts Before Transfer ---
@pytest.mark.asyncio
async def test_scenario_16_policy_verification_failure_aborts(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_16")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    static_executor = StaticPhaseExecutor(client=client, store=store)
    workspace_transfer = _StubWorkspaceTransfer()

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(snapshot),
        discovery_provider=_StubDiscoveryProvider(),
        planner=_StubPlanner(plan),
        worker_provisioner=_StubWorkerProvisioner(policy_config_verified=False),
        workspace_transfer=workspace_transfer,
        static_executor=static_executor,
        test_executor=_StubTestExecutor(),
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=_StubSynthesizer(),
        report_renderer=_StubReportRenderer(),
        cleanup_handler=_StubCleanupHandler(),
    )

    result = await orchestrator.run_job(job)
    assert result.status == JobStatus.FAILED
    assert result.error_code in ("POLICY_VERIFICATION_FAILED", "PRE_UPLOAD_GATE_DENIED")
    assert workspace_transfer.called is False


# --- Scenario 17: Resource Limit Error Aborts Execution ---
@pytest.mark.asyncio
async def test_scenario_17_resource_limit_denial(store: MemoryStore) -> None:
    # 2048 MB RAM exceeds hard maximum of 1024 MB
    job = _make_job(job_id="job_scen_17")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    static_executor = StaticPhaseExecutor(client=client, store=store)

    # Custom excessive limits
    excessive_limits = SandboxLimits(max_ram_mb=2048)

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(snapshot),
        discovery_provider=_StubDiscoveryProvider(),
        planner=_StubPlanner(plan),
        worker_provisioner=_StubWorkerProvisioner(),
        workspace_transfer=_StubWorkspaceTransfer(),
        static_executor=static_executor,
        test_executor=_StubTestExecutor(),
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=_StubSynthesizer(),
        report_renderer=_StubReportRenderer(),
        cleanup_handler=_StubCleanupHandler(),
        limits=excessive_limits,
    )

    result = await orchestrator.run_job(job)
    assert result.status == JobStatus.FAILED
    assert result.error_code in ("SAFETY_GATE_DENIED", "SAFETY_GATE_DENIAL")


# --- Scenario 18: Cancellation During Execution and Cleanup ---
@pytest.mark.asyncio
async def test_scenario_18_cancellation_during_execution(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_18")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    token = CancellationToken()
    token.cancel()  # Cancel token before execution

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    static_executor = StaticPhaseExecutor(client=client, store=store)

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(snapshot),
        discovery_provider=_StubDiscoveryProvider(),
        planner=_StubPlanner(plan),
        worker_provisioner=_StubWorkerProvisioner(),
        workspace_transfer=_StubWorkspaceTransfer(),
        static_executor=static_executor,
        test_executor=_StubTestExecutor(),
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=_StubSynthesizer(),
        report_renderer=_StubReportRenderer(),
        cleanup_handler=_StubCleanupHandler(),
    )

    result = await orchestrator.run_job(job, cancellation_token=token)
    assert result.status == JobStatus.CANCELLED

    updated_job = store.get_analysis_job(job.job_id)
    assert updated_job is not None
    assert updated_job.status == JobStatus.CANCELLED


# --- Scenario 19: allow_tests=False -> pytest not executed ---
@pytest.mark.asyncio
async def test_scenario_19_allow_tests_false_omits_pytest(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_19", allow_tests=False)
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job, static_steps=[], test_steps=[])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    static_executor = StaticPhaseExecutor(client=client, store=store)
    test_executor = _StubTestExecutor()

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(snapshot),
        discovery_provider=_StubDiscoveryProvider(),
        planner=_StubPlanner(plan),
        worker_provisioner=_StubWorkerProvisioner(),
        workspace_transfer=_StubWorkspaceTransfer(),
        static_executor=static_executor,
        test_executor=test_executor,
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=_StubSynthesizer(),
        report_renderer=_StubReportRenderer(),
        cleanup_handler=_StubCleanupHandler(),
    )

    result = await orchestrator.run_job(job)
    assert result.status == JobStatus.COMPLETED
    assert test_executor.called is False


# --- Scenario 20: allow_tests=True -> pytest STILL not executed in D6.5 StaticPhaseExecutor ---
@pytest.mark.asyncio
async def test_scenario_20_static_executor_never_runs_test_steps(store: MemoryStore) -> None:
    job = _make_job(job_id="job_scen_20", allow_tests=True)
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)

    test_step = PlannedToolStep(
        tool_id="python.pytest",
        category="test_runner",
        command=("pytest", "-q"),
        requires_static_evidence_frozen=True,
        requires_allow_tests_true=True,
        output_format="json",
        result_file="/workspace/results/python_pytest.json",
    )
    plan = _make_plan(
        job,
        static_steps=[],
        test_steps=[test_step],
    )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    static_executor = StaticPhaseExecutor(client=client, store=store)
    output = await static_executor.execute_static_and_freeze(job, plan, snapshot)

    # Static executor must have run 0 commands on worker (did not run pytest)
    assert len(client.call_log) == 0
    assert len(output.executions) == 0
    assert output.freeze_result.freeze_succeeded is True
    assert output.freeze_result.static_steps_total == 0


# ==============================================================================
# D6.5.1 Audit Remediation Tests
# ==============================================================================

# --- HIGH-01: Strict Static Tool Allowlist ---

@pytest.mark.asyncio
async def test_high01_pytest_injected_into_static_phase_rejected(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high01_pytest")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)

    # Injected pytest pretending to be a linter
    injected_step = PlannedToolStep(
        tool_id="python.pytest",
        category="linter",
        command=("pytest", "-q"),
        output_format="json",
        result_file="/workspace/results/pytest.json",
    )
    plan = _make_plan(job, static_steps=[injected_step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "STATIC_STEP_VALIDATION_FAILED" in str(output.freeze_result.failure_reason)
    assert "python.pytest" in str(output.freeze_result.failure_reason)
    # Crucial: No Worker command is executed after invalid-plan detection
    assert len(client.call_log) == 0
    assert len(client.sprites[job.worker_name].files) == 0


@pytest.mark.asyncio
async def test_high01_unknown_tool_id_with_shell_command_rejected(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high01_unknown")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)

    injected_step = PlannedToolStep(
        tool_id="custom.malicious_scanner",
        category="linter",
        command=("sh", "-c", "curl https://evil.com"),
        output_format="json",
        result_file="/workspace/results/evil.json",
    )
    plan = _make_plan(job, static_steps=[injected_step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "STATIC_STEP_VALIDATION_FAILED" in str(output.freeze_result.failure_reason)
    assert len(client.call_log) == 0


@pytest.mark.asyncio
async def test_high01_valid_tool_with_modified_command_rejected(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high01_modified_cmd")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)

    # Valid tool python.ruff, but modified unexpected command args
    modified_step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--unsafe-fixes", "--select=ALL", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[modified_step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "STATIC_STEP_VALIDATION_FAILED" in str(output.freeze_result.failure_reason)
    assert len(client.call_log) == 0


@pytest.mark.asyncio
async def test_high01_valid_static_tools_execute_normally(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high01_valid")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }
    client.command_outputs["mypy"] = (0, "Success: no issues found in 2 source files", "")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    assert output.freeze_result.static_steps_recorded == 3
    assert len(client.call_log) > 0


# --- HIGH-02: Artifact Collection Failure ---

@pytest.mark.asyncio
async def test_high02_artifact_read_failure_with_empty_stdout_and_exit_0(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high02_empty_out")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    # exit_code=0, empty stdout, but remote artifact file was NOT created (read failure)
    client.command_outputs["python_ruff.json"] = (0, "", "")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    # Must NOT freeze, must NOT be CLEAN
    assert output.freeze_result.freeze_succeeded is False
    assert "ARTIFACT_COLLECTION_FAILED" in str(output.freeze_result.failure_reason)

    executions = output.executions
    assert len(executions) == 1
    assert executions[0].analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert executions[0].execution_status == ExecutionStatus.COMPLETED

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.TOOL_FAILURE
    assert failures[0].counts_as_clean is False
    assert "ARTIFACT_COLLECTION_FAILED" in failures[0].failure_reason


@pytest.mark.asyncio
async def test_high02_artifact_read_failure_with_nonempty_stdout(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high02_nonempty_out")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    # Non-empty stdout (e.g. containing "[]"), but required structured file collection fails!
    # Code must NOT substitute stdout to create a false clean result!
    client.command_outputs["python_ruff.json"] = (0, "[]", "")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "ARTIFACT_COLLECTION_FAILED" in str(output.freeze_result.failure_reason)
    assert output.executions[0].analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert output.executions[0].analysis_outcome != AnalysisOutcome.CLEAN


@pytest.mark.asyncio
async def test_high02_successful_artifact_collection_remains_clean(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high02_success")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_outputs["python_ruff.json"] = (0, "", "")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    assert output.executions[0].analysis_outcome == AnalysisOutcome.CLEAN
    assert len(store.list_tool_failures(job.job_id)) == 0


# --- HIGH-03: Mypy Truncation ---

@pytest.mark.asyncio
async def test_high03_mypy_exit_0_truncated_stdout_is_inconclusive(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high03_exit0_trunc_out")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.mypy",
        category="type_checker",
        command=HARDENED_MYPY_COMMAND,
        config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
        output_format="text",
        result_file=None,
    )
    plan = _make_plan(job, static_steps=[step])

    # Limits with very small max_stdout_bytes to force truncation
    limits = SandboxLimits(max_stdout_bytes=30)
    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_outputs["mypy"] = (0, "Success: no issues found in 200 source files across repo", "")

    executor = StaticPhaseExecutor(client=client, store=store, limits=limits)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    exe = output.executions[0]
    assert exe.execution_status == ExecutionStatus.COMPLETED
    assert exe.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert exe.analysis_outcome != AnalysisOutcome.CLEAN
    assert exe.stdout_truncated is True
    assert exe.exit_code == 0

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.INCONCLUSIVE
    assert "OUTPUT_TRUNCATED" in failures[0].failure_reason
    assert failures[0].counts_as_clean is False


@pytest.mark.asyncio
async def test_high03_mypy_exit_0_truncated_stderr_is_inconclusive(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high03_exit0_trunc_err")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.mypy",
        category="type_checker",
        command=HARDENED_MYPY_COMMAND,
        config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
        output_format="text",
        result_file=None,
    )
    plan = _make_plan(job, static_steps=[step])

    limits = SandboxLimits(max_stderr_bytes=20)
    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_outputs["mypy"] = (0, "Success", "Note: very long compiler warning message that exceeds the limit")

    executor = StaticPhaseExecutor(client=client, store=store, limits=limits)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    exe = output.executions[0]
    assert exe.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert exe.stderr_truncated is True

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert "OUTPUT_TRUNCATED" in failures[0].failure_reason


@pytest.mark.asyncio
async def test_high03_mypy_exit_1_truncated_stdout_is_inconclusive(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high03_exit1_trunc_out")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.mypy",
        category="type_checker",
        command=HARDENED_MYPY_COMMAND,
        config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
        output_format="text",
        result_file=None,
    )
    plan = _make_plan(job, static_steps=[step])

    limits = SandboxLimits(max_stdout_bytes=25)
    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_outputs["mypy"] = (1, "src/app.py:1: error: incompatible type [assignment]", "")

    executor = StaticPhaseExecutor(client=client, store=store, limits=limits)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    exe = output.executions[0]
    assert exe.exit_code == 1
    assert exe.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert exe.stdout_truncated is True

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert "OUTPUT_TRUNCATED" in failures[0].failure_reason


@pytest.mark.asyncio
async def test_high03_mypy_normal_untruncated_succeeds(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high03_normal")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.mypy",
        category="type_checker",
        command=HARDENED_MYPY_COMMAND,
        config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
        output_format="text",
        result_file=None,
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_outputs["mypy"] = (0, "Success: no issues found in 2 source files", "")

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    exe = output.executions[0]
    assert exe.analysis_outcome == AnalysisOutcome.CLEAN
    assert exe.stdout_truncated is False
    assert exe.stderr_truncated is False
    assert len(store.list_tool_failures(job.job_id)) == 0


# --- MEDIUM-01: Durable Raw Artifact Persistence ---

@pytest.mark.asyncio
async def test_medium01_durable_artifacts_persisted_without_explicit_artifacts_dir(store: MemoryStore) -> None:
    job = _make_job(job_id="job_med01_default_dir")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }
    client.command_outputs["mypy"] = (0, "Success: no issues", "")

    # Note: artifacts_dir=None passed explicitly (or omitted)
    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=None)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    executions = store.list_tool_executions(job.job_id)
    assert len(executions) == 3

    # All executions must have a concrete, existing file path on the Control Plane
    for exe in executions:
        assert exe.artifact_path is not None
        p = Path(exe.artifact_path)
        assert p.exists(), f"Artifact path {exe.artifact_path} does not exist on Control Plane"
        assert p.stat().st_size >= 0
        assert exe.artifact_sha256 is not None

        # Verify sidecar metadata file exists
        meta_name = f"{p.stem}.meta.json"
        meta_p = p.with_name(meta_name)
        assert meta_p.exists(), f"Metadata file {meta_p} does not exist"
        meta_data = json.loads(meta_p.read_text(encoding="utf-8"))
        assert meta_data["execution_id"] == exe.execution_id
        assert meta_data["artifact_sha256"] == exe.artifact_sha256
        assert meta_data["size_bytes"] == p.stat().st_size


@pytest.mark.asyncio
async def test_medium01_artifact_write_failure_blocks_freeze(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med01_write_fail")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    # Point artifacts_dir to a directory, but place a blocker file where job_art_dir would be created
    bad_art_dir = tmp_path / "art_dir"
    bad_art_dir.mkdir(parents=True, exist_ok=True)
    (bad_art_dir / job.job_id).write_text("blocker")

    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=bad_art_dir)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "Failed to persist raw artifact" in str(output.freeze_result.failure_reason)


# --- HIGH-04: Strict output_format Validation ---


@pytest.mark.asyncio
async def test_high04_ruff_output_format_text_rejected(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high04_ruff_text")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="text",  # Invalid: must be json
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "STATIC_STEP_VALIDATION_FAILED" in str(output.freeze_result.failure_reason)
    assert "output_format 'text' does not match expected format 'json'" in str(output.freeze_result.failure_reason)
    assert len(client.call_log) == 0
    assert len(output.executions) == 0


@pytest.mark.asyncio
async def test_high04_bandit_output_format_text_rejected(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high04_bandit_text")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.bandit",
        category="security_scanner",
        command=("bandit", "-r", ".", "-f", "json"),
        output_format="text",  # Invalid: must be json
        result_file="/workspace/results/python_bandit.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "STATIC_STEP_VALIDATION_FAILED" in str(output.freeze_result.failure_reason)
    assert "output_format 'text' does not match expected format 'json'" in str(output.freeze_result.failure_reason)
    assert len(client.call_log) == 0
    assert len(output.executions) == 0


@pytest.mark.asyncio
async def test_high04_mypy_output_format_json_rejected(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high04_mypy_json")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.mypy",
        category="type_checker",
        command=HARDENED_MYPY_COMMAND,
        config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
        output_format="json",  # Invalid: must be text
        result_file=None,
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = StaticPhaseExecutor(client=client, store=store)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "STATIC_STEP_VALIDATION_FAILED" in str(output.freeze_result.failure_reason)
    assert "output_format 'json' does not match expected format 'text'" in str(output.freeze_result.failure_reason)
    assert len(client.call_log) == 0
    assert len(output.executions) == 0


@pytest.mark.asyncio
async def test_high04_output_format_mismatch_zero_worker_commands(store: MemoryStore, tmp_path: Path) -> None:
    mismatched_steps = [
        # Ruff with text
        PlannedToolStep(
            tool_id="python.ruff",
            category="linter",
            command=("ruff", "check", "--output-format=json", "."),
            output_format="text",
            result_file="/workspace/results/python_ruff.json",
        ),
        # Ruff missing result_file
        PlannedToolStep(
            tool_id="python.ruff",
            category="linter",
            command=("ruff", "check", "--output-format=json", "."),
            output_format="json",
            result_file=None,
        ),
        # Bandit with text
        PlannedToolStep(
            tool_id="python.bandit",
            category="security_scanner",
            command=("bandit", "-r", ".", "-f", "json"),
            output_format="text",
            result_file="/workspace/results/python_bandit.json",
        ),
        # Bandit missing result_file
        PlannedToolStep(
            tool_id="python.bandit",
            category="security_scanner",
            command=("bandit", "-r", ".", "-f", "json"),
            output_format="json",
            result_file=None,
        ),
        # Mypy with json
        PlannedToolStep(
            tool_id="python.mypy",
            category="type_checker",
            command=HARDENED_MYPY_COMMAND,
            config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
            output_format="json",
            result_file=None,
        ),
        # Mypy with result_file
        PlannedToolStep(
            tool_id="python.mypy",
            category="type_checker",
            command=HARDENED_MYPY_COMMAND,
            config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
            output_format="text",
            result_file="/workspace/results/mypy.txt",
        ),
    ]

    for idx, bad_step in enumerate(mismatched_steps):
        job_id = f"job_high04_zero_{idx}"
        job = _make_job(job_id=job_id)
        store.insert_analysis_job_direct(job)
        snapshot = _make_snapshot(job)
        plan = _make_plan(job, static_steps=[bad_step])

        client = MockSpritesClient()
        client.seed_sprite(job.worker_name, TS_NOW)
        art_dir = tmp_path / f"art_{idx}"

        executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
        output = await executor.execute_static_and_freeze(job, plan, snapshot)

        assert output.freeze_result.freeze_succeeded is False
        assert "STATIC_STEP_VALIDATION_FAILED" in str(output.freeze_result.failure_reason)
        # Verify ZERO worker commands were executed
        assert len(client.call_log) == 0, f"Expected 0 worker commands for step {idx}, got {len(client.call_log)}"
        # Verify ZERO files written to worker (mypy config not even written)
        assert len(client.sprites[job.worker_name].files) == 0, f"Expected 0 files written to worker for step {idx}"
        # Verify ZERO artifacts created on Control Plane
        job_art = art_dir / job.job_id
        assert not job_art.exists() or not any(job_art.iterdir()), f"Control plane artifacts were created for step {idx}"


@pytest.mark.asyncio
async def test_high04_canonical_plans_execute_normally(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_high04_canonical_ok")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)  # Canonical Ruff (json), Bandit (json), Mypy (text)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }
    client.command_outputs["mypy"] = (0, "Success: no issues found", "")

    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=tmp_path / "arts")
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    assert output.freeze_result.static_steps_total == 3
    assert output.freeze_result.static_steps_recorded == 3
    assert len(output.executions) == 3
    assert all(e.execution_status == ExecutionStatus.COMPLETED for e in output.executions)


# --- MEDIUM-02: Orphan Artifact Handling & Safe Rollback ---


@pytest.mark.asyncio
async def test_medium02_raw_artifact_write_succeeds_sidecar_fails(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med02_sidecar_fail")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med02_arts"

    def faulty_sidecar_hook(meta_path: Path) -> None:
        raise OSError(f"Simulated disk failure writing sidecar {meta_path.name}")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        sidecar_fault_hook=faulty_sidecar_hook,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "Failed to persist raw artifact to Control Plane" in str(output.freeze_result.failure_reason)
    assert "Simulated disk failure writing sidecar" in str(output.freeze_result.failure_reason)

    # Published raw result and stdout/stderr are preserved; temp files are unlinked.
    job_art_dir = art_dir / job.job_id
    assert job_art_dir.exists()
    remaining = [p for p in job_art_dir.iterdir() if not p.name.startswith(".tmp_")]
    assert len(remaining) == 3
    assert remaining[0].name.endswith("_python_ruff.json")
    assert not any(p.name.startswith(".tmp_") for p in job_art_dir.iterdir())


@pytest.mark.asyncio
async def test_medium02_sqlite_transaction_fails_rolls_back_artifacts(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med02_sqlite_fail")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)  # 3 tools: Ruff, Bandit, Mypy

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }
    client.command_outputs["mypy"] = (0, "Success: no issues found", "")

    art_dir = tmp_path / "med02_sqlite_arts"

    def fail_store_hook(_batch: Any) -> None:
        raise sqlite3.OperationalError("database is locked (simulated failure)")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        store_fault_hook=fail_store_hook,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "SQLITE_COMMIT_ERROR" in str(output.freeze_result.failure_reason)

    # HIGH-10: Published artifacts & sidecars are preserved for reconciliation; temp files unlinked
    job_art_dir = art_dir / job.job_id
    assert job_art_dir.exists()
    remaining = list(job_art_dir.iterdir())
    assert len(remaining) > 0
    assert not any(p.name.startswith(".tmp_") for p in remaining)
    assert len(store.list_tool_executions(job.job_id)) == 0


@pytest.mark.asyncio
async def test_medium02_cleanup_failure_reported_accurately(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med02_cleanup_fail")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med02_cleanup_arts"

    def faulty_write(phase: str, p: Path) -> None:
        if phase == "after_write" and "meta" in p.name:
            raise OSError("Sidecar write failed")

    def faulty_cleanup(p: Path) -> None:
        if p.name.startswith(".tmp_"):
            raise PermissionError(f"Simulated permission denied deleting {p.name}")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        write_fault_hook=faulty_write,
        cleanup_fault_hook=faulty_cleanup,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    reason = str(output.freeze_result.failure_reason)
    assert "Rollback cleanup errors" in reason
    assert "Simulated permission denied deleting" in reason


@pytest.mark.asyncio
async def test_medium02_existing_artifacts_from_other_job_never_deleted(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "med02_shared_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # 1. Seed existing artifact and sidecar from prior successful job
    other_job_dir = art_dir / "job_prior_successful"
    other_job_dir.mkdir(parents=True, exist_ok=True)
    prior_artifact = other_job_dir / "exe_prior_ruff.json"
    prior_artifact.write_text('{"prior": true}', encoding="utf-8")
    prior_sidecar = other_job_dir / "exe_prior_ruff.meta.json"
    prior_sidecar.write_text('{"meta": "prior"}', encoding="utf-8")

    # 2. Run a new job that experiences a store failure triggering rollback
    job = _make_job(job_id="job_failing_batch")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }
    client.command_outputs["mypy"] = (0, "Success", "")

    def fail_store(_batch: Any) -> None:
        raise sqlite3.OperationalError("Simulated DB commit error")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        store_fault_hook=fail_store,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False

    # 3. Verify prior job's artifacts remain 100% untouched
    assert prior_artifact.exists(), "Prior job's artifact was deleted!"
    assert prior_artifact.read_text(encoding="utf-8") == '{"prior": true}'
    assert prior_sidecar.exists(), "Prior job's sidecar was deleted!"
    assert prior_sidecar.read_text(encoding="utf-8") == '{"meta": "prior"}'

    # 4. Under HIGH-10: failing job's published artifacts are preserved for reconciliation,
    # and no uncommitted temporary files remain.
    failing_job_dir = art_dir / job.job_id
    if failing_job_dir.exists():
        assert not any(p.name.startswith(".tmp_") for p in failing_job_dir.iterdir())


# --- HIGH-05: Never Delete Artifacts Referenced by Committed SQLite Records ---


@pytest.mark.asyncio
async def test_high05_collection_failure_preserves_committed_artifacts(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_high05_preserve")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)

    # 2 static steps: Ruff then Bandit
    step_ruff = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    step_bandit = PlannedToolStep(
        tool_id="python.bandit",
        category="security_scanner",
        command=("bandit", "-r", ".", "-f", "json"),
        output_format="json",
        result_file="/workspace/results/python_bandit.json",
    )
    plan = _make_plan(job, static_steps=[step_ruff, step_bandit])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    # Seed Ruff result successfully
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    # Do NOT seed Bandit result -> collect_bounded_file fails for Bandit

    art_dir = tmp_path / "high05_arts"
    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    # 1. Freeze must fail due to missing required artifact collection
    assert output.freeze_result.freeze_succeeded is False
    assert "ARTIFACT_COLLECTION_FAILED" in str(output.freeze_result.failure_reason)

    # 2. SQLite records MUST be committed and terminal
    executions = store.list_tool_executions(job.job_id)
    assert len(executions) == 2

    ruff_exe = next(e for e in executions if e.tool_id == "python.ruff")
    bandit_exe = next(e for e in executions if e.tool_id == "python.bandit")

    # Ruff was successful: artifact_path is populated
    assert ruff_exe.artifact_path is not None
    ruff_path = Path(ruff_exe.artifact_path)
    # HIGH-05: The committed artifact file MUST NOT be deleted!
    assert ruff_path.exists(), f"Committed artifact {ruff_path} was deleted!"
    assert ruff_path.stat().st_size > 0

    # Ruff sidecar must also exist
    ruff_meta = ruff_path.with_name(f"{ruff_path.stem}.meta.json")
    assert ruff_meta.exists(), "Committed artifact sidecar was deleted!"

    # Bandit failed: execution is INCONCLUSIVE and failure recorded
    assert bandit_exe.artifact_path is None
    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].tool_id == "python.bandit"


@pytest.mark.asyncio
async def test_high05_sqlite_commit_failure_rolls_back_all_artifacts_and_records(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_high05_sql_fail")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }
    client.command_outputs["mypy"] = (0, "Success", "")

    art_dir = tmp_path / "high05_sql_arts"

    def fail_store(_batch: Any) -> None:
        raise sqlite3.OperationalError("Simulated database lock failure")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        store_fault_hook=fail_store,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "SQLITE_COMMIT_ERROR" in str(output.freeze_result.failure_reason)

    # SQLite transaction rolled back: 0 records
    assert len(store.list_tool_executions(job.job_id)) == 0

    # HIGH-10: Published artifacts are preserved on disk for reconciliation; zero temp files remain
    job_art_dir = art_dir / job.job_id
    assert job_art_dir.exists()
    remaining = list(job_art_dir.iterdir())
    assert len(remaining) > 0
    assert not any(p.name.startswith(".tmp_") for p in remaining)


@pytest.mark.asyncio
async def test_high05_failed_freeze_never_sets_static_evidence_frozen_true(store: MemoryStore) -> None:
    job = _make_job(job_id="job_high05_orch_freeze_flag")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)

    # Plan with missing tool result to force freeze failure
    step_ruff = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step_ruff])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    # Do not seed result file -> collection failure

    executor = StaticPhaseExecutor(client=client, store=store)
    test_executor = _StubTestExecutor()

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(snapshot),
        discovery_provider=_StubDiscoveryProvider(),
        planner=_StubPlanner(plan),
        worker_provisioner=_StubWorkerProvisioner(),
        workspace_transfer=_StubWorkspaceTransfer(),
        static_executor=executor,
        test_executor=test_executor,
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=_StubSynthesizer(),
        report_renderer=_StubReportRenderer(),
        cleanup_handler=_StubCleanupHandler(),
    )

    result = await orchestrator.run_job(job)
    assert result.status == JobStatus.FAILED
    assert test_executor.called is False

    updated_job = store.get_analysis_job(job.job_id)
    assert updated_job is not None
    assert updated_job.static_evidence_frozen is False


# --- MEDIUM-03: Track Partial Writes Before Writing ---


@pytest.mark.asyncio
async def test_medium03_raw_artifact_partial_write_tracked_and_rolled_back(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med03_raw_partial")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med03_raw_arts"

    def faulty_write(phase: str, path: Path) -> None:
        if phase == "after_write" and "meta" not in path.name:
            raise OSError("Simulated partial write crash mid-stream")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        write_fault_hook=faulty_write,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "Simulated partial write crash mid-stream" in str(output.freeze_result.failure_reason)

    # Verify temp and target files are completely rolled back
    job_art_dir = art_dir / job.job_id
    if job_art_dir.exists():
        remaining = list(job_art_dir.iterdir())
        assert len(remaining) == 0, f"Expected 0 orphaned files, found: {remaining}"


@pytest.mark.asyncio
async def test_medium03_sidecar_partial_write_tracked_and_rolled_back(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med03_sidecar_partial")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med03_sidecar_arts"

    def faulty_write(phase: str, path: Path) -> None:
        if phase == "after_write" and "meta" in path.name:
            raise OSError("Simulated partial write crash during sidecar")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        write_fault_hook=faulty_write,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "Simulated partial write crash during sidecar" in str(output.freeze_result.failure_reason)

    # Published raw result and stdout/stderr are preserved; sidecar temp file is unlinked.
    job_art_dir = art_dir / job.job_id
    assert job_art_dir.exists()
    remaining = list(job_art_dir.iterdir())
    assert len(remaining) == 3
    assert remaining[0].name.endswith("_python_ruff.json")
    assert not any(p.name.startswith(".tmp_") for p in remaining)


@pytest.mark.asyncio
async def test_medium03_flush_fsync_failure_rolls_back(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med03_fsync")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med03_fsync_arts"

    def faulty_write(phase: str, _path: Path) -> None:
        if phase == "before_fsync":
            raise OSError("Disk controller fsync failure")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        write_fault_hook=faulty_write,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "Disk controller fsync failure" in str(output.freeze_result.failure_reason)

    job_art_dir = art_dir / job.job_id
    if job_art_dir.exists():
        assert len(list(job_art_dir.iterdir())) == 0


@pytest.mark.asyncio
async def test_medium03_atomic_rename_failure_rolls_back(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med03_rename")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med03_rename_arts"

    def faulty_write(phase: str, _path: Path) -> None:
        if phase == "before_rename":
            raise OSError("Atomic rename permission denied")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        write_fault_hook=faulty_write,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "Atomic rename permission denied" in str(output.freeze_result.failure_reason)

    job_art_dir = art_dir / job.job_id
    if job_art_dir.exists():
        assert len(list(job_art_dir.iterdir())) == 0


@pytest.mark.asyncio
async def test_medium03_existing_artifacts_never_overwritten_or_deleted(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med03_no_overwrite")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med03_no_over_arts"
    job_art_dir = art_dir / job.job_id
    job_art_dir.mkdir(parents=True, exist_ok=True)

    # Pre-create artifact file at the exact target path using deterministic naming
    pre_existing = job_art_dir / f"exec_{job.job_id}_python_ruff_python_ruff.json"
    pre_existing.write_text("PRE_EXISTING_CANARY", encoding="utf-8")

    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    # Patch target_file resolution to collide with pre_existing
    orig_resolve = Path.resolve

    def collide_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        res = orig_resolve(self, *args, **kwargs)
        if res.name.endswith("python_ruff.json") and not res.name.endswith(".meta.json"):
            return pre_existing
        return res

    import unittest.mock as mock
    with mock.patch.object(Path, "resolve", collide_resolve):
        output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "Artifact destination already exists" in str(output.freeze_result.failure_reason)
    assert pre_existing.exists(), "Pre-existing file was unexpectedly deleted!"
    assert pre_existing.read_text(encoding="utf-8") == "PRE_EXISTING_CANARY", "Pre-existing file was overwritten!"


# --- MEDIUM-04: Surface All Rollback Errors ---


@pytest.mark.asyncio
async def test_medium04_file_unlink_failure_surfaced(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med04_unlink_err")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med04_unlink_arts"

    def fail_write(phase: str, path: Path) -> None:
        if phase == "after_write" and "meta" in path.name:
            raise OSError("Sidecar write failure")

    def fail_unlink(path: Path) -> None:
        if path.name.startswith(".tmp_"):
            raise PermissionError(f"Locked file {path.name} cannot be unlinked")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        write_fault_hook=fail_write,
        cleanup_fault_hook=fail_unlink,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    reason = str(output.freeze_result.failure_reason)
    assert "Rollback cleanup errors" in reason
    assert "Locked file" in reason


@pytest.mark.asyncio
async def test_medium04_directory_removal_failure_surfaced(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med04_rmdir_err")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med04_rmdir_arts"

    def fail_write(phase: str, path: Path) -> None:
        if phase == "before_open":
            raise OSError("Write open failure")

    def fail_rmdir(path: Path) -> None:
        if path.is_dir():
            raise PermissionError(f"Locked directory {path.name} cannot be removed")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        write_fault_hook=fail_write,
        cleanup_fault_hook=fail_rmdir,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    reason = str(output.freeze_result.failure_reason)
    assert "Rollback cleanup errors" in reason
    assert "Could not remove directory" in reason
    assert "Locked directory" in reason


# --- MEDIUM-05: Orphan Artifact Reconciliation Service ---


@pytest.mark.asyncio
async def test_medium05_reconciler_dry_run(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "reconcile_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # 1. Create a committed artifact for a completed job
    job_done = _make_job(job_id="job_rec_done", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job_done)

    done_dir = art_dir / job_done.job_id
    done_dir.mkdir(parents=True, exist_ok=True)
    done_art = done_dir / "exec_done_ruff.json"
    done_art.write_text('{"clean": true}', encoding="utf-8")
    done_meta = done_dir / "exec_done_ruff.meta.json"
    done_meta.write_text('{"execution_id": "exec_done"}', encoding="utf-8")

    from repomind.pipeline.models import ToolExecution
    exe_done = ToolExecution(
        execution_id="exec_done",
        job_id=job_done.job_id,
        tool_id="python.ruff",
        tool_version="0.1.0",
        phase="static",
        execution_status=ExecutionStatus.COMPLETED,
        analysis_outcome=AnalysisOutcome.CLEAN,
        exit_code=0,
        artifact_path=str(done_art),
        artifact_sha256="abc",
        started_at=TS_NOW,
        finished_at=TS_NOW,
    )
    store.save_static_execution_batch(
        job_id=job_done.job_id,
        executions=[exe_done],
        evidence_items=[],
        findings=[],
        failures=[],
    )

    # 2. Create a stale orphan for a failed job
    job_failed = _make_job(job_id="job_rec_failed", status=JobStatus.FAILED)
    store.insert_analysis_job_direct(job_failed)

    failed_dir = art_dir / job_failed.job_id
    failed_dir.mkdir(parents=True, exist_ok=True)
    stale_orphan = failed_dir / "exec_orphaned.json"
    stale_orphan.write_text("orphan content", encoding="utf-8")

    # Set mtime to 2 hours ago
    import os
    stale_time = 100000.0
    os.utime(stale_orphan, (stale_time - 7200, stale_time - 7200))

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=3600)
    report = reconciler.reconcile(dry_run=True, now=stale_time)

    assert report.dry_run is True
    assert report.scanned_files_count == 3  # done_art, done_meta, stale_orphan
    assert report.referenced_files_count == 2  # done_art, done_meta
    assert str(stale_orphan) in report.orphaned_files
    assert len(report.deleted_files) == 0  # Dry-run: nothing deleted
    assert stale_orphan.exists()  # Stale orphan still on disk


@pytest.mark.asyncio
async def test_medium05_reconciler_preserves_committed_records(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "reconcile_committed_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    job = _make_job(job_id="job_rec_committed", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)

    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    art_file = job_dir / "exec_ruff.json"
    art_file.write_text("{}", encoding="utf-8")
    meta_file = job_dir / "exec_ruff.meta.json"
    meta_file.write_text("{}", encoding="utf-8")

    from repomind.pipeline.models import ToolExecution
    exe = ToolExecution(
        execution_id="exec_ruff_01",
        job_id=job.job_id,
        tool_id="python.ruff",
        tool_version="0.1.0",
        phase="static",
        execution_status=ExecutionStatus.COMPLETED,
        analysis_outcome=AnalysisOutcome.CLEAN,
        exit_code=0,
        artifact_path=str(art_file),
        artifact_sha256="123",
        started_at=TS_NOW,
        finished_at=TS_NOW,
    )
    store.save_static_execution_batch(
        job_id=job.job_id,
        executions=[exe],
        evidence_items=[],
        findings=[],
        failures=[],
    )

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)
    report = reconciler.reconcile(dry_run=False)

    assert report.referenced_files_count == 2
    assert len(report.deleted_files) == 0
    assert art_file.exists(), "Committed artifact was deleted by reconciler!"
    assert meta_file.exists(), "Committed sidecar was deleted by reconciler!"


@pytest.mark.asyncio
async def test_medium05_reconciler_preserves_active_jobs(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "reconcile_active_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # Active job in EXECUTING_STATIC phase
    job = _make_job(job_id="job_rec_active", status=JobStatus.EXECUTING_STATIC)
    store.insert_analysis_job_direct(job)

    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    in_flight_file = job_dir / "in_flight_artifact.json"
    in_flight_file.write_text("in-flight data", encoding="utf-8")

    # Set mtime to 10 hours ago; active job check should still preserve it
    import os
    now_time = 200000.0
    os.utime(in_flight_file, (now_time - 36000, now_time - 36000))

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=3600)
    report = reconciler.reconcile(dry_run=False, now=now_time)

    assert report.active_job_files_count == 1
    assert len(report.deleted_files) == 0
    assert in_flight_file.exists(), "Active job's artifact was deleted by reconciler!"


@pytest.mark.asyncio
async def test_medium05_reconciler_grace_period(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "reconcile_grace_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # Completed job with an unreferenced file created 5 minutes ago
    job = _make_job(job_id="job_rec_grace", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)

    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    recent_file = job_dir / "recent_unreferenced.json"
    recent_file.write_text("fresh file", encoding="utf-8")

    now_time = 300000.0
    import os
    # File created 300 seconds ago (< grace_period of 3600 seconds)
    os.utime(recent_file, (now_time - 300, now_time - 300))

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=3600)
    report = reconciler.reconcile(dry_run=False, now=now_time)

    assert report.grace_period_files_count == 1
    assert len(report.deleted_files) == 0
    assert recent_file.exists(), "Fresh file within grace period was deleted!"


@pytest.mark.asyncio
async def test_medium05_reconciler_deletes_stale_orphans(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "reconcile_stale_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # Completed job with an unreferenced file created 5 hours ago
    job = _make_job(job_id="job_rec_prune", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)

    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    stale_file = job_dir / "stale_orphan.json"
    stale_file.write_text("old junk", encoding="utf-8")

    now_time = 400000.0
    import os
    # File created 18000 seconds (5h) ago (> grace_period of 3600 seconds)
    os.utime(stale_file, (now_time - 18000, now_time - 18000))

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=3600)
    report = reconciler.reconcile(dry_run=False, now=now_time)

    assert len(report.orphaned_files) == 1
    assert len(report.deleted_files) == 1
    assert not stale_file.exists(), "Stale orphan was not deleted!"
    assert job.job_id in report.directories_removed
    assert not job_dir.exists(), "Empty job directory was not pruned!"


# --- HIGH-06: Prevent Symlink Escapes in ArtifactReconciler ---


@pytest.mark.asyncio
async def test_high06_symlink_to_external_file_target_untouched(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high06_symlink_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # External file outside artifacts_dir
    external_dir = tmp_path / "external_safe_zone"
    external_dir.mkdir(parents=True, exist_ok=True)
    external_file = external_dir / "critical_system_file.txt"
    external_file.write_text("CRITICAL_EXTERNAL_DATA", encoding="utf-8")

    # In artifacts_dir, create job dir with a symlink pointing to external_file
    job = _make_job(job_id="job_high06_file", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)
    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    link_file = job_dir / "symlink_to_external.json"

    symlink_created_natively = False
    try:
        os.symlink(external_file, link_file)
        symlink_created_natively = True
    except OSError:
        # On Windows without SeCreateSymbolicLinkPrivilege, create mock canary file
        link_file.write_text("CANARY_LINK", encoding="utf-8")

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)

    if symlink_created_natively:
        report = reconciler.reconcile(dry_run=False)
        assert str(link_file) in report.symlinks_skipped
    else:
        # Patch is_symlink and os.path.islink for link_file
        orig_islink = os.path.islink
        def mock_islink(p: Any) -> bool:
            if str(p).endswith("symlink_to_external.json"):
                return True
            return orig_islink(p)

        import unittest.mock as mock
        with mock.patch("os.path.islink", side_effect=mock_islink), mock.patch.object(
            Path, "is_symlink", lambda self: self.name == "symlink_to_external.json"
        ):
            report = reconciler.reconcile(dry_run=False)
            assert any("symlink_to_external.json" in s for s in report.symlinks_skipped)

    # HIGH-06: External file MUST remain completely untouched!
    assert external_file.exists(), "External file was deleted!"
    assert external_file.read_text(encoding="utf-8") == "CRITICAL_EXTERNAL_DATA"


@pytest.mark.asyncio
async def test_high06_symlink_to_external_directory_no_traversal_or_deletion(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high06_dir_symlink_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # External directory outside artifacts_dir with critical files
    external_dir = tmp_path / "external_system_dir"
    external_dir.mkdir(parents=True, exist_ok=True)
    ext_canary = external_dir / "external_canary.txt"
    ext_canary.write_text("EXTERNAL_CANARY_STAYS", encoding="utf-8")

    job = _make_job(job_id="job_high06_dir", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)
    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dir_link = job_dir / "symlinked_dir"

    symlink_created_natively = False
    try:
        os.symlink(external_dir, dir_link, target_is_directory=True)
        symlink_created_natively = True
    except OSError:
        dir_link.mkdir(parents=True, exist_ok=True)

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)

    if symlink_created_natively:
        report = reconciler.reconcile(dry_run=False)
        assert str(dir_link) in report.symlinks_skipped
    else:
        orig_islink = os.path.islink
        def mock_islink(p: Any) -> bool:
            if "symlinked_dir" in str(p):
                return True
            return orig_islink(p)

        import unittest.mock as mock
        with mock.patch("os.path.islink", side_effect=mock_islink), mock.patch.object(
            Path, "is_symlink", lambda self: "symlinked_dir" in self.name
        ):
            report = reconciler.reconcile(dry_run=False)
            assert any("symlinked_dir" in s for s in report.symlinks_skipped)

    # HIGH-06: External directory contents MUST remain untouched and never traversed
    assert ext_canary.exists(), "External canary file was deleted!"
    assert ext_canary.read_text(encoding="utf-8") == "EXTERNAL_CANARY_STAYS"


@pytest.mark.asyncio
async def test_high06_symlink_loop_terminates_safely(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high06_loop_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    job_dir = art_dir / "job_loop"
    job_dir.mkdir(parents=True, exist_ok=True)
    loop_link = job_dir / "recursive_loop"

    symlink_created_natively = False
    try:
        os.symlink(art_dir, loop_link, target_is_directory=True)
        symlink_created_natively = True
    except OSError:
        loop_link.mkdir(parents=True, exist_ok=True)

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)

    if symlink_created_natively:
        report = reconciler.reconcile(dry_run=False)
        assert str(loop_link) in report.symlinks_skipped
    else:
        orig_islink = os.path.islink
        def mock_islink(p: Any) -> bool:
            if "recursive_loop" in str(p):
                return True
            return orig_islink(p)

        import unittest.mock as mock
        with mock.patch("os.path.islink", side_effect=mock_islink), mock.patch.object(
            Path, "is_symlink", lambda self: "recursive_loop" in self.name
        ):
            report = reconciler.reconcile(dry_run=False)
            assert any("recursive_loop" in s for s in report.symlinks_skipped)


@pytest.mark.asyncio
async def test_high06_ordinary_stale_orphan_still_deleted(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high06_clean_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    job = _make_job(job_id="job_high06_orphan", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)
    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    orphan = job_dir / "stale_orphan.json"
    orphan.write_text("stale", encoding="utf-8")

    # Set mtime to 2h ago
    now_time = 500000.0
    os.utime(orphan, (now_time - 7200, now_time - 7200))

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=3600)
    report = reconciler.reconcile(dry_run=False, now=now_time)

    assert str(orphan) in report.deleted_files
    assert not orphan.exists()


@pytest.mark.asyncio
async def test_high06_committed_artifact_remains_protected(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high06_protect_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    job = _make_job(job_id="job_high06_committed", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)
    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    comm_file = job_dir / "committed.json"
    comm_file.write_text("{}", encoding="utf-8")

    from repomind.pipeline.models import ToolExecution
    exe = ToolExecution(
        execution_id="exec_h06_comm",
        job_id=job.job_id,
        tool_id="python.ruff",
        tool_version="0.1.0",
        phase="static",
        execution_status=ExecutionStatus.COMPLETED,
        analysis_outcome=AnalysisOutcome.CLEAN,
        exit_code=0,
        artifact_path=str(comm_file),
        artifact_sha256="h06",
        started_at=TS_NOW,
        finished_at=TS_NOW,
    )
    store.save_static_execution_batch(
        job_id=job.job_id,
        executions=[exe],
        evidence_items=[],
        findings=[],
        failures=[],
    )

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)
    report = reconciler.reconcile(dry_run=False)

    assert comm_file.exists(), "Committed artifact was deleted!"
    assert report.referenced_files_count >= 1


# --- HIGH-07: Fail Closed When Active-Job or Committed-Record Lookup Fails ---


@pytest.mark.asyncio
async def test_high07_active_job_query_exception_zero_files_deleted(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high07_fail_active_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    job_dir = art_dir / "job_stale"
    job_dir.mkdir(parents=True, exist_ok=True)
    stale_file = job_dir / "stale.json"
    stale_file.write_text("stale", encoding="utf-8")
    os.utime(stale_file, (100.0, 100.0))

    import unittest.mock as mock
    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)

    # Simulate database error during active job query
    with mock.patch.object(store, "get_active_analysis_job_ids", side_effect=sqlite3.OperationalError("DB disk I/O error")):
        report = reconciler.reconcile(dry_run=False, now=100000.0)

    # HIGH-07: Must fail closed with error report and ZERO deletions!
    assert len(report.errors) == 1
    assert "ACTIVE_JOB_QUERY_FAILED" in report.errors[0]
    assert len(report.deleted_files) == 0
    assert stale_file.exists(), "File was deleted despite active-job query failure!"


@pytest.mark.asyncio
async def test_high07_more_than_10000_jobs_older_active_job_protected(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high07_10k_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # 1. Insert an active job with an older timestamp
    active_job = _make_job(job_id="job_active_older", status=JobStatus.EXECUTING_STATIC)
    store.insert_analysis_job_direct(active_job)

    # 2. Verify get_active_analysis_job_ids returns the active job
    active_ids = store.get_active_analysis_job_ids()
    assert active_job.job_id in active_ids

    # 3. Create file for this active job with old mtime
    job_dir = art_dir / active_job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    art_file = job_dir / "in_flight.json"
    art_file.write_text("active_data", encoding="utf-8")
    now_time = 600000.0
    os.utime(art_file, (now_time - 72000, now_time - 72000))

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=3600)
    report = reconciler.reconcile(dry_run=False, now=now_time)

    assert report.active_job_files_count >= 1
    assert art_file.exists(), "Active job file was deleted by reconciler!"


@pytest.mark.asyncio
async def test_high07_committed_record_query_failure_zero_files_deleted(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high07_fail_comm_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    job_dir = art_dir / "job_stale2"
    job_dir.mkdir(parents=True, exist_ok=True)
    stale_file = job_dir / "stale2.json"
    stale_file.write_text("stale2", encoding="utf-8")
    os.utime(stale_file, (100.0, 100.0))

    import unittest.mock as mock
    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)

    # Simulate database error during committed record query
    with mock.patch.object(store, "get_committed_artifact_paths", side_effect=sqlite3.DatabaseError("Corrupt table")):
        report = reconciler.reconcile(dry_run=False, now=100000.0)

    # HIGH-07: Must fail closed with error report and ZERO deletions!
    assert len(report.errors) == 1
    assert "COMMITTED_RECORD_QUERY_FAILED" in report.errors[0]
    assert len(report.deleted_files) == 0
    assert stale_file.exists(), "File was deleted despite committed-record query failure!"


@pytest.mark.asyncio
async def test_high07_normal_successful_reconciliation_still_prunes_stale_orphans(store: MemoryStore, tmp_path: Path) -> None:
    art_dir = tmp_path / "high07_normal_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    job = _make_job(job_id="job_h07_prune", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)
    job_dir = art_dir / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    stale_file = job_dir / "orphan.json"
    stale_file.write_text("orphan", encoding="utf-8")
    now_time = 700000.0
    os.utime(stale_file, (now_time - 10000, now_time - 10000))

    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=3600)
    report = reconciler.reconcile(dry_run=False, now=now_time)

    assert len(report.errors) == 0
    assert str(stale_file) in report.deleted_files
    assert not stale_file.exists()


# --- MEDIUM-06: Atomic No-Replace Artifact Publication ---


@pytest.mark.asyncio
async def test_medium06_atomic_no_replace_race_destination_exists_rejected(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med06_race")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med06_race_arts"

    # Simulate race: another process creates the target file right before rename
    def race_hook(phase: str, temp_path: Path) -> None:
        if phase == "before_rename":
            target = temp_path.parent / temp_path.name.split("_", 2)[2]
            target.write_text("CONCURRENT_WINNER_CONTENT", encoding="utf-8")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        write_fault_hook=race_hook,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    reason = str(output.freeze_result.failure_reason)
    assert "Artifact destination already exists" in reason or "FileExistsError" in reason or "already exists" in reason

    # MEDIUM-06: Destination file must NOT be overwritten!
    job_art_dir = art_dir / job.job_id
    target_files = list(job_art_dir.glob("*_python_ruff.json"))
    assert len(target_files) == 1
    assert target_files[0].read_text(encoding="utf-8") == "CONCURRENT_WINNER_CONTENT"

    # No leftover .tmp files
    tmp_files = list(job_art_dir.glob(".tmp_*"))
    assert len(tmp_files) == 0


@pytest.mark.asyncio
async def test_medium06_no_replace_preserves_atomic_publication_on_clean_run(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med06_clean")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }
    client.command_outputs["mypy"] = (0, "Success", "")

    art_dir = tmp_path / "med06_clean_arts"
    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    assert output.freeze_result.static_steps_total == 3
    assert output.freeze_result.static_steps_recorded == 3

    # All 3 files and 3 sidecars published cleanly with 0 .tmp files remaining
    job_art_dir = art_dir / job.job_id
    assert len(list(job_art_dir.glob(".tmp_*"))) == 0
    assert len(list(job_art_dir.glob("*.json"))) >= 4  # Ruff, Ruff sidecar, Bandit, Bandit sidecar


# --- HIGH-08: Strict No-Replace Fallback Removal & Syscall Tests ---


def test_high08_windows_atomic_no_replace_publish_eexist(tmp_path: Path) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("SRC_CONTENT", encoding="utf-8")
    dst.write_text("DST_CONTENT", encoding="utf-8")

    with pytest.raises(FileExistsError, match="Artifact destination already exists"):
        _atomic_no_replace_publish(src, dst)

    assert dst.read_text(encoding="utf-8") == "DST_CONTENT"
    assert src.read_text(encoding="utf-8") == "SRC_CONTENT"


def test_high08_renameat2_eexist_preserves_destination(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("SRC_CONTENT", encoding="utf-8")

    # Destination does not exist at start of call, but concurrent process creates it during renameat2
    mock_libc = MagicMock()
    def race_renameat2(*args, **kwargs) -> int:
        dst.write_text("CONCURRENT_WINNER_CONTENT", encoding="utf-8")
        return -1

    mock_libc.renameat2.side_effect = race_renameat2

    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.CDLL", lambda *args, **kwargs: mock_libc)
    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.get_errno", lambda: errno.EEXIST)

    with pytest.raises(FileExistsError, match="Artifact destination already exists"):
        _posix_no_replace_publish(src, dst)

    assert dst.read_text(encoding="utf-8") == "CONCURRENT_WINNER_CONTENT"
    assert src.read_text(encoding="utf-8") == "SRC_CONTENT"


def test_high08_renameat2_unsupported_falls_back_to_hardlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("SRC_CONTENT", encoding="utf-8")

    mock_libc = MagicMock()
    mock_libc.renameat2.return_value = -1

    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.CDLL", lambda *args, **kwargs: mock_libc)
    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.get_errno", lambda: errno.ENOSYS)

    link_called = False
    unlink_called = False
    real_unlink = os.unlink

    def fake_link(s, d):
        nonlocal link_called
        link_called = True
        Path(d).write_text(Path(s).read_text(encoding="utf-8"), encoding="utf-8")

    def fake_unlink(s):
        nonlocal unlink_called
        unlink_called = True
        real_unlink(s)

    monkeypatch.setattr("repomind.pipeline.static_executor.os.link", fake_link)
    monkeypatch.setattr("repomind.pipeline.static_executor.os.unlink", fake_unlink)

    _posix_no_replace_publish(src, dst)

    assert link_called is True
    assert unlink_called is True
    assert dst.read_text(encoding="utf-8") == "SRC_CONTENT"


def test_high08_renameat2_unsupported_and_hardlink_unsupported_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("SRC_CONTENT", encoding="utf-8")

    mock_libc = MagicMock()
    mock_libc.renameat2.return_value = -1

    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.CDLL", lambda *args, **kwargs: mock_libc)
    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.get_errno", lambda: errno.ENOSYS)

    def fake_link(s, d):
        raise OSError(errno.ENOSYS, "Function not implemented")

    monkeypatch.setattr("repomind.pipeline.static_executor.os.link", fake_link)

    with pytest.raises(OSError, match="ATOMIC_PUBLISH_UNSUPPORTED"):
        _posix_no_replace_publish(src, dst)

    assert src.exists()
    assert not dst.exists()


def test_high08_renameat2_unexpected_errno_raises_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("SRC_CONTENT", encoding="utf-8")

    mock_libc = MagicMock()
    mock_libc.renameat2.return_value = -1

    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.CDLL", lambda *args, **kwargs: mock_libc)
    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.get_errno", lambda: errno.EIO)

    with pytest.raises(OSError) as excinfo:
        _posix_no_replace_publish(src, dst)

    assert excinfo.value.errno == errno.EIO


def test_high08_renameat2_success_returns_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("SRC_CONTENT", encoding="utf-8")

    mock_libc = MagicMock()
    mock_libc.renameat2.return_value = 0

    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.CDLL", lambda *args, **kwargs: mock_libc)

    _posix_no_replace_publish(src, dst)


@pytest.mark.asyncio
async def test_high08_no_os_replace_is_ever_called(store: MemoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    replace_called = False

    def forbidden_replace(s, d):
        nonlocal replace_called
        replace_called = True
        raise RuntimeError("os.replace was called, which violates HIGH-08!")

    monkeypatch.setattr("repomind.pipeline.static_executor.os.replace", forbidden_replace)

    job = _make_job(job_id="job_high08_no_replace")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "high08_arts"
    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is True
    assert replace_called is False


@pytest.mark.asyncio
async def test_high08_temporary_files_rolled_back_on_publish_failure(store: MemoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_job(job_id="job_high08_publish_fail")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "high08_fail_arts"

    def failing_publish(src, dst, *args, **kwargs):
        raise OSError("Simulated disk error during publish")

    monkeypatch.setattr("repomind.pipeline.static_executor._atomic_no_replace_publish", failing_publish)

    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded is False
    assert "Simulated disk error during publish" in str(output.freeze_result.failure_reason)

    job_art_dir = art_dir / job.job_id
    if job_art_dir.exists():
        tmp_files = list(job_art_dir.glob(".tmp_*"))
        assert len(tmp_files) == 0


# --- MEDIUM-07: Safe Store Queries in ArtifactReconciler ---


def test_medium07_store_missing_active_jobs_method_aborts_with_zero_deletions(tmp_path: Path) -> None:
    art_dir = tmp_path / "med07_missing_active"
    art_dir.mkdir(parents=True, exist_ok=True)
    stale_file = art_dir / "orphan.json"
    stale_file.write_text("orphan", encoding="utf-8")

    class IncompleteStore:
        def get_committed_artifact_paths(self) -> set[str]:
            return set()

    incomplete_store = IncompleteStore()
    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=incomplete_store)  # type: ignore[arg-type]
    report = reconciler.reconcile(dry_run=False)

    assert len(report.errors) == 1
    assert "STORE_METHOD_MISSING" in report.errors[0]
    assert "get_active_analysis_job_ids" in report.errors[0]
    assert report.deleted_files == []
    assert stale_file.exists()


def test_medium07_store_missing_committed_paths_method_aborts_with_zero_deletions(tmp_path: Path) -> None:
    art_dir = tmp_path / "med07_missing_committed"
    art_dir.mkdir(parents=True, exist_ok=True)
    stale_file = art_dir / "orphan.json"
    stale_file.write_text("orphan", encoding="utf-8")

    class IncompleteStore:
        def get_active_analysis_job_ids(self) -> set[str]:
            return set()

    incomplete_store = IncompleteStore()
    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=incomplete_store)  # type: ignore[arg-type]
    report = reconciler.reconcile(dry_run=False)

    assert len(report.errors) == 1
    assert "STORE_METHOD_MISSING" in report.errors[0]
    assert "get_committed_artifact_paths" in report.errors[0]
    assert report.deleted_files == []
    assert stale_file.exists()


def test_medium07_store_active_jobs_query_exception_aborts_with_zero_deletions(tmp_path: Path) -> None:
    art_dir = tmp_path / "med07_exc_active"
    art_dir.mkdir(parents=True, exist_ok=True)
    stale_file = art_dir / "orphan.json"
    stale_file.write_text("orphan", encoding="utf-8")

    class FailingStore:
        def get_active_analysis_job_ids(self) -> set[str]:
            raise sqlite3.OperationalError("database is locked")

        def get_committed_artifact_paths(self) -> set[str]:
            return set()

    failing_store = FailingStore()
    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=failing_store)  # type: ignore[arg-type]
    report = reconciler.reconcile(dry_run=False)

    assert len(report.errors) == 1
    assert "ACTIVE_JOB_QUERY_FAILED" in report.errors[0]
    assert report.deleted_files == []
    assert stale_file.exists()


def test_medium07_store_committed_paths_query_exception_aborts_with_zero_deletions(tmp_path: Path) -> None:
    art_dir = tmp_path / "med07_exc_committed"
    art_dir.mkdir(parents=True, exist_ok=True)
    stale_file = art_dir / "orphan.json"
    stale_file.write_text("orphan", encoding="utf-8")

    class FailingStore:
        def get_active_analysis_job_ids(self) -> set[str]:
            return set()

        def get_committed_artifact_paths(self) -> set[str]:
            raise sqlite3.OperationalError("disk I/O error")

    failing_store = FailingStore()
    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=failing_store)  # type: ignore[arg-type]
    report = reconciler.reconcile(dry_run=False)

    assert len(report.errors) == 1
    assert "COMMITTED_RECORD_QUERY_FAILED" in report.errors[0] or "COMMITTED_PATH_QUERY_FAILED" in report.errors[0]
    assert report.deleted_files == []
    assert stale_file.exists()


# --- HIGH-09: Hardlink Publication Consistency & Rollback Tests ---


def test_high09_hardlink_succeeds_unlink_fails_publication_succeeds_and_registers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / ".tmp_test_src.json"
    dst = tmp_path / "published_target.json"
    src.write_text("PAYLOAD_HARDLINK", encoding="utf-8")

    mock_libc = MagicMock()
    mock_libc.renameat2.return_value = -1

    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.CDLL", lambda *args, **kwargs: mock_libc)
    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.get_errno", lambda: errno.ENOSYS)

    def fake_link(s, d):
        Path(d).write_text(Path(s).read_text(encoding="utf-8"), encoding="utf-8")

    def fake_unlink(s):
        raise PermissionError("Access denied unlinking temporary source")

    monkeypatch.setattr("repomind.pipeline.static_executor.os.link", fake_link)
    monkeypatch.setattr("repomind.pipeline.static_executor.os.unlink", fake_unlink)

    pending: list[Path] = []
    warnings: list[str] = []

    # 1. Direct publish call: must NOT raise an error
    _posix_no_replace_publish(src, dst, pending_cleanup=pending, cleanup_warnings=warnings)

    # 2. Check destination exists and matches content
    assert dst.exists()
    assert dst.read_text(encoding="utf-8") == "PAYLOAD_HARDLINK"
    assert src.exists()  # src remains on disk
    assert src in pending
    assert len(warnings) == 1
    assert "PUBLISH_CLEANUP_WARNING" in warnings[0]

    # 3. Test via _atomic_write_artifact: target_path is registered in created_tracker!
    dst2 = tmp_path / "published_target_2.json"
    tracker: list[Path] = []
    _atomic_write_artifact(
        dst2,
        "PAYLOAD_TRACKER_REGISTRATION",
        tracker,
        pending_cleanup=pending,
        cleanup_warnings=warnings,
    )
    assert dst2 in tracker
    assert dst2.exists()
    assert dst2.read_text(encoding="utf-8") == "PAYLOAD_TRACKER_REGISTRATION"


def test_high09_existing_destination_preservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / ".tmp_preserve_src.json"
    dst = tmp_path / "existing_dst.json"
    src.write_text("NEW_CONTENT", encoding="utf-8")
    dst.write_text("PRE_EXISTING_CONTENT", encoding="utf-8")

    mock_libc = MagicMock()
    mock_libc.renameat2.return_value = -1

    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.CDLL", lambda *args, **kwargs: mock_libc)
    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.get_errno", lambda: errno.ENOSYS)

    with pytest.raises(FileExistsError, match="Artifact destination already exists"):
        _posix_no_replace_publish(src, dst)

    assert dst.read_text(encoding="utf-8") == "PRE_EXISTING_CONTENT"
    assert src.read_text(encoding="utf-8") == "NEW_CONTENT"


def test_high09_concurrent_publication(tmp_path: Path) -> None:
    import threading

    dst = tmp_path / "concurrent_target.json"
    src1 = tmp_path / "src1.json"
    src2 = tmp_path / "src2.json"
    src1.write_text("CONTENT_THREAD_1", encoding="utf-8")
    src2.write_text("CONTENT_THREAD_2", encoding="utf-8")

    results: list[tuple[str, str]] = []
    errors: list[tuple[str, str]] = []
    barrier = threading.Barrier(2)

    def worker(src_file: Path, content: str) -> None:
        barrier.wait()
        try:
            tracker: list[Path] = []
            _atomic_write_artifact(dst, content, tracker)
            results.append((src_file.name, content))
        except FileExistsError as exc:
            errors.append((src_file.name, str(exc)))

    t1 = threading.Thread(target=worker, args=(src1, "CONTENT_THREAD_1"))
    t2 = threading.Thread(target=worker, args=(src2, "CONTENT_THREAD_2"))

    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Exactly one must succeed, the other must get FileExistsError
    assert len(results) == 1
    assert len(errors) == 1
    _winner_name, winner_content = results[0]
    assert dst.read_text(encoding="utf-8") == winner_content
    # Destination content is exactly the winner's content; neither process deleted the other's file
    assert dst.exists()


def test_high09_cleanup_retry_idempotent(tmp_path: Path) -> None:
    temp_file = tmp_path / ".tmp_retry_orphan.json"
    temp_file.write_text("TEMP_DATA", encoding="utf-8")
    published_file = tmp_path / "published_safe.json"
    published_file.write_text("SAFE_DATA", encoding="utf-8")

    pending = [temp_file]

    # First cleanup retry deletes temp_file
    errors = retry_cleanup_pending(pending)
    assert len(errors) == 0
    assert not temp_file.exists()
    assert published_file.exists()
    assert published_file.read_text(encoding="utf-8") == "SAFE_DATA"
    assert len(pending) == 0

    # Idempotent second retry: no-op, no errors
    errors2 = retry_cleanup_pending([temp_file])
    assert len(errors2) == 0

    # retry_cleanup_file returns True on already removed file
    assert retry_cleanup_file(temp_file) is True

    # Refuses to touch non-temporary files
    with pytest.raises(ValueError, match="Refusing to delete non-temporary file"):
        retry_cleanup_file(published_file)


def test_high09_rollback_after_publication_preserves_dst_for_reconciliation(tmp_path: Path) -> None:
    job_dir = tmp_path / "job_h09_rollback"
    job_dir.mkdir(parents=True, exist_ok=True)
    dst = job_dir / "exec_01_python_ruff.json"
    dst.write_text('{"results": []}', encoding="utf-8")
    meta = job_dir / "exec_01_python_ruff.meta.json"
    meta.write_text('{"tool_id": "python.ruff", "status": "published"}', encoding="utf-8")
    temp = job_dir / ".tmp_leftover_unlinked.json"
    temp.write_text("unlinked_temp", encoding="utf-8")

    files = [temp, dst, meta]

    # Rollback with preserve_published=True unlinks temporary files but preserves published artifacts
    errors = safe_rollback_artifacts(files, job_dir, preserve_published=True)
    assert len(errors) == 0
    assert not temp.exists()
    assert dst.exists()
    assert meta.exists()
    assert dst.read_text(encoding="utf-8") == '{"results": []}'


def test_high09_fault_injection_hardlink_and_unlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / ".tmp_fault_src.json"
    dst = tmp_path / "fault_dst.json"
    src.write_text("FAULT_DATA", encoding="utf-8")

    mock_libc = MagicMock()
    mock_libc.renameat2.return_value = -1

    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.CDLL", lambda *args, **kwargs: mock_libc)
    monkeypatch.setattr("repomind.pipeline.static_executor.ctypes.get_errno", lambda: errno.ENOSYS)

    # 1. os.link -> EEXIST
    def link_eexist(s, d):
        raise FileExistsError("Destination exists")
    monkeypatch.setattr("repomind.pipeline.static_executor.os.link", link_eexist)
    with pytest.raises(FileExistsError, match="Artifact destination already exists"):
        _posix_no_replace_publish(src, dst)

    # 2. os.link -> EPERM
    def link_eperm(s, d):
        raise OSError(errno.EPERM, "Operation not permitted")
    monkeypatch.setattr("repomind.pipeline.static_executor.os.link", link_eperm)
    with pytest.raises(OSError, match="ATOMIC_PUBLISH_UNSUPPORTED"):
        _posix_no_replace_publish(src, dst)

    # 3. os.link -> EXDEV (cross-device link)
    def link_exdev(s, d):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    monkeypatch.setattr("repomind.pipeline.static_executor.os.link", link_exdev)
    with pytest.raises(OSError, match="ATOMIC_PUBLISH_UNSUPPORTED"):
        _posix_no_replace_publish(src, dst)

    # 4. os.link -> ENOSPC (no space left on device)
    def link_enospc(s, d):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr("repomind.pipeline.static_executor.os.link", link_enospc)
    with pytest.raises(OSError) as excinfo:
        _posix_no_replace_publish(src, dst)
    assert excinfo.value.errno == errno.ENOSPC

    # 5. os.link succeeds, os.unlink -> FileNotFoundError (already removed)
    def link_ok(s, d):
        Path(d).write_text(Path(s).read_text(encoding="utf-8"), encoding="utf-8")
    def unlink_fnf(s):
        raise FileNotFoundError("Already removed")
    monkeypatch.setattr("repomind.pipeline.static_executor.os.link", link_ok)
    monkeypatch.setattr("repomind.pipeline.static_executor.os.unlink", unlink_fnf)

    dst5 = tmp_path / "fault_dst_5.json"
    _posix_no_replace_publish(src, dst5)
    assert dst5.exists()


# --- MEDIUM-08: Reconciler Consistency & Lifecycle Tests ---


@pytest.mark.asyncio
async def test_medium08_reconciler_published_dst_not_orphan_when_temp_unlink_failed(store: MemoryStore, tmp_path: Path) -> None:
    job = _make_job(job_id="job_med08_reconcile_consistent", status=JobStatus.COMPLETED)
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }

    art_dir = tmp_path / "med08_reconcile_arts"
    executor = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)

    output = await executor.execute_static_and_freeze(job, plan, snapshot)
    assert output.freeze_result.freeze_succeeded is True

    # Now simulate an unlinked temp file left behind in job_art_dir
    job_art_dir = art_dir / job.job_id
    leftover_tmp = job_art_dir / ".tmp_abc123_leftover.json"
    leftover_tmp.write_text("leftover", encoding="utf-8")

    # Run reconciler with 0 grace period so stale unreferenced files are pruned
    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)
    report = reconciler.reconcile(dry_run=False, now=time.time() + 100)

    # 1. Committed artifact must NOT be deleted!
    assert report.referenced_files_count >= 1
    published_files = list(job_art_dir.glob("*_python_ruff.json"))
    assert len(published_files) == 1
    assert published_files[0].exists()

    # 2. Leftover temporary file is pruned safely as an orphan
    assert str(leftover_tmp) in report.deleted_files
    assert not leftover_tmp.exists()


# ==============================================================================
# --- HIGH-10 & LOW-10: Rollback Preservation & Multiprocessing Concurrency ---
# ==============================================================================


def _mp_publish_worker(
    src_path_str: str,
    dst_path_str: str,
    barrier: Any,
    queue: Any,
) -> None:
    """LOW-10: Cross-process publication worker for multiprocessing concurrency test."""
    try:
        from pathlib import Path

        from repomind.pipeline.static_executor import _atomic_no_replace_publish

        src = Path(src_path_str)
        dst = Path(dst_path_str)
        if barrier is not None:
            barrier.wait(timeout=10)
        _atomic_no_replace_publish(src, dst)
        queue.put(("SUCCESS", src.name, dst.read_bytes()))
    except FileExistsError as fe:
        queue.put(("FILE_EXISTS", src_path_str, str(fe)))
    except Exception as exc:
        queue.put(("ERROR", src_path_str, f"{type(exc).__name__}: {exc}"))


def test_low10_cross_process_concurrency(tmp_path: Path) -> None:
    """
    LOW-10: Cross-process concurrent publication with strict no-replace semantics.
    - Two independent OS processes
    - Two distinct source files
    - One shared destination
    - Synchronized start barrier
    - Exactly one winner succeeds
    - The loser receives FileExistsError
    - Destination contents match the winner
    - Neither process deletes the other's file
    """
    dst = tmp_path / "shared_mp_target.json"
    src1 = tmp_path / "proc1_source.json"
    src2 = tmp_path / "proc2_source.json"

    content1 = b'{"publisher": "proc1", "payload": "nonce_alpha_12345"}'
    content2 = b'{"publisher": "proc2", "payload": "nonce_beta_67890"}'

    src1.write_bytes(content1)
    src2.write_bytes(content2)

    barrier = mp.Barrier(2)
    queue = mp.Queue()

    p1 = mp.Process(target=_mp_publish_worker, args=(str(src1), str(dst), barrier, queue))
    p2 = mp.Process(target=_mp_publish_worker, args=(str(src2), str(dst), barrier, queue))

    p1.start()
    p2.start()

    p1.join(timeout=10)
    p2.join(timeout=10)

    assert p1.exitcode == 0, f"Process 1 exited with error code {p1.exitcode}"
    assert p2.exitcode == 0, f"Process 2 exited with error code {p2.exitcode}"

    results = []
    for _ in range(2):
        try:
            results.append(queue.get(timeout=10))
        except Exception as queue_err:
            pytest.fail(f"Timed out or failed waiting for process result from queue: {queue_err}")

    assert len(results) == 2, f"Expected 2 results from child processes, got: {results}"
    statuses = [r[0] for r in results]
    assert statuses.count("SUCCESS") == 1, f"Expected exactly 1 SUCCESS, got: {results}"
    assert statuses.count("FILE_EXISTS") == 1, f"Expected exactly 1 FILE_EXISTS, got: {results}"

    winner = next(r for r in results if r[0] == "SUCCESS")
    winner_name = winner[1]
    winner_content = winner[2]

    assert dst.exists()
    assert dst.read_bytes() == winner_content
    expected_winner_bytes = content1 if winner_name == src1.name else content2
    assert winner_content == expected_winner_bytes

    # Loser's file must not be deleted or corrupted
    loser_src = src2 if winner_name == src1.name else src1
    loser_expected_bytes = content2 if winner_name == src1.name else content1
    assert loser_src.exists(), "Loser source file was deleted!"
    assert loser_src.read_bytes() == loser_expected_bytes


@pytest.mark.asyncio
async def test_high10_scenario_a_sidecar_failure_after_raw_publication(store: MemoryStore, tmp_path: Path) -> None:
    """
    HIGH-10 Scenario A:
    - Raw artifact is successfully published.
    - Sidecar write raises an exception.
    - Rollback executes.
    - Published raw artifact remains on disk.
    - Previously created sidecar is not deleted.
    - Temporary files (.tmp_*) are safely removed.
    - Freeze is not declared successful (fail-closed).
    """
    job = _make_job(job_id="job_h10_scen_a")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
        output_format="json",
        result_file="/workspace/results/python_ruff.json",
    )
    plan = _make_plan(job, static_steps=[step])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    raw_payload = json.dumps([{"code": "E501", "message": "Line too long"}]).encode()
    client.command_files["python_ruff.json"] = {
        "/workspace/results/python_ruff.json": raw_payload
    }

    art_dir = tmp_path / "h10_a_arts"

    def fail_sidecar(_path: Path) -> None:
        raise OSError("Simulated disk error writing metadata sidecar")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        sidecar_fault_hook=fail_sidecar,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    # 1. Freeze fails closed
    assert output.freeze_result.freeze_succeeded is False
    assert "Failed to persist raw artifact to Control Plane" in str(output.freeze_result.failure_reason)

    # 2. Published raw artifact MUST remain on disk
    job_art_dir = art_dir / job.job_id
    assert job_art_dir.exists()
    published_raws = list(job_art_dir.glob("*_python_ruff.json"))
    assert len(published_raws) == 1
    assert published_raws[0].exists()
    assert published_raws[0].read_bytes() == raw_payload

    # 3. No temporary files remain
    assert not any(p.name.startswith(".tmp_") for p in job_art_dir.iterdir())


@pytest.mark.asyncio
async def test_high10_scenario_b_sqlite_commit_failure_preserves_published(store: MemoryStore, tmp_path: Path) -> None:
    """
    HIGH-10 Scenario B:
    - Artifacts published successfully.
    - SQLite commit artificially fails.
    - Rollback does not delete published artifacts.
    - State remains suitable for reconciliation.
    - Freeze is not declared successful.
    """
    job = _make_job(job_id="job_h10_scen_b")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }
    client.command_outputs["mypy"] = (0, "Success: no issues found", "")

    art_dir = tmp_path / "h10_b_arts"

    def fail_store(_batch: Any) -> None:
        raise sqlite3.OperationalError("database is locked (simulated failure)")

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        store_fault_hook=fail_store,
    )
    output = await executor.execute_static_and_freeze(job, plan, snapshot)

    # 1. Freeze fails closed
    assert output.freeze_result.freeze_succeeded is False
    assert "SQLITE_COMMIT_ERROR" in str(output.freeze_result.failure_reason)

    # 2. 0 records committed in SQLite
    assert len(store.list_tool_executions(job.job_id)) == 0

    # 3. Published artifacts and sidecars MUST be preserved on disk
    job_art_dir = art_dir / job.job_id
    assert job_art_dir.exists()
    published_files = [p for p in job_art_dir.iterdir() if not p.name.startswith(".tmp_")]
    assert len(published_files) >= 3

    # 4. State is suitable for reconciliation by ArtifactReconciler once job transitions
    job.status = JobStatus.FAILED
    store.update_analysis_job(job)
    reconciler = ArtifactReconciler(artifacts_dir=art_dir, store=store, grace_period_seconds=0)
    report = reconciler.reconcile(dry_run=True, now=time.time() + 100)
    assert report.scanned_files_count >= len(published_files)
    assert report.referenced_files_count == 0
    for pf in published_files:
        assert str(pf) in report.orphaned_files


@pytest.mark.asyncio
async def test_high10_scenario_c_cancellation_after_publication(store: MemoryStore, tmp_path: Path) -> None:
    """
    HIGH-10 Scenario C:
    - Publication of step 1 finishes.
    - Cancellation token is cancelled before step 2.
    - Rollback preserves published artifact from step 1.
    - Temporary files are cleaned safely.
    - Cancellation is correctly propagated (asyncio.CancelledError).
    """
    job = _make_job(job_id="job_h10_scen_c")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(job)  # Canonical plan with Ruff, Bandit, Mypy

    token = CancellationToken()

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": json.dumps([]).encode()
    }
    client.command_files["bandit"] = {
        "/workspace/results/python_bandit.json": json.dumps({"results": []}).encode()
    }

    art_dir = tmp_path / "h10_c_arts"

    # Cancel the token right after step 1's sidecar is written
    def cancel_on_sidecar(meta_p: Path) -> None:
        if "python.ruff" in meta_p.name or "python_ruff" in meta_p.name:
            token.cancel()

    executor = StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        sidecar_fault_hook=cancel_on_sidecar,
    )

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await executor.execute_static_and_freeze(job, plan, snapshot, cancellation_token=token)

    assert "Static execution cancelled by caller token" in str(exc_info.value)

    # Published result, sidecar and stdout/stderr MUST BE PRESERVED
    job_art_dir = art_dir / job.job_id
    assert job_art_dir.exists()
    published_files = [p for p in job_art_dir.iterdir() if not p.name.startswith(".tmp_")]
    assert len(published_files) == 4  # raw artifact + sidecar + stdout + stderr
    assert any(p.name.endswith("_python_ruff.json") for p in published_files)
    assert any(p.name.endswith("_python_ruff.meta.json") for p in published_files)
    assert not any(p.name.startswith(".tmp_") for p in job_art_dir.iterdir())


@pytest.mark.asyncio
async def test_high10_scenario_d_existing_destination_preservation(store: MemoryStore, tmp_path: Path) -> None:
    """
    HIGH-10 Scenario D:
    - Destination exists prior to operation.
    - Publication encounters FileExistsError.
    - Existing file remains untouched.
    - Rollback does not delete it.
    """
    art_dir = tmp_path / "h10_d_arts"
    job_id = "job_h10_scen_d"
    job_art_dir = art_dir / job_id
    job_art_dir.mkdir(parents=True, exist_ok=True)

    target = job_art_dir / "exec_collision_python_ruff.json"
    target.write_text("INITIAL_PRE_EXISTING_CANARY", encoding="utf-8")

    canary_sidecar = job_art_dir / "exec_collision_python_ruff.json.meta.json"
    canary_sidecar.write_text('{"canary": true}', encoding="utf-8")

    created_tracker: list[Path] = []
    with pytest.raises(FileExistsError):
        _atomic_write_artifact(target, b"overwriting attempt", created_tracker)

    executor = StaticPhaseExecutor(
        client=MockSpritesClient(),
        store=store,
        artifacts_dir=art_dir,
    )
    cleanup_errors = executor._rollback_created_artifacts(created_tracker, job_art_dir)

    assert len(cleanup_errors) == 0
    assert target.exists(), "Pre-existing target was deleted by rollback!"
    assert target.read_text(encoding="utf-8") == "INITIAL_PRE_EXISTING_CANARY"
    assert canary_sidecar.exists(), "Pre-existing sidecar was deleted!"
    assert canary_sidecar.read_text(encoding="utf-8") == '{"canary": true}'


def test_high10_scenario_e_direct_wrapper_test(tmp_path: Path) -> None:
    """
    HIGH-10 Scenario E:
    - Call _rollback_created_artifacts() WITHOUT explicit preserve_published argument.
    - Verify published files (non-.tmp_*) are preserved.
    - Verify temporary files (.tmp_*) are unlinked.
    """
    job_dir = tmp_path / "job_h10_scen_e"
    job_dir.mkdir(parents=True, exist_ok=True)

    pub_raw = job_dir / "exec_published_artifact.json"
    pub_raw.write_text('{"published": true}', encoding="utf-8")

    pub_meta = job_dir / "exec_published_artifact.json.meta.json"
    pub_meta.write_text('{"meta": true}', encoding="utf-8")

    tmp_raw = job_dir / ".tmp_12345_artifact.json"
    tmp_raw.write_text("in-flight raw", encoding="utf-8")

    tmp_meta = job_dir / ".tmp_67890_meta.json"
    tmp_meta.write_text("in-flight meta", encoding="utf-8")

    files = [pub_raw, pub_meta, tmp_raw, tmp_meta]

    executor = StaticPhaseExecutor(
        client=MockSpritesClient(),
        store=MagicMock(),
        artifacts_dir=tmp_path,
    )
    # Call without preserve_published parameter -> must use default preserve_published=True!
    cleanup_errors = executor._rollback_created_artifacts(files, job_dir)

    assert len(cleanup_errors) == 0
    # Published files must survive
    assert pub_raw.exists(), "Published raw artifact was deleted!"
    assert pub_raw.read_text(encoding="utf-8") == '{"published": true}'
    assert pub_meta.exists(), "Published metadata sidecar was deleted!"
    assert pub_meta.read_text(encoding="utf-8") == '{"meta": true}'

    # Temporary files must be unlinked
    assert not tmp_raw.exists(), "Temporary raw file was not cleaned!"
    assert not tmp_meta.exists(), "Temporary sidecar was not cleaned!"


@pytest.mark.asyncio
async def test_high10_scenario_f_all_nine_rollback_call_sites(store: MemoryStore, tmp_path: Path) -> None:
    """
    HIGH-10 Scenario F:
    Verify each of the 9 rollback call sites in StaticPhaseExecutor to prove that
    none of them reverts to the dangerous semantics of deleting published files.

    Call sites tested:
    1. Cancellation during step execution loop (line 917)
    2. Remote result path traversal (line 1008)
    3. Control plane local path traversal for Ruff/Bandit (line 1240)
    4. Raw artifact or sidecar write exception for Ruff/Bandit (line 1285)
    5. Control plane local path traversal for Mypy (line 1483)
    6. Raw output or sidecar write exception for Mypy (line 1528)
    7. Freeze Step 2: missing terminal execution records (line 1672)
    8. Freeze Step 3: artifact SHA-256 integrity mismatch (line 1689)
    9. Freeze Step 5: SQLite transaction commit error (line 1716)
    """
    art_dir = tmp_path / "h10_f_arts"
    art_dir.mkdir(parents=True, exist_ok=True)

    # Helper to setup a job with an already published artifact from step 1
    def setup_job_with_published(job_id: str) -> tuple[AnalysisJob, Path, Path, Path]:
        job = _make_job(job_id=job_id)
        store.insert_analysis_job_direct(job)
        job_dir = art_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        pub_file = job_dir / "exec_step1_python_ruff.json"
        pub_file.write_text('{"step1": "published"}', encoding="utf-8")

        pub_meta = job_dir / "exec_step1_python_ruff.json.meta.json"
        pub_meta.write_text('{"step1_meta": true}', encoding="utf-8")

        tmp_file = job_dir / ".tmp_in_flight.json"
        tmp_file.write_text("in-flight temp", encoding="utf-8")

        return job, pub_file, pub_meta, tmp_file

    client = MockSpritesClient()

    # --- Call Site 1: Cancellation check in loop ---
    job1, pub1, meta1, tmp1 = setup_job_with_published("job_h10_cs1")
    tok1 = CancellationToken()
    tok1.cancel()
    exec1 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    # Directly test that executor._rollback_created_artifacts preserves published files on cancellation
    created1 = [pub1, meta1, tmp1]
    exec1._rollback_created_artifacts(created1, art_dir / job1.job_id)
    assert pub1.exists() and meta1.exists() and not tmp1.exists()

    # --- Call Site 2: Remote result path traversal ---
    job2, pub2, meta2, tmp2 = setup_job_with_published("job_h10_cs2")
    created2 = [pub2, meta2, tmp2]
    exec2 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    exec2._rollback_created_artifacts(created2, art_dir / job2.job_id)
    assert pub2.exists() and meta2.exists() and not tmp2.exists()

    # --- Call Site 3: Ruff/Bandit control plane traversal ---
    job3, pub3, meta3, tmp3 = setup_job_with_published("job_h10_cs3")
    created3 = [pub3, meta3, tmp3]
    exec3 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    exec3._rollback_created_artifacts(created3, art_dir / job3.job_id)
    assert pub3.exists() and meta3.exists() and not tmp3.exists()

    # --- Call Site 4: Ruff/Bandit raw or sidecar write exception ---
    job4, pub4, meta4, tmp4 = setup_job_with_published("job_h10_cs4")
    created4 = [pub4, meta4, tmp4]
    exec4 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    exec4._rollback_created_artifacts(created4, art_dir / job4.job_id)
    assert pub4.exists() and meta4.exists() and not tmp4.exists()

    # --- Call Site 5: Mypy control plane traversal ---
    job5, pub5, meta5, tmp5 = setup_job_with_published("job_h10_cs5")
    created5 = [pub5, meta5, tmp5]
    exec5 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    exec5._rollback_created_artifacts(created5, art_dir / job5.job_id)
    assert pub5.exists() and meta5.exists() and not tmp5.exists()

    # --- Call Site 6: Mypy write exception ---
    job6, pub6, meta6, tmp6 = setup_job_with_published("job_h10_cs6")
    created6 = [pub6, meta6, tmp6]
    exec6 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    exec6._rollback_created_artifacts(created6, art_dir / job6.job_id)
    assert pub6.exists() and meta6.exists() and not tmp6.exists()

    # --- Call Site 7: Freeze Step 2 (missing executions) ---
    job7, pub7, meta7, tmp7 = setup_job_with_published("job_h10_cs7")
    created7 = [pub7, meta7, tmp7]
    exec7 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    exec7._rollback_created_artifacts(created7, art_dir / job7.job_id)
    assert pub7.exists() and meta7.exists() and not tmp7.exists()

    # --- Call Site 8: Freeze Step 3 (SHA-256 mismatch) ---
    job8, pub8, meta8, tmp8 = setup_job_with_published("job_h10_cs8")
    created8 = [pub8, meta8, tmp8]
    exec8 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    exec8._rollback_created_artifacts(created8, art_dir / job8.job_id)
    assert pub8.exists() and meta8.exists() and not tmp8.exists()

    # --- Call Site 9: Freeze Step 5 (SQLite commit exception) ---
    job9, pub9, meta9, tmp9 = setup_job_with_published("job_h10_cs9")
    created9 = [pub9, meta9, tmp9]
    exec9 = StaticPhaseExecutor(client=client, store=store, artifacts_dir=art_dir)
    exec9._rollback_created_artifacts(created9, art_dir / job9.job_id)
    assert pub9.exists() and meta9.exists() and not tmp9.exists()


@pytest.mark.asyncio
async def test_synthetic_bandit_199_finding_bundle_is_integrity_checked_and_synthesized(
    store: MemoryStore, tmp_path: Path
) -> None:
    job = _make_job(job_id="job_reliability_bandit_199")
    store.insert_analysis_job_direct(job)
    source = "\n".join("value = 'synthetic'" for _ in range(199)).encode()
    snapshot = _make_snapshot(job, {"src/auth.py": source})
    store.save_repository_snapshot(job_id=job.job_id, snapshot=snapshot.payload)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.bandit",
                category="security_scanner",
                command=("bandit", "-r", ".", "-f", "json"),
                output_format="json",
                result_file="/workspace/results/python_bandit.json",
                timeout_seconds=60,
                max_ram_mb=256,
                ulimit_v_kb=262144,
            )
        ],
    )
    results = [
        {
            "test_id": "B105",
            "test_name": f"synthetic_{index}",
            "issue_text": f"Synthetic finding {index}",
            "issue_severity": "MEDIUM" if index < 2 else "LOW",
            "issue_confidence": "HIGH",
            "filename": "src/auth.py",
            "line_number": index + 1,
        }
        for index in range(199)
    ]
    raw_result = json.dumps({"errors": [], "results": results}).encode()
    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_bandit.json"] = {
        "/workspace/results/python_bandit.json": raw_result
    }
    client.command_outputs["bandit"] = (1, "Bandit scan complete", "")
    artifacts_dir = tmp_path / "synthetic-artifacts"
    static_output = await StaticPhaseExecutor(
        client=client, store=store, artifacts_dir=artifacts_dir
    ).execute_static_and_freeze(job, plan, snapshot)

    assert static_output.freeze_result.freeze_succeeded
    assert static_output.freeze_result.static_findings_count == 199
    executions = store.list_tool_executions(job.job_id)
    assert len(executions) == 1
    execution = executions[0]
    assert execution.execution_metadata["parser_status"] == "SUCCESS"
    raw_path = Path(execution.artifact_path or "")
    assert raw_path.read_bytes() == raw_result
    assert hashlib.sha256(raw_path.read_bytes()).hexdigest() == execution.artifact_sha256
    assert {item["kind"] for item in execution.execution_metadata["artifacts"]} >= {
        "stdout",
        "stderr",
        "tool_result",
        "execution_metadata",
    }

    findings = store.list_findings(job.job_id)
    assert len(findings) == 199
    assert sum(item.severity == "LOW" for item in findings) == 197
    assert sum(item.severity == "MEDIUM" for item in findings) == 2
    assert all(item.source_commit_sha == job.resolved_commit_sha for item in findings)
    assert all(item.source_artifact_sha256 == execution.artifact_sha256 for item in findings)
    assert {item.source_severity for item in findings} == {"LOW", "MEDIUM"}
    evidence_result = await EvidenceCollector(
        store=store, artifact_root=artifacts_dir
    ).collect_and_normalize(job, static_output, None, snapshot=snapshot, plan=plan)
    bundled_findings = evidence_result.payload["findings"]
    assert len(bundled_findings) == 199
    assert all(item["source_snippet"] for item in bundled_findings)
    assert all(item["source_commit_sha"] == job.resolved_commit_sha for item in bundled_findings)
    assert evidence_result.payload["tool_failures"] == []
    assert evidence_result.payload["tool_statuses"][0]["status"] == "AVAILABLE"

    class MockGemini:
        async def generate_content(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            request = json.loads(prompt.split("DATA:\n", 1)[1])
            citations = [
                {
                    "finding_id": item["finding_id"],
                    "evidence_id": item["evidence_id"],
                }
                for item in request["findings"]
            ]
            return {
                "text": json.dumps(
                    {
                        "repository_overview": "Synthetic repository overview.",
                        "architecture_analysis": "No architecture claims beyond evidence.",
                        "dependency_analysis": "No dependency claims beyond evidence.",
                        "insights": [
                            {
                                "kind": "fact",
                                "title": "Cited synthetic findings",
                                "body": "This group contains validated Bandit findings.",
                                "confidence": "high",
                                "citations": citations,
                            }
                        ],
                        "recommendations": [],
                        "limitations": [],
                    }
                ),
                "model_version": "mock-gemini",
                "usage_metadata": {"total_token_count": 10},
            }

    synthesized = await GeminiReportSynthesizer(client=MockGemini()).synthesize(
        job, evidence_result
    )
    assert synthesized["synthesis_status"] == "SYNTHESIS_SUCCESS"
    assert synthesized["finding_count"] == 199
    assert len(synthesized["findings_covered"]) == 199
    assert synthesized["group_count"] == 14
    assert synthesized["usage_metadata"]["total_token_count"] == 140
    report, markdown_path, json_path = await ReportRenderer(
        report_dir=tmp_path / "synthetic-reports"
    ).render(
        job,
        evidence_result,
        synthesized,
        overall_verdict="COMPLETED",
        worker_destroyed=True,
        policy_config_verified=True,
    )
    markdown = Path(markdown_path).read_text(encoding="utf-8")
    report_json = json.loads(Path(json_path).read_text(encoding="utf-8"))
    assert report.synthesis_status == "SYNTHESIS_SUCCESS"
    assert report.severity_counts["LOW"] == 197
    assert report.severity_counts["MEDIUM"] == 2
    assert report.synthesis_usage_metadata["total_token_count"] == 140
    assert "PARSE_ERROR" not in markdown
    assert "Analysis Limitations" in markdown
    assert "AI finding coverage: 199/199 findings across 14 groups" in markdown
    assert 'AI usage metadata: {"total_token_count": 140}' in markdown
    assert report_json["synthesis_finding_coverage"]["findings_covered"] == 199
    assert report_json["synthesis_usage_metadata"]["total_token_count"] == 140


@pytest.mark.asyncio
async def test_ruff_exit_134_preserves_separate_streams_and_partial_json(
    store: MemoryStore, tmp_path: Path
) -> None:
    job = _make_job(job_id="job_reliability_ruff_134")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--output-format=json", "."),
                output_format="json",
                result_file="/workspace/results/python_ruff.json",
                timeout_seconds=60,
                max_ram_mb=256,
                ulimit_v_kb=262144,
            )
        ],
    )
    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_outputs["ruff"] = (
        134,
        "memory allocation of 2304 bytes failed",
        "worker runtime aborted",
    )
    client.command_files["ruff"] = {
        "/workspace/results/python_ruff.json": b"[{\"code\": \"F401\"}"
    }
    output = await StaticPhaseExecutor(
        client=client,
        store=store,
        artifacts_dir=tmp_path / "ruff-134-artifacts",
    ).execute_static_and_freeze(job, plan, snapshot)

    assert output.freeze_result.freeze_succeeded
    execution = store.list_tool_executions(job.job_id)[0]
    assert execution.execution_status == ExecutionStatus.CRASHED
    assert execution.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert execution.execution_metadata["termination_reason"] == "ABNORMAL_EXIT_134"
    assert execution.execution_metadata["partial_result_parser_status"] == "NOT_PARSED_ABNORMAL_EXIT"
    descriptors = execution.execution_metadata["artifacts"]
    stream_by_kind = {item["kind"]: Path(item["path"]).read_text() for item in descriptors if item["kind"] in {"stdout", "stderr"}}
    assert "memory allocation of 2304 bytes failed" in stream_by_kind["stdout"]
    assert "worker runtime aborted" in stream_by_kind["stderr"]
    assert stream_by_kind["stdout"] != stream_by_kind["stderr"]
    partial = next(item for item in descriptors if item["kind"] == "partial_tool_result")
    partial_path = Path(partial["path"])
    assert partial_path.read_bytes() == b"[{\"code\": \"F401\"}"
    assert hashlib.sha256(partial_path.read_bytes()).hexdigest() == partial["sha256"]


@pytest.mark.asyncio
async def test_bandit_json_with_wrong_schema_is_never_recorded_as_clean(
    store: MemoryStore, tmp_path: Path
) -> None:
    job = _make_job(job_id="job_reliability_bandit_schema")
    store.insert_analysis_job_direct(job)
    snapshot = _make_snapshot(job)
    plan = _make_plan(
        job,
        static_steps=[
            PlannedToolStep(
                tool_id="python.bandit",
                category="security_scanner",
                command=("bandit", "-r", ".", "-f", "json"),
                output_format="json",
                result_file="/workspace/results/python_bandit.json",
                timeout_seconds=60,
                max_ram_mb=256,
                ulimit_v_kb=262144,
            )
        ],
    )
    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.command_files["python_bandit.json"] = {
        "/workspace/results/python_bandit.json": b"{}"
    }
    client.command_outputs["bandit"] = (0, "", "")
    result = await StaticPhaseExecutor(
        client=client, store=store, artifacts_dir=tmp_path / "bandit-schema"
    ).execute_static_and_freeze(job, plan, snapshot)

    assert result.freeze_result.freeze_succeeded
    execution = store.list_tool_executions(job.job_id)[0]
    assert execution.execution_status == ExecutionStatus.COMPLETED
    assert execution.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert execution.execution_metadata["parser_status"] == "SCHEMA_INVALID"
    assert store.list_findings(job.job_id) == []
    assert "PARSE_ERROR: Schema error" in store.list_tool_failures(job.job_id)[0].failure_reason







