"""Sequential Stage B ToolPlan executor with resource caps and evidence mapping (Stage D Phase D4)."""

from __future__ import annotations

import json
import shlex
import time
from pathlib import PurePosixPath
from typing import Any

from repomind.sandbox.client import SpritesClientProtocol
from repomind.sandbox.models import (
    SandboxJobRequest,
    SandboxLimits,
    SanitizedArchive,
    ToolExecutionResult,
)
from repomind.tools.catalog import ToolCatalog


def _truncate_text(value: str, max_bytes: int) -> tuple[str, bool]:
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return value, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _normalize_repo_path(raw_path: str) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/"):]
    elif cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return PurePosixPath(cleaned).as_posix() if cleaned else ""


def _extract_evidence_from_payload(
    *,
    tool_id: str,
    commit_sha: str,
    payload: dict[str, Any] | list[Any],
    archive_files: dict[str, bytes] | None,
) -> list[dict[str, Any]]:
    """Extract structured evidence items and drop any referencing non-existent archive paths."""
    candidates: list[dict[str, Any]] = []

    if isinstance(payload, list):
        # Ruff JSON format: list of {filename, location: {row}, code, message}
        for item in payload:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("filename") or item.get("path") or "")
            loc = item.get("location") if isinstance(item.get("location"), dict) else {}
            line = loc.get("row") or item.get("line") or item.get("line_number")
            candidates.append({
                "tool_id": tool_id,
                "commit_sha": commit_sha,
                "file_path": _normalize_repo_path(fname),
                "line": int(line) if isinstance(line, int) else None,
                "rule_id": str(item.get("code") or item.get("test_id") or ""),
                "message": str(item.get("message") or item.get("issue_text") or "")[:300],
            })
    elif isinstance(payload, dict):
        # Bandit JSON format: {"results": [{filename, line_number, test_id, issue_text, issue_severity}]}
        results = payload.get("results")
        if isinstance(results, list):
            for item in results:
                if not isinstance(item, dict):
                    continue
                fname = str(item.get("filename") or "")
                line = item.get("line_number")
                candidates.append({
                    "tool_id": tool_id,
                    "commit_sha": commit_sha,
                    "file_path": _normalize_repo_path(fname),
                    "line": int(line) if isinstance(line, int) else None,
                    "rule_id": str(item.get("test_id") or ""),
                    "severity": str(item.get("issue_severity") or ""),
                    "message": str(item.get("issue_text") or "")[:300],
                })

    if archive_files is None:
        return candidates

    verified: list[dict[str, Any]] = []
    for ev in candidates:
        fp = ev.get("file_path") or ""
        if fp and fp in archive_files:
            verified.append(ev)
    return verified


class SandboxToolExecutor:
    """Executes Stage B ToolPlan entries sequentially inside an isolated Worker Sprite."""

    def __init__(
        self,
        *,
        client: SpritesClientProtocol,
        catalog: ToolCatalog | None = None,
        limits: SandboxLimits | None = None,
    ) -> None:
        self.client = client
        self.catalog = catalog or ToolCatalog()
        self.limits = limits or SandboxLimits()

    async def execute_plan(
        self,
        *,
        sprite_name: str,
        request: SandboxJobRequest,
        archive: SanitizedArchive | None = None,
    ) -> list[ToolExecutionResult]:
        """Run allowlisted Stage B tools sequentially with RAM/timeout/output bounds."""
        results: list[ToolExecutionResult] = []
        archive_files = archive.files if archive is not None else None

        for entry in request.tool_plan.selected_tools:
            tool_def = self.catalog.get(entry.tool_id)
            if tool_def is None:
                results.append(
                    ToolExecutionResult(
                        tool_id=entry.tool_id,
                        command=[],
                        exit_code=-1,
                        status="SKIPPED_RESOURCE_LIMIT",
                        duration_ms=0,
                        stdout="",
                        stderr=f"Tool {entry.tool_id} is not in verified Stage B ToolCatalog.",
                    )
                )
                continue

            res_req = tool_def.resource_requirements
            if not res_req.is_known_budget() or (
                res_req.estimated_ram_mb is not None and res_req.estimated_ram_mb > request.limits.max_ram_mb
            ):
                results.append(
                    ToolExecutionResult(
                        tool_id=entry.tool_id,
                        command=list(tool_def.planned_command_template),
                        exit_code=-1,
                        status="SKIPPED_RESOURCE_LIMIT",
                        duration_ms=0,
                        stdout="",
                        stderr=(
                            f"Skipped {entry.tool_id}: RAM requirement {res_req.estimated_ram_mb} MB "
                            f"({res_req.metadata_status}) exceeds worker cap {request.limits.max_ram_mb} MB."
                        ),
                    )
                )
                continue

            base_cmd = list(tool_def.planned_command_template)
            ram_kb = request.limits.max_ram_mb * 1024
            quoted_cmd = " ".join(shlex.quote(arg) for arg in base_cmd)
            wrapped_cmd = [
                "sh",
                "-c",
                f"cd /workspace && ulimit -v {ram_kb} 2>/dev/null || true; "
                f"timeout --kill-after=5s {request.limits.per_tool_timeout_seconds} {quoted_cmd}",
            ]

            t0 = time.monotonic()
            exit_code, raw_stdout, raw_stderr = await self.client.run_command(
                sprite_name,
                wrapped_cmd,
                request.limits.per_tool_timeout_seconds,
            )
            duration_ms = int((time.monotonic() - t0) * 1000)

            stdout, trunc_out = _truncate_text(raw_stdout, request.limits.max_stdout_bytes)
            stderr, trunc_err = _truncate_text(raw_stderr, request.limits.max_stderr_bytes)

            parsed_payload: dict[str, Any] | list[Any] | None = None
            evidence_items: list[dict[str, Any]] = []
            trunc_json = False
            status = "PASSED" if exit_code == 0 else "FAILED"

            if exit_code == 124:
                status = "TIMED_OUT"
            elif tool_def.expected_output_format in ("json", "sarif") and stdout.strip():
                raw_json_bytes = stdout.encode("utf-8", errors="replace")
                if len(raw_json_bytes) > request.limits.max_result_json_bytes:
                    trunc_json = True
                    status = "PARSE_ERROR"
                else:
                    try:
                        parsed_payload = json.loads(stdout)
                        evidence_items = _extract_evidence_from_payload(
                            tool_id=entry.tool_id,
                            commit_sha=request.commit_sha,
                            payload=parsed_payload,
                            archive_files=archive_files,
                        )
                    except json.JSONDecodeError:
                        status = "PARSE_ERROR"

            results.append(
                ToolExecutionResult(
                    tool_id=entry.tool_id,
                    command=base_cmd,
                    exit_code=exit_code,
                    status=status,
                    duration_ms=duration_ms,
                    stdout=stdout,
                    stderr=stderr,
                    truncated_stdout=trunc_out,
                    truncated_stderr=trunc_err,
                    truncated_result=trunc_json,
                    parsed_payload=parsed_payload,
                    evidence_items=evidence_items,
                )
            )

        return results
