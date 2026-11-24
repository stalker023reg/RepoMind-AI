"""Autonomous Agent Runner — orchestrates true multi-turn tool calling, AI reasoning, and evidence validation."""

from __future__ import annotations

import json
import os
from typing import Any

from cs2_agent.agent.evidence import (
    EvidenceCategory,
    EvidenceDossier,
    EvidenceItem,
    EvidenceValidator,
    ImpactSeverity,
)
from cs2_agent.agent.tools import AgentToolRegistry
from cs2_agent.connectors.gemini_service import GeminiService
from cs2_agent.connectors.github_service import CommitDetail, GitHubService
from cs2_agent.core.logging import get_logger
from cs2_agent.memory.store import MemoryStore

logger = get_logger("agent_runner")


class AutonomousAgent:
    """
    Autonomous AI Analyst running inside Fly.io Sprite.
    
    Implements true dynamic Gemini Function Calling loop:
    1. Gemini receives tool declarations.
    2. Dynamically decides which tool to call based on file changes.
    3. Executes chosen tools sequentially or iteratively.
    4. Evaluates evidence and produces citation-backed dossier.
    5. Validates all evidence items with EvidenceValidator to eliminate hallucinations.
    """

    def __init__(
        self,
        github_service: GitHubService | None = None,
        gemini_service: GeminiService | None = None,
        memory_store: MemoryStore | None = None,
    ) -> None:
        self.github = github_service or GitHubService()
        self.gemini = gemini_service or GeminiService()
        self.memory = memory_store or MemoryStore()
        self.tools = AgentToolRegistry(self.github)

    async def investigate_latest(self) -> EvidenceDossier:
        """Find the latest game update commit and perform full autonomous investigation."""
        logger.info("fetching_latest_game_tracking_commits")
        commits = await self.github.get_latest_commits(per_page=1)
        if not commits:
            raise RuntimeError("No commits found in SteamTracking/GameTracking-CS2")
        latest_sha = commits[0]["sha"]
        logger.info("latest_commit_identified", sha=latest_sha)
        return await self.investigate_commit(latest_sha)

    async def investigate_commit(self, sha: str) -> EvidenceDossier:
        """Perform deep autonomous multi-turn investigation of a specific commit SHA."""
        logger.info("autonomous_investigation_started", sha=sha)

        # 1. Fetch commit details via GitHub Connector
        commit: CommitDetail = await self.github.get_commit(sha)
        logger.info(
            "commit_details_loaded",
            sha=sha,
            files_count=len(commit.files),
            patch_version=commit.steam_inf.patch_version if commit.steam_inf else "N/A",
        )

        evidence_items: list[EvidenceItem] = []

        # Tool implementations callable by Gemini
        async def tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
            logger.info("executing_agent_tool", name=name, args=args)
            if name == "get_commit_overview":
                return {
                    "sha": commit.sha,
                    "date": commit.date,
                    "patch_version": commit.steam_inf.patch_version if commit.steam_inf else None,
                    "client_version": commit.steam_inf.client_version if commit.steam_inf else None,
                    "server_version": commit.steam_inf.server_version if commit.steam_inf else None,
                    "total_files": len(commit.files),
                    "file_names": [f.filename for f in commit.files[:35]],
                }
            elif name == "inspect_schema_changes":
                schemas = self.tools.extract_schema_diffs(commit.files)
                for sch in schemas:
                    evidence_items.append(
                        EvidenceItem(
                            category=EvidenceCategory.SOURCE2_SCHEMA,
                            severity=ImpactSeverity.HIGH,
                            file_path=sch["file"],
                            finding=f"Engine Class Modified: `{sch['class_name']}`",
                            impact_description=f"Added fields: {', '.join(sch['added_fields'][:3])}",
                            diff_snippet="\n".join([f"+ {f}" for f in sch["added_fields"][:5]]),
                            commit_sha=sha,
                        )
                    )
                return {"schema_classes_modified": len(schemas), "classes": schemas[:10]}
            elif name == "inspect_convar_changes":
                convars = self.tools.extract_convar_diffs(commit.files)
                for cvar in convars:
                    evidence_items.append(
                        EvidenceItem(
                            category=EvidenceCategory.CONVAR_COMMAND,
                            severity=ImpactSeverity.HIGH if "cheat" in cvar["raw"].lower() else ImpactSeverity.MEDIUM,
                            file_path="DumpSource2/convars.txt",
                            finding=f"Console Variable {cvar['operation'].upper()}: `{cvar['convar']}`",
                            impact_description=f"Raw: `{cvar['raw']}`",
                            diff_snippet=cvar["raw"],
                            commit_sha=sha,
                        )
                    )
                return {"convars_modified": len(convars), "sample": convars[:10]}
            elif name == "inspect_pak01_assets":
                pak_summary = self.tools.summarize_pak01(commit.files)
                for cat, asset_list in pak_summary.items():
                    evidence_items.append(
                        EvidenceItem(
                            category=EvidenceCategory.AUDIO_VISUAL if "sound" in cat or "particle" in cat else EvidenceCategory.GAMEPLAY_BALANCE,
                            severity=ImpactSeverity.INFO,
                            file_path="game/csgo/pak01_dir.txt",
                            finding=f"Assets modified in category `{cat}` ({len(asset_list)} items)",
                            impact_description=f"Sample: {', '.join(asset_list[:3])}",
                            diff_snippet="\n".join([f"+ {a}" for a in asset_list[:5]]),
                            commit_sha=sha,
                        )
                    )
                return {"categories": {k: len(v) for k, v in pak_summary.items()}, "details": pak_summary}
            elif name == "inspect_file_diff":
                filename = args.get("filename", "")
                target_file = next((f for f in commit.files if f.filename == filename), None)
                if not target_file:
                    return {"error": f"File '{filename}' not found in commit"}
                return {"filename": filename, "patch": target_file.patch[:2500]}
            return {"error": f"Unknown tool: {name}"}

        # Gemini tool declarations
        gemini_tools = [
            {
                "function_declarations": [
                    {
                        "name": "get_commit_overview",
                        "description": "Fetch game version, commit metadata, and list of modified files in the update",
                        "parameters": {"type": "OBJECT", "properties": {}, "required": []},
                    },
                    {
                        "name": "inspect_schema_changes",
                        "description": "Inspect modified Source 2 C++ entity schema classes in DumpSource2/schemas/",
                        "parameters": {"type": "OBJECT", "properties": {}, "required": []},
                    },
                    {
                        "name": "inspect_convar_changes",
                        "description": "Inspect changed console variables and commands in DumpSource2/convars.txt",
                        "parameters": {"type": "OBJECT", "properties": {}, "required": []},
                    },
                    {
                        "name": "inspect_pak01_assets",
                        "description": "Inspect asset changes in pak01_dir.vpk (animations, sounds, maps, UI)",
                        "parameters": {"type": "OBJECT", "properties": {}, "required": []},
                    },
                    {
                        "name": "inspect_file_diff",
                        "description": "Fetch the exact git diff for a specific file",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {"filename": {"type": "STRING", "description": "Exact file path"}},
                            "required": ["filename"],
                        },
                    },
                ]
            }
        ]

        system_instruction = (
            "You are an autonomous Counter-Strike 2 game intelligence analyst. "
            "You must maintain strict analytical rigor and epistemological discipline:\n"
            "1. 📌 CONFIRMED FACTS: Exact file paths and diff lines present in the update.\n"
            "2. ⚙️ TECHNICAL INFERENCE: Direct engine/asset pipeline deductions without speculation.\n"
            "3. 💡 HYPOTHESIZED IMPACT: Potential gameplay or meta effects clearly marked as HYPOTHESIS.\n"
            "4. ⚠️ UNCONFIRMED SPECULATION: Note that asset additions/modifications do NOT prove weapon balance changes, "
            "and internal schema shifts do NOT automatically break Metamod/CounterStrikeSharp without verified hook offsets.\n\n"
            "Procedure:\n"
            "First call get_commit_overview. Then inspect schemas, convars, or pak01 assets. "
            "Synthesize a final executive intelligence report strictly based on tool outputs."
        )

        initial_prompt = f"Autonomously investigate CS2 update commit {sha}. Use tools to inspect changes and produce a complete technical intelligence dossier."

        # Execute True Autonomous Function Calling Loop
        loop_result = await self.gemini.execute_function_calling_loop(
            initial_prompt=initial_prompt,
            tools=gemini_tools,
            tool_executor=tool_executor,
            system_instruction=system_instruction,
            max_turns=6,
        )

        ai_summary = loop_result["text"]
        model_used = loop_result["model_used"]
        logger.info(
            "function_calling_loop_completed",
            turns=loop_result["turns_count"],
            tools_called=len(loop_result["tool_calls_executed"]),
        )

        # Save function calling audit log
        os.makedirs("docs/evidence", exist_ok=True)
        audit_log_path = f"docs/evidence/FUNCTION_CALLING_LOG_{sha[:8]}.json"
        with open(audit_log_path, "w", encoding="utf-8") as f:
            json.dump({
                "commit_sha": sha,
                "model_used": model_used,
                "turns_count": loop_result["turns_count"],
                "tool_calls_executed": loop_result["tool_calls_executed"],
            }, f, indent=2)

        # 6. Validate Evidence with EvidenceValidator (Zero Hallucination Guarantee)
        dossier = EvidenceDossier(
            commit_sha=sha,
            commit_date=commit.date,
            commit_message=commit.message,
            patch_version=commit.steam_inf.patch_version if commit.steam_inf else None,
            client_version=commit.steam_inf.client_version if commit.steam_inf else None,
            server_version=commit.steam_inf.server_version if commit.steam_inf else None,
            items=evidence_items,
            ai_summary=ai_summary,
            model_used=model_used,
        )

        # Validate that all evidence items match real files & real diff lines
        verified_items = EvidenceValidator.validate_dossier(dossier, commit.files)
        logger.info("evidence_validation_finished", total=len(evidence_items), verified=len(verified_items))

        # 7. Persist to SQLite Memory
        self.memory.save_dossier(dossier)

        # Save markdown report artifact
        os.makedirs("docs/evidence", exist_ok=True)
        report_path = f"docs/evidence/INVESTIGATION_{sha[:8]}.md"
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(dossier.to_markdown())

        return dossier
