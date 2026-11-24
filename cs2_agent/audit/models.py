"""Models and anti-hallucination validator for Stage 2 Static Code Audit."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import UTC, datetime
from enum import Enum
from typing import Any


class AuditFindingSeverity(str, Enum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"


class EpistemicConfidence(str, Enum):
    CONFIRMED_FACT = "CONFIRMED_FACT"
    TECHNICAL_INFERENCE = "TECHNICAL_INFERENCE"
    HYPOTHESIZED_IMPACT = "HYPOTHESIZED_IMPACT"
    UNCONFIRMED_SPECULATION = "UNCONFIRMED_SPECULATION"


@dataclass
class StaticAuditFinding:
    """Strict evidence-backed finding from static repository audit."""
    id: str
    title: str
    severity: AuditFindingSeverity
    confidence: EpistemicConfidence
    area: str
    file_path: str
    line_numbers: str
    code_snippet: str
    call_chain: str
    technical_explanation: str
    user_impact: str
    trigger_conditions: str
    verification_method: str
    recommendation: str
    is_verified: bool = True
    verification_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["severity"] = self.severity.value
        data["confidence"] = self.confidence.value
        return data


class AuditEvidenceValidator:
    """Validates audit findings directly against real source files retrieved via GitHub Connector."""

    @staticmethod
    def validate_finding(
        finding: StaticAuditFinding,
        repo_tree_paths: set[str],
        file_contents_cache: dict[str, str],
    ) -> bool:
        """
        Verify:
        1. Target file_path exists in the actual repository tree.
        2. Target file was actually fetched/read from GitHub Connector.
        3. Cited line_numbers fall within actual file length.
        4. Cited code_snippet lines exist in the source file (no fabricated code).
        """
        if not finding.file_path or finding.file_path not in repo_tree_paths:
            finding.is_verified = False
            finding.verification_error = f"File '{finding.file_path}' does not exist in repository tree."
            return False

        raw_content = file_contents_cache.get(finding.file_path)
        if raw_content is None:
            finding.is_verified = False
            finding.verification_error = f"File '{finding.file_path}' was not fetched/inspected before citing."
            return False

        lines = raw_content.splitlines()
        total_lines = len(lines)

        # Validate line numbers if numeric range provided
        nums = [int(n) for n in re.findall(r"\d+", finding.line_numbers or "")]
        if nums:
            max_line = max(nums)
            min_line = min(nums)
            if min_line < 1 or max_line > total_lines:
                finding.is_verified = False
                finding.verification_error = (
                    f"Line range {finding.line_numbers} exceeds actual file line count ({total_lines})."
                )
                return False

        # Validate code snippet presence against actual file content (normalizing whitespace)
        if finding.code_snippet and finding.code_snippet.strip():
            norm_file = "\n".join(line.strip() for line in lines)
            snippet_lines = [
                re.sub(r"^L\d+:\s*", "", s).strip()
                for s in finding.code_snippet.splitlines()
                if s.strip() and not s.strip().startswith("...")
            ]
            if snippet_lines:
                matched = sum(1 for sl in snippet_lines if sl in norm_file)
                if matched == 0:
                    finding.is_verified = False
                    finding.verification_error = (
                        "None of the cited code_snippet lines match actual file content (potential hallucination)."
                    )
                    return False

        finding.is_verified = True
        finding.verification_error = None
        return True
