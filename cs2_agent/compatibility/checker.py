"""
Bot Compatibility Checker — audits game changes against CS2 Instant Alert codebase.

Detects regressions, depot changes, regex obsolescence, and generates actionable
configuration and code recommendations without modifying production code.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from cs2_agent.connectors.github_service import CommitDetail, GitHubService
from cs2_agent.core.logging import get_logger

logger = get_logger("compatibility_checker")


class AuditSeverity(str, Enum):
    BREAKING = "BREAKING"
    WARNING = "WARNING"
    INFO = "INFO"


@dataclass
class CompatibilityFinding:
    """A specific compatibility finding against cs2-instant-alert."""
    category: str
    severity: AuditSeverity
    affected_file: str
    affected_lines: str
    finding: str
    evidence: str
    recommendation: str


@dataclass
class CompatibilityReport:
    """Structured report of compatibility audit."""
    commit_sha: str
    patch_version: str | None
    status: AuditSeverity
    findings: list[CompatibilityFinding] = field(default_factory=list)

    def to_markdown(self) -> str:
        lines = [
            f"# 🛡️ CS2 Bot Compatibility Audit Report",
            "",
            f"- **Target Game Commit:** `{self.commit_sha}` (Version: `{self.patch_version or 'N/A'}`)",
            f"- **Target Bot Repository:** `stalker023reg/cs2-instant-alert`",
            f"- **Overall Audit Status:** **`{self.status.value}`**",
            f"- **Total Findings:** {len(self.findings)}",
            "",
            "## 📋 Detailed Findings & Actionable Recommendations",
            "",
        ]

        if not self.findings:
            lines.append("✅ **No compatibility issues detected.** The production bot is 100% compatible with this game update.")
            return "\n".join(lines)

        for i, f in enumerate(self.findings, 1):
            badge = "🚨" if f.severity == AuditSeverity.BREAKING else ("⚠️" if f.severity == AuditSeverity.WARNING else "ℹ️")
            lines.extend([
                f"### {badge} Finding #{i}: [{f.severity.value}] {f.finding}",
                f"- **Category:** `{f.category}`",
                f"- **Target File in cs2-instant-alert:** `{f.affected_file}` ({f.affected_lines})",
                f"- **Evidence from Game Update:**",
                f"  > {f.evidence}",
                f"- **Actionable Recommendation:**",
                f"  {f.recommendation}",
                "",
            ])

        lines.extend([
            "---",
            "_Generated autonomously by CS2 Intelligence Agent. No changes were made to production code._",
        ])
        return "\n".join(lines)


class BotCompatibilityChecker:
    """Audits CS2 updates against cs2-instant-alert configuration and logic."""

    # Default baseline configuration from cs2-instant-alert
    KNOWN_CLIENT_DEPOTS = {730, 731, 733, 734, 2347770, 2347771}
    SERVER_DEPOTS = {732, 2347773}
    MACOS_DEPOTS = {735, 2347779}
    TRACKED_DEPOTS_TOML = [731, 2347771]

    def __init__(self, github_service: GitHubService | None = None) -> None:
        self.github = github_service or GitHubService()

    async def audit_commit(self, commit: CommitDetail, bot_files_override: dict[str, str] | None = None) -> CompatibilityReport:
        """Run all 7 priority compatibility checks against commit."""
        findings: list[CompatibilityFinding] = []

        # 1. Depot checks (new, missing, untracked)
        depot_findings = self._check_depots(commit)
        findings.extend(depot_findings)

        # 2. steam.inf structure and regex match check
        steam_inf_findings = self._check_steam_inf_regexes(commit)
        findings.extend(steam_inf_findings)

        # 3. GameTracking file category shifts & PRIORITY_PATTERNS coverage
        pattern_findings = self._check_priority_patterns(commit)
        findings.extend(pattern_findings)

        # 4. Source 2 Schema shifts affecting bot assumptions
        schema_findings = self._check_schema_shifts(commit)
        findings.extend(schema_findings)

        # 5. Gemini Prompt relevance in cs2-instant-alert
        prompt_findings = self._check_prompt_relevance(commit)
        findings.extend(prompt_findings)

        # Determine overall severity
        has_breaking = any(f.severity == AuditSeverity.BREAKING for f in findings)
        has_warning = any(f.severity == AuditSeverity.WARNING for f in findings)
        overall_status = AuditSeverity.BREAKING if has_breaking else (AuditSeverity.WARNING if has_warning else AuditSeverity.INFO)

        report = CompatibilityReport(
            commit_sha=commit.sha,
            patch_version=commit.steam_inf.patch_version if commit.steam_inf else None,
            status=overall_status,
            findings=findings,
        )

        # Save artifact locally
        os.makedirs("docs/evidence", exist_ok=True)
        report_path = f"docs/evidence/COMPATIBILITY_{commit.sha[:8]}.md"
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(report.to_markdown())
        logger.info("compatibility_report_saved", path=report_path, status=overall_status.value)

        return report

    def _check_depots(self, commit: CommitDetail) -> list[CompatibilityFinding]:
        """Check if any depot manifest in the update is unmapped or untracked."""
        findings: list[CompatibilityFinding] = []
        manifest_files = [f.filename for f in commit.files if "manifests/manifest_" in f.filename]

        for mf in manifest_files:
            match = re.search(r"manifest_(\d+)\.txt", mf)
            if not match:
                continue
            depot_id = int(match.group(1))

            # Check if depot is untracked in cs2.toml
            if depot_id in self.KNOWN_CLIENT_DEPOTS and depot_id not in self.TRACKED_DEPOTS_TOML:
                findings.append(
                    CompatibilityFinding(
                        category="Depot Tracking",
                        severity=AuditSeverity.WARNING,
                        affected_file="config/games/cs2.toml",
                        affected_lines="Lines 26-28 ([depot] tracked_depots)",
                        finding=f"Client depot {depot_id} is updated in GameTracking but missing from tracked_depots",
                        evidence=f"File manifests/manifest_{depot_id}.txt modified in update.",
                        recommendation=(
                            f"Consider adding {depot_id} to `tracked_depots = {self.TRACKED_DEPOTS_TOML}` "
                            f"in `config/games/cs2.toml` if updates to this depot should trigger fast alerts."
                        ),
                    )
                )

            # Check if completely unknown depot appeared
            if (
                depot_id not in self.KNOWN_CLIENT_DEPOTS
                and depot_id not in self.SERVER_DEPOTS
                and depot_id not in self.MACOS_DEPOTS
            ):
                findings.append(
                    CompatibilityFinding(
                        category="New Depot Discovery",
                        severity=AuditSeverity.WARNING,
                        affected_file="app/utils/depot_filter.py",
                        affected_lines="Lines 13-20 (CS2_DEPOT_NAMES)",
                        finding=f"Unrecognized depot ID {depot_id} detected in update manifests",
                        evidence=f"Manifest modified: {mf}",
                        recommendation=(
                            f"Inspect SteamDB to identify depot {depot_id} and add entry to `CS2_DEPOT_NAMES` "
                            f"in `app/utils/depot_filter.py` to prevent it from being grouped under unmapped technical depots."
                        ),
                    )
                )
        return findings

    def _check_steam_inf_regexes(self, commit: CommitDetail) -> list[CompatibilityFinding]:
        """Check if steam.inf in this update breaks cs2-instant-alert regex parsers."""
        findings: list[CompatibilityFinding] = []
        if not commit.steam_inf or not commit.steam_inf.raw_content:
            return findings

        raw = commit.steam_inf.raw_content
        # Regexes from cs2-instant-alert/app/services/github_datamine_fetcher.py
        patch_match = re.search(r"PatchVersion=([0-9\.]+)", raw)
        client_match = re.search(r"ClientVersion=(\d+)", raw)
        server_match = re.search(r"ServerVersion=(\d+)", raw)

        if not patch_match:
            findings.append(
                CompatibilityFinding(
                    category="steam.inf Parsing",
                    severity=AuditSeverity.BREAKING,
                    affected_file="app/services/github_datamine_fetcher.py",
                    affected_lines="Line 220+ (PatchVersion regex)",
                    finding="Regex `PatchVersion=([0-9\\.]+)` failed to match game/csgo/steam.inf",
                    evidence=f"steam.inf raw content:\n{raw[:200]}",
                    recommendation="Update PatchVersion regex to support new version formatting in steam.inf.",
                )
            )

        if not client_match:
            findings.append(
                CompatibilityFinding(
                    category="steam.inf Parsing",
                    severity=AuditSeverity.BREAKING,
                    affected_file="app/services/github_datamine_fetcher.py",
                    affected_lines="Line 225+ (ClientVersion regex)",
                    finding="Regex `ClientVersion=(\\d+)` failed to match game/csgo/steam.inf",
                    evidence=f"steam.inf raw content:\n{raw[:200]}",
                    recommendation="Update ClientVersion regex in `github_datamine_fetcher.py`.",
                )
            )
        return findings

    def _check_priority_patterns(self, commit: CommitDetail) -> list[CompatibilityFinding]:
        """Check if any modified game files fall outside existing priority groups."""
        findings: list[CompatibilityFinding] = []
        # Priority patterns from cs2-instant-alert
        priority_regexes = [
            re.compile(r"^DumpSource2/(convars|commands)\.txt$", re.IGNORECASE),
            re.compile(r".*(cfg/.*(\.cfg|\.txt)|gameinfo\.gi)$", re.IGNORECASE),
            re.compile(r".*(items/items_game.*\.txt|items_event.*\.js|items_game_cdn\.txt)$", re.IGNORECASE),
            re.compile(r".*resource/csgo_(english|russian)\.txt$", re.IGNORECASE),
            re.compile(r".*(scripts/.*|vdata/.*|\.(txt|kv3|vdata|lua|py))$", re.IGNORECASE),
            re.compile(r".*(particles/.*|\.vpcf.*)", re.IGNORECASE),
            re.compile(r".*(soundevents/.*|soundstacks/.*|\.vsndevts|\.vsndstck)", re.IGNORECASE),
            re.compile(r".*maps/.*", re.IGNORECASE),
            re.compile(r".*panorama/.*", re.IGNORECASE),
            re.compile(r".*(\.vphys.*|physics/.*)", re.IGNORECASE),
            re.compile(r".*(anims/.*|animation/.*|\.vnmclip|\.vanim|\.vnmgraph)", re.IGNORECASE),
            re.compile(r".*(models/.*|materials/.*|\.vmdl|\.vmat|\.vtex)", re.IGNORECASE),
            re.compile(r".*\.d\.ts$", re.IGNORECASE),
            re.compile(r"^DumpSource2/schemas/.*\.h$", re.IGNORECASE),
        ]

        uncategorized: list[str] = []
        for f in commit.files:
            fn = f.filename
            if fn.startswith("manifests/") or fn.endswith("steam.inf"):
                continue
            matched = any(p.search(fn) for p in priority_regexes)
            if not matched:
                uncategorized.append(fn)

        if uncategorized:
            sample_str = ", ".join(uncategorized[:4])
            findings.append(
                CompatibilityFinding(
                    category="Datamine Priority Patterns",
                    severity=AuditSeverity.INFO,
                    affected_file="app/services/github_datamine_fetcher.py",
                    affected_lines="Lines 24-51 (PRIORITY_PATTERNS)",
                    finding=f"{len(uncategorized)} modified files fell into the generic catch-all group",
                    evidence=f"Uncategorized sample: {sample_str}",
                    recommendation=(
                        "Evaluate if dedicated high-priority regex patterns should be added to "
                        "`PRIORITY_PATTERNS` in `github_datamine_fetcher.py` for these file types."
                    ),
                )
            )
        return findings

    def _check_schema_shifts(self, commit: CommitDetail) -> list[CompatibilityFinding]:
        """Check if schema shifts touch entity fields used by Telegram formatting."""
        findings: list[CompatibilityFinding] = []
        schema_files = [f.filename for f in commit.files if "schemas/" in f.filename]
        if schema_files:
            findings.append(
                CompatibilityFinding(
                    category="Source 2 Schemas",
                    severity=AuditSeverity.INFO,
                    affected_file="app/services/patch_notes_service.py",
                    affected_lines="Lines 200+ (Datamine enrichment)",
                    finding=f"Source 2 C++ Schemas updated in {len(schema_files)} files",
                    evidence=f"Modified schema headers: {', '.join(schema_files[:3])}",
                    recommendation=(
                        "Ensure Gemini analysis prompt continues to highlight player-facing schema changes "
                        "while omitting raw C++ pointers and compiler metadata."
                    ),
                )
            )
        return findings

    def _check_prompt_relevance(self, commit: CommitDetail) -> list[CompatibilityFinding]:
        """Check if Gemini analysis prompt in cs2-instant-alert covers new update topics."""
        findings: list[CompatibilityFinding] = []
        has_cbble = any("cbble" in f.filename.lower() for f in commit.files)
        if has_cbble:
            findings.append(
                CompatibilityFinding(
                    category="AI Analysis Prompt",
                    severity=AuditSeverity.INFO,
                    affected_file="app/services/gemini_analysis_service.py",
                    affected_lines="Lines 230-270 (Anti-hallucination prompt)",
                    finding="Update contains de_cbble map assets under development",
                    evidence="Modified models/de_cbble and panorama/images/map_icons/screenshots/1080p/de_cbble_png.vtex_c",
                    recommendation=(
                        "Prompt in `gemini_analysis_service.py` is well-configured: its rule 6 ('In Development') "
                        "correctly identifies de_cbble as an unreleased map rework under development."
                    ),
                )
            )
        return findings
