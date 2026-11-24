"""Autonomous Multi-Stage Static Auditor for CS2 Instant Alert."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

from cs2_agent.audit.models import (
    AuditEvidenceValidator,
    AuditFindingSeverity,
    EpistemicConfidence,
    StaticAuditFinding,
)
from cs2_agent.connectors.gemini_service import GeminiService
from cs2_agent.connectors.github_service import GitHubService
from cs2_agent.core.logging import get_logger
from cs2_agent.memory.store import MemoryStore

logger = get_logger("bot_auditor")


AUDIT_STAGES: list[dict[str, Any]] = [
    {
        "stage_id": "stage_1_steam_monitoring",
        "title": "Steam Monitoring & Depot Filtering",
        "focus_prefixes": ["app/steam/", "app/utils/depot_filter.py", "config/games/"],
        "objectives": (
            "Inspect Steam PICS, WebAPI, Store, MultiSourceMonitor, RaceMode, and depot_filter.py. "
            "Check manifest diff calculation, PICS reconnect/recovery after downtime, duplicate event prevention, "
            "timeouts/retries, and whether tracked_depots in cs2.toml is used at runtime or dead config."
        ),
    },
    {
        "stage_id": "stage_2_update_processing",
        "title": "Update Processing, Event Bus & Criticality",
        "focus_prefixes": ["app/services/update_service.py", "app/events/", "app/scheduler/"],
        "objectives": (
            "Inspect UpdateService, EventBus, UpdateDetectedEvent, and scheduler tasks. "
            "Trace determine_criticality() in app/utils/depot_filter.py -> update_service.py -> manager.py -> dispatcher.py. "
            "Verify: (1) Can critical events bypass quiet hours? (2) Can critical events trigger fallback escalation? "
            "(3) Check race conditions between monitors/handlers, idempotency, and build state persistence."
        ),
    },
    {
        "stage_id": "stage_3_github_datamining",
        "title": "GitHub Datamining & Patch Notes",
        "focus_prefixes": [
            "app/services/github_datamine_fetcher.py",
            "app/services/patch_notes_service.py",
            "app/services/steam_news_fetcher.py",
        ],
        "objectives": (
            "Inspect github_datamine_fetcher.py, patch_notes_service.py, and steam_news_fetcher.py. "
            "Check how commits in GameTracking-CS2 are matched to updates, how diffs >=300 files or truncated diffs "
            "are handled, whether incomplete diffs can be analyzed as complete, pagination, HTTP error handling, "
            "rate limits, and renamed/deleted file handling."
        ),
    },
    {
        "stage_id": "stage_4_gemini_analysis",
        "title": "Gemini AI Analysis & Publishing",
        "focus_prefixes": [
            "app/services/gemini_analysis_service.py",
            "app/services/translation_service.py",
            "app/services/x_publisher_service.py",
        ],
        "objectives": (
            "Inspect gemini_analysis_service.py, translation_service.py, and x_publisher_service.py. "
            "Check prompt construction, context limits, large diff handling/truncation, error retries, "
            "hallucination guards, fact vs speculation separation, empty/malformed model responses, and risk of sending "
            "unverified information to users or X."
        ),
    },
    {
        "stage_id": "stage_5_notifications",
        "title": "Notifications Manager, Dispatcher & Channels",
        "focus_prefixes": ["app/notifications/", "app/services/admin_notifier.py"],
        "objectives": (
            "Inspect manager.py, dispatcher.py, retry_engine.py, formatter.py, acknowledgement.py, and channels/. "
            "Check which notification channels actually exist (Telegram, Pushover, Discord, ntfy, SMTP, X, Webhook) "
            "vs configured/enumerated! Inspect retries, timeouts, rate limits, deduplication, partial success, "
            "post-restart redelivery, quiet hours, critical alerts, and editing already-sent messages."
        ),
    },
    {
        "stage_id": "stage_6_security_and_infra",
        "title": "Security, API, Bot Handlers, Database & Reliability",
        "focus_prefixes": [
            "app/api/",
            "app/core/",
            "app/bot/",
            "app/database/",
            "app/services/watchdog.py",
            "config/",
        ],
        "objectives": (
            "Inspect secret handling, log leakage risks, FastAPI webhook/health endpoints, admin command access control, "
            "user input validation, SQLAlchemy queries/session handling, Redis usage, external dependencies, and watchdog."
        ),
    },
    {
        "stage_id": "stage_7_tests_and_ci",
        "title": "Testing & CI Coverage",
        "focus_prefixes": ["tests/", ".pre-commit-config.yaml", "pyproject.toml", "fly.toml"],
        "objectives": (
            "Inspect test files in tests/ and project tooling. Identify which components are tested and which critical "
            "scenarios lack coverage (error recovery, fallback escalation, quiet hours, determine_criticality, "
            "duplicate events, truncated GitHub diffs). Do NOT invent coverage percentages."
        ),
    },
]


class AutonomousBotAuditor:
    """Runs multi-stage static code audit of cs2-instant-alert using Sprites Connectors & Function Calling."""

    def __init__(
        self,
        github_service: GitHubService | None = None,
        gemini_service: GeminiService | None = None,
        memory_store: MemoryStore | None = None,
    ) -> None:
        self.github = github_service or GitHubService()
        self.gemini = gemini_service or GeminiService()
        self.memory = memory_store or MemoryStore()

    async def run_full_audit(
        self,
        repo: str = "stalker023reg/cs2-instant-alert",
        branch: str = "main",
        max_turns_per_stage: int = 12,
    ) -> dict[str, Any]:
        """Execute full 7-stage read-only audit via GitHub Connector + Gemini Function Calling."""
        logger.info("bot_audit_started", repo=repo, branch=branch)

        # 1. Fetch complete file tree via GitHub Connector
        tree_items = await self.github.get_repo_tree(repo=repo, ref=branch)
        all_paths = sorted([item["path"] for item in tree_items])
        repo_paths_set = set(all_paths)
        logger.info("repo_tree_loaded", total_files=len(all_paths))

        file_cache: dict[str, str] = {}
        inspected_files: set[str] = set()
        findings: list[StaticAuditFinding] = []
        seen_finding_ids: set[str] = set()
        stage_summaries: dict[str, str] = {}
        audit_trace: list[dict[str, Any]] = []

        # Tool executor shared across stages (strictly read-only)
        async def tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == "list_files":
                prefix = args.get("prefix", "")
                matched = [p for p in all_paths if p.startswith(prefix)] if prefix else all_paths
                return {"count": len(matched), "files": matched[:100]}

            elif name == "read_repo_file":
                path = args.get("file_path", "")
                start_line = int(args.get("start_line", 1))
                end_line = int(args.get("end_line", 650))
                if path not in repo_paths_set:
                    return {"error": f"File '{path}' does not exist in repo."}

                if path not in file_cache:
                    file_info = await self.github.get_file_lines(
                        path=path, repo=repo, ref=branch, start_line=1, end_line=10000
                    )
                    file_cache[path] = file_info["raw_content"]
                inspected_files.add(path)

                all_lines = file_cache[path].splitlines()
                total_lines = len(all_lines)
                s_idx = max(0, start_line - 1)
                e_idx = min(total_lines, end_line)
                numbered = [f"L{idx + 1}: {all_lines[idx]}" for idx in range(s_idx, e_idx)]
                return {
                    "file_path": path,
                    "total_lines": total_lines,
                    "start_line": s_idx + 1,
                    "end_line": e_idx,
                    "content": "\n".join(numbered),
                }

            elif name == "search_cached_files":
                keyword = args.get("keyword", "")
                if not keyword:
                    return {"error": "keyword required"}
                matches = []
                for fpath, content in file_cache.items():
                    for idx, line in enumerate(content.splitlines(), 1):
                        if keyword in line:
                            matches.append(f"{fpath}:L{idx}: {line.strip()[:120]}")
                            if len(matches) >= 40:
                                break
                return {"matches_count": len(matches), "matches": matches}

            elif name == "submit_finding":
                fid = args.get("id", f"AUDIT-{len(findings)+1:03d}")
                if fid in seen_finding_ids:
                    return {"status": "duplicate", "message": f"Finding ID {fid} already recorded."}
                try:
                    sev = AuditFindingSeverity(args.get("severity", "INFO").upper())
                except ValueError:
                    sev = AuditFindingSeverity.INFO
                try:
                    conf = EpistemicConfidence(args.get("confidence", "CONFIRMED_FACT").upper())
                except ValueError:
                    conf = EpistemicConfidence.CONFIRMED_FACT

                finding = StaticAuditFinding(
                    id=fid,
                    title=args.get("title", "Untitled Finding"),
                    severity=sev,
                    confidence=conf,
                    area=args.get("area", "General"),
                    file_path=args.get("file_path", ""),
                    line_numbers=args.get("line_numbers", ""),
                    code_snippet=args.get("code_snippet", ""),
                    call_chain=args.get("call_chain", ""),
                    technical_explanation=args.get("technical_explanation", ""),
                    user_impact=args.get("user_impact", ""),
                    trigger_conditions=args.get("trigger_conditions", ""),
                    verification_method=args.get("verification_method", ""),
                    recommendation=args.get("recommendation", ""),
                )

                is_valid = AuditEvidenceValidator.validate_finding(
                    finding=finding,
                    repo_tree_paths=repo_paths_set,
                    file_contents_cache=file_cache,
                )
                if not is_valid:
                    logger.warning("finding_rejected_by_validator", id=fid, error=finding.verification_error)
                    return {
                        "status": "REJECTED",
                        "reason": finding.verification_error,
                        "instruction": "Read the actual file lines with read_repo_file and resubmit with an exact code_snippet and valid line_numbers.",
                    }

                findings.append(finding)
                seen_finding_ids.add(fid)
                logger.info("finding_verified_and_recorded", id=fid, severity=sev.value, file=finding.file_path)
                return {"status": "ACCEPTED", "id": fid}

            return {"error": f"Unknown tool: {name}"}

        audit_tools = [
            {
                "function_declarations": [
                    {
                        "name": "list_files",
                        "description": "List repository file paths matching an optional directory prefix",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "prefix": {"type": "STRING", "description": "Directory or file prefix, e.g. 'app/steam/'"}
                            },
                        },
                    },
                    {
                        "name": "read_repo_file",
                        "description": "Read numbered source code lines from a file in stalker023reg/cs2-instant-alert",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "file_path": {"type": "STRING", "description": "Exact path in repo"},
                                "start_line": {"type": "INTEGER", "description": "1-based start line (default 1)"},
                                "end_line": {"type": "INTEGER", "description": "1-based end line (default 220)"},
                            },
                            "required": ["file_path"],
                        },
                    },
                    {
                        "name": "search_cached_files",
                        "description": "Search for a symbol or keyword across already-fetched repository files",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "keyword": {"type": "STRING", "description": "Exact substring to search"}
                            },
                            "required": ["keyword"],
                        },
                    },
                    {
                        "name": "submit_finding",
                        "description": "Record a verified defect, architectural insight, or test gap. Automatically validated against real source files.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "id": {"type": "STRING", "description": "Unique ID e.g. AUDIT-STEAM-001"},
                                "title": {"type": "STRING"},
                                "severity": {"type": "STRING", "description": "CRITICAL, HIGH, MEDIUM, LOW, or INFO"},
                                "confidence": {
                                    "type": "STRING",
                                    "description": "CONFIRMED_FACT, TECHNICAL_INFERENCE, HYPOTHESIZED_IMPACT, or UNCONFIRMED_SPECULATION",
                                },
                                "area": {"type": "STRING"},
                                "file_path": {"type": "STRING"},
                                "line_numbers": {"type": "STRING", "description": "e.g. L95-L97"},
                                "code_snippet": {"type": "STRING", "description": "Exact lines copied from read_repo_file"},
                                "call_chain": {"type": "STRING"},
                                "technical_explanation": {"type": "STRING"},
                                "user_impact": {"type": "STRING"},
                                "trigger_conditions": {"type": "STRING"},
                                "verification_method": {"type": "STRING"},
                                "recommendation": {"type": "STRING"},
                            },
                            "required": [
                                "id", "title", "severity", "confidence", "area",
                                "file_path", "line_numbers", "code_snippet", "technical_explanation", "recommendation"
                            ],
                        },
                    },
                ]
            }
        ]

        # Execute each stage independently via Gemini Function Calling
        for stage in AUDIT_STAGES:
            stage_id = stage["stage_id"]
            logger.info("audit_stage_started", stage=stage_id)

            sys_prompt = (
                "You are a Senior Python Engineer & Code Auditor performing a read-only static audit of "
                f"'{repo}' (CS2 Instant Alert).\n"
                "STRICT EVIDENCE RULES:\n"
                "1. NEVER cite a file, line number, or code snippet unless you just read it with `read_repo_file`.\n"
                "2. Use `submit_finding` to record each finding. Copy `code_snippet` verbatim from `read_repo_file`.\n"
                "3. Epistemic discipline: distinguish CONFIRMED_FACT, TECHNICAL_INFERENCE, HYPOTHESIZED_IMPACT, UNCONFIRMED_SPECULATION.\n"
                "4. Do NOT report `tracked_depots` in cs2.toml as causing missed updates (it is dead config; PICS monitors all depots).\n"
                "5. After reading the target files and submitting findings, write a concise technical summary of this stage."
            )

            init_prompt = (
                f"Audit Stage: {stage['title']}\n"
                f"Focus paths: {', '.join(stage['focus_prefixes'])}\n"
                f"Objectives: {stage['objectives']}\n"
                "Batch your `read_repo_file` calls in parallel (up to 650 lines per call) to minimize turns, "
                "immediately verify exact line numbers and snippets, call `submit_finding` for every confirmed defect or insight, "
                "and finish with a concise technical stage synthesis."
            )

            # Gentle RPM pacing between stages to respect Gemini Connector quotas
            if stage != AUDIT_STAGES[0]:
                import asyncio
                await asyncio.sleep(2.5)

            try:
                res = await self.gemini.execute_function_calling_loop(
                    initial_prompt=init_prompt,
                    tools=audit_tools,
                    tool_executor=tool_executor,
                    system_instruction=sys_prompt,
                    max_turns=max_turns_per_stage,
                )
                stage_summaries[stage_id] = res["text"]
                audit_trace.append({
                    "stage_id": stage_id,
                    "model_used": res["model_used"],
                    "turns_count": res["turns_count"],
                    "tool_calls": res["tool_calls_executed"],
                })
                logger.info("audit_stage_completed", stage=stage_id, turns=res["turns_count"])
            except Exception as e:
                logger.error("audit_stage_failed", stage=stage_id, error=str(e))
                stage_summaries[stage_id] = f"Stage failed due to gateway error: {e}"

        uninspected_files = sorted(list(repo_paths_set - inspected_files))
        audit_id = f"BOT_AUDIT_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"

        result_bundle = {
            "audit_id": audit_id,
            "repo": repo,
            "branch": branch,
            "generated_at": datetime.now(UTC).isoformat(),
            "total_files_in_repo": len(all_paths),
            "inspected_files_count": len(inspected_files),
            "inspected_files": sorted(list(inspected_files)),
            "uninspected_files_count": len(uninspected_files),
            "uninspected_files": uninspected_files,
            "verified_findings_count": len(findings),
            "findings": [f.to_dict() for f in findings],
            "stage_summaries": stage_summaries,
            "audit_trace": audit_trace,
        }

        # Persist to SQLite MemoryStore
        self.memory.save_bot_audit(
            audit_id=audit_id,
            repo=repo,
            branch=branch,
            total_files=len(all_paths),
            inspected_files_count=len(inspected_files),
            findings=result_bundle["findings"],
            report_json=json.dumps({
                "total_files": len(all_paths),
                "inspected": len(inspected_files),
                "findings_count": len(findings),
            }),
        )

        # Save raw agent trace & findings
        os.makedirs("reports", exist_ok=True)
        raw_json_path = "reports/RAW_AGENT_AUDIT_TRACE.json"
        with open(raw_json_path, "w", encoding="utf-8") as f:
            json.dump(result_bundle, f, indent=2, ensure_ascii=False)

        logger.info(
            "bot_audit_completed",
            audit_id=audit_id,
            inspected=len(inspected_files),
            findings=len(findings),
        )
        return result_bundle
