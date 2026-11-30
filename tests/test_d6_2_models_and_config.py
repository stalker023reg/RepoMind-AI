"""Stage D6.2 unit tests for typed models, strict TaskConfig validation, serialization & fingerprints."""

from __future__ import annotations

import json
import pytest
from pydantic import ValidationError

from repomind.jobs import (
    AnalysisJob,
    AnalysisJobRequest,
    AnalysisJobResult,
    AnalysisOutcome,
    ExecutionStatus,
    FindingEpistemicStatus,
    JobStatus,
    TaskConfig,
    TaskProfile,
    ToolFailureEpistemicStatus,
)
from repomind.pipeline import (
    AnalysisPlan,
    AnalysisReport,
    EvidenceItem,
    Finding,
    PlannedToolStep,
    SafetyGateDecision,
    SkippedToolEntry,
    ToolExecution,
    ToolFailure,
)

SHA_A = "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a"
TS = "2026-11-27T18:00:00+00:00"


def test_valid_analysis_job_request_and_defaults() -> None:
    req = AnalysisJobRequest(requested_url="https://github.com/pallets/click.git")
    assert req.canonical_repo == "pallets/click"
    assert req.requested_ref == "main"
    assert req.task_profile == TaskProfile.FULL_AUDIT
    assert req.user_instructions == ""
    assert req.task_config.allow_tests is False
    assert req.task_config.use_ai_discovery is True
    assert req.task_config.use_ai_synthesis is True
    assert req.task_config.max_job_timeout_seconds == 180

    slug_req = AnalysisJobRequest(requested_url="example-org/repo_1.py")
    assert slug_req.canonical_repo == "example-org/repo_1.py"


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"requested_url": "http://github.com/owner/repo"},
        {"requested_url": "https://gitlab.com/owner/repo"},
        {"requested_url": "https://tok@github.com/owner/repo"},
        {"requested_url": "https://github.com:8443/owner/repo"},
        {"requested_url": "https://github.com/owner/repo?foo=bar"},
        {"requested_url": "https://github.com/owner/repo#frag"},
        {"requested_url": "https://github.com/owner/.."},
        {"requested_url": "https://github.com/-bad/repo"},
        {"requested_url": "https://github.com/bad--owner/repo"},
        {"requested_url": "owner/repo", "requested_ref": "../etc/passwd"},
        {"requested_url": "owner/repo", "requested_ref": "main branch"},
        {"requested_url": "owner/repo", "job_id": "abc123456789"},
        {"requested_url": "owner/repo", "status": "CREATED"},
        {"requested_url": "owner/repo", "worker_name": "repomind-worker-1234"},
        {"requested_url": "owner/repo", "resolved_commit_sha": SHA_A},
        {"requested_url": "owner/repo", "idempotency_key": "a" * 64},
        {"requested_url": "owner/repo", "task_profile": "unknown_profile"},
        {"requested_url": "owner/repo", "user_instructions": "bad\x00byte"},
        {"requested_url": "owner/repo", "user_instructions": "ctrl\x07bell"},
        {"requested_url": "owner/repo", "user_instructions": "x" * 1001},
    ],
)
def test_invalid_analysis_job_requests_rejected(bad_payload: dict) -> None:
    with pytest.raises((ValidationError, ValueError)):
        AnalysisJobRequest.model_validate(bad_payload)


def test_task_config_strict_field_validation_and_unknown_keys() -> None:
    cfg = TaskConfig()
    assert cfg.allow_tests is False
    assert cfg.use_ai_discovery is True
    assert cfg.use_ai_synthesis is True
    assert cfg.max_job_timeout_seconds == 180

    # Strict type checking (no silent bool/int coercion)
    with pytest.raises(ValidationError):
        TaskConfig.model_validate({"allow_tests": "true"})
    with pytest.raises(ValidationError):
        TaskConfig.model_validate({"allow_tests": 1})
    with pytest.raises(ValidationError):
        TaskConfig.model_validate({"use_ai_discovery": 0})
    with pytest.raises(ValidationError):
        TaskConfig.model_validate({"max_job_timeout_seconds": "120"})

    # Range enforcement against SandboxLimits ceiling (180s)
    with pytest.raises(ValidationError):
        TaskConfig(max_job_timeout_seconds=0)
    with pytest.raises(ValidationError):
        TaskConfig(max_job_timeout_seconds=181)

    # Unknown and reserved keys rejected
    with pytest.raises(ValidationError):
        TaskConfig.model_validate({"extra_flag": True})
    with pytest.raises(ValidationError):
        TaskConfig.model_validate({"force": True})
    with pytest.raises(ValidationError):
        TaskConfig.model_validate({"worker_name": "repomind-worker-1234"})


def test_fingerprint_consistency_instructions_and_task_config() -> None:
    # Exact D6.1.4 Section 1.1 reference vector
    ref_req = AnalysisJobRequest.model_validate({
        "requested_url": "https://github.com/pallets/click",
        "requested_ref": "main",
        "task_profile": "full_audit",
        "user_instructions": "Focus on CLI parsing safety and test health.",
        "task_config": {
            "use_ai_discovery": True,
            "use_ai_synthesis": True,
            "allow_tests": False,
            "max_job_timeout_seconds": 180,
        },
    })
    assert (
        ref_req.compute_idempotency_key(SHA_A)
        == "18c3e46e5fe73c66922e804d03c700b872be93b97c345311584e6bd17bb1dc34"
    )

    # Omitted allow_tests == explicit allow_tests=False; key ordering invariant
    omitted_cfg = AnalysisJobRequest(
        requested_url="pallets/click",
        user_instructions="Focus on CLI parsing safety and test health.",
        task_config=TaskConfig.model_validate({"max_job_timeout_seconds": 180}),
    )
    reordered_cfg = AnalysisJobRequest.model_validate({
        "task_config": {
            "max_job_timeout_seconds": 180,
            "use_ai_synthesis": True,
            "allow_tests": False,
            "use_ai_discovery": True,
        },
        "user_instructions": "Focus on CLI parsing safety and test health.",
        "task_profile": "full_audit",
        "requested_ref": "main",
        "requested_url": "https://github.com/pallets/click",
    })
    assert omitted_cfg.compute_idempotency_key(SHA_A) == ref_req.compute_idempotency_key(SHA_A)
    assert reordered_cfg.compute_idempotency_key(SHA_A) == ref_req.compute_idempotency_key(SHA_A)

    # Instruction variations: omitted/None vs "" identical; CRLF/CR == LF; meaningful diffs distinct
    req_none = AnalysisJobRequest.model_validate({"requested_url": "pallets/click", "user_instructions": None})
    req_empty = AnalysisJobRequest.model_validate({"requested_url": "pallets/click", "user_instructions": ""})
    assert req_none.compute_idempotency_key(SHA_A) == req_empty.compute_idempotency_key(SHA_A)

    req_lf = AnalysisJobRequest(requested_url="pallets/click", user_instructions="Line A\n  Line B")
    req_crlf = AnalysisJobRequest(requested_url="pallets/click", user_instructions="Line A\r\n  Line B")
    req_cr = AnalysisJobRequest(requested_url="pallets/click", user_instructions="Line A\r  Line B")
    req_changed_space = AnalysisJobRequest(requested_url="pallets/click", user_instructions="Line A\nLine B")
    assert req_lf.compute_idempotency_key(SHA_A) == req_crlf.compute_idempotency_key(SHA_A)
    assert req_lf.compute_idempotency_key(SHA_A) == req_cr.compute_idempotency_key(SHA_A)
    assert req_lf.compute_idempotency_key(SHA_A) != req_changed_space.compute_idempotency_key(SHA_A)

    # Effective task_config differences yield different keys
    req_tests_on = AnalysisJobRequest(
        requested_url="pallets/click",
        user_instructions="Focus on CLI parsing safety and test health.",
        task_config=TaskConfig(allow_tests=True),
    )
    req_short_timeout = AnalysisJobRequest(
        requested_url="pallets/click",
        user_instructions="Focus on CLI parsing safety and test health.",
        task_config=TaskConfig(max_job_timeout_seconds=120),
    )
    assert req_tests_on.compute_idempotency_key(SHA_A) != ref_req.compute_idempotency_key(SHA_A)
    assert req_short_timeout.compute_idempotency_key(SHA_A) != ref_req.compute_idempotency_key(SHA_A)


def test_models_serialization_timestamps_and_epistemic_separation() -> None:
    req = AnalysisJobRequest(requested_url="pallets/click")
    key = req.compute_idempotency_key(SHA_A)

    job = AnalysisJob(
        job_id="a94f3c12b801",
        worker_name="repomind-worker-a94f3c12b801",
        repo="pallets/click",
        requested_ref="main",
        resolved_commit_sha=SHA_A,
        task_profile=TaskProfile.FULL_AUDIT,
        user_instructions="",
        task_config=TaskConfig(),
        idempotency_key=key,
        status=JobStatus.CREATED,
        created_at=TS,
        updated_at=TS,
    )
    restored_job = AnalysisJob.model_validate_json(job.model_dump_json())
    assert restored_job == job

    # Naive timestamp rejected
    with pytest.raises(ValidationError):
        AnalysisJob(
            job_id="a94f3c12b801",
            worker_name="repomind-worker-a94f3c12b801",
            repo="pallets/click",
            requested_ref="main",
            resolved_commit_sha=SHA_A,
            task_profile=TaskProfile.FULL_AUDIT,
            idempotency_key=key,
            created_at="2026-11-27T18:00:00",
            updated_at=TS,
        )

    step = PlannedToolStep(
        tool_id="python.ruff",
        category="linter",
        command=("ruff", "check", "--output-format=json", "."),
    )
    plan = AnalysisPlan(
        plan_id="plan_a94f3c12b801",
        job_id=job.job_id,
        repo=job.repo,
        commit_sha=SHA_A,
        task_profile=TaskProfile.FULL_AUDIT,
        allow_tests=False,
        detected_profile="python",
        static_phase_steps=[step],
        test_phase_steps=[],
        skipped_tools=[
            SkippedToolEntry(
                tool_id="python.pytest",
                explanation="Disabled by default allow_tests=false",
            )
        ],
        created_at=TS,
    )
    assert AnalysisPlan.model_validate(json.loads(plan.model_dump_json())) == plan

    exec_rec = ToolExecution(
        execution_id="exec_1",
        job_id=job.job_id,
        tool_id="python.ruff",
        tool_version="0.15.20",
        phase="static",
        execution_status=ExecutionStatus.COMPLETED,
        analysis_outcome=AnalysisOutcome.FINDINGS,
        exit_code=1,
        started_at=TS,
        finished_at=TS,
    )
    assert ToolExecution.model_validate_json(exec_rec.model_dump_json()) == exec_rec

    ev = EvidenceItem(
        evidence_id="ev_1",
        job_id=job.job_id,
        execution_id="exec_1",
        tool_id="python.ruff",
        file_path="src/app.py",
        line_start=1,
        line_end=1,
        raw_ref="data/artifacts/a94f3c12b801/exec_1.json#0",
        created_at=TS,
    )
    finding = Finding(
        finding_id="fnd_1",
        job_id=job.job_id,
        evidence_id=ev.evidence_id,
        category="lint",
        severity="LOW",
        confidence="HIGH",
        epistemic_status=FindingEpistemicStatus.CONFIRMED_FINDING,
        title="Unused import",
        description="F401",
        file_path="src/app.py",
        line_start=1,
        line_end=1,
        tool_id="python.ruff",
        created_at=TS,
    )
    assert Finding.model_validate_json(finding.model_dump_json()) == finding

    # Epistemic separation strictly enforced
    with pytest.raises(ValidationError):
        Finding(
            finding_id="fnd_bad",
            job_id=job.job_id,
            evidence_id=ev.evidence_id,
            category="security",
            severity="INFO",
            confidence="LOW",
            epistemic_status=ToolFailureEpistemicStatus.TOOL_FAILURE,  # type: ignore[arg-type]
            title="Bad mix",
            description="Must fail",
            file_path="src/app.py",
            tool_id="python.mypy",
        )

    failure = ToolFailure(
        failure_id="fail_mypy",
        job_id=job.job_id,
        execution_id="exec_mypy",
        tool_id="python.mypy",
        phase="static",
        execution_status=ExecutionStatus.UNAVAILABLE,
        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
        exit_code=None,
        epistemic_status=ToolFailureEpistemicStatus.INCONCLUSIVE,
        failure_reason="INCONCLUSIVE_UNSAFE_CONFIGURATION",
        created_at=TS,
    )
    assert ToolFailure.model_validate_json(failure.model_dump_json()) == failure

    with pytest.raises(ValidationError):
        ToolFailure.model_validate({
            "failure_id": "fail_bad",
            "job_id": job.job_id,
            "execution_id": "exec_x",
            "tool_id": "python.mypy",
            "phase": "static",
            "execution_status": ExecutionStatus.CRASHED,
            "analysis_outcome": AnalysisOutcome.INCONCLUSIVE,
            "epistemic_status": ToolFailureEpistemicStatus.TOOL_FAILURE,
            "failure_reason": "boom",
            "counts_as_clean": True,
        })

    gate = SafetyGateDecision(
        gate_phase="PRE_CREATE",
        job_id=job.job_id,
        worker_name=job.worker_name,
        passed=True,
        checks={"allow_tests_consent_enforced": True},
        checked_at=TS,
    )
    assert SafetyGateDecision.model_validate_json(gate.model_dump_json()) == gate

    report = AnalysisReport(
        report_id="rpt_1",
        job_id=job.job_id,
        repo=job.repo,
        commit_sha=SHA_A,
        task_profile=TaskProfile.FULL_AUDIT,
        allow_tests=False,
        overall_verdict="COMPLETED",
        worker_destroyed=True,
        policy_config_verified=True,
        generated_at=TS,
    )
    res = AnalysisJobResult(
        job_id=job.job_id,
        status=JobStatus.COMPLETED,
        overall_verdict="COMPLETED",
        report_id=report.report_id,
        worker_destroyed=True,
        policy_config_verified=True,
        finished_at=TS,
    )
    assert AnalysisReport.model_validate_json(report.model_dump_json()) == report
    assert AnalysisJobResult.model_validate_json(res.model_dump_json()) == res
