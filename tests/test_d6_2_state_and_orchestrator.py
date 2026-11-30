"""Stage D6.2.1 tests: StateMachine, SafetyGate ToolCatalog/SandboxLimits, Pre-Upload Gate & Worker Lifecycle."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from repomind.jobs import (
    ALLOWED_TRANSITIONS,
    AnalysisJob,
    AnalysisJobRequest,
    InvalidTransitionError,
    JobIntakeService,
    JobStateMachine,
    JobStatus,
    TaskConfig,
    TaskProfile,
    TransitionContext,
)
from repomind.memory.store import MemoryStore
from repomind.pipeline import (
    HARDENED_MYPY_COMMAND,
    AnalysisPipelineOrchestrator,
    AnalysisPlan,
    AnalysisReport,
    CancellationToken,
    EvidenceCollectionOutput,
    PlannedToolStep,
    PreExecutionSafetyGate,
    SkippedToolEntry,
    SnapshotOutput,
    StaticFreezeResult,
    StaticPhaseOutput,
    TestPhaseOutput,
    WorkerProvisionOutput,
)
from repomind.sandbox.models import SandboxLimits

SHA_A = "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a"
SNAP_HASH = "9e25fa85ac578dcb3531f65a065702c2555301c25fcb2e42f055938d9bba35e6"
TS = "2026-11-27T18:10:00+00:00"


def _make_job(*, allow_tests: bool = False, status: JobStatus = JobStatus.CREATED) -> AnalysisJob:
    cfg = TaskConfig(allow_tests=allow_tests)
    req = AnalysisJobRequest(requested_url="pallets/click", task_config=cfg)
    return AnalysisJob(
        job_id="a94f3c12b801",
        worker_name="repomind-worker-a94f3c12b801",
        repo="pallets/click",
        requested_ref="main",
        resolved_commit_sha=SHA_A,
        task_profile=TaskProfile.FULL_AUDIT,
        task_config=cfg,
        idempotency_key=req.compute_idempotency_key(SHA_A),
        status=status,
        created_at=TS,
        updated_at=TS,
    )


def _valid_plan(job: AnalysisJob, *, include_mypy: bool = False) -> AnalysisPlan:
    static_steps = [
        PlannedToolStep(
            tool_id="python.ruff",
            category="linter",
            command=("ruff", "check", "--output-format=json", "."),
            max_ram_mb=128,
            ulimit_v_kb=131072,
        ),
        PlannedToolStep(
            tool_id="python.bandit",
            category="security_scanner",
            command=("bandit", "-r", ".", "-f", "json"),
            max_ram_mb=192,
            ulimit_v_kb=196608,
        ),
    ]
    if include_mypy:
        static_steps.append(
            PlannedToolStep(
                tool_id="python.mypy",
                category="type_checker",
                command=HARDENED_MYPY_COMMAND,
                config_policy="REPOMIND_CONTROLLED_NO_PLUGINS",
                max_ram_mb=384,
                ulimit_v_kb=393216,
            )
        )
    test_steps = (
        [
            PlannedToolStep(
                tool_id="python.pytest",
                category="test_runner",
                command=("pytest", "-q"),
                requires_static_evidence_frozen=True,
                requires_allow_tests_true=True,
                max_ram_mb=256,
                ulimit_v_kb=262144,
            )
        ]
        if job.task_config.allow_tests
        else []
    )
    skipped = (
        []
        if job.task_config.allow_tests
        else [
            SkippedToolEntry(
                tool_id="python.pytest",
                explanation="Disabled by allow_tests=false",
            )
        ]
    )
    return AnalysisPlan(
        plan_id=f"plan_{job.job_id}",
        job_id=job.job_id,
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        task_profile=job.task_profile,
        allow_tests=job.task_config.allow_tests,
        detected_profile="python",
        static_phase_steps=static_steps,
        test_phase_steps=test_steps,
        skipped_tools=skipped,
        created_at=TS,
    )


def test_state_machine_allowed_and_forbidden_transitions() -> None:
    for src, targets in ALLOWED_TRANSITIONS.items():
        if src.is_terminal():
            assert targets == frozenset()
            for candidate in JobStatus:
                with pytest.raises(InvalidTransitionError):
                    JobStateMachine.validate_transition(src, candidate)
            continue

        for target in targets:
            ctx = TransitionContext(
                static_evidence_frozen=True,
                allow_tests=True,
                worker_attempted=True,
                worker_destroyed=True,
            )
            JobStateMachine.validate_transition(src, target, context=ctx)

        for illegal in set(JobStatus) - targets:
            with pytest.raises(InvalidTransitionError):
                JobStateMachine.validate_transition(
                    src,
                    illegal,
                    context=TransitionContext(
                        static_evidence_frozen=True,
                        allow_tests=True,
                        worker_attempted=True,
                        worker_destroyed=True,
                    ),
                )


def test_high04_state_machine_apply_cannot_bypass_allow_tests() -> None:
    job = _make_job(allow_tests=False, status=JobStatus.EXECUTING_STATIC).model_copy(
        update={"static_evidence_frozen": True}
    )

    # Caller tries to bypass allow_tests=False using TransitionContext(allow_tests=True)
    with pytest.raises(InvalidTransitionError, match="TransitionContext cannot enable allow_tests"):
        JobStateMachine.apply(
            job,
            JobStatus.EXECUTING_TESTS,
            updated_at=TS,
            context=TransitionContext(static_evidence_frozen=True, allow_tests=True),
        )

    # Direct apply without context also strictly fails
    with pytest.raises(InvalidTransitionError, match="allow_tests=False"):
        JobStateMachine.apply(
            job,
            JobStatus.EXECUTING_TESTS,
            updated_at=TS,
        )

    # Cannot enter EXECUTING_TESTS even with allow_tests=True if static_evidence_frozen=False
    job_tests_allowed = _make_job(allow_tests=True, status=JobStatus.EXECUTING_STATIC)
    with pytest.raises(InvalidTransitionError, match="static_evidence_frozen=True"):
        JobStateMachine.apply(
            job_tests_allowed,
            JobStatus.EXECUTING_TESTS,
            updated_at=TS,
        )

    # Cannot finalize COMPLETED when worker_attempted=True & worker_destroyed=False
    reporting_job = _make_job(allow_tests=False, status=JobStatus.REPORTING).model_copy(
        update={"policy_config_verified": True, "worker_destroyed": False}
    )
    with pytest.raises(InvalidTransitionError, match="worker_destroyed=False"):
        JobStateMachine.apply(
            reporting_job,
            JobStatus.COMPLETED,
            updated_at=TS,
        )


class _StubRefResolver:
    async def resolve_commit_sha(self, repo: str, requested_ref: str) -> str:
        return SHA_A


class _StubSnapshotBuilder:
    async def build_snapshot(self, job: AnalysisJob) -> SnapshotOutput:
        return SnapshotOutput(snapshot_id=f"snap_{job.job_id}", snapshot_sha256=SNAP_HASH)


class _StubDiscovery:
    async def discover(self, job: AnalysisJob, snapshot: SnapshotOutput) -> dict[str, str]:
        return {"detected_profile": "python"}


class _StubPlanner:
    async def plan(self, job: AnalysisJob, discovery: Any, snapshot: SnapshotOutput) -> AnalysisPlan:
        return _valid_plan(job, include_mypy=True)


@dataclass
class _StubWorkerProvisioner:
    policy_config_verified: bool = True
    orphan_count: int = 0
    worker_name_override: str | None = None
    raise_error: Exception | None = None
    cancel_token_on_run: CancellationToken | None = None
    called: bool = False

    async def create_and_apply_policy(self, job: AnalysisJob) -> WorkerProvisionOutput:
        self.called = True
        if self.cancel_token_on_run is not None:
            self.cancel_token_on_run.cancel()
        if self.raise_error is not None:
            raise self.raise_error
        return WorkerProvisionOutput(
            worker_name=self.worker_name_override or job.worker_name,
            policy_config_verified=self.policy_config_verified,
            orphan_count=self.orphan_count,
            sandbox_job_id=f"sbx_{job.job_id}",
        )


@dataclass
class _StubWorkspaceTransfer:
    called: bool = False
    raise_error: Exception | None = None
    cancel_token_on_run: CancellationToken | None = None

    async def install_and_upload(
        self,
        job: AnalysisJob,
        plan: AnalysisPlan,
        snapshot: SnapshotOutput,
        provision: WorkerProvisionOutput,
    ) -> None:
        self.called = True
        if self.cancel_token_on_run is not None:
            self.cancel_token_on_run.cancel()
        if self.raise_error is not None:
            raise self.raise_error


@dataclass
class _StubStaticExecutor:
    freeze_succeeded: bool = True
    tool_failures_count: int = 0
    raise_error: Exception | None = None
    cancel_token_on_run: CancellationToken | None = None
    called: bool = False

    async def execute_static_and_freeze(
        self, job: AnalysisJob, plan: AnalysisPlan, snapshot: SnapshotOutput
    ) -> StaticPhaseOutput:
        self.called = True
        if self.cancel_token_on_run is not None:
            self.cancel_token_on_run.cancel()
        if self.raise_error is not None:
            raise self.raise_error
        return StaticPhaseOutput(
            freeze_result=StaticFreezeResult(
                job_id=job.job_id,
                freeze_succeeded=self.freeze_succeeded,
                static_steps_total=len(plan.static_phase_steps),
                static_steps_recorded=len(plan.static_phase_steps) if self.freeze_succeeded else 0,
                static_tool_failures_count=self.tool_failures_count,
                failure_reason=None if self.freeze_succeeded else "SQLITE_COMMIT_ERROR",
                frozen_at=TS if self.freeze_succeeded else None,
            )
        )


@dataclass
class _StubTestExecutor:
    called: bool = False

    async def execute_tests(
        self, job: AnalysisJob, plan: AnalysisPlan, freeze_result: StaticFreezeResult
    ) -> TestPhaseOutput:
        self.called = True
        assert freeze_result.freeze_succeeded is True
        return TestPhaseOutput()


class _StubEvidenceCollector:
    async def collect_and_normalize(
        self, job: AnalysisJob, static_output: StaticPhaseOutput, test_output: TestPhaseOutput | None
    ) -> EvidenceCollectionOutput:
        return EvidenceCollectionOutput(has_warnings=False)


@dataclass
class _StubSynthesizer:
    should_fail: bool = False

    async def synthesize(self, job: AnalysisJob, evidence: EvidenceCollectionOutput) -> dict[str, Any]:
        if self.should_fail:
            raise RuntimeError("Gateway rate limit")
        return {"executive_summary": "All static checks completed."}


class _StubRenderer:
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
        report = AnalysisReport(
            report_id=f"rpt_{job.job_id}",
            job_id=job.job_id,
            repo=job.repo,
            commit_sha=job.resolved_commit_sha,
            task_profile=job.task_profile,
            allow_tests=job.task_config.allow_tests,
            overall_verdict=overall_verdict,
            worker_destroyed=worker_destroyed,
            policy_config_verified=policy_config_verified,
            generated_at=TS,
        )
        return report, f"reports/{job.job_id}.md", f"reports/{job.job_id}.json"


@dataclass
class _StubCleanup:
    succeeds: bool = True
    raise_error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    async def cleanup_worker(self, job: AnalysisJob) -> bool:
        self.calls.append(job.job_id)
        if self.raise_error is not None:
            raise self.raise_error
        return self.succeeds


def _build_orchestrator(
    store: MemoryStore,
    *,
    provisioner: _StubWorkerProvisioner | None = None,
    transfer: _StubWorkspaceTransfer | None = None,
    static_exec: _StubStaticExecutor | None = None,
    test_exec: _StubTestExecutor | None = None,
    synth: _StubSynthesizer | None = None,
    cleanup: _StubCleanup | None = None,
    limits: SandboxLimits | None = None,
) -> AnalysisPipelineOrchestrator:
    return AnalysisPipelineOrchestrator(
        store=store,
        snapshot_builder=_StubSnapshotBuilder(),
        discovery_provider=_StubDiscovery(),
        planner=_StubPlanner(),
        worker_provisioner=provisioner or _StubWorkerProvisioner(),
        workspace_transfer=transfer or _StubWorkspaceTransfer(),
        static_executor=static_exec or _StubStaticExecutor(),
        test_executor=test_exec or _StubTestExecutor(),
        evidence_collector=_StubEvidenceCollector(),
        synthesizer=synth or _StubSynthesizer(),
        report_renderer=_StubRenderer(),
        cleanup_handler=cleanup or _StubCleanup(),
        limits=limits,
    )


@pytest.mark.asyncio
async def test_orchestrator_default_allow_tests_false_and_allow_tests_true(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "d6_2.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())

    sub_default = await intake.submit({"requested_url": "pallets/click"})
    test_exec_1 = _StubTestExecutor()
    cleanup_1 = _StubCleanup(succeeds=True)
    res_1 = await _build_orchestrator(
        store, test_exec=test_exec_1, cleanup=cleanup_1
    ).run_job(sub_default.job)
    assert res_1.status == JobStatus.COMPLETED
    assert res_1.worker_destroyed is True
    assert test_exec_1.called is False
    assert cleanup_1.calls == [sub_default.job.job_id]

    sub_opt_in = await intake.submit({
        "requested_url": "pallets/click",
        "task_config": {"allow_tests": True},
    })
    test_exec_2 = _StubTestExecutor()
    res_2 = await _build_orchestrator(store, test_exec=test_exec_2).run_job(sub_opt_in.job)
    assert res_2.status == JobStatus.COMPLETED
    assert test_exec_2.called is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_stage",
    ["provision_create_or_policy", "transfer_install_or_upload", "static_execute", "cancel_during_provision", "cancel_during_transfer"],
)
async def test_high01_worker_cleanup_runs_on_every_partial_lifecycle_failure(tmp_path, failure_stage: str) -> None:
    store = MemoryStore(db_path=str(tmp_path / "h1.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({"requested_url": "pallets/click", "user_instructions": failure_stage})

    token = CancellationToken()
    cleanup = _StubCleanup(succeeds=True)
    provisioner = _StubWorkerProvisioner()
    transfer = _StubWorkspaceTransfer()
    static_exec = _StubStaticExecutor()

    if failure_stage == "provision_create_or_policy":
        provisioner.raise_error = RuntimeError("create_sprite or policy apply crashed")
    elif failure_stage == "transfer_install_or_upload":
        transfer.raise_error = RuntimeError("wheel offline install or snapshot upload failed")
    elif failure_stage == "static_execute":
        static_exec.raise_error = RuntimeError("static analyzer runner crashed")
    elif failure_stage == "cancel_during_provision":
        provisioner.cancel_token_on_run = token
    elif failure_stage == "cancel_during_transfer":
        transfer.cancel_token_on_run = token

    orch = _build_orchestrator(
        store,
        provisioner=provisioner,
        transfer=transfer,
        static_exec=static_exec,
        cleanup=cleanup,
    )
    res = await orch.run_job(sub.job, cancellation_token=token if "cancel" in failure_stage else None)
    assert cleanup.calls == [sub.job.job_id]
    assert res.worker_destroyed is True
    if "cancel" in failure_stage:
        assert res.status == JobStatus.CANCELLED
    else:
        assert res.status == JobStatus.FAILED


@pytest.mark.asyncio
async def test_high01_no_false_worker_destroyed_when_cleanup_fails_or_no_worker_created(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "h1_false.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())

    # 1. Cleanup returns False after passing tools -> FAILED & worker_destroyed=False
    s1 = await intake.submit({"requested_url": "pallets/click", "user_instructions": "c_false"})
    res1 = await _build_orchestrator(store, cleanup=_StubCleanup(succeeds=False)).run_job(s1.job)
    assert res1.status == JobStatus.FAILED
    assert res1.error_code == "CLEANUP_NOT_CONFIRMED"
    assert res1.worker_destroyed is False

    # 2. Cleanup raises exception after transfer failure -> FAILED & worker_destroyed=False
    s2 = await intake.submit({"requested_url": "pallets/click", "user_instructions": "c_raise"})
    res2 = await _build_orchestrator(
        store,
        transfer=_StubWorkspaceTransfer(raise_error=RuntimeError("upload crashed")),
        cleanup=_StubCleanup(raise_error=RuntimeError("destroy timeout")),
    ).run_job(s2.job)
    assert res2.status == JobStatus.FAILED
    assert res2.error_code == "CLEANUP_NOT_CONFIRMED"
    assert res2.worker_destroyed is False

    # 3. Cancelled BEFORE worker provisioning -> zero cleanup call and worker_destroyed=False
    s3 = await intake.submit({"requested_url": "pallets/click", "user_instructions": "pre_worker"})
    tok = CancellationToken()
    tok.cancel()
    cleanup3 = _StubCleanup(succeeds=True)
    res3 = await _build_orchestrator(store, cleanup=cleanup3).run_job(s3.job, cancellation_token=tok)
    assert res3.status == JobStatus.CANCELLED
    assert res3.worker_destroyed is False
    assert cleanup3.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provision_kwargs",
    [
        {"policy_config_verified": False, "orphan_count": 0},
        {"policy_config_verified": True, "orphan_count": 1},
        {"policy_config_verified": True, "orphan_count": -1},
        {"policy_config_verified": True, "orphan_count": 0, "worker_name_override": "repomind-worker-other"},
    ],
)
async def test_high02_pre_upload_gate_blocks_upload_and_executes_cleanup(
    tmp_path, provision_kwargs: dict[str, Any]
) -> None:
    store = MemoryStore(db_path=str(tmp_path / "h2.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({
        "requested_url": "pallets/click",
        "user_instructions": str(provision_kwargs),
    })

    transfer = _StubWorkspaceTransfer()
    static_exec = _StubStaticExecutor()
    test_exec = _StubTestExecutor()
    cleanup = _StubCleanup(succeeds=True)

    orch = _build_orchestrator(
        store,
        provisioner=_StubWorkerProvisioner(**provision_kwargs),
        transfer=transfer,
        static_exec=static_exec,
        test_exec=test_exec,
        cleanup=cleanup,
    )
    res = await orch.run_job(sub.job)
    assert res.status == JobStatus.FAILED
    assert res.error_code == "PRE_UPLOAD_GATE_DENIED"
    assert transfer.called is False
    assert static_exec.called is False
    assert test_exec.called is False
    assert cleanup.calls == [sub.job.job_id]
    assert res.worker_destroyed is True


@pytest.mark.asyncio
async def test_orchestrator_failed_freeze_blocks_tests_and_synth_degrades(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "freeze.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())

    sub = await intake.submit({
        "requested_url": "pallets/click",
        "task_config": {"allow_tests": True},
    })
    test_exec = _StubTestExecutor()
    cleanup = _StubCleanup(succeeds=True)
    res = await _build_orchestrator(
        store,
        static_exec=_StubStaticExecutor(freeze_succeeded=False),
        test_exec=test_exec,
        cleanup=cleanup,
    ).run_job(sub.job)
    assert res.status == JobStatus.FAILED
    assert res.error_code == "STATIC_FREEZE_FAILED"
    assert test_exec.called is False
    assert cleanup.calls == [sub.job.job_id]

    # Synthesis degradation produces COMPLETED_WITH_WARNINGS
    sub2 = await intake.submit({
        "requested_url": "pallets/click",
        "user_instructions": "synth-degrade",
    })
    res2 = await _build_orchestrator(store, synth=_StubSynthesizer(should_fail=True)).run_job(sub2.job)
    assert res2.status == JobStatus.COMPLETED_WITH_WARNINGS


@pytest.mark.parametrize(
    ("bad_step", "is_test_phase", "allow_tests", "expected_substr"),
    [
        (
            PlannedToolStep(tool_id="unknown.tool", category="linter", command=("unknown", "--flag")),
            False,
            False,
            "not registered in ToolCatalog",
        ),
        (
            PlannedToolStep(tool_id="python.ruff", category="test_runner", command=("ruff", "check", "--output-format=json", ".")),
            False,
            False,
            "mismatches catalog category",
        ),
        (
            PlannedToolStep(tool_id="python.ruff", category="linter", command=("pytest", "-q")),
            False,
            False,
            "does not match ToolCatalog executable",
        ),
        (
            PlannedToolStep(
                tool_id="python.ruff",
                category="linter",
                command=("ruff", "check", "--config", "/tmp/evil.toml", "."),
            ),
            False,
            False,
            "do not match approved ToolCatalog command",
        ),
        (
            PlannedToolStep(
                tool_id="python.pytest",
                category="test_runner",
                command=("pytest", "-o", "addopts=malicious"),
                requires_static_evidence_frozen=True,
                requires_allow_tests_true=True,
            ),
            True,
            True,
            "do not match approved ToolCatalog command",
        ),
        (
            PlannedToolStep(
                tool_id="python.mypy",
                category="type_checker",
                command=("mypy", "--no-error-summary", "."),
            ),
            False,
            False,
            "REPOMIND_CONTROLLED_NO_PLUGINS",
        ),
        (
            PlannedToolStep(
                tool_id="python.bandit",
                category="security_scanner",
                command=("bandit", "-r", ".", "-f", "json;id"),
            ),
            False,
            False,
            "Disallowed shell metacharacter",
        ),
    ],
)
def test_high03_safety_gate_strict_tool_catalog_validation(
    bad_step: PlannedToolStep,
    is_test_phase: bool,
    allow_tests: bool,
    expected_substr: str,
) -> None:
    gate = PreExecutionSafetyGate()
    job = _make_job(allow_tests=allow_tests)
    snapshot = SnapshotOutput(snapshot_id="snap_1", snapshot_sha256=SNAP_HASH)
    plan = AnalysisPlan(
        plan_id="plan_1",
        job_id=job.job_id,
        repo=job.repo,
        commit_sha=SHA_A,
        task_profile=TaskProfile.FULL_AUDIT,
        allow_tests=allow_tests,
        detected_profile="python",
        static_phase_steps=[] if is_test_phase else [bad_step],
        test_phase_steps=[bad_step] if is_test_phase else [],
        created_at=TS,
    )
    decision = gate.verify_pre_create(
        job=job, snapshot=snapshot, plan=plan, limits=SandboxLimits()
    )
    assert decision.passed is False
    assert any(expected_substr in r for r in decision.denial_reasons)


@pytest.mark.parametrize(
    "bad_limits",
    [
        SandboxLimits(max_concurrent_workers=2),
        SandboxLimits(max_ram_mb=32),
        SandboxLimits(max_ram_mb=2048),
        SandboxLimits(job_timeout_seconds=181, lock_ttl_seconds=400, orphan_ttl_seconds=400),
        SandboxLimits(per_tool_timeout_seconds=61),
        SandboxLimits(create_timeout_seconds=21),
        SandboxLimits(max_files=5001),
        SandboxLimits(max_stdout_bytes=512 * 1024),
        SandboxLimits(max_output_bytes=4 * 1024 * 1024),
        SandboxLimits(lock_ttl_seconds=180),
    ],
)
def test_medium01_safety_gate_rejects_excessive_sandbox_limits(bad_limits: SandboxLimits) -> None:
    gate = PreExecutionSafetyGate()
    job = _make_job(allow_tests=False)
    snapshot = SnapshotOutput(snapshot_id="snap_1", snapshot_sha256=SNAP_HASH)
    plan = _valid_plan(job, include_mypy=True)

    decision = gate.verify_pre_create(job=job, snapshot=snapshot, plan=plan, limits=bad_limits)
    assert decision.passed is False
    assert decision.checks["sandbox_limits_valid"] is False


# --- D6.2.2 HIGH-01: Real asyncio.Task.cancel() & Shielded Cleanup Tests ---


class _BlockingStep:
    """Deterministic async barrier allowing asyncio.Task.cancel() mid-await."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.completed = False

    async def wait_forever(self) -> None:
        self.entered.set()
        await asyncio.Future()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_stage",
    ["provision", "transfer", "static_execution"],
)
async def test_d6_2_2_high01_external_asyncio_task_cancel_runs_shielded_cleanup(
    tmp_path, cancel_stage: str
) -> None:
    store = MemoryStore(db_path=str(tmp_path / f"cancel_{cancel_stage}.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({"requested_url": "pallets/click", "user_instructions": cancel_stage})

    barrier = _BlockingStep()
    cleanup = _StubCleanup(succeeds=True)

    class _CancelProvisioner(_StubWorkerProvisioner):
        async def create_and_apply_policy(self, job: AnalysisJob) -> WorkerProvisionOutput:
            if cancel_stage == "provision":
                await barrier.wait_forever()
            return await super().create_and_apply_policy(job)

    class _CancelTransfer(_StubWorkspaceTransfer):
        async def install_and_upload(
            self,
            job: AnalysisJob,
            plan: AnalysisPlan,
            snapshot: SnapshotOutput,
            provision: WorkerProvisionOutput,
        ) -> None:
            if cancel_stage == "transfer":
                await barrier.wait_forever()
            await super().install_and_upload(job, plan, snapshot, provision)

    class _CancelStatic(_StubStaticExecutor):
        async def execute_static_and_freeze(
            self, job: AnalysisJob, plan: AnalysisPlan, snapshot: SnapshotOutput
        ) -> StaticPhaseOutput:
            if cancel_stage == "static_execution":
                await barrier.wait_forever()
            return await super().execute_static_and_freeze(job, plan, snapshot)

    orch = _build_orchestrator(
        store,
        provisioner=_CancelProvisioner(),
        transfer=_CancelTransfer(),
        static_exec=_CancelStatic(),
        cleanup=cleanup,
    )
    task = asyncio.create_task(orch.run_job(sub.job))
    await barrier.entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled()
    assert cleanup.calls == [sub.job.job_id]
    persisted = store.get_analysis_job(sub.job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.CANCELLED
    assert persisted.worker_destroyed is True


@pytest.mark.asyncio
async def test_d6_2_2_high01_cancel_during_cleanup_completes_shielded_once(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "cancel_cleanup.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({"requested_url": "pallets/click", "user_instructions": "in-cleanup"})

    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanup_finished = False
    cleanup_calls: list[str] = []

    class _SlowShieldedCleanup:
        async def cleanup_worker(self, job: AnalysisJob) -> bool:
            nonlocal cleanup_finished
            cleanup_calls.append(job.job_id)
            cleanup_entered.set()
            await cleanup_release.wait()
            cleanup_finished = True
            return True

    orch = _build_orchestrator(store, cleanup=_SlowShieldedCleanup())  # type: ignore[arg-type]
    task = asyncio.create_task(orch.run_job(sub.job))
    await cleanup_entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    cleanup_release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert cleanup_finished is True
    assert cleanup_calls == [sub.job.job_id]
    persisted = store.get_analysis_job(sub.job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.CANCELLED
    assert persisted.worker_destroyed is True


@pytest.mark.asyncio
async def test_d6_2_2_high01_no_duplicate_cleanup_and_failed_cleanup_sets_failed(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "post_cleanup_and_fail.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())

    # 1. Cancel AFTER cleanup already ran (during COLLECTING_EVIDENCE) -> cleanup NOT called twice
    sub1 = await intake.submit({"requested_url": "pallets/click", "user_instructions": "after-cleanup"})
    cleanup1 = _StubCleanup(succeeds=True)
    ev_barrier = _BlockingStep()

    class _BlockingEvidence:
        async def collect_and_normalize(
            self, job: AnalysisJob, static_output: StaticPhaseOutput, test_output: TestPhaseOutput | None
        ) -> EvidenceCollectionOutput:
            await ev_barrier.wait_forever()
            return EvidenceCollectionOutput()

    orch1 = _build_orchestrator(store, cleanup=cleanup1)
    orch1.evidence_collector = _BlockingEvidence()
    task1 = asyncio.create_task(orch1.run_job(sub1.job))
    await ev_barrier.entered.wait()
    task1.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task1

    assert cleanup1.calls == [sub1.job.job_id]
    p1 = store.get_analysis_job(sub1.job.job_id)
    assert p1 is not None
    assert p1.status == JobStatus.CANCELLED
    assert p1.worker_destroyed is True

    # 2. Cancel during static exec + cleanup returns False -> FAILED (CLEANUP_NOT_CONFIRMED), worker_destroyed=False
    sub2 = await intake.submit({"requested_url": "pallets/click", "user_instructions": "cancel-fail-cleanup"})
    static_barrier = _BlockingStep()

    class _BlockingStatic2(_StubStaticExecutor):
        async def execute_static_and_freeze(
            self, job: AnalysisJob, plan: AnalysisPlan, snapshot: SnapshotOutput
        ) -> StaticPhaseOutput:
            await static_barrier.wait_forever()
            return await super().execute_static_and_freeze(job, plan, snapshot)

    cleanup2 = _StubCleanup(succeeds=False)
    orch2 = _build_orchestrator(store, static_exec=_BlockingStatic2(), cleanup=cleanup2)
    task2 = asyncio.create_task(orch2.run_job(sub2.job))
    await static_barrier.entered.wait()
    task2.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task2

    assert cleanup2.calls == [sub2.job.job_id]
    p2 = store.get_analysis_job(sub2.job.job_id)
    assert p2 is not None
    assert p2.status == JobStatus.FAILED
    assert p2.error_code == "CLEANUP_NOT_CONFIRMED"
    assert p2.worker_destroyed is False


# --- D6.2.2 HIGH-02: Strict StaticFreezeResult Validation Negative Tests ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_freeze_factory", "expected_error_code"),
    [
        (
            lambda job, n: StaticFreezeResult(
                job_id="otherjob1234",
                freeze_succeeded=True,
                static_steps_total=n,
                static_steps_recorded=n,
                frozen_at=TS,
            ),
            "STATIC_FREEZE_VALIDATION_FAILED",
        ),
        (
            lambda job, n: StaticFreezeResult(
                job_id=job.job_id,
                freeze_succeeded=True,
                static_steps_total=n + 1,
                static_steps_recorded=n + 1,
                frozen_at=TS,
            ),
            "STATIC_FREEZE_VALIDATION_FAILED",
        ),
        (
            lambda job, n: StaticFreezeResult(
                job_id=job.job_id,
                freeze_succeeded=True,
                static_steps_total=n,
                static_steps_recorded=n - 1,
                frozen_at=TS,
            ),
            "STATIC_FREEZE_VALIDATION_FAILED",
        ),
        (
            lambda job, n: StaticFreezeResult(
                job_id=job.job_id,
                freeze_succeeded=True,
                static_steps_total=n,
                static_steps_recorded=n,
                frozen_at=None,
            ),
            "STATIC_FREEZE_VALIDATION_FAILED",
        ),
        (
            lambda job, n: StaticFreezeResult(
                job_id=job.job_id,
                freeze_succeeded=False,
                static_steps_total=n,
                static_steps_recorded=n,
                failure_reason="explicit freeze abort",
                frozen_at=None,
            ),
            "STATIC_FREEZE_FAILED",
        ),
    ],
)
async def test_d6_2_2_high02_invalid_static_freeze_rejected_and_blocks_tests(
    tmp_path, bad_freeze_factory, expected_error_code: str
) -> None:
    store = MemoryStore(db_path=str(tmp_path / f"freeze_val_{expected_error_code}.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({
        "requested_url": "pallets/click",
        "task_config": {"allow_tests": True},
        "user_instructions": expected_error_code,
    })

    class _InjectedBadFreezeExecutor:
        async def execute_static_and_freeze(
            self, job: AnalysisJob, plan: AnalysisPlan, snapshot: SnapshotOutput
        ) -> StaticPhaseOutput:
            return StaticPhaseOutput(
                freeze_result=bad_freeze_factory(job, len(plan.static_phase_steps))
            )

    test_exec = _StubTestExecutor()
    cleanup = _StubCleanup(succeeds=True)
    orch = _build_orchestrator(
        store,
        static_exec=_InjectedBadFreezeExecutor(),  # type: ignore[arg-type]
        test_exec=test_exec,
        cleanup=cleanup,
    )
    res = await orch.run_job(sub.job)
    assert res.status == JobStatus.FAILED
    assert res.error_code == expected_error_code
    assert test_exec.called is False
    assert cleanup.calls == [sub.job.job_id]
    persisted = store.get_analysis_job(sub.job.job_id)
    assert persisted is not None
    assert persisted.static_evidence_frozen is False


# --- D6.2.3: Cleanup Cancellation Classification Tests ---


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_directly", [True, False])
async def test_d6_2_3_cleanup_self_cancelled_classified_as_unconfirmed_not_parent_cancel(
    tmp_path, raise_directly: bool
) -> None:
    store = MemoryStore(db_path=str(tmp_path / f"cleanup_self_cancel_{raise_directly}.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({
        "requested_url": "pallets/click",
        "user_instructions": f"cleanup-self-cancel-{raise_directly}",
    })

    cleanup_calls: list[str] = []

    class _SelfCancellingCleanup:
        async def cleanup_worker(self, job: AnalysisJob) -> bool:
            cleanup_calls.append(job.job_id)
            if raise_directly:
                raise asyncio.CancelledError("internal cleanup cancelled")
            self_task = asyncio.current_task()
            assert self_task is not None
            self_task.cancel()
            await asyncio.sleep(0)
            return True

    orch = _build_orchestrator(store, cleanup=_SelfCancellingCleanup())  # type: ignore[arg-type]
    task = asyncio.create_task(orch.run_job(sub.job))
    res = await task

    assert task.cancelled() is False
    assert cleanup_calls == [sub.job.job_id]
    assert res.status == JobStatus.FAILED
    assert res.error_code == "CLEANUP_NOT_CONFIRMED"
    assert res.worker_destroyed is False

    persisted = store.get_analysis_job(sub.job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.FAILED
    assert persisted.error_code == "CLEANUP_NOT_CONFIRMED"
    assert persisted.worker_destroyed is False


@pytest.mark.asyncio
async def test_d6_2_3_cleanup_self_cancelled_after_pipeline_error_returns_failed(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "cleanup_self_cancel_err.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({"requested_url": "pallets/click", "user_instructions": "err-then-cancel-cleanup"})

    cleanup_calls: list[str] = []

    class _FailingStatic(_StubStaticExecutor):
        async def execute_static_and_freeze(
            self, job: AnalysisJob, plan: AnalysisPlan, snapshot: SnapshotOutput
        ) -> StaticPhaseOutput:
            raise RuntimeError("static boom")

    class _SelfCancellingCleanup:
        async def cleanup_worker(self, job: AnalysisJob) -> bool:
            cleanup_calls.append(job.job_id)
            raise asyncio.CancelledError("cleanup crashed via CancelledError")

    orch = _build_orchestrator(
        store,
        static_exec=_FailingStatic(),
        cleanup=_SelfCancellingCleanup(),  # type: ignore[arg-type]
    )
    task = asyncio.create_task(orch.run_job(sub.job))
    res = await task

    assert task.cancelled() is False
    assert cleanup_calls == [sub.job.job_id]
    assert res.status == JobStatus.FAILED
    assert res.error_code == "CLEANUP_NOT_CONFIRMED"
    assert res.worker_destroyed is False


@pytest.mark.asyncio
async def test_d6_2_3_parent_cancelled_once_during_cleanup_finishes_shielded_and_reraises(
    tmp_path,
) -> None:
    store = MemoryStore(db_path=str(tmp_path / "parent_cancel_once_cleanup.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({"requested_url": "pallets/click", "user_instructions": "parent-cancel-once"})

    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanup_calls: list[str] = []
    cleanup_completed = False

    class _SlowCleanup:
        async def cleanup_worker(self, job: AnalysisJob) -> bool:
            nonlocal cleanup_completed
            cleanup_calls.append(job.job_id)
            cleanup_entered.set()
            await cleanup_release.wait()
            cleanup_completed = True
            return True

    orch = _build_orchestrator(store, cleanup=_SlowCleanup())  # type: ignore[arg-type]
    task = asyncio.create_task(orch.run_job(sub.job))
    await cleanup_entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    cleanup_release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled() is True
    assert cleanup_completed is True
    assert cleanup_calls == [sub.job.job_id]
    persisted = store.get_analysis_job(sub.job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.CANCELLED
    assert persisted.error_code == "JOB_CANCELLED"
    assert persisted.worker_destroyed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("yield_between_cancels", [True, False])
async def test_d6_2_3_parent_cancelled_multiple_times_during_cleanup(
    tmp_path, yield_between_cancels: bool
) -> None:
    store = MemoryStore(db_path=str(tmp_path / f"parent_multi_cancel_{yield_between_cancels}.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({
        "requested_url": "pallets/click",
        "user_instructions": f"multi-cancel-{yield_between_cancels}",
    })

    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanup_calls: list[str] = []
    cleanup_completed = False

    class _SlowCleanup:
        async def cleanup_worker(self, job: AnalysisJob) -> bool:
            nonlocal cleanup_completed
            cleanup_calls.append(job.job_id)
            cleanup_entered.set()
            await cleanup_release.wait()
            cleanup_completed = True
            return True

    orch = _build_orchestrator(store, cleanup=_SlowCleanup())  # type: ignore[arg-type]
    task = asyncio.create_task(orch.run_job(sub.job))
    await cleanup_entered.wait()

    for _ in range(3):
        task.cancel()
        if yield_between_cancels:
            await asyncio.sleep(0)

    cleanup_release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled() is True
    assert cleanup_completed is True
    assert cleanup_calls == [sub.job.job_id]
    persisted = store.get_analysis_job(sub.job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.CANCELLED
    assert persisted.error_code == "JOB_CANCELLED"
    assert persisted.worker_destroyed is True


@pytest.mark.asyncio
async def test_d6_2_3_cleanup_returns_false_sets_failed_once(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "cleanup_false.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({"requested_url": "pallets/click", "user_instructions": "cleanup-false"})

    cleanup = _StubCleanup(succeeds=False)
    orch = _build_orchestrator(store, cleanup=cleanup)
    task = asyncio.create_task(orch.run_job(sub.job))
    res = await task

    assert task.cancelled() is False
    assert cleanup.calls == [sub.job.job_id]
    assert res.status == JobStatus.FAILED
    assert res.error_code == "CLEANUP_NOT_CONFIRMED"
    assert res.worker_destroyed is False

    persisted = store.get_analysis_job(sub.job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.FAILED
    assert persisted.error_code == "CLEANUP_NOT_CONFIRMED"
    assert persisted.worker_destroyed is False


@pytest.mark.asyncio
async def test_d6_2_3_cleanup_raises_normal_exception_sets_failed_once(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "cleanup_exc.db"))
    intake = JobIntakeService(store=store, ref_resolver=_StubRefResolver())
    sub = await intake.submit({"requested_url": "pallets/click", "user_instructions": "cleanup-exc"})

    cleanup = _StubCleanup(raise_error=True)
    orch = _build_orchestrator(store, cleanup=cleanup)
    task = asyncio.create_task(orch.run_job(sub.job))
    res = await task

    assert task.cancelled() is False
    assert cleanup.calls == [sub.job.job_id]
    assert res.status == JobStatus.FAILED
    assert res.error_code == "CLEANUP_NOT_CONFIRMED"
    assert res.worker_destroyed is False

    persisted = store.get_analysis_job(sub.job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.FAILED
    assert persisted.error_code == "CLEANUP_NOT_CONFIRMED"
    assert persisted.worker_destroyed is False
