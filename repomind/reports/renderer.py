"""Stage 10 deterministic JSON and Markdown engineering report renderer."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from repomind.jobs.models import AnalysisJob
from repomind.pipeline.interfaces import EvidenceCollectionOutput
from repomind.pipeline.models import AnalysisReport

_SECRET_PATTERNS = (
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;]+"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
)
_SECTION_NAMES = (
    "Repository Overview",
    "Commit and Analysis Metadata",
    "Detected Languages and Technologies",
    "Architecture Overview",
    "Dependency Analysis",
    "Static Analysis Results",
    "Security Findings",
    "Test Execution Results",
    "Evidence References",
    "Tool Failures and Unavailable Checks",
    "AI Analysis and Recommendations",
    "Overall Repository Health",
    "Limitations and Remediation Roadmap",
    "Analysis Limitations",
    "Remote Execution Recovery",
)
_SECTION_KEYS = (
    "01_repository_overview",
    "02_analysis_metadata",
    "03_languages_technologies",
    "04_architecture",
    "05_dependencies",
    "06_static_analysis",
    "07_security_findings",
    "08_test_results",
    "09_evidence_references",
    "10_tool_failures",
    "11_ai_analysis_recommendations",
    "12_repository_health",
    "13_limitations_remediation",
    "14_analysis_limitations",
    "15_remote_execution_recovery",
)
_LEGACY_SECTION_NAMES = _SECTION_NAMES[:-1]
_LEGACY_SECTION_KEYS = _SECTION_KEYS[:-1]


def _redact(value: str) -> str:
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return value


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _report_digest(report: AnalysisReport | dict[str, Any]) -> str:
    canonical = (
        report.model_dump(mode="json")
        if isinstance(report, AnalysisReport)
        else dict(report)
    )
    canonical["report_sha256"] = ""
    return hashlib.sha256(_json_text(canonical).encode("utf-8")).hexdigest()


def _render_markdown(report: AnalysisReport) -> str:
    keys = tuple(report.sections)
    if keys == _SECTION_KEYS:
        names = _SECTION_NAMES
    elif keys == _LEGACY_SECTION_KEYS:
        names = _LEGACY_SECTION_NAMES
    else:
        raise ValueError("Persisted report sections are invalid")
    lines = [f"# RepoMind Engineering Report — {report.repo}", ""]
    for name, key in zip(names, keys, strict=True):
        lines.extend([f"## {name}", "", report.sections[key] or "No data available.", ""])
    return "\n".join(lines)


def verify_report_artifacts(
    record: dict[str, Any], *, report_root: str | Path, max_report_bytes: int = 2_000_000
) -> tuple[str, str]:
    """Read and verify both persisted artifacts before returning either one to the CLI."""
    try:
        root = Path(report_root).resolve()
        markdown_path = Path(str(record["markdown_path"])).resolve()
        json_path = Path(str(record["json_path"])).resolve()
        for path in (markdown_path, json_path):
            if (
                root not in path.parents
                or not path.is_file()
                or path.stat().st_size > max_report_bytes
            ):
                raise ValueError
        markdown_bytes = markdown_path.read_bytes()
        json_bytes = json_path.read_bytes()
        if len(markdown_bytes) > max_report_bytes or len(json_bytes) > max_report_bytes:
            raise ValueError
        markdown = markdown_bytes.decode("utf-8")
        json_text = json_bytes.decode("utf-8")
        report_data = json.loads(json_text)
        if not isinstance(report_data, dict):
            raise TypeError
        report = AnalysisReport.model_validate(report_data)
        digest = _report_digest(report_data)
        if not digest or report.report_sha256 != digest:
            raise ValueError("json digest")
        if str(record.get("report_sha256", "")) != digest:
            raise ValueError("database digest")
        if report.job_id != str(record.get("job_id", report.job_id)):
            raise ValueError("job id")
        if markdown.replace("\r\n", "\n") != _render_markdown(report):
            raise ValueError("markdown render")
    except (OSError, UnicodeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("Persisted report integrity verification failed") from None
    return markdown, json_text


class ReportRenderer:
    """Render bounded reports under reports/ and return persisted schema metadata."""

    def __init__(
        self, *, report_dir: str | Path = "reports", max_report_bytes: int = 2_000_000
    ) -> None:
        self.report_dir = Path(report_dir)
        self.max_report_bytes = max_report_bytes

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
        payload = evidence.payload if isinstance(evidence.payload, dict) else {}
        findings = [x for x in payload.get("findings", []) if isinstance(x, dict)]
        failures = [x for x in payload.get("tool_failures", []) if isinstance(x, dict)]
        integrity_failures = [
            x
            for x in payload.get("artifact_integrity_failures", [])
            if isinstance(x, dict)
        ]
        unavailable = [
            x for x in payload.get("unavailable_tools", []) if isinstance(x, dict)
        ]
        executions = [x for x in payload.get("executions", []) if isinstance(x, dict)]
        test_executions = [
            x for x in payload.get("test_executions", []) if isinstance(x, dict)
        ]
        skipped = [x for x in payload.get("skipped_tools", []) if isinstance(x, dict)]
        tool_statuses = [x for x in payload.get("tool_statuses", []) if isinstance(x, dict)]
        severity = {
            name: sum(1 for f in findings if f.get("severity") == name)
            for name in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
        }
        epistemic = {
            name: sum(1 for f in findings if f.get("epistemic_status") == name)
            for name in ("CONFIRMED_FINDING", "POTENTIAL_FINDING", "INFORMATIONAL")
        }
        failure_counts: dict[str, int] = {}
        for failure in failures:
            name = str(failure.get("epistemic_status", "INCONCLUSIVE"))
            failure_counts[name] = failure_counts.get(name, 0) + 1
        discovery = payload.get("discovery", {})
        if isinstance(discovery, dict):
            disc = discovery.get("result", discovery)
            if isinstance(disc, dict):
                languages = disc.get("languages", [])
                frameworks = disc.get("frameworks", [])
                dependencies = disc.get("dependencies", [])
                architecture = disc.get("architecture", {})
            else:
                languages = frameworks = dependencies = []
                architecture = {}
        else:
            languages = frameworks = dependencies = []
            architecture = {}
        synthesis = synthesis or {}
        synthesis_status = str(
            synthesis.get(
                "synthesis_status",
                "SYNTHESIS_FAILED"
                if job.task_config.use_ai_synthesis
                else "DISABLED",
            )
        )
        raw_synthesis_coverage = synthesis.get("findings_covered", [])
        synthesis_findings_available = int(synthesis.get("finding_count", 0) or 0)
        synthesis_findings_covered = (
            len(raw_synthesis_coverage)
            if isinstance(raw_synthesis_coverage, list)
            else 0
        )
        synthesis_groups = int(synthesis.get("group_count", 0) or 0)
        raw_synthesis_usage = synthesis.get("usage_metadata", {})
        synthesis_usage_metadata = (
            raw_synthesis_usage if isinstance(raw_synthesis_usage, dict) else {}
        )
        insights = synthesis.get("insights", [])
        recommendations = synthesis.get("recommendations", [])
        limitations = list(synthesis.get("limitations", [])) + list(evidence.warnings)
        if not job.task_config.allow_tests:
            limitations.append(
                "Tests were disabled for this job (TEST_EXECUTION_DISABLED)."
            )
        if failures:
            limitations.append(
                "One or more tools failed or returned inconclusive results; see tool failure details."
            )
        failed_or_partial = [
            {
                "tool_id": item.get("tool_id"),
                "status": item.get("execution_status"),
                "outcome": item.get("analysis_outcome"),
                "parser_status": (
                    item.get("execution_metadata", {}).get("parser_status")
                    if isinstance(item.get("execution_metadata"), dict)
                    else None
                ),
                "artifact_verification_status": (
                    item.get("execution_metadata", {}).get("artifact_verification_status")
                    if isinstance(item.get("execution_metadata"), dict)
                    else None
                ),
                "stdout_truncated": item.get("stdout_truncated", False),
                "stderr_truncated": item.get("stderr_truncated", False),
            }
            for item in executions
            if item.get("execution_status") != "COMPLETED"
            or item.get("analysis_outcome") == "INCONCLUSIVE"
            or (
                isinstance(item.get("execution_metadata"), dict)
                and (
                    item["execution_metadata"].get("parser_status")
                    not in (None, "SUCCESS", "NOT_RUN", "TEXT_DIAGNOSTICS")
                    or item["execution_metadata"].get("artifact_verification_status")
                    not in (None, "SHA256_VERIFIED")
                )
            )
            or item.get("stdout_truncated")
            or item.get("stderr_truncated")
        ]
        analysis_limitations = list(evidence.warnings)
        recovery_summary = payload.get("remote_recovery", {})
        if isinstance(recovery_summary, dict) and (
            recovery_summary.get("examined", 0) or recovery_summary.get("errors")
        ):
            analysis_limitations.append(
                "Startup remote recovery: " + _json_text(recovery_summary)
            )
        analysis_limitations.extend(
            f"Unavailable check: {item.get('tool_id')} ({item.get('reason_code', 'unspecified')})."
            for item in unavailable
        )
        analysis_limitations.extend(
            f"Skipped check: {item.get('tool_id')} ({item.get('reason_code', 'unspecified')})."
            for item in skipped
        )
        if failed_or_partial:
            analysis_limitations.append(
                "One or more checks failed, were incomplete, or had output/integrity diagnostics; see execution metadata."
            )
        if integrity_failures:
            analysis_limitations.append(
                f"{len(integrity_failures)} artifact(s) failed local size/SHA-256 verification; linked findings were excluded."
            )
        if synthesis_status not in {"SYNTHESIS_SUCCESS", "NO_FINDINGS"}:
            analysis_limitations.append(f"AI synthesis status: {synthesis_status}.")
        if not job.task_config.allow_tests:
            analysis_limitations.append("Repository tests were not run because consent was not granted.")
        if not analysis_limitations:
            analysis_limitations.append("No additional analysis limitations were recorded.")
        health = (
            "UNASSESSED"
            if not executions
            else (
                "NEEDS ATTENTION"
                if findings or failures or unavailable or evidence.warnings
                else "NO FINDINGS IN COMPLETED CHECKS"
            )
        )
        sections = {
            "01_repository_overview": _redact(
                str(synthesis.get("repository_overview") or f"Analysis of {job.repo}.")
            ),
            "02_analysis_metadata": _redact(
                f"Job: {job.job_id}\n"
                f"Commit: {job.resolved_commit_sha}\n"
                f"Task: {job.task_profile.value}\n"
                f"Tests authorized: {job.task_config.allow_tests}\n"
                f"AI synthesis status: {synthesis_status}\n"
                f"AI synthesis model: {synthesis.get('model_used', '') or 'not used'}\n"
                "AI finding coverage: "
                f"{synthesis_findings_covered}/{synthesis_findings_available} "
                f"findings across {synthesis_groups} groups\n"
                f"AI usage metadata: {_json_text(synthesis_usage_metadata)}"
            ),
            "03_languages_technologies": _redact(
                f"Languages: {_json_text(languages)}\nFrameworks: {_json_text(frameworks)}"
            ),
            "04_architecture": _redact(
                str(synthesis.get("architecture_analysis") or _json_text(architecture))
            ),
            "05_dependencies": _redact(
                str(synthesis.get("dependency_analysis") or _json_text(dependencies))
            ),
            "06_static_analysis": _redact(
                _json_text([e for e in executions if e.get("phase") == "static"])
            ),
            "07_security_findings": _redact(
                _json_text([f for f in findings if f.get("category") == "security"])
            ),
            "08_test_results": _redact(
                _json_text(test_executions)
                if job.task_config.allow_tests
                else "NOT_APPLICABLE — TEST_EXECUTION_DISABLED"
            ),
            "09_evidence_references": _redact(
                _json_text(payload.get("evidence_items", []))
            ),
            "10_tool_failures": _redact(
                _json_text(
                    {
                        "tool_failures": failures,
                        "unavailable_checks": unavailable,
                        "tool_statuses": tool_statuses,
                        "artifact_integrity_failures": integrity_failures,
                    }
                )
                if failures or unavailable or tool_statuses or integrity_failures
                else "No recorded tool failures or unavailable checks."
            ),
            "11_ai_analysis_recommendations": _redact(
                _json_text({"insights": insights, "recommendations": recommendations})
            ),
            "12_repository_health": _redact(f"{health}. Verdict: {overall_verdict}."),
            "13_limitations_remediation": _redact(
                "\n".join(limitations + [str(x) for x in recommendations])
                or "No additional limitations recorded."
            ),
            "14_analysis_limitations": _redact("\n".join(analysis_limitations)),
            "15_remote_execution_recovery": _redact(
                _json_text(recovery_summary)
                if isinstance(recovery_summary, dict) and recovery_summary
                else "No incomplete remote executions required recovery."
            ),
        }
        now = datetime.now(UTC).isoformat()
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
            severity_counts=severity,
            finding_epistemic_counts=epistemic,
            tool_failure_counts=failure_counts,
            tool_executions=executions,
            tool_failures=failures,
            skipped_tools=skipped,
            sections=sections,
            synthesis_model=str(synthesis.get("model_used", "")),
            synthesis_status=synthesis_status,
            synthesis_finding_coverage={
                "findings_available": synthesis_findings_available,
                "findings_covered": synthesis_findings_covered,
                "groups": synthesis_groups,
            },
            synthesis_usage_metadata=synthesis_usage_metadata,
            remote_recovery_summary=(
                recovery_summary if isinstance(recovery_summary, dict) else {}
            ),
            generated_at=now,
        )
        digest = _report_digest(report)
        report = report.model_copy(update={"report_sha256": digest})
        markdown = _render_markdown(report)
        json_body = report.model_dump_json(indent=2)
        if (
            len(markdown.encode("utf-8")) > self.max_report_bytes
            or len(json_body.encode("utf-8")) > self.max_report_bytes
        ):
            raise ValueError("Rendered report exceeds configured byte limit")
        self.report_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^A-Za-z0-9_.-]", "_", job.repo)
        md_path = self.report_dir / f"ANALYSIS_{slug}_{job.job_id}.md"
        json_path = self.report_dir / f"ANALYSIS_{slug}_{job.job_id}.json"
        md_tmp = md_path.with_suffix(md_path.suffix + ".tmp")
        json_tmp = json_path.with_suffix(json_path.suffix + ".tmp")
        md_tmp.write_bytes(markdown.encode("utf-8"))
        json_tmp.write_bytes(json_body.encode("utf-8"))
        md_tmp.replace(md_path)
        json_tmp.replace(json_path)
        return report, str(md_path), str(json_path)
