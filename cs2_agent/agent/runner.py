"""Autonomous Agent Runner — orchestrates research, tools, AI reasoning, and evidence generation."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime

from cs2_agent.agent.evidence import (
    EvidenceCategory,
    EvidenceDossier,
    EvidenceItem,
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
    
    Orchestrates:
    1. GitHub Connector: Fetches real GameTracking diffs without raw tokens.
    2. Tool Registry: Dissects C++ schemas, convars, and pak01 assets.
    3. Gemini Connector: Multi-perspective intelligence analysis via gemini-3.5-flash-lite.
    4. Evidence Engine: Links every finding to cryptographic commit & diff citations.
    5. Memory Store: Persists investigations into SQLite.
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
        """Perform deep autonomous investigation of a specific commit SHA."""
        logger.info("investigation_started", sha=sha)

        # 1. Fetch full commit and diff details through GitHub Connector
        commit: CommitDetail = await self.github.get_commit(sha)
        logger.info(
            "commit_details_loaded",
            sha=sha,
            files_count=len(commit.files),
            patch_version=commit.steam_inf.patch_version if commit.steam_inf else "N/A",
        )

        evidence_items: list[EvidenceItem] = []

        # 2. Tool Registry: Parse ConVars
        convar_changes = self.tools.extract_convar_diffs(commit.files)
        for cvar in convar_changes:
            op = cvar["operation"].upper()
            evidence_items.append(
                EvidenceItem(
                    category=EvidenceCategory.CONVAR_COMMAND,
                    severity=ImpactSeverity.HIGH if "cheat" in cvar["raw"].lower() else ImpactSeverity.MEDIUM,
                    file_path="DumpSource2/convars.txt",
                    finding=f"Console Variable {op}: `{cvar['convar']}`",
                    impact_description=f"Raw definition: `{cvar['raw']}`",
                    diff_snippet=cvar["raw"],
                    commit_sha=sha,
                )
            )

        # 3. Tool Registry: Parse Source 2 C++ Schemas
        schema_changes = self.tools.extract_schema_diffs(commit.files)
        for sch in schema_changes:
            added_desc = ", ".join(sch["added_fields"][:3]) if sch["added_fields"] else "None"
            evidence_items.append(
                EvidenceItem(
                    category=EvidenceCategory.SOURCE2_SCHEMA,
                    severity=ImpactSeverity.HIGH,
                    file_path=sch["file"],
                    finding=f"Engine Class Modified: `{sch['class_name']}`",
                    impact_description=f"Added entity fields: {added_desc}",
                    diff_snippet="\n".join([f"+ {f}" for f in sch["added_fields"][:5]]),
                    commit_sha=sha,
                )
            )

        # 4. Tool Registry: Parse pak01_dir.vpk Asset Catalog
        pak_summary = self.tools.summarize_pak01(commit.files)
        for cat_name, asset_list in pak_summary.items():
            evidence_items.append(
                EvidenceItem(
                    category=EvidenceCategory.AUDIO_VISUAL if "sound" in cat_name or "particle" in cat_name else EvidenceCategory.GAMEPLAY_BALANCE,
                    severity=ImpactSeverity.INFO,
                    file_path="game/csgo/pak01_dir.txt",
                    finding=f"Asset updates in category: `{cat_name}` ({len(asset_list)} items)",
                    impact_description=f"Notable files: {', '.join(asset_list[:3])}",
                    diff_snippet="\n".join([f"+ {a}" for a in asset_list[:5]]),
                    commit_sha=sha,
                )
            )

        # 5. Gemini AI Multi-Perspective Analysis via Sprites Gateway
        prompt = self._build_gemini_prompt(commit, convar_changes, schema_changes, pak_summary)
        system_instruction = (
            "You are a principal Counter-Strike 2 engine analyst and esports researcher. "
            "Analyze the provided factual game diffs. Do NOT hallucinate unannounced features. "
            "Classify findings into Gameplay Meta, Engine & Schemas, Economy, and Community Server impacts. "
            "Write clear, professional, factual prose."
        )

        ai_summary = ""
        model_used = "none"
        try:
            logger.info("dispatching_gemini_analysis", items_count=len(evidence_items))
            gen_res = await self.gemini.generate_content(
                prompt=prompt,
                system_instruction=system_instruction,
            )
            ai_summary = gen_res["text"]
            model_used = gen_res["model_used"]
            logger.info("gemini_analysis_complete", model=model_used, summary_len=len(ai_summary))
        except Exception as e:
            logger.error("gemini_analysis_failed", error=str(e))
            ai_summary = f"_AI analysis encountered error: {e}_"

        # 6. Build and persist Evidence Dossier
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

        self.memory.save_dossier(dossier)

        # Save markdown report artifact
        os.makedirs("docs/evidence", exist_ok=True)
        report_path = f"docs/evidence/INVESTIGATION_{sha[:8]}.md"
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(dossier.to_markdown())
        logger.info("investigation_report_saved", path=report_path)

        return dossier

    def _build_gemini_prompt(
        self,
        commit: CommitDetail,
        convars: list[dict[str, Any]],
        schemas: list[dict[str, Any]],
        pak: dict[str, list[str]],
    ) -> str:
        v_str = commit.steam_inf.patch_version if commit.steam_inf else "N/A"
        lines = [
            f"CS2 Update Investigation for commit {commit.sha} (Patch: {v_str}):",
            "",
            f"Commit Message:\n{commit.message[:400]}",
            "",
            f"Total Modified Files: {len(commit.files)}",
            "",
        ]

        if convars:
            lines.append("### ConVar & Command Changes:")
            for c in convars[:15]:
                lines.append(f"- [{c['operation']}] {c['convar']}: {c['raw']}")
            lines.append("")

        if schemas:
            lines.append("### Source 2 C++ Schemas Modified:")
            for s in schemas[:10]:
                lines.append(f"- Class {s['class_name']} ({s['file']}): Added {len(s['added_fields'])} fields")
                for f in s["added_fields"][:3]:
                    lines.append(f"    + {f}")
            lines.append("")

        if pak:
            lines.append("### Asset Categorization (pak01):")
            for cat, items in pak.items():
                lines.append(f"- {cat}: {len(items)} items (e.g. {items[0]})")
            lines.append("")

        lines.extend([
            "TASK:",
            "Produce an executive summary structured as:",
            "1. 🎯 Gameplay & Esports Meta Impact",
            "2. ⚙️ Source 2 Engine & Network Changes (Subtick, Schemas, Netcode)",
            "3. 🎨 Assets & Visuals",
            "4. ⚠️ Community Server & Modding Risks (Metamod, CounterStrikeSharp)",
        ])
        return "\n".join(lines)
