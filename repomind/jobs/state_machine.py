"""Authoritative JobStatus State Machine enforcing D6.1.4 transitions & invariants."""

from __future__ import annotations

from dataclasses import dataclass

from repomind.jobs.models import AnalysisJob, JobStatus


class InvalidTransitionError(ValueError):
    """Raised when an illegal JobStatus transition or invariant violation is attempted."""


ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.CREATED: frozenset({
        JobStatus.SNAPSHOTTING,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.SNAPSHOTTING: frozenset({
        JobStatus.DISCOVERING,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.DISCOVERING: frozenset({
        JobStatus.PLANNING,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.PLANNING: frozenset({
        JobStatus.SAFETY_CHECK,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.SAFETY_CHECK: frozenset({
        JobStatus.QUEUED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.QUEUED: frozenset({
        JobStatus.EXECUTING_STATIC,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.EXECUTING_STATIC: frozenset({
        JobStatus.EXECUTING_TESTS,
        JobStatus.COLLECTING_EVIDENCE,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.EXECUTING_TESTS: frozenset({
        JobStatus.COLLECTING_EVIDENCE,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.COLLECTING_EVIDENCE: frozenset({
        JobStatus.AI_SYNTHESIS,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.AI_SYNTHESIS: frozenset({
        JobStatus.REPORTING,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }),
    JobStatus.REPORTING: frozenset({
        JobStatus.COMPLETED,
        JobStatus.COMPLETED_WITH_WARNINGS,
        JobStatus.FAILED,
    }),
    JobStatus.COMPLETED: frozenset(),
    JobStatus.COMPLETED_WITH_WARNINGS: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}


@dataclass(frozen=True)
class TransitionContext:
    """Explicit transition guards enforcing D6.1.4 freeze, consent, and cleanup supremacy."""

    static_evidence_frozen: bool = False
    allow_tests: bool = False
    worker_attempted: bool = False
    worker_destroyed: bool = False


class JobStateMachine:
    """Validates and executes strict AnalysisJob state transitions."""

    @staticmethod
    def allowed_next(status: JobStatus) -> frozenset[JobStatus]:
        """Return valid target statuses from the given state."""
        return ALLOWED_TRANSITIONS[status]

    @staticmethod
    def validate_transition(
        current: JobStatus,
        target: JobStatus,
        *,
        context: TransitionContext | None = None,
    ) -> None:
        """Raise InvalidTransitionError if transitioning current -> target violates rules."""
        if current.is_terminal():
            raise InvalidTransitionError(
                f"Cannot transition out of terminal state {current.value} -> {target.value}"
            )
        if target not in ALLOWED_TRANSITIONS[current]:
            raise InvalidTransitionError(
                f"Illegal JobStatus transition {current.value} -> {target.value}"
            )

        ctx = context or TransitionContext()
        if current == JobStatus.EXECUTING_STATIC and target == JobStatus.EXECUTING_TESTS:
            if not ctx.allow_tests:
                raise InvalidTransitionError(
                    "Cannot transition EXECUTING_STATIC -> EXECUTING_TESTS when allow_tests=False"
                )
            if not ctx.static_evidence_frozen:
                raise InvalidTransitionError(
                    "Cannot transition EXECUTING_STATIC -> EXECUTING_TESTS before static_evidence_frozen=True"
                )

        if current == JobStatus.EXECUTING_STATIC and target == JobStatus.COLLECTING_EVIDENCE:
            if not ctx.static_evidence_frozen:
                raise InvalidTransitionError(
                    "Cannot leave EXECUTING_STATIC to COLLECTING_EVIDENCE before static_evidence_frozen=True"
                )

        if target in (JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS):
            if ctx.worker_attempted and not ctx.worker_destroyed:
                raise InvalidTransitionError(
                    f"Cannot finalize as {target.value} while worker_destroyed=False"
                )

    @classmethod
    def apply(
        cls,
        job: AnalysisJob,
        target: JobStatus,
        *,
        updated_at: str,
        context: TransitionContext | None = None,
        error_code: str | None = None,
        error_summary: str | None = None,
        overall_verdict: str | None = None,
        static_evidence_frozen: bool | None = None,
        policy_config_verified: bool | None = None,
        worker_destroyed: bool | None = None,
    ) -> AnalysisJob:
        """
        Validate transition + guards and return a new AnalysisJob copy.

        HIGH-04: job.task_config.allow_tests is the ONLY source of truth for test consent.
        Caller-supplied TransitionContext cannot override allow_tests=False (nor spoof
        static_evidence_frozen=True or worker_destroyed=True).
        """
        if context is not None and context.allow_tests and not job.task_config.allow_tests:
            raise InvalidTransitionError(
                "TransitionContext cannot enable allow_tests when job.task_config.allow_tests=False"
            )

        effective_frozen = (
            job.static_evidence_frozen
            if static_evidence_frozen is None
            else static_evidence_frozen
        )
        effective_destroyed = job.worker_destroyed if worker_destroyed is None else worker_destroyed
        effective_worker_attempted = (
            (context.worker_attempted if context is not None else False)
            or job.sandbox_job_id is not None
            or job.policy_config_verified
        )
        effective_ctx = TransitionContext(
            static_evidence_frozen=effective_frozen,
            allow_tests=job.task_config.allow_tests,
            worker_attempted=effective_worker_attempted,
            worker_destroyed=effective_destroyed,
        )
        cls.validate_transition(job.status, target, context=effective_ctx)

        updates: dict[str, object] = {
            "status": target,
            "updated_at": updated_at,
        }
        if static_evidence_frozen is not None:
            updates["static_evidence_frozen"] = static_evidence_frozen
        if policy_config_verified is not None:
            updates["policy_config_verified"] = policy_config_verified
        if worker_destroyed is not None:
            updates["worker_destroyed"] = worker_destroyed
        if error_code is not None:
            updates["error_code"] = error_code
        if error_summary is not None:
            updates["error_summary"] = error_summary
        if overall_verdict is not None:
            updates["overall_verdict"] = overall_verdict
        if job.started_at is None and target != JobStatus.CREATED:
            updates["started_at"] = updated_at
        if target.is_terminal():
            updates["finished_at"] = updated_at
            if overall_verdict is None and job.overall_verdict is None:
                updates["overall_verdict"] = target.value

        return job.model_copy(update=updates)
