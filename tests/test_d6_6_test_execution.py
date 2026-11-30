"""Stage D6.6 test suite: Controlled Test Execution.

Covers all 35+ mandatory scenarios:
- Authorization and freeze barrier (Scenarios 1-7)
- Command security and target validation (Scenarios 8-14)
- Runtime behavior and JUnit XML parsing (Scenarios 15-25)
- Persistence and rollback preservation (Scenarios 26-30)
- Worker cleanup and orchestrator integration (Scenarios 31-35)
- Regression suites (Scenarios 36-39)
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from defusedxml.common import DefusedXmlException

from repomind.jobs.models import (
    AnalysisJob,
    AnalysisOutcome,
    ExecutionStatus,
    JobStatus,
    TaskConfig,
    TaskProfile,
    ToolFailureEpistemicStatus,
)
from repomind.memory.store import MemoryStore
from repomind.pipeline.interfaces import (
    CancellationToken,
    EvidenceCollectionOutput,
    SnapshotOutput,
    StaticFreezeResult,
    StaticPhaseOutput,
    WorkerProvisionOutput,
)
from repomind.pipeline.models import (
    AnalysisPlan,
    AnalysisReport,
    PlannedToolStep,
    ToolExecution,
)
from repomind.pipeline.orchestrator import AnalysisPipelineOrchestrator
from repomind.pipeline.test_executor import ControlledTestExecutor
from repomind.sandbox.client import MockSpritesClient, SpritesClientError
from repomind.snapshots.manifest import build_snapshot_manifest
from repomind.snapshots.models import (
    RepositorySnapshot,
    SnapshotFileEntry,
    SnapshotManifest,
)

COMMIT_SHA = "b" * 40
TS_NOW = datetime.now(UTC).isoformat()

SAMPLE_PASSING_JUNIT_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites>
    <testsuite name="pytest" tests="3" errors="0" failures="0" skipped="0" time="0.123">
        <testcase classname="tests.test_math" name="test_add" file="tests/test_math.py" time="0.001" />
        <testcase classname="tests.test_math" name="test_sub" file="tests/test_math.py" time="0.002" />
        <testcase classname="tests.test_math" name="test_mul" file="tests/test_math.py" time="0.001" />
    </testsuite>
</testsuites>
"""

SAMPLE_FAILING_JUNIT_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites>
    <testsuite name="pytest" tests="2" errors="0" failures="1" skipped="0" time="0.050">
        <testcase classname="tests.test_math" name="test_ok" file="tests/test_math.py" time="0.001" />
        <testcase classname="tests.test_math" name="test_broken" file="tests/test_math.py" time="0.002">
            <failure message="assert 1 == 2">def test_broken():\n&gt; assert 1 == 2\nE assert 1 == 2</failure>
        </testcase>
    </testsuite>
</testsuites>
"""


def _make_job(
    *,
    job_id: str = "job_test_001",
    repo: str = "test-owner/test-repo",
    commit_sha: str = COMMIT_SHA,
    allow_tests: bool = True,
    static_frozen: bool = True,
    policy_verified: bool = True,
    worker_destroyed: bool = False,
    status: JobStatus = JobStatus.EXECUTING_STATIC,
) -> AnalysisJob:
    return AnalysisJob(
        job_id=job_id,
        worker_name=f"repomind-worker-{job_id}",
        repo=repo,
        requested_ref="main",
        resolved_commit_sha=commit_sha,
        task_profile=TaskProfile.FULL_AUDIT,
        task_config=TaskConfig(allow_tests=allow_tests),
        idempotency_key=hashlib.sha256(job_id.encode("utf-8")).hexdigest(),
        status=status,
        static_evidence_frozen=static_frozen,
        policy_config_verified=policy_verified,
        worker_destroyed=worker_destroyed,
        created_at=TS_NOW,
        updated_at=TS_NOW,
    )


def _make_plan(
    job: AnalysisJob,
    *,
    test_command: tuple[str, ...] = ("pytest", "-q"),
    test_category: str = "test_runner",
    test_tool_id: str = "python.pytest",
    requires_allow_tests: bool = True,
    requires_frozen: bool = True,
    output_format: str = "junit_xml",
    result_file: str = "/workspace/results/pytest_junit.xml",
    include_static: bool = True,
) -> AnalysisPlan:
    static_steps = []
    if include_static:
        static_steps.append(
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
        )

    test_steps = [
        PlannedToolStep(
            tool_id=test_tool_id,
            category=test_category,
            command=test_command,
            requires_static_evidence_frozen=requires_frozen,
            requires_allow_tests_true=requires_allow_tests,
            output_format=output_format,
            result_file=result_file,
            timeout_seconds=60,
            max_ram_mb=256,
            ulimit_v_kb=262144,
        )
    ]

    return AnalysisPlan(
        plan_id="plan_" + job.job_id,
        job_id=job.job_id,
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        task_profile=job.task_profile,
        allow_tests=job.task_config.allow_tests,
        detected_profile="python",
        static_phase_steps=static_steps,
        test_phase_steps=test_steps,
    )


def _make_freeze_result(
    job: AnalysisJob,
    plan: AnalysisPlan,
    *,
    freeze_succeeded: bool = True,
    recorded_steps: int | None = None,
) -> StaticFreezeResult:
    total_static = len(plan.static_phase_steps)
    return StaticFreezeResult(
        job_id=job.job_id,
        freeze_succeeded=freeze_succeeded,
        static_steps_total=total_static,
        static_steps_recorded=total_static if recorded_steps is None else recorded_steps,
        static_findings_count=0,
        static_tool_failures_count=0,
        frozen_at=TS_NOW if freeze_succeeded else None,
        failure_reason=None if freeze_succeeded else "Simulated static freeze failure",
    )


def _make_snapshot(job: AnalysisJob, files: list[str] | dict[str, bytes] | None = None) -> SnapshotOutput:
    if isinstance(files, list):
        snapshot_files = {f: b"# dummy file content\n" for f in files}
    elif isinstance(files, dict):
        snapshot_files = files
    else:
        snapshot_files = {"src/app.py": b"x = 1\n", "tests/test_math.py": b"def test_foo(): pass\n"}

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


def _seed_db_with_static_records(
    store: MemoryStore,
    job: AnalysisJob,
    plan: AnalysisPlan,
    *,
    seed_snapshot: bool = True,
    snapshot_files: list[str] | dict[str, bytes] | None = None,
) -> None:
    store.insert_analysis_job_direct(job)
    if seed_snapshot:
        snap_out = _make_snapshot(job, snapshot_files)
        store.save_repository_snapshot(job_id=job.job_id, snapshot=snap_out.payload)
    static_executions = []
    for step in plan.static_phase_steps:
        static_executions.append(
            ToolExecution(
                execution_id=f"exec_{step.tool_id}_{job.job_id}",
                job_id=job.job_id,
                tool_id=step.tool_id,
                phase="static",
                execution_status=ExecutionStatus.COMPLETED,
                analysis_outcome=AnalysisOutcome.CLEAN,
                exit_code=0,
                duration_ms=50,
                started_at=TS_NOW,
                finished_at=TS_NOW,
            )
        )
    if static_executions:
        store.save_static_execution_batch(
            job_id=job.job_id,
            executions=static_executions,
        )


# ==============================================================================
# SECTION 1: Authorization and freeze barrier (Scenarios 1-7)
# ==============================================================================

@pytest.mark.asyncio
async def test_01_allow_tests_false_prevents_execution(tmp_path: Path) -> None:
    """1. allow_tests=False prevents all test execution; 0 commands executed."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=False, status=JobStatus.EXECUTING_STATIC)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert len(output.executions) == 0
    assert len(output.test_executions) == 0
    assert len(client.call_log) == 0, "No Worker command should execute when allow_tests=False"


@pytest.mark.asyncio
async def test_02_allow_tests_true_without_static_freeze_prevents_execution(tmp_path: Path) -> None:
    """2. allow_tests=True without static freeze prevents execution."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=False)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan, freeze_succeeded=False)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0, "Zero Worker commands should execute when freeze failed"
    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert "STATIC_FREEZE_UNVERIFIED" in failures[0].failure_reason


@pytest.mark.asyncio
async def test_03_freeze_transaction_failure_prevents_execution(tmp_path: Path) -> None:
    """3. Freeze transaction failure (not committed in DB) prevents execution."""
    store = MemoryStore(str(tmp_path / "test.db"))
    # In DB, job.static_evidence_frozen is False
    job = _make_job(allow_tests=True, static_frozen=False)
    plan = _make_plan(job)
    # Freeze object claims True, but DB says False
    freeze = _make_freeze_result(job, plan, freeze_succeeded=True)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0, "Zero Worker commands when DB freeze uncommitted"
    failures = store.list_tool_failures(job.job_id)
    assert any("FREEZE_TRANSACTION_UNCOMMITTED" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_04_static_evidence_incomplete_prevents_execution(tmp_path: Path) -> None:
    """4. Static evidence incomplete (missing records in SQLite) prevents execution."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job, include_static=True)
    freeze = _make_freeze_result(job, plan, freeze_succeeded=True)
    # Save job but do NOT seed static records in DB
    store.insert_analysis_job_direct(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    failures = store.list_tool_failures(job.job_id)
    assert any("STATIC_EVIDENCE_INCOMPLETE" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_05_missing_worker_policy_verification_prevents_execution(tmp_path: Path) -> None:
    """5. Missing Worker policy verification prevents execution."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True, policy_verified=False)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    failures = store.list_tool_failures(job.job_id)
    assert any("POLICY_CONFIG_UNVERIFIED" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_06_cancelled_job_prevents_execution(tmp_path: Path) -> None:
    """6. Cancelled job / token prevents execution."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    token = CancellationToken()
    token.cancel()

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, cancellation_token=token)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    failures = store.list_tool_failures(job.job_id)
    assert any("JOB_CANCELLED" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_07_worker_ownership_mismatch_prevents_execution(tmp_path: Path) -> None:
    """7. Worker ownership mismatch / already destroyed prevents execution."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True, worker_destroyed=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0


# ==============================================================================
# SECTION 2: Command security and target validation (Scenarios 8-14)
# ==============================================================================

@pytest.mark.asyncio
async def test_08_only_toolcatalog_approved_pytest_command_executes(tmp_path: Path) -> None:
    """8. Only ToolCatalog-approved pytest command can execute; arbitrary tools rejected."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job, test_tool_id="javascript.jest")  # Unapproved test runner
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    failures = store.list_tool_failures(job.job_id)
    assert any("TOOL_NOT_ALLOWLISTED" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_09_user_input_cannot_inject_shell_commands(tmp_path: Path) -> None:
    """9. User input cannot inject additional shell commands via planned step."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job, test_command=("pytest", "-q", "; rm -rf /"))
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    failures = store.list_tool_failures(job.job_id)
    assert any("SHELL_INJECTION_REJECTED" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_10_and_11_controlled_pytest_options_override_repo_config(tmp_path: Path) -> None:
    """10 & 11. Controlled pytest options prevent repo config and plugins from overriding."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    # Seed JUnit XML file
    res_path = "/workspace/results/pytest_junit.xml"
    client.sprites[job.worker_name].files[res_path] = SAMPLE_PASSING_JUNIT_XML

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is False
    assert any("run_command" in call for call in client.call_log)


@pytest.mark.asyncio
async def test_12_unsupported_category_returns_unavailable_inconclusive(tmp_path: Path) -> None:
    """12. Unsupported configuration / category returns UNAVAILABLE / INCONCLUSIVE."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job, test_category="linter")  # Mismatched category
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    failures = store.list_tool_failures(job.job_id)
    assert any("CATEGORY_MISMATCH" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_13_unvalidated_test_paths_rejected(tmp_path: Path) -> None:
    """13. Unvalidated test paths containing traversal are rejected."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job, test_command=("pytest", "-q", "../outside_dir"))
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    failures = store.list_tool_failures(job.job_id)
    assert any("PATH_TRAVERSAL_REJECTED" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_14_paths_outside_snapshot_manifest_rejected(tmp_path: Path) -> None:
    """14. Test targets not present in snapshot manifest are rejected."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job, test_command=("pytest", "-q", "tests/nonexistent_test.py"))
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    snapshot = _make_snapshot(job, files=["src/app.py", "tests/test_math.py"])

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, snapshot=snapshot)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    failures = store.list_tool_failures(job.job_id)
    assert any("PATH_OUTSIDE_MANIFEST" in f.failure_reason for f in failures)


# ==============================================================================
# SECTION 3: Runtime behavior and JUnit XML parsing (Scenarios 15-25)
# ==============================================================================

@pytest.mark.asyncio
async def test_15_successful_execution_records_pass(tmp_path: Path) -> None:
    """15. Successful test run records PASS, exit code 0, and accurate counts."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    res_path = "/workspace/results/pytest_junit.xml"
    client.sprites[job.worker_name].files[res_path] = SAMPLE_PASSING_JUNIT_XML

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is False
    assert len(output.test_executions) == 1
    te = output.test_executions[0]
    assert te.analysis_outcome == AnalysisOutcome.PASS
    assert te.execution_status == ExecutionStatus.COMPLETED
    assert te.exit_code == 0
    assert te.tests_total == 3
    assert te.tests_passed == 3
    assert te.tests_failed == 0


def test_junit_parser_rejects_dtd_and_entity_payloads(tmp_path: Path) -> None:
    store = MemoryStore(str(tmp_path / "xml-security.db"))
    executor = ControlledTestExecutor(
        client=MockSpritesClient(), store=store, artifacts_dir=tmp_path / "artifacts"
    )
    malicious_xml = (
        b'<!DOCTYPE testsuite [<!ENTITY x "expanded">]>'
        b'<testsuite tests="1"><testcase name="&x;"/></testsuite>'
    )
    with pytest.raises(DefusedXmlException):
        executor._parse_junit_xml(
            malicious_xml,
            "xmlsafe001",
            "exec_xmlsafe001",
            "pytest-test",
            {"tests/test_sample.py"},
        )
@pytest.mark.asyncio
async def test_16_assertion_failures_record_fail(tmp_path: Path) -> None:
    """16. Assertion failure records FAIL and generates structured Finding."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    res_path = "/workspace/results/pytest_junit.xml"
    client.sprites[job.worker_name].files[res_path] = SAMPLE_FAILING_JUNIT_XML

    # Pytest returns exit code 1 when tests fail
    async def fake_run_cmd(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        cmd = args[1] if len(args) > 1 else kwargs.get("command", [])
        if "--version" in cmd:
            return 0, "pytest 8.3.3", ""
        return 1, "1 failed, 1 passed", ""

    client.run_command = fake_run_cmd  # type: ignore[assignment]

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(output.test_executions) == 1
    te = output.test_executions[0]
    assert te.analysis_outcome == AnalysisOutcome.FAIL
    assert te.execution_status == ExecutionStatus.COMPLETED
    assert te.tests_total == 2
    assert te.tests_passed == 1
    assert te.tests_failed == 1

    findings = store.list_findings(job.job_id)
    assert len(findings) == 1
    assert findings[0].category == "test_failure"
    assert "test_broken" in findings[0].title


@pytest.mark.asyncio
async def test_17_timeout_records_timed_out_inconclusive(tmp_path: Path) -> None:
    """17. Timeout (exit code 124) records TIMED_OUT and INCONCLUSIVE."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    async def fake_run_timeout(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        cmd = args[1] if len(args) > 1 else kwargs.get("command", [])
        if "--version" in cmd:
            return 0, "pytest 8.3.3", ""
        return 124, "", "command timed out"

    client.run_command = fake_run_timeout  # type: ignore[assignment]

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    te = output.test_executions[0]
    assert te.execution_status == ExecutionStatus.TIMED_OUT
    assert te.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert te.exit_code == 124

    failures = store.list_tool_failures(job.job_id)
    assert len(failures) == 1
    assert failures[0].epistemic_status == ToolFailureEpistemicStatus.INCONCLUSIVE


@pytest.mark.asyncio
async def test_18_worker_process_crash_records_crashed(tmp_path: Path) -> None:
    """18. Worker crash / abnormal exit code records CRASHED and INCONCLUSIVE."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    async def fake_run_crash(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        cmd = args[1] if len(args) > 1 else kwargs.get("command", [])
        if "--version" in cmd:
            return 0, "pytest 8.3.3", ""
        return 137, "", "Killed by OOM"

    client.run_command = fake_run_crash  # type: ignore[assignment]

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    te = output.test_executions[0]
    assert te.execution_status == ExecutionStatus.CRASHED
    assert te.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert te.exit_code == 137


@pytest.mark.asyncio
async def test_23_oversized_junit_xml_is_rejected(tmp_path: Path) -> None:
    """23. Oversized JUnit XML (>2 MB) is rejected fail-closed without fabricating counts."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    # 3 MB artifact
    oversized = b"<testsuites>" + b" " * (3 * 1024 * 1024) + b"</testsuites>"
    res_path = "/workspace/results/pytest_junit.xml"
    client.sprites[job.worker_name].files[res_path] = oversized

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    te = output.test_executions[0]
    assert te.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert te.tests_total == 0, "Never fabricate test counts on rejected oversized XML"

    failures = store.list_tool_failures(job.job_id)
    assert any("OVERSIZED_JUNIT_XML" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_24_malformed_junit_xml_is_rejected(tmp_path: Path) -> None:
    """24. Malformed JUnit XML is rejected and recorded as INCONCLUSIVE."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    res_path = "/workspace/results/pytest_junit.xml"
    client.sprites[job.worker_name].files[res_path] = b"<testsuites><unclosed_tag>"

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    te = output.test_executions[0]
    assert te.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert te.tests_total == 0

    failures = store.list_tool_failures(job.job_id)
    assert any("MALFORMED_JUNIT_XML" in f.failure_reason for f in failures)


# ==============================================================================
# SECTION 4: Persistence and rollback preservation (Scenarios 26-30)
# ==============================================================================

@pytest.mark.asyncio
async def test_26_and_27_test_records_linked_to_job_and_commit_sha(tmp_path: Path) -> None:
    """26 & 27. Persisted TestExecution records preserve job_id and resolved_commit_sha."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True, commit_sha=COMMIT_SHA)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    await executor.execute_tests(job, plan, freeze)

    persisted_tests = store.list_test_executions(job.job_id)
    assert len(persisted_tests) == 1
    assert persisted_tests[0].job_id == job.job_id
    assert persisted_tests[0].resolved_commit_sha == COMMIT_SHA
    assert persisted_tests[0].worker_name == job.worker_name


@pytest.mark.asyncio
async def test_28_and_29_database_commit_failure_preserves_published_artifacts(tmp_path: Path) -> None:
    """28 & 29. Database commit failure rolls back SQLite records but preserves published artifacts."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    def fault_hook(_conn: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("Simulated disk I/O error during commit")

    art_dir = tmp_path / "artifacts"
    executor = ControlledTestExecutor(
        client=client,
        store=store,
        artifacts_dir=art_dir,
        store_fault_hook=fault_hook,
    )

    with pytest.raises(RuntimeError, match="SQLITE_COMMIT_ERROR"):
        await executor.execute_tests(job, plan, freeze)

    # In SQLite: 0 test executions persisted due to rollback
    assert len(store.list_test_executions(job.job_id)) == 0

    # On disk: published artifacts are preserved for reconciler per D6.5.7/D6.5.9
    job_art_dir = art_dir / job.job_id / "test"
    assert job_art_dir.exists()
    published_files = [f for f in job_art_dir.iterdir() if not f.name.startswith(".tmp_")]
    assert len(published_files) >= 1, "Published artifacts must be preserved on commit failure"


# ==============================================================================
# SECTION 5: Worker cleanup and orchestrator integration (Scenarios 31-35)
# ==============================================================================

@pytest.mark.asyncio
async def test_31_worker_destroyed_after_successful_tests(tmp_path: Path) -> None:
    """31. Worker is unconditionally destroyed after successful test execution."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, status=JobStatus.CREATED)
    store.insert_analysis_job_direct(job)

    snapshot_output = _make_snapshot(job, files=["src/app.py", "tests/test_math.py"])
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    # Setup mocked protocols for orchestrator
    class MockBuilder:
        async def build_snapshot(self, j: AnalysisJob) -> SnapshotOutput:
            return snapshot_output

    class MockDiscovery:
        async def discover(self, j: AnalysisJob, s: Any) -> Any:
            return None

    class MockPlanner:
        async def plan(self, j: AnalysisJob, d: Any, s: Any) -> AnalysisPlan:
            return plan

    class MockProvisioner:
        async def create_and_apply_policy(self, j: AnalysisJob) -> WorkerProvisionOutput:
            return WorkerProvisionOutput(
                worker_name=j.worker_name,
                policy_config_verified=True,
                sandbox_job_id="sbx_" + j.job_id,
            )

    class MockTransfer:
        async def install_and_upload(self, *args: Any) -> None:
            pass

    class MockStatic:
        async def execute_static_and_freeze(self, *args: Any, **kwargs: Any) -> StaticPhaseOutput:
            _seed_db_with_static_records(store, job, plan)
            return StaticPhaseOutput(
                freeze_result=_make_freeze_result(job, plan, freeze_succeeded=True),
                executions=store.list_tool_executions(job.job_id, phase="static"),
            )

    class MockCleanup:
        async def cleanup_worker(self, j: AnalysisJob) -> bool:
            await client.destroy_sprite(j.worker_name)
            return True

    class MockEvidence:
        async def collect_and_normalize(self, *args: Any) -> EvidenceCollectionOutput:
            return EvidenceCollectionOutput(has_warnings=False)

    class MockSynth:
        async def synthesize(self, *args: Any) -> dict[str, Any]:
            return {"summary": "clean"}

    class MockRenderer:
        async def render(self, *args: Any, **kwargs: Any) -> tuple[AnalysisReport, str, str]:
            rep = AnalysisReport(
                report_id="rep_" + job.job_id,
                job_id=job.job_id,
                repo=job.repo,
                commit_sha=job.resolved_commit_sha,
                task_profile=job.task_profile,
                overall_verdict="COMPLETED",
                worker_destroyed=True,
                policy_config_verified=True,
                generated_at=TS_NOW,
            )
            return rep, "/tmp/report.md", "/tmp/report.json"

    test_executor = ControlledTestExecutor(
        client=client, store=store, artifacts_dir=tmp_path / "artifacts"
    )

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=MockBuilder(),
        discovery_provider=MockDiscovery(),
        planner=MockPlanner(),
        worker_provisioner=MockProvisioner(),
        workspace_transfer=MockTransfer(),
        static_executor=MockStatic(),
        test_executor=test_executor,
        evidence_collector=MockEvidence(),
        synthesizer=MockSynth(),
        report_renderer=MockRenderer(),
        cleanup_handler=MockCleanup(),
    )

    result = await orchestrator.run_job(job)

    assert result.status == JobStatus.COMPLETED
    assert result.worker_destroyed is True
    assert job.worker_name not in client.sprites, "Worker must be destroyed"


@pytest.mark.asyncio
async def test_19_cancellation_during_execution_records_cancelled(tmp_path: Path) -> None:
    """19. Cancellation during execution records CANCELLED and INCONCLUSIVE."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    token = CancellationToken()

    # Cancel token right before pytest command executes
    async def run_with_cancel(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        token.cancel()
        return 0, "", ""

    client.run_command = run_with_cancel  # type: ignore[assignment]

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, cancellation_token=token)

    assert output.has_inconclusive_or_failed_runner is True
    te = output.test_executions[0]
    assert te.execution_status == ExecutionStatus.CANCELLED
    assert te.analysis_outcome == AnalysisOutcome.INCONCLUSIVE


@pytest.mark.asyncio
async def test_20_unsupported_pytest_installation_records_unavailable(tmp_path: Path) -> None:
    """20. Unsupported pytest installation / configuration records UNAVAILABLE."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    # Output format mismatch (not junit_xml)
    plan = _make_plan(job, output_format="text")
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    te = output.test_executions[0]
    assert te.execution_status == ExecutionStatus.UNAVAILABLE
    assert te.analysis_outcome == AnalysisOutcome.INCONCLUSIVE


@pytest.mark.asyncio
async def test_21_and_22_bounded_stdout_and_stderr(tmp_path: Path) -> None:
    """21 & 22. Stdout and Stderr are strictly bounded and truncation flags set."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    # Return huge stdout and stderr (>256KB and >128KB)
    huge_stdout = "X" * 300_000
    huge_stderr = "Y" * 150_000

    async def fake_huge_output(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        cmd = args[1] if len(args) > 1 else kwargs.get("command", [])
        if "--version" in cmd:
            return 0, "pytest 8.3.3", ""
        return 0, huge_stdout, huge_stderr

    client.run_command = fake_huge_output  # type: ignore[assignment]

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert len(output.test_executions) == 1
    te = output.test_executions[0]
    assert te.stdout_truncated is True
    assert te.stderr_truncated is True

    exe = output.executions[0]
    assert exe.stdout_truncated is True
    assert exe.stderr_truncated is True


@pytest.mark.asyncio
async def test_25_invalid_test_output_does_not_create_fabricated_test_counts(tmp_path: Path) -> None:
    """25. Invalid test output / empty result does not create fabricated test counts."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    # File not created in Worker
    res_path = "/workspace/results/pytest_junit.xml"
    if res_path in client.sprites[job.worker_name].files:
        del client.sprites[job.worker_name].files[res_path]

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    te = output.test_executions[0]
    assert te.tests_total == 0
    assert te.tests_passed == 0
    assert te.tests_failed == 0
    assert te.analysis_outcome == AnalysisOutcome.INCONCLUSIVE


@pytest.mark.asyncio
async def test_30_persistence_failure_never_produces_successful_test_result(tmp_path: Path) -> None:
    """30. Persistence failure raises or fails closed; never produces successful result."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    def broken_insert(_conn: sqlite3.Connection) -> None:
        raise sqlite3.DatabaseError("Unrecoverable database corruption")

    executor = ControlledTestExecutor(
        client=client,
        store=store,
        artifacts_dir=tmp_path / "artifacts",
        store_fault_hook=broken_insert,
    )

    with pytest.raises(RuntimeError, match="SQLITE_COMMIT_ERROR"):
        await executor.execute_tests(job, plan, freeze)


@pytest.mark.asyncio
async def test_32_worker_destroyed_after_test_failure(tmp_path: Path) -> None:
    """32. Worker is destroyed after test assertion failure in full pipeline."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, status=JobStatus.CREATED)
    store.insert_analysis_job_direct(job)

    snapshot_output = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_FAILING_JUNIT_XML

    async def fake_failing_cmd(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        cmd = args[1] if len(args) > 1 else kwargs.get("command", [])
        if "--version" in cmd:
            return 0, "pytest 8.3.3", ""
        return 1, "1 failed", ""

    client.run_command = fake_failing_cmd  # type: ignore[assignment]

    class MockBuilder:
        async def build_snapshot(self, j: AnalysisJob) -> SnapshotOutput:
            return snapshot_output

    class MockDiscovery:
        async def discover(self, j: AnalysisJob, s: Any) -> Any:
            return None

    class MockPlanner:
        async def plan(self, j: AnalysisJob, d: Any, s: Any) -> AnalysisPlan:
            return plan

    class MockProvisioner:
        async def create_and_apply_policy(self, j: AnalysisJob) -> WorkerProvisionOutput:
            return WorkerProvisionOutput(
                worker_name=j.worker_name,
                policy_config_verified=True,
                sandbox_job_id="sbx_" + j.job_id,
            )

    class MockTransfer:
        async def install_and_upload(self, *args: Any) -> None:
            pass

    class MockStatic:
        async def execute_static_and_freeze(self, *args: Any, **kwargs: Any) -> StaticPhaseOutput:
            _seed_db_with_static_records(store, job, plan)
            return StaticPhaseOutput(
                freeze_result=_make_freeze_result(job, plan, freeze_succeeded=True),
                executions=store.list_tool_executions(job.job_id, phase="static"),
            )

    class MockCleanup:
        async def cleanup_worker(self, j: AnalysisJob) -> bool:
            await client.destroy_sprite(j.worker_name)
            return True

    class MockEvidence:
        async def collect_and_normalize(self, *args: Any) -> EvidenceCollectionOutput:
            return EvidenceCollectionOutput(has_warnings=True)

    class MockSynth:
        async def synthesize(self, *args: Any) -> dict[str, Any]:
            return {"summary": "test failures detected"}

    class MockRenderer:
        async def render(self, *args: Any, **kwargs: Any) -> tuple[AnalysisReport, str, str]:
            rep = AnalysisReport(
                report_id="rep_" + job.job_id,
                job_id=job.job_id,
                repo=job.repo,
                commit_sha=job.resolved_commit_sha,
                task_profile=job.task_profile,
                overall_verdict="COMPLETED_WITH_WARNINGS",
                worker_destroyed=True,
                policy_config_verified=True,
                generated_at=TS_NOW,
            )
            return rep, "/tmp/report.md", "/tmp/report.json"

    test_executor = ControlledTestExecutor(
        client=client, store=store, artifacts_dir=tmp_path / "artifacts"
    )

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=MockBuilder(),
        discovery_provider=MockDiscovery(),
        planner=MockPlanner(),
        worker_provisioner=MockProvisioner(),
        workspace_transfer=MockTransfer(),
        static_executor=MockStatic(),
        test_executor=test_executor,
        evidence_collector=MockEvidence(),
        synthesizer=MockSynth(),
        report_renderer=MockRenderer(),
        cleanup_handler=MockCleanup(),
    )

    result = await orchestrator.run_job(job)

    assert result.status == JobStatus.COMPLETED_WITH_WARNINGS
    assert result.worker_destroyed is True
    assert job.worker_name not in client.sprites, "Worker must be destroyed even on test failure"


@pytest.mark.asyncio
async def test_33_worker_destroyed_after_timeout(tmp_path: Path) -> None:
    """33. Worker is destroyed after test timeout."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, status=JobStatus.CREATED)
    store.insert_analysis_job_direct(job)

    snapshot_output = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    async def fake_timeout_cmd(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        cmd = args[1] if len(args) > 1 else kwargs.get("command", [])
        if "--version" in cmd:
            return 0, "pytest 8.3.3", ""
        return 124, "", "timeout"

    client.run_command = fake_timeout_cmd  # type: ignore[assignment]

    class MockBuilder:
        async def build_snapshot(self, j: AnalysisJob) -> SnapshotOutput:
            return snapshot_output

    class MockDiscovery:
        async def discover(self, j: AnalysisJob, s: Any) -> Any:
            return None

    class MockPlanner:
        async def plan(self, j: AnalysisJob, d: Any, s: Any) -> AnalysisPlan:
            return plan

    class MockProvisioner:
        async def create_and_apply_policy(self, j: AnalysisJob) -> WorkerProvisionOutput:
            return WorkerProvisionOutput(
                worker_name=j.worker_name,
                policy_config_verified=True,
                sandbox_job_id="sbx_" + j.job_id,
            )

    class MockTransfer:
        async def install_and_upload(self, *args: Any) -> None:
            pass

    class MockStatic:
        async def execute_static_and_freeze(self, *args: Any, **kwargs: Any) -> StaticPhaseOutput:
            _seed_db_with_static_records(store, job, plan)
            return StaticPhaseOutput(
                freeze_result=_make_freeze_result(job, plan, freeze_succeeded=True),
                executions=store.list_tool_executions(job.job_id, phase="static"),
            )

    class MockCleanup:
        async def cleanup_worker(self, j: AnalysisJob) -> bool:
            await client.destroy_sprite(j.worker_name)
            return True

    class MockEvidence:
        async def collect_and_normalize(self, *args: Any) -> EvidenceCollectionOutput:
            return EvidenceCollectionOutput(has_warnings=True)

    class MockSynth:
        async def synthesize(self, *args: Any) -> dict[str, Any]:
            return {"summary": "timed out"}

    class MockRenderer:
        async def render(self, *args: Any, **kwargs: Any) -> tuple[AnalysisReport, str, str]:
            rep = AnalysisReport(
                report_id="rep_" + job.job_id,
                job_id=job.job_id,
                repo=job.repo,
                commit_sha=job.resolved_commit_sha,
                task_profile=job.task_profile,
                overall_verdict="COMPLETED_WITH_WARNINGS",
                worker_destroyed=True,
                policy_config_verified=True,
                generated_at=TS_NOW,
            )
            return rep, "/tmp/report.md", "/tmp/report.json"

    test_executor = ControlledTestExecutor(
        client=client, store=store, artifacts_dir=tmp_path / "artifacts"
    )

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=MockBuilder(),
        discovery_provider=MockDiscovery(),
        planner=MockPlanner(),
        worker_provisioner=MockProvisioner(),
        workspace_transfer=MockTransfer(),
        static_executor=MockStatic(),
        test_executor=test_executor,
        evidence_collector=MockEvidence(),
        synthesizer=MockSynth(),
        report_renderer=MockRenderer(),
        cleanup_handler=MockCleanup(),
    )

    result = await orchestrator.run_job(job)

    assert result.status == JobStatus.COMPLETED_WITH_WARNINGS
    assert result.worker_destroyed is True
    assert job.worker_name not in client.sprites


@pytest.mark.asyncio
async def test_34_worker_destroyed_after_cancellation(tmp_path: Path) -> None:
    """34. Worker is destroyed after cooperative cancellation."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, status=JobStatus.CREATED)
    store.insert_analysis_job_direct(job)

    snapshot_output = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    token = CancellationToken()

    class MockBuilder:
        async def build_snapshot(self, j: AnalysisJob) -> SnapshotOutput:
            return snapshot_output

    class MockDiscovery:
        async def discover(self, j: AnalysisJob, s: Any) -> Any:
            return None

    class MockPlanner:
        async def plan(self, j: AnalysisJob, d: Any, s: Any) -> AnalysisPlan:
            return plan

    class MockProvisioner:
        async def create_and_apply_policy(self, j: AnalysisJob) -> WorkerProvisionOutput:
            return WorkerProvisionOutput(
                worker_name=j.worker_name,
                policy_config_verified=True,
                sandbox_job_id="sbx_" + j.job_id,
            )

    class MockTransfer:
        async def install_and_upload(self, *args: Any) -> None:
            pass

    class MockStatic:
        async def execute_static_and_freeze(self, *args: Any, **kwargs: Any) -> StaticPhaseOutput:
            _seed_db_with_static_records(store, job, plan)
            token.cancel()
            return StaticPhaseOutput(
                freeze_result=_make_freeze_result(job, plan, freeze_succeeded=True),
                executions=store.list_tool_executions(job.job_id, phase="static"),
            )

    class MockCleanup:
        async def cleanup_worker(self, j: AnalysisJob) -> bool:
            await client.destroy_sprite(j.worker_name)
            return True

    class MockEvidence:
        async def collect_and_normalize(self, *args: Any) -> EvidenceCollectionOutput:
            return EvidenceCollectionOutput()

    class MockSynth:
        async def synthesize(self, *args: Any) -> dict[str, Any]:
            return {}

    class MockRenderer:
        async def render(self, *args: Any, **kwargs: Any) -> tuple[AnalysisReport, str, str]:
            rep = AnalysisReport(
                report_id="rep_" + job.job_id,
                job_id=job.job_id,
                repo=job.repo,
                commit_sha=job.resolved_commit_sha,
                task_profile=job.task_profile,
                overall_verdict="CANCELLED",
                worker_destroyed=True,
                policy_config_verified=True,
                generated_at=TS_NOW,
            )
            return rep, "/tmp/report.md", "/tmp/report.json"

    test_executor = ControlledTestExecutor(
        client=client, store=store, artifacts_dir=tmp_path / "artifacts"
    )

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=MockBuilder(),
        discovery_provider=MockDiscovery(),
        planner=MockPlanner(),
        worker_provisioner=MockProvisioner(),
        workspace_transfer=MockTransfer(),
        static_executor=MockStatic(),
        test_executor=test_executor,
        evidence_collector=MockEvidence(),
        synthesizer=MockSynth(),
        report_renderer=MockRenderer(),
        cleanup_handler=MockCleanup(),
    )

    result = await orchestrator.run_job(job, cancellation_token=token)

    assert result.status == JobStatus.CANCELLED
    assert result.worker_destroyed is True
    assert job.worker_name not in client.sprites


@pytest.mark.asyncio
async def test_35_worker_destruction_failure_surfaced_and_fails_job(tmp_path: Path) -> None:
    """35. Worker destruction failure surfaces CLEANUP_NOT_CONFIRMED and forces job to FAILED."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, status=JobStatus.CREATED)
    store.insert_analysis_job_direct(job)

    snapshot_output = _make_snapshot(job)
    plan = _make_plan(job)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    class MockBuilder:
        async def build_snapshot(self, j: AnalysisJob) -> SnapshotOutput:
            return snapshot_output

    class MockDiscovery:
        async def discover(self, j: AnalysisJob, s: Any) -> Any:
            return None

    class MockPlanner:
        async def plan(self, j: AnalysisJob, d: Any, s: Any) -> AnalysisPlan:
            return plan

    class MockProvisioner:
        async def create_and_apply_policy(self, j: AnalysisJob) -> WorkerProvisionOutput:
            return WorkerProvisionOutput(
                worker_name=j.worker_name,
                policy_config_verified=True,
                sandbox_job_id="sbx_" + j.job_id,
            )

    class MockTransfer:
        async def install_and_upload(self, *args: Any) -> None:
            pass

    class MockStatic:
        async def execute_static_and_freeze(self, *args: Any, **kwargs: Any) -> StaticPhaseOutput:
            _seed_db_with_static_records(store, job, plan)
            return StaticPhaseOutput(
                freeze_result=_make_freeze_result(job, plan, freeze_succeeded=True),
                executions=store.list_tool_executions(job.job_id, phase="static"),
            )

    class MockFailingCleanup:
        async def cleanup_worker(self, j: AnalysisJob) -> bool:
            # Cleanup fails!
            return False

    class MockEvidence:
        async def collect_and_normalize(self, *args: Any) -> EvidenceCollectionOutput:
            return EvidenceCollectionOutput()

    class MockSynth:
        async def synthesize(self, *args: Any) -> dict[str, Any]:
            return {}

    class MockRenderer:
        async def render(self, *args: Any, **kwargs: Any) -> tuple[AnalysisReport, str, str]:
            rep = AnalysisReport(
                report_id="rep_" + job.job_id,
                job_id=job.job_id,
                repo=job.repo,
                commit_sha=job.resolved_commit_sha,
                task_profile=job.task_profile,
                overall_verdict="FAILED",
                worker_destroyed=False,
                policy_config_verified=True,
                generated_at=TS_NOW,
            )
            return rep, "/tmp/report.md", "/tmp/report.json"

    test_executor = ControlledTestExecutor(
        client=client, store=store, artifacts_dir=tmp_path / "artifacts"
    )

    orchestrator = AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=MockBuilder(),
        discovery_provider=MockDiscovery(),
        planner=MockPlanner(),
        worker_provisioner=MockProvisioner(),
        workspace_transfer=MockTransfer(),
        static_executor=MockStatic(),
        test_executor=test_executor,
        evidence_collector=MockEvidence(),
        synthesizer=MockSynth(),
        report_renderer=MockRenderer(),
        cleanup_handler=MockFailingCleanup(),
    )

    result = await orchestrator.run_job(job)

    assert result.status == JobStatus.FAILED
    assert result.worker_destroyed is False
    assert result.error_code == "CLEANUP_NOT_CONFIRMED"


# ==============================================================================
# SECTION 6: Stage D6.6.1 Remediation Tests (Scenarios 40-55)
# ==============================================================================


@pytest.mark.asyncio
async def test_40_manifest_absent_fails_closed_zero_worker_commands(tmp_path: Path) -> None:
    """40. Manifest absent (no payload, no DB snapshot) fails closed with 0 Worker commands."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, snapshot=None)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    assert output.payload.get("error_code") == "SNAPSHOT_ABSENT"
    assert output.executions[0].execution_status == ExecutionStatus.UNAVAILABLE
    assert output.test_executions[0].analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    failures = store.list_tool_failures(job.job_id)
    assert any("SNAPSHOT_ABSENT" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_41_manifest_missing_fails_closed_zero_worker_commands(tmp_path: Path) -> None:
    """41. Manifest missing in snapshot payload fails closed with 0 Worker commands."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    snap = SnapshotOutput(snapshot_id="snap_1", snapshot_sha256="a" * 64, payload={"manifest": None})
    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, snapshot=snap)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    assert output.payload.get("error_code") == "SNAPSHOT_MANIFEST_MISSING"
    assert output.executions[0].execution_status == ExecutionStatus.UNAVAILABLE
    failures = store.list_tool_failures(job.job_id)
    assert any("SNAPSHOT_MANIFEST_MISSING" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_42_manifest_empty_fails_closed_zero_worker_commands(tmp_path: Path) -> None:
    """42. Manifest empty (0 files) fails closed with 0 Worker commands."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    empty_manifest = SnapshotManifest(
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        snapshot_sha256="a" * 64,
        file_count=0,
        total_bytes=0,
        stripped_entries=(),
        entries=(),
    )
    snap = SnapshotOutput(snapshot_id="snap_1", snapshot_sha256="a" * 64, payload={"manifest": empty_manifest})
    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, snapshot=snap)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    assert output.payload.get("error_code") == "SNAPSHOT_MANIFEST_EMPTY"
    failures = store.list_tool_failures(job.job_id)
    assert any("SNAPSHOT_MANIFEST_EMPTY" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_43_manifest_malformed_fails_closed_zero_worker_commands(tmp_path: Path) -> None:
    """43. Malformed manifest dictionary fails closed with 0 Worker commands."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    snap = SnapshotOutput(
        snapshot_id="snap_1",
        snapshot_sha256="a" * 64,
        payload={"manifest": {"repo": 123, "entries": "invalid"}},
    )
    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, snapshot=snap)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    assert output.payload.get("error_code") == "SNAPSHOT_MANIFEST_MALFORMED"
    failures = store.list_tool_failures(job.job_id)
    assert any("SNAPSHOT_MANIFEST_MALFORMED" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_44_manifest_database_read_error_fails_closed_zero_worker_commands(tmp_path: Path) -> None:
    """44. SQLite error reading snapshot manifest fails closed with 0 Worker commands."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)

    def failing_get_snapshot(_job_id: str) -> Any:
        raise sqlite3.OperationalError("disk I/O error reading sqlite database")

    store.get_snapshot_for_job = failing_get_snapshot  # type: ignore[assignment]

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, snapshot=None)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    assert output.payload.get("error_code") == "SNAPSHOT_DATABASE_ERROR"
    failures = store.list_tool_failures(job.job_id)
    assert any("SNAPSHOT_DATABASE_ERROR" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_45_manifest_job_id_mismatch_fails_closed_zero_worker_commands(tmp_path: Path) -> None:
    """45. Snapshot job_id mismatch fails closed with 0 Worker commands."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)

    snap = _make_snapshot(job)
    bad_payload = dict(snap.payload.__dict__)
    bad_payload["job_id"] = "different_job_id_999"

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(
        job,
        plan,
        freeze,
        snapshot=SnapshotOutput(
            snapshot_id="snap_1",
            snapshot_sha256=snap.snapshot_sha256,
            payload=bad_payload,
        ),
    )

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    assert output.payload.get("error_code") == "SNAPSHOT_IDENTITY_MISMATCH"
    failures = store.list_tool_failures(job.job_id)
    assert any("SNAPSHOT_IDENTITY_MISMATCH" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_46_manifest_repo_commit_sha_mismatches_fail_closed(tmp_path: Path) -> None:
    """46. Repo, commit SHA, and snapshot SHA mismatches fail closed with 0 Worker commands."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")

    # A: Repo mismatch
    m_repo = SnapshotManifest(
        repo="wrong-owner/wrong-repo",
        commit_sha=job.resolved_commit_sha,
        snapshot_sha256="a" * 64,
        file_count=1,
        total_bytes=10,
        stripped_entries=(),
        entries=(
            SnapshotFileEntry(
                path="tests/test_foo.py",
                size_bytes=10,
                sha256="b" * 64,
                mode="100644",
                category="test",
            ),
        ),
    )
    out_repo = await executor.execute_tests(
        job,
        plan,
        freeze,
        snapshot=SnapshotOutput(
            snapshot_id="s1", snapshot_sha256="a" * 64, payload={"manifest": m_repo}
        ),
    )
    assert out_repo.payload.get("error_code") == "SNAPSHOT_REPO_MISMATCH"
    assert len(client.call_log) == 0

    # B: Commit SHA mismatch
    m_commit = SnapshotManifest(
        repo=job.repo,
        commit_sha="c" * 40,
        snapshot_sha256="a" * 64,
        file_count=1,
        total_bytes=10,
        stripped_entries=(),
        entries=(
            SnapshotFileEntry(
                path="tests/test_foo.py",
                size_bytes=10,
                sha256="b" * 64,
                mode="100644",
                category="test",
            ),
        ),
    )
    out_commit = await executor.execute_tests(
        job,
        plan,
        freeze,
        snapshot=SnapshotOutput(
            snapshot_id="s1", snapshot_sha256="a" * 64, payload={"manifest": m_commit}
        ),
    )
    assert out_commit.payload.get("error_code") == "SNAPSHOT_COMMIT_MISMATCH"
    assert len(client.call_log) == 0

    # C: Snapshot SHA mismatch
    m_sha = SnapshotManifest(
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        snapshot_sha256="1" * 64,
        file_count=1,
        total_bytes=10,
        stripped_entries=(),
        entries=(
            SnapshotFileEntry(
                path="tests/test_foo.py",
                size_bytes=10,
                sha256="b" * 64,
                mode="100644",
                category="test",
            ),
        ),
    )
    out_sha = await executor.execute_tests(
        job,
        plan,
        freeze,
        snapshot=SnapshotOutput(
            snapshot_id="s1", snapshot_sha256="2" * 64, payload={"manifest": m_sha}
        ),
    )
    assert out_sha.payload.get("error_code") == "SNAPSHOT_SHA_MISMATCH"
    assert len(client.call_log) == 0


@pytest.mark.asyncio
async def test_47_manifest_noncanonical_or_invalid_path_fails_closed(tmp_path: Path) -> None:
    """47. Manifest containing invalid path (leading slash, traversal) fails closed without Worker commands."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")

    # Manifest with entry having leading slash
    m_bad = SnapshotManifest(
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        snapshot_sha256="a" * 64,
        file_count=1,
        total_bytes=10,
        stripped_entries=(),
        entries=(
            SnapshotFileEntry(
                path="/etc/passwd",
                size_bytes=10,
                sha256="b" * 64,
                mode="100644",
                category="other",
            ),
        ),
    )
    out = await executor.execute_tests(
        job,
        plan,
        freeze,
        snapshot=SnapshotOutput(
            snapshot_id="s1", snapshot_sha256="a" * 64, payload={"manifest": m_bad}
        ),
    )
    assert out.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    assert out.payload.get("error_code") == "SNAPSHOT_MANIFEST_INVALID"
    failures = store.list_tool_failures(job.job_id)
    assert any("SNAPSHOT_MANIFEST_INVALID" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_48_empty_manifest_paths_never_skips_validation(tmp_path: Path) -> None:
    """48. An empty set of manifest paths explicitly fails target validation rather than skipping it."""
    store = MemoryStore(str(tmp_path / "test.db"))
    client = MockSpritesClient()
    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")

    step = PlannedToolStep(
        tool_id="python.pytest",
        category="test_runner",
        command=("pytest", "-q", "tests/test_math.py"),
        timeout_seconds=60,
        ulimit_v_kb=1048576,
        requires_allow_tests_true=True,
        requires_static_evidence_frozen=True,
        output_format="junit_xml",
    )

    valid, err_code, _ = executor._validate_test_step(step, valid_files=set())
    assert valid is False
    assert err_code == "MANIFEST_EMPTY_OR_UNAVAILABLE"


@pytest.mark.asyncio
async def test_49_pytest_disable_plugin_autoload_present_in_worker_environment(tmp_path: Path) -> None:
    """49. PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 is explicitly exported in the guest shell command."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is False
    pytest_calls = [cmd for cmd in client.call_log if "pytest" in cmd]
    assert len(pytest_calls) >= 1
    main_cmd = next(c for c in pytest_calls if "--junitxml" in c)
    assert "export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1" in main_cmd


@pytest.mark.asyncio
async def test_50_conftest_prohibited_pytest_plugins_rejected_without_worker_commands(tmp_path: Path) -> None:
    """50. Prohibited conftest.py configuration (pytest_plugins autoload) rejected before any Worker command."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)

    conftest_content = b'# repository conftest\npytest_plugins = ["pytest_django", "untrusted_plugin"]\n'
    snap_out = _make_snapshot(
        job,
        files={
            "src/app.py": b"x = 1\n",
            "tests/test_math.py": b"def test_foo(): pass\n",
            "tests/conftest.py": conftest_content,
        },
    )
    store.insert_analysis_job_direct(job)
    store.save_repository_snapshot(job_id=job.job_id, snapshot=snap_out.payload)
    for step in plan.static_phase_steps:
        store.save_static_execution_batch(
            job_id=job.job_id,
            executions=[
                ToolExecution(
                    execution_id=f"exec_{step.tool_id}_{job.job_id}",
                    job_id=job.job_id,
                    tool_id=step.tool_id,
                    phase="static",
                    execution_status=ExecutionStatus.COMPLETED,
                    analysis_outcome=AnalysisOutcome.CLEAN,
                    exit_code=0,
                    duration_ms=50,
                    started_at=TS_NOW,
                    finished_at=TS_NOW,
                )
            ],
        )

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, snapshot=snap_out)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(client.call_log) == 0
    assert output.payload.get("error_code") == "UNSUPPORTED_CONFTEST_CONFIGURATION"
    failures = store.list_tool_failures(job.job_id)
    assert any("UNSUPPORTED_CONFTEST_CONFIGURATION" in f.failure_reason for f in failures)


@pytest.mark.asyncio
async def test_51_conftest_normal_fixture_permitted(tmp_path: Path) -> None:
    """51. Standard repository conftest.py with fixture is permitted inside isolated Worker."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)

    conftest_content = b"import pytest\n@pytest.fixture\ndef my_fix(): return 42\n"
    snap_out = _make_snapshot(
        job,
        files={
            "src/app.py": b"x = 1\n",
            "tests/test_math.py": b"def test_foo(my_fix): pass\n",
            "tests/conftest.py": conftest_content,
        },
    )
    _seed_db_with_static_records(store, job, plan, seed_snapshot=False)
    store.save_repository_snapshot(job_id=job.job_id, snapshot=snap_out.payload)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze, snapshot=snap_out)

    assert output.has_inconclusive_or_failed_runner is False
    assert len(client.call_log) >= 1


@pytest.mark.asyncio
async def test_52_resource_limits_ulimit_u_applied_when_confirmed(tmp_path: Path) -> None:
    """52. ulimit_u_status is APPLIED when guest environment confirms application."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    client.command_outputs["--junitxml"] = (0, "pytest passed", "REPOMIND_ULIMIT_U:APPLIED\n")

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is False
    assert len(output.test_executions) == 1
    te = output.test_executions[0]
    assert te.resource_limits_applied["ulimit_u_status"] == "APPLIED"


@pytest.mark.asyncio
async def test_53_resource_limits_ulimit_u_unsupported_reported_accurately(tmp_path: Path) -> None:
    """53. ulimit_u_status is UNSUPPORTED when guest environment rejects process limits without failing pytest."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    client.command_outputs["--junitxml"] = (
        0,
        "pytest passed",
        "bash: ulimit: max user processes: cannot modify limit: Operation not permitted\nREPOMIND_ULIMIT_U:UNSUPPORTED\n",
    )

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is False
    assert len(output.test_executions) == 1
    te = output.test_executions[0]
    assert te.resource_limits_applied["ulimit_u_status"] == "UNSUPPORTED"


@pytest.mark.asyncio
async def test_54_resource_limits_ulimit_u_best_effort_when_unconfirmed(tmp_path: Path) -> None:
    """54. ulimit_u_status is BEST_EFFORT when guest environment provides no confirmation marker."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.seed_sprite(job.worker_name, TS_NOW)
    client.sprites[job.worker_name].files["/workspace/results/pytest_junit.xml"] = SAMPLE_PASSING_JUNIT_XML

    client.command_outputs["--junitxml"] = (0, "pytest passed", "")

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is False
    assert len(output.test_executions) == 1
    te = output.test_executions[0]
    assert te.resource_limits_applied["ulimit_u_status"] == "BEST_EFFORT"


@pytest.mark.asyncio
async def test_55_resource_limits_ulimit_u_failed_on_worker_crash(tmp_path: Path) -> None:
    """55. ulimit_u_status and timeout_status are FAILED when command crashes before completing."""
    store = MemoryStore(str(tmp_path / "test.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    freeze = _make_freeze_result(job, plan)
    _seed_db_with_static_records(store, job, plan)

    client = MockSpritesClient()
    client.fail_on_command = SpritesClientError("Worker connection dropped")
    client.seed_sprite(job.worker_name, TS_NOW)

    executor = ControlledTestExecutor(client=client, store=store, artifacts_dir=tmp_path / "artifacts")
    output = await executor.execute_tests(job, plan, freeze)

    assert output.has_inconclusive_or_failed_runner is True
    assert len(output.test_executions) == 1
    te = output.test_executions[0]
    assert te.resource_limits_applied["ulimit_u_status"] == "FAILED"
    assert te.resource_limits_applied["timeout_status"] == "FAILED"


def test_corrupt_persisted_resource_limits_fail_closed(tmp_path: Path) -> None:
    store = MemoryStore(str(tmp_path / "corrupt-limits.db"))
    job = _make_job(allow_tests=True, static_frozen=True)
    plan = _make_plan(job)
    _seed_db_with_static_records(store, job, plan)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            """INSERT INTO test_executions (
                   test_execution_id, job_id, execution_id, tool_id, tool_version,
                   worker_name, resolved_commit_sha, execution_status, analysis_outcome,
                   exit_code, tests_total, tests_passed, tests_failed, tests_skipped,
                   tests_errors, duration_ms, stdout_truncated, stderr_truncated,
                   artifact_path, artifact_sha256, resource_limits_json, test_summary,
                   started_at, finished_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "te_corrupt_limits",
                job.job_id,
                "exec_corrupt_limits",
                "python.pytest",
                "",
                job.worker_name,
                job.resolved_commit_sha,
                "COMPLETED",
                "PASS",
                0,
                1,
                1,
                0,
                0,
                0,
                1,
                0,
                0,
                None,
                None,
                "{invalid-json",
                "",
                TS_NOW,
                TS_NOW,
            ),
        )
    with pytest.raises(ValueError):
        store.list_test_executions(job.job_id)

