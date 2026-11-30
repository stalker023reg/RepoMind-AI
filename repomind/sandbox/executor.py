"""Sequential Stage B ToolPlan executor with static-first ordering, resource caps, and evidence mapping."""

from __future__ import annotations

import json
import shlex
import time
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from repomind.sandbox.client import SpritesClientError, SpritesClientProtocol
from repomind.sandbox.models import (
    WORKER_TOOLS_BIN,
    SandboxJobRequest,
    SandboxLimits,
    SanitizedArchive,
    ToolExecutionResult,
)
from repomind.sandbox.transfer import SpriteTransferManager

if TYPE_CHECKING:
    from repomind.pipeline.static_executor import StaticPhaseExecutor
    from repomind.tools.catalog import ToolCatalog
    from repomind.tools.models import PlannedToolEntry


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


def _order_tools_static_first(tools: list[PlannedToolEntry]) -> list[PlannedToolEntry]:
    """Guarantee read-only static analyzers execute strictly before test_runner tools."""
    static_tools = [t for t in tools if t.category != "test_runner"]
    test_runners = [t for t in tools if t.category == "test_runner"]
    return static_tools + test_runners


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
        for item in payload:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("filename") or item.get("path") or "")
            raw_loc = item.get("location")
            loc: dict[str, Any] = raw_loc if isinstance(raw_loc, dict) else {}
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

    return [ev for ev in candidates if (ev.get("file_path") or "") in archive_files]


class SandboxToolExecutor:
    """Executes Stage B ToolPlan entries sequentially inside an isolated Worker Sprite."""

    def __init__(
        self,
        *,
        client: SpritesClientProtocol,
        catalog: ToolCatalog | None = None,
        limits: SandboxLimits | None = None,
        transfer: SpriteTransferManager | None = None,
    ) -> None:
        self.client = client
        if catalog is None:
            from repomind.tools.catalog import ToolCatalog

            catalog = ToolCatalog()
        self.catalog = catalog
        self.limits = limits or SandboxLimits()
        self.transfer = transfer or SpriteTransferManager(client, self.limits)

    async def execute_plan(
        self,
        *,
        sprite_name: str,
        request: SandboxJobRequest,
        archive: SanitizedArchive | None = None,
    ) -> list[ToolExecutionResult]:
        """Run allowlisted Stage B tools sequentially (static analyzers before test_runners)."""
        results: list[ToolExecutionResult] = []
        archive_files = archive.files if archive is not None else None
        ordered_tools = _order_tools_static_first(request.tool_plan.selected_tools)

        for entry in ordered_tools:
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
            is_structured = tool_def.expected_output_format in ("json", "sarif")
            safe_id = entry.tool_id.replace(".", "_")
            result_file_path = f"/workspace/results/{safe_id}.json"

            # Strict ulimit -v (NO '|| true') and user-writable venv PATH
            path_export = f"export PATH={shlex.quote(WORKER_TOOLS_BIN)}:$PATH"
            if is_structured:
                shell_script = (
                    f"mkdir -p /workspace/results && cd /workspace && {path_export} && "
                    f"ulimit -v {ram_kb} && "
                    f"timeout --kill-after=5s {request.limits.per_tool_timeout_seconds} "
                    f"{quoted_cmd} > {shlex.quote(result_file_path)}"
                )
                stdout_cap = request.limits.max_result_json_bytes
            else:
                shell_script = (
                    f"cd /workspace && {path_export} && ulimit -v {ram_kb} && "
                    f"timeout --kill-after=5s {request.limits.per_tool_timeout_seconds} {quoted_cmd}"
                )
                stdout_cap = request.limits.max_stdout_bytes

            wrapped_cmd = ["sh", "-c", shell_script]

            t0 = time.monotonic()
            exit_code, raw_stdout, raw_stderr = await self.client.run_command(
                sprite_name,
                wrapped_cmd,
                request.limits.per_tool_timeout_seconds,
                max_stdout_bytes=stdout_cap + 1,
                max_stderr_bytes=request.limits.max_stderr_bytes + 1,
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
            elif is_structured:
                json_text = ""
                try:
                    file_bytes, file_trunc = await self.transfer.collect_bounded_file(
                        sprite_name=sprite_name,
                        remote_path=result_file_path,
                        max_bytes=request.limits.max_result_json_bytes,
                    )
                    trunc_json = file_trunc
                    json_text = file_bytes.decode("utf-8", errors="replace")
                except SpritesClientError:
                    # Fallback to stdout if mock/command wrote directly to stdout
                    raw_bytes = raw_stdout.encode("utf-8", errors="replace")
                    if len(raw_bytes) > request.limits.max_result_json_bytes:
                        trunc_json = True
                    else:
                        json_text = raw_stdout

                if trunc_json:
                    status = "PARSE_ERROR"
                elif json_text.strip():
                    try:
                        parsed_payload = json.loads(json_text)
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


def __getattr__(name: str) -> Any:
    if name == "StaticPhaseExecutor":
        from repomind.pipeline.static_executor import StaticPhaseExecutor

        return StaticPhaseExecutor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "SandboxToolExecutor",
    "StaticPhaseExecutor",
]
