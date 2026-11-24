"""Unit tests for Stage 2 AuditValidator and GitHub repository inspection tools."""

import pytest
from cs2_agent.audit.models import (
    AuditEvidenceValidator,
    AuditFindingSeverity,
    EpistemicConfidence,
    StaticAuditFinding,
)


def test_audit_validator_accepts_verified_finding():
    repo_paths = {"app/utils/depot_filter.py"}
    cache = {
        "app/utils/depot_filter.py": (
            "# line 1\n"
            "def determine_criticality(depot_changes):\n"
            "    return False, 'Обновление'\n"
        )
    }

    finding = StaticAuditFinding(
        id="AUDIT-CRIT-001",
        title="determine_criticality hardcoded to False",
        severity=AuditFindingSeverity.HIGH,
        confidence=EpistemicConfidence.CONFIRMED_FACT,
        area="Update Processing",
        file_path="app/utils/depot_filter.py",
        line_numbers="L2-L3",
        code_snippet="L2: def determine_criticality(depot_changes):\nL3:     return False, 'Обновление'",
        call_chain="update_service -> determine_criticality",
        technical_explanation="Hardcoded False return.",
        user_impact="Quiet hours bypass broken.",
        trigger_conditions="Any update during quiet hours.",
        verification_method="Inspect lines 2-3.",
        recommendation="Implement binary/schema check.",
    )

    assert AuditEvidenceValidator.validate_finding(finding, repo_paths, cache) is True
    assert finding.is_verified is True


def test_audit_validator_rejects_unfetched_file():
    repo_paths = {"app/utils/depot_filter.py", "app/services/update_service.py"}
    cache = {"app/utils/depot_filter.py": "line1\n"}

    finding = StaticAuditFinding(
        id="AUDIT-FAKE-001",
        title="Claim without reading",
        severity=AuditFindingSeverity.HIGH,
        confidence=EpistemicConfidence.CONFIRMED_FACT,
        area="Update Processing",
        file_path="app/services/update_service.py",
        line_numbers="L1-L2",
        code_snippet="fake",
        call_chain="",
        technical_explanation="",
        user_impact="",
        trigger_conditions="",
        verification_method="",
        recommendation="",
    )

    assert AuditEvidenceValidator.validate_finding(finding, repo_paths, cache) is False
    assert "was not fetched" in finding.verification_error


def test_audit_validator_rejects_out_of_bounds_lines_and_hallucinated_snippet():
    repo_paths = {"app/utils/depot_filter.py"}
    cache = {"app/utils/depot_filter.py": "line 1\nline 2\n"}

    finding_oob = StaticAuditFinding(
        id="AUDIT-OOB",
        title="OOB line number",
        severity=AuditFindingSeverity.LOW,
        confidence=EpistemicConfidence.CONFIRMED_FACT,
        area="Test",
        file_path="app/utils/depot_filter.py",
        line_numbers="L99-L105",
        code_snippet="line 1",
        call_chain="",
        technical_explanation="",
        user_impact="",
        trigger_conditions="",
        verification_method="",
        recommendation="",
    )
    assert AuditEvidenceValidator.validate_finding(finding_oob, repo_paths, cache) is False
    assert "exceeds actual file line count" in finding_oob.verification_error

    finding_bad_snippet = StaticAuditFinding(
        id="AUDIT-BAD-SNIPPET",
        title="Hallucinated snippet",
        severity=AuditFindingSeverity.LOW,
        confidence=EpistemicConfidence.CONFIRMED_FACT,
        area="Test",
        file_path="app/utils/depot_filter.py",
        line_numbers="L1-L2",
        code_snippet="completely_fabricated_function_call()",
        call_chain="",
        technical_explanation="",
        user_impact="",
        trigger_conditions="",
        verification_method="",
        recommendation="",
    )
    assert AuditEvidenceValidator.validate_finding(finding_bad_snippet, repo_paths, cache) is False
    assert "hallucination" in finding_bad_snippet.verification_error
