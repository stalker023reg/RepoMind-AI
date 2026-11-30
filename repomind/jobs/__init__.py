"""Pipeline job intake, state machine, and typed request/job/result models (Stage D6.2)."""

from repomind.jobs.models import (
    AnalysisJob,
    AnalysisJobRequest,
    AnalysisJobResult,
    AnalysisOutcome,
    ExecutionStatus,
    FindingEpistemicStatus,
    IntakeSubmissionResult,
    JobStatus,
    TaskConfig,
    TaskProfile,
    ToolFailureEpistemicStatus,
    normalize_user_instructions,
    validate_and_canonicalize_repo,
)
from repomind.jobs.service import JobIntakeService
from repomind.jobs.state_machine import (
    ALLOWED_TRANSITIONS,
    InvalidTransitionError,
    JobStateMachine,
    TransitionContext,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "AnalysisJob",
    "AnalysisJobRequest",
    "AnalysisJobResult",
    "AnalysisOutcome",
    "ExecutionStatus",
    "FindingEpistemicStatus",
    "IntakeSubmissionResult",
    "InvalidTransitionError",
    "JobIntakeService",
    "JobStateMachine",
    "JobStatus",
    "TaskConfig",
    "TaskProfile",
    "ToolFailureEpistemicStatus",
    "TransitionContext",
    "normalize_user_instructions",
    "validate_and_canonicalize_repo",
]
