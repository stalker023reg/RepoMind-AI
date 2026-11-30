"""Atomic Job Intake Service implementing D6.1.4 pre-tx pinning and BEGIN IMMEDIATE idempotency."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from repomind.jobs.models import (
    AnalysisJobRequest,
    IntakeSubmissionResult,
)
from repomind.sandbox.models import COMMIT_SHA_PATTERN

if TYPE_CHECKING:
    from repomind.memory.store import MemoryStore
    from repomind.pipeline.interfaces import RefResolverProtocol


class JobIntakeService:
    """Validates requests, pins commit SHAs before tx, and executes atomic SQLite intake."""

    def __init__(self, *, store: MemoryStore, ref_resolver: RefResolverProtocol) -> None:
        self.store = store
        self.ref_resolver = ref_resolver

    async def submit(
        self,
        raw_request: AnalysisJobRequest | dict[str, Any],
        *,
        force: bool = False,
        _after_insert_hook: Callable[[sqlite3.Connection], None] | None = None,
    ) -> IntakeSubmissionResult:
        """
        Validate request, resolve ref outside DB lock, compute idempotency_key,
        and execute duplicate check + INSERT inside one SQLite BEGIN IMMEDIATE transaction.
        """
        if not isinstance(force, bool):
            raise ValueError("force flag must strictly be a bool")

        request = (
            raw_request
            if isinstance(raw_request, AnalysisJobRequest)
            else AnalysisJobRequest.model_validate(raw_request)
        )

        # Remote ref resolution occurs strictly BEFORE opening SQLite write transaction.
        resolved_commit_sha = await self.ref_resolver.resolve_commit_sha(
            request.canonical_repo,
            request.requested_ref,
        )
        if not isinstance(resolved_commit_sha, str) or not COMMIT_SHA_PATTERN.match(
            resolved_commit_sha
        ):
            raise ValueError(
                f"Ref resolver returned invalid 40-hex commit SHA: {resolved_commit_sha!r}"
            )

        idempotency_key = request.compute_idempotency_key(resolved_commit_sha)
        return self.store.create_or_get_analysis_job_atomic(
            request=request,
            resolved_commit_sha=resolved_commit_sha,
            idempotency_key=idempotency_key,
            force=force,
            _after_insert_hook=_after_insert_hook,
        )
