"""Extensible Base Pipeline Orchestrator enforcing D6.2.2 shielded cancellation & freeze validation."""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from repomind.jobs.models import (
    SHA256_HEX_PATTERN,
    AnalysisJob,
    AnalysisJobResult,
    JobStatus,
    _validate_iso_timestamp,
)
from repomind.jobs.state_machine import JobStateMachine, TransitionContext
from repomind.pipeline.interfaces import (
    AnalysisPlannerProtocol,
    CancellationToken,
    DiscoveryProviderProtocol,
    EvidenceCollectionOutput,
    EvidenceCollectorProtocol,
    ReportRendererProtocol,
    SafetyGateProtocol,
    SnapshotBuilderProtocol,
    StaticExecutorProtocol,
    SynthesisProviderProtocol,
    TestExecutorProtocol,
    TestPhaseOutput,
    WorkerCleanupProtocol,
    WorkerProvisionerProtocol,
    WorkspaceTransferProtocol,
)
from repomind.pipeline.models import StaticFreezeResult
from repomind.pipeline.safety_gate import PreExecutionSafetyGate
from repomind.sandbox.models import SandboxLimits
from repomind.snapshots.models import (
    DiscoveryExecutionError,
    SnapshotArchiveError,
    redact_sensitive_text,
)

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore
    from repomind.sandbox.recovery import RemoteExecutionRecoveryManager


class CancellationRequestedError(RuntimeError):
    """Raised internally when cooperative CancellationToken cancellation is triggered."""


def _validate_static_freeze_result(
    freeze: StaticFreezeResult,
    *,
    expected_job_id: str,
    expected_steps_total: int,
) -> tuple[str | None, str | None]:
    """
    Validate completeness and identity of StaticFreezeResult before trusting freeze.

    Returns (error_code, error_message) on failure, or (None, None) if valid.
    """
    if freeze.freeze_succeeded is not True:
        return (
            "STATIC_FREEZE_FAILED",
            freeze.failure_reason
            or "Static evidence freeze failed; test execution blocked.",
        )

    errors: list[str] = []
    if freeze.job_id != expected_job_id:
        errors.append(
            f"StaticFreezeResult.job_id {freeze.job_id!r} != expected {expected_job_id!r}"
        )
    if freeze.static_steps_total != expected_steps_total:
        errors.append(
            f"StaticFreezeResult.static_steps_total={freeze.static_steps_total} "
            f"!= planned static steps {expected_steps_total}"
        )
    if freeze.static_steps_recorded != freeze.static_steps_total:
        errors.append(
            f"StaticFreezeResult.static_steps_recorded={freeze.static_steps_recorded} "
            f"!= static_steps_total={freeze.static_steps_total}"
        )
    if freeze.frozen_at is None or not freeze.frozen_at.strip():
        errors.append(
            "StaticFreezeResult.frozen_at is required when freeze_succeeded=True"
        )
    else:
        try:
            _validate_iso_timestamp(freeze.frozen_at, "frozen_at")
        except ValueError as exc:
            errors.append(str(exc))

    if errors:
        return "STATIC_FREEZE_VALIDATION_FAILED", "; ".join(errors)
    return None, None


class AnalysisPipelineOrchestrator:
    """
    State-driven orchestrator enforcing phased Worker lifecycle:
    Pre-Create Gate -> Provision & Apply Policy (worker_attempted=True BEFORE call) ->
    Pre-Upload Gate -> Wheel Install & Snapshot Upload -> Static Phase + Strict Freeze Check ->
    Conditional Tests -> Unconditional Shielded Worker Cleanup -> Evidence -> Synthesis -> Report.
    """

    def __init__(
        self,
        *,
        store: MemoryStore,
        snapshot_builder: SnapshotBuilderProtocol,
        discovery_provider: DiscoveryProviderProtocol,
        planner: AnalysisPlannerProtocol,
        worker_provisioner: WorkerProvisionerProtocol,
        workspace_transfer: WorkspaceTransferProtocol,
        static_executor: StaticExecutorProtocol,
        test_executor: TestExecutorProtocol,
        evidence_collector: EvidenceCollectorProtocol,
        synthesizer: SynthesisProviderProtocol,
        report_renderer: ReportRendererProtocol,
        cleanup_handler: WorkerCleanupProtocol,
        safety_gate: SafetyGateProtocol | None = None,
        remote_recovery_manager: RemoteExecutionRecoveryManager | None = None,
        limits: SandboxLimits | None = None,
    ) -> None:
        self.store = store
        self.snapshot_builder = snapshot_builder
        self.discovery_provider = discovery_provider
        self.planner = planner
        self.worker_provisioner = worker_provisioner
        self.workspace_transfer = workspace_transfer
        self.static_executor = static_executor
        self.test_executor = test_executor
        self.evidence_collector = evidence_collector
        self.synthesizer = synthesizer
        self.report_renderer = report_renderer
        self.cleanup_handler = cleanup_handler
        self.safety_gate = safety_gate or PreExecutionSafetyGate()
        self.remote_recovery_manager = remote_recovery_manager
        self.limits = limits or SandboxLimits()

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(UTC).isoformat()

    def _transition(
        self,
        job: AnalysisJob,
        target: JobStatus,
        *,
        worker_attempted: bool = False,
        error_code: str | None = None,
        error_summary: str | None = None,
        overall_verdict: str | None = None,
        static_evidence_frozen: bool | None = None,
        policy_config_verified: bool | None = None,
        worker_destroyed: bool | None = None,
    ) -> AnalysisJob:
        ctx = TransitionContext(
            static_evidence_frozen=(
                job.static_evidence_frozen
                if static_evidence_frozen is None
                else static_evidence_frozen
            ),
            allow_tests=job.task_config.allow_tests,
            worker_attempted=worker_attempted,
            worker_destroyed=(
                job.worker_destroyed if worker_destroyed is None else worker_destroyed
            ),
        )
        updated = JobStateMachine.apply(
            job,
            target,
            updated_at=self._now_iso(),
            context=ctx,
            error_code=error_code,
            error_summary=error_summary,
            overall_verdict=overall_verdict,
            static_evidence_frozen=static_evidence_frozen,
            policy_config_verified=policy_config_verified,
            worker_destroyed=worker_destroyed,
        )
        self.store.update_analysis_job(updated)
        return updated

    @staticmethod
    def _check_cancelled(token: CancellationToken | None) -> None:
        if token is not None and token.is_cancelled:
            raise CancellationRequestedError("Job cancelled by caller")

    async def _run_cleanup_shielded(
        self,
        job: AnalysisJob,
    ) -> tuple[AnalysisJob, bool, bool]:
        """
        Execute Worker cleanup shielded from external asyncio cancellation.

        Distinguishes parent task cancellation from child cleanup_task cancellation.
        Returns (updated_job, confirmed_destroyed, cancelled_during_cleanup).
        Never sets worker_destroyed=True unless cleanup_worker returns True cleanly.
        """
        cleanup_task = asyncio.create_task(self.cleanup_handler.cleanup_worker(job))
        current_task = asyncio.current_task()
        prev_cancelling = current_task.cancelling() if current_task is not None else 0
        cancelled_during_cleanup = False
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cur_cancelling = (
                    current_task.cancelling() if current_task is not None else 0
                )
                if cleanup_task.cancelled():
                    # Do not misclassify child cleanup cancellation as external parent cancellation
                    # unless the parent task also received a new cancel() request.
                    if cur_cancelling > prev_cancelling:
                        cancelled_during_cleanup = True
                        prev_cancelling = cur_cancelling
                    break
                cancelled_during_cleanup = True
                prev_cancelling = cur_cancelling
            except Exception:  # noqa: BLE001 - cleanup task failure must force an unconfirmed result
                break

        confirmed_destroyed = False
        if cleanup_task.done() and not cleanup_task.cancelled():
            try:
                confirmed_destroyed = cleanup_task.result() is True
            except Exception:  # noqa: BLE001 - any cleanup exception means absence is unconfirmed
                confirmed_destroyed = False

        updated = job.model_copy(
            update={
                "worker_destroyed": confirmed_destroyed,
                "updated_at": self._now_iso(),
            }
        )
        self.store.update_analysis_job(updated)
        return updated, confirmed_destroyed, cancelled_during_cleanup

    async def run_job(
        self,
        job: AnalysisJob,
        *,
        cancellation_token: CancellationToken | None = None,
    ) -> AnalysisJobResult:
        """Execute a CREATED AnalysisJob strictly through D6.1.4 state transitions."""
        current = job
        worker_attempted = False
        cleanup_done = False
        recovery_summary: dict[str, Any] | None = None

        async def _ensure_cleanup() -> tuple[bool, bool]:
            nonlocal current, cleanup_done
            if not worker_attempted:
                return True, False
            if cleanup_done:
                return bool(current.worker_destroyed), False
            cleanup_done = True
            current, ok, cancelled_in_cleanup = await self._run_cleanup_shielded(
                current
            )
            return ok, cancelled_in_cleanup

        try:
            self._check_cancelled(cancellation_token)
            if self.remote_recovery_manager is not None:
                try:
                    recovery_summary = await self.remote_recovery_manager.reconcile_incomplete()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - recovery failure is reported without resubmission
                    recovery_summary = {
                        "examined": 0,
                        "verified": 0,
                        "unknown": 0,
                        "expired": 0,
                        "errors": [{"error_type": type(exc).__name__}],
                    }
            current = self._transition(current, JobStatus.SNAPSHOTTING)
            snapshot = await self.snapshot_builder.build_snapshot(current)
            if (
                snapshot is None
                or not snapshot.snapshot_id
                or not SHA256_HEX_PATTERN.match(snapshot.snapshot_sha256)
            ):
                raise SnapshotArchiveError(
                    "Snapshot builder returned missing or invalid SnapshotOutput",
                    error_code="DISCOVERY_INVALID_SNAPSHOT",
                )
            snap_payload = getattr(snapshot, "payload", None)
            if (
                snap_payload is not None
                and hasattr(snap_payload, "job_id")
                and snap_payload.job_id != current.job_id
            ):
                raise DiscoveryExecutionError(
                    f"Cross-job snapshot rejected: job {current.job_id!r} received snapshot for "
                    f"{snap_payload.job_id!r}",
                    error_code="SNAPSHOT_JOB_MISMATCH",
                )
            current = current.model_copy(
                update={
                    "snapshot_id": snapshot.snapshot_id,
                    "updated_at": self._now_iso(),
                }
            )
            self.store.update_analysis_job(current)

            self._check_cancelled(cancellation_token)
            current = self._transition(current, JobStatus.DISCOVERING)
            discovery = await self.discovery_provider.discover(current, snapshot)

            self._check_cancelled(cancellation_token)
            current = self._transition(current, JobStatus.PLANNING)
            plan = await self.planner.plan(current, discovery, snapshot)
            current = current.model_copy(
                update={"plan_id": plan.plan_id, "updated_at": self._now_iso()}
            )
            self.store.update_analysis_job(current)

            self._check_cancelled(cancellation_token)
            current = self._transition(current, JobStatus.SAFETY_CHECK)
            pre_create = self.safety_gate.verify_pre_create(
                job=current,
                snapshot=snapshot,
                plan=plan,
                limits=self.limits,
            )
            if not pre_create.passed:
                reason = (
                    "; ".join(pre_create.denial_reasons)
                    or "Pre-create safety gate denied"
                )
                current = self._transition(
                    current,
                    JobStatus.FAILED,
                    error_code="SAFETY_GATE_DENIED",
                    error_summary=reason,
                    overall_verdict=JobStatus.FAILED.value,
                )
                return AnalysisJobResult(
                    job_id=current.job_id,
                    status=current.status,
                    overall_verdict=JobStatus.FAILED.value,
                    policy_config_verified=current.policy_config_verified,
                    worker_destroyed=current.worker_destroyed,
                    error_code=current.error_code,
                    error_summary=current.error_summary,
                    finished_at=current.finished_at,
                )

            self._check_cancelled(cancellation_token)
            current = self._transition(current, JobStatus.QUEUED)

            # HIGH-01: Mark worker_attempted=True BEFORE provisioning so ANY exception
            # or external Task.cancel() guarantees shielded Worker cleanup.
            self._check_cancelled(cancellation_token)
            worker_attempted = True
            provision = await self.worker_provisioner.create_and_apply_policy(current)
            current = current.model_copy(
                update={
                    "sandbox_job_id": provision.sandbox_job_id,
                    "policy_config_verified": provision.policy_config_verified,
                    "updated_at": self._now_iso(),
                }
            )
            self.store.update_analysis_job(current)

            # Pre-Upload Safety Gate strictly BEFORE workspace transfer
            pre_upload = self.safety_gate.verify_pre_upload(
                job=current,
                current_worker_name=provision.worker_name,
                policy_config_verified=provision.policy_config_verified,
                orphan_count=provision.orphan_count,
            )
            if not pre_upload.passed:
                cleanup_ok, cancelled_during_cleanup = await _ensure_cleanup()
                err_code = (
                    "PRE_UPLOAD_GATE_DENIED" if cleanup_ok else "CLEANUP_NOT_CONFIRMED"
                )
                reason = (
                    "; ".join(pre_upload.denial_reasons)
                    or "Pre-upload safety gate denied"
                )
                if not cleanup_ok:
                    reason = f"{reason} (worker cleanup verification failed)"
                current = self._transition(
                    current,
                    JobStatus.FAILED,
                    worker_attempted=worker_attempted,
                    error_code=err_code,
                    error_summary=reason,
                    overall_verdict=JobStatus.FAILED.value,
                )
                if cancelled_during_cleanup:
                    raise asyncio.CancelledError("Cancelled during pre-upload cleanup")
                return AnalysisJobResult(
                    job_id=current.job_id,
                    status=current.status,
                    overall_verdict=JobStatus.FAILED.value,
                    policy_config_verified=current.policy_config_verified,
                    worker_destroyed=current.worker_destroyed,
                    error_code=current.error_code,
                    error_summary=current.error_summary,
                    finished_at=current.finished_at,
                )

            self._check_cancelled(cancellation_token)
            await self.workspace_transfer.install_and_upload(
                current, plan, snapshot, provision
            )

            self._check_cancelled(cancellation_token)
            current = self._transition(
                current,
                JobStatus.EXECUTING_STATIC,
                worker_attempted=worker_attempted,
            )
            try:
                static_output = await self.static_executor.execute_static_and_freeze(
                    current, plan, snapshot, cancellation_token=cancellation_token
                )
            except TypeError:
                static_output = await self.static_executor.execute_static_and_freeze(
                    current, plan, snapshot
                )

            # HIGH-02 (D6.2.2): Strictly validate StaticFreezeResult BEFORE trusting freeze_succeeded
            freeze_err_code, freeze_err_msg = _validate_static_freeze_result(
                static_output.freeze_result,
                expected_job_id=current.job_id,
                expected_steps_total=len(plan.static_phase_steps),
            )
            if freeze_err_code is not None:
                # Never set static_evidence_frozen=True when validation or freeze failed
                cleanup_ok, cancelled_during_cleanup = await _ensure_cleanup()
                final_code = freeze_err_code if cleanup_ok else "CLEANUP_NOT_CONFIRMED"
                final_msg = freeze_err_msg or "Static freeze invalid"
                if not cleanup_ok:
                    final_msg = f"{final_msg} (worker cleanup verification failed)"
                current = self._transition(
                    current,
                    JobStatus.FAILED,
                    worker_attempted=worker_attempted,
                    static_evidence_frozen=False,
                    error_code=final_code,
                    error_summary=final_msg,
                    overall_verdict=JobStatus.FAILED.value,
                )
                if cancelled_during_cleanup:
                    raise asyncio.CancelledError(
                        "Cancelled during static freeze failure cleanup"
                    )
                return AnalysisJobResult(
                    job_id=current.job_id,
                    status=current.status,
                    overall_verdict=JobStatus.FAILED.value,
                    policy_config_verified=current.policy_config_verified,
                    worker_destroyed=current.worker_destroyed,
                    error_code=current.error_code,
                    error_summary=current.error_summary,
                    finished_at=current.finished_at,
                )

            current = current.model_copy(
                update={
                    "static_evidence_frozen": True,
                    "updated_at": self._now_iso(),
                }
            )
            self.store.update_analysis_job(current)

            test_output: TestPhaseOutput | None = None
            if current.task_config.allow_tests and plan.test_phase_steps:
                self._check_cancelled(cancellation_token)
                current = self._transition(
                    current,
                    JobStatus.EXECUTING_TESTS,
                    worker_attempted=worker_attempted,
                )
                try:
                    test_output = await self.test_executor.execute_tests(
                        current,
                        plan,
                        static_output.freeze_result,
                        snapshot=snapshot,
                        cancellation_token=cancellation_token,
                    )
                except TypeError:
                    try:
                        test_output = await self.test_executor.execute_tests(
                            current,
                            plan,
                            static_output.freeze_result,
                            cancellation_token=cancellation_token,
                        )
                    except TypeError:
                        test_output = await self.test_executor.execute_tests(
                            current, plan, static_output.freeze_result
                        )

            # Shielded Worker destruction BEFORE proceeding to Evidence / Reporting
            cleanup_ok, cancelled_during_cleanup = await _ensure_cleanup()
            if not cleanup_ok:
                current = self._transition(
                    current,
                    JobStatus.FAILED,
                    worker_attempted=worker_attempted,
                    error_code="CLEANUP_NOT_CONFIRMED",
                    error_summary="Worker destruction could not be confirmed; job forced FAILED.",
                    overall_verdict=JobStatus.FAILED.value,
                )
                if cancelled_during_cleanup:
                    raise asyncio.CancelledError(
                        "Cancelled during failed Worker cleanup"
                    )
                return AnalysisJobResult(
                    job_id=current.job_id,
                    status=current.status,
                    overall_verdict=JobStatus.FAILED.value,
                    policy_config_verified=current.policy_config_verified,
                    worker_destroyed=False,
                    error_code=current.error_code,
                    error_summary=current.error_summary,
                    finished_at=current.finished_at,
                )
            if cancelled_during_cleanup:
                if not current.status.is_terminal():
                    current = self._transition(
                        current,
                        JobStatus.CANCELLED,
                        worker_attempted=worker_attempted,
                        error_code="JOB_CANCELLED",
                        error_summary="External task cancellation during Worker cleanup",
                        overall_verdict=JobStatus.CANCELLED.value,
                    )
                raise asyncio.CancelledError("Cancelled during Worker cleanup")

            self._check_cancelled(cancellation_token)
            current = self._transition(
                current,
                JobStatus.COLLECTING_EVIDENCE,
                worker_attempted=worker_attempted,
            )
            collector_method = self.evidence_collector.collect_and_normalize
            collector_parameters = inspect.signature(
                collector_method
            ).parameters.values()
            accepts_context = any(
                parameter.name in {"snapshot", "plan"}
                or parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in collector_parameters
            )
            if accepts_context:
                evidence = await collector_method(
                    current, static_output, test_output, snapshot=snapshot, plan=plan
                )
            else:
                # Preserve compatibility with pre-D6.7 collector adapters without
                # retrying a component that raised TypeError internally.
                evidence = await self.evidence_collector.collect_and_normalize(
                    current, static_output, test_output
                )
            if recovery_summary is not None:
                payload = dict(evidence.payload) if isinstance(evidence.payload, dict) else {}
                payload["remote_recovery"] = recovery_summary
                evidence = EvidenceCollectionOutput(
                    has_warnings=evidence.has_warnings or bool(recovery_summary.get("errors")),
                    warnings=list(evidence.warnings),
                    payload=payload,
                )

            self._check_cancelled(cancellation_token)
            current = self._transition(
                current,
                JobStatus.AI_SYNTHESIS,
                worker_attempted=worker_attempted,
            )
            synthesis: dict[str, Any] | None = None
            synthesis_degraded = False
            if current.task_config.use_ai_synthesis:
                try:
                    synthesis = await self.synthesizer.synthesize(current, evidence)
                except Exception as synthesis_error:  # noqa: BLE001 - synthesis failure degrades to evidence-only report
                    synthesis = {
                        "synthesis_status": getattr(
                            synthesis_error, "status", "SYNTHESIS_FAILED"
                        ),
                        "finding_count": len(
                            evidence.payload.get("findings", [])
                            if isinstance(evidence.payload, dict)
                            and isinstance(evidence.payload.get("findings", []), list)
                            else []
                        ),
                        "findings_covered": [],
                        "group_count": 0,
                    }
                    synthesis_degraded = True
                    evidence = EvidenceCollectionOutput(
                        has_warnings=True,
                        warnings=[
                            *evidence.warnings,
                            f"Gemini synthesis unavailable or invalid: {redact_sensitive_text(str(synthesis_error))}",
                        ],
                        payload=evidence.payload,
                    )
            else:
                synthesis = {
                    "synthesis_status": "SYNTHESIS_SKIPPED",
                    "finding_count": len(
                        evidence.payload.get("findings", [])
                        if isinstance(evidence.payload, dict)
                        and isinstance(evidence.payload.get("findings", []), list)
                        else []
                    ),
                    "findings_covered": [],
                    "group_count": 0,
                }
                evidence = EvidenceCollectionOutput(
                    has_warnings=evidence.has_warnings,
                    warnings=[
                        *evidence.warnings,
                        "AI synthesis disabled by job configuration.",
                    ],
                    payload=evidence.payload,
                )

            self._check_cancelled(cancellation_token)
            current = self._transition(
                current,
                JobStatus.REPORTING,
                worker_attempted=worker_attempted,
            )
            has_warnings = (
                evidence.has_warnings
                or synthesis_degraded
                or static_output.freeze_result.static_tool_failures_count > 0
                or bool(plan.unavailable_tools)
                or (
                    test_output is not None
                    and test_output.has_inconclusive_or_failed_runner
                )
            )
            terminal_status = (
                JobStatus.COMPLETED_WITH_WARNINGS
                if has_warnings
                else JobStatus.COMPLETED
            )
            verdict = terminal_status.value
            report, md_path, json_path = await self.report_renderer.render(
                current,
                evidence,
                synthesis,
                overall_verdict=verdict,
                worker_destroyed=current.worker_destroyed,
                policy_config_verified=current.policy_config_verified,
            )
            self.store.save_analysis_report(
                report,
                markdown_path=md_path,
                json_path=json_path,
            )
            current = self._transition(
                current,
                terminal_status,
                worker_attempted=worker_attempted,
                overall_verdict=verdict,
            )
            return AnalysisJobResult(
                job_id=current.job_id,
                status=current.status,
                overall_verdict=verdict,
                report_id=report.report_id,
                markdown_path=md_path,
                json_path=json_path,
                policy_config_verified=current.policy_config_verified,
                worker_destroyed=current.worker_destroyed,
                finished_at=current.finished_at,
            )

        except asyncio.CancelledError:
            cleanup_ok, _ = await _ensure_cleanup()
            if not current.status.is_terminal():
                if not cleanup_ok or current.status == JobStatus.REPORTING:
                    current = self._transition(
                        current,
                        JobStatus.FAILED,
                        worker_attempted=worker_attempted,
                        error_code=(
                            "CLEANUP_NOT_CONFIRMED"
                            if not cleanup_ok
                            else "CANCELLED_IN_REPORTING"
                        ),
                        error_summary="Asyncio task cancelled externally",
                        overall_verdict=JobStatus.FAILED.value,
                    )
                else:
                    current = self._transition(
                        current,
                        JobStatus.CANCELLED,
                        worker_attempted=worker_attempted,
                        error_code="JOB_CANCELLED",
                        error_summary="Asyncio task cancelled externally",
                        overall_verdict=JobStatus.CANCELLED.value,
                    )
            # Never suppress external asyncio cancellation
            raise

        except CancellationRequestedError as cancel_exc:
            cleanup_ok, cancelled_during_cleanup = await _ensure_cleanup()
            if not current.status.is_terminal():
                if not cleanup_ok or current.status == JobStatus.REPORTING:
                    current = self._transition(
                        current,
                        JobStatus.FAILED,
                        worker_attempted=worker_attempted,
                        error_code=(
                            "CLEANUP_NOT_CONFIRMED"
                            if not cleanup_ok
                            else "CANCELLED_IN_REPORTING"
                        ),
                        error_summary=str(cancel_exc),
                        overall_verdict=JobStatus.FAILED.value,
                    )
                else:
                    current = self._transition(
                        current,
                        JobStatus.CANCELLED,
                        worker_attempted=worker_attempted,
                        error_code="JOB_CANCELLED",
                        error_summary=str(cancel_exc),
                        overall_verdict=JobStatus.CANCELLED.value,
                    )
            if cancelled_during_cleanup:
                raise asyncio.CancelledError(
                    "External cancel interrupted cooperative cancel cleanup"
                )
            return AnalysisJobResult(
                job_id=current.job_id,
                status=current.status,
                overall_verdict=current.overall_verdict or current.status.value,
                policy_config_verified=current.policy_config_verified,
                worker_destroyed=current.worker_destroyed,
                error_code=current.error_code,
                error_summary=current.error_summary,
                finished_at=current.finished_at,
            )

        except Exception as exc:  # noqa: BLE001 - fail job and run shielded cleanup for all stage errors
            cleanup_ok, cancelled_during_cleanup = await _ensure_cleanup()
            if not current.status.is_terminal():
                domain_code = getattr(exc, "error_code", None)
                base_code = (
                    domain_code
                    if isinstance(domain_code, str) and domain_code
                    else "PIPELINE_ERROR"
                )
                err_code = "CLEANUP_NOT_CONFIRMED" if not cleanup_ok else base_code
                safe_summary = redact_sensitive_text(str(exc))
                current = self._transition(
                    current,
                    JobStatus.FAILED,
                    worker_attempted=worker_attempted,
                    error_code=err_code,
                    error_summary=safe_summary,
                    overall_verdict=JobStatus.FAILED.value,
                )
            if cancelled_during_cleanup:
                raise asyncio.CancelledError(
                    "External cancel interrupted error-path cleanup"
                )
            return AnalysisJobResult(
                job_id=current.job_id,
                status=current.status,
                overall_verdict=JobStatus.FAILED.value,
                policy_config_verified=current.policy_config_verified,
                worker_destroyed=current.worker_destroyed,
                error_code=current.error_code,
                error_summary=current.error_summary,
                finished_at=current.finished_at,
            )
