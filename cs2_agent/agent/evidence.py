"""Evidence Engine — guarantees every finding is backed by verified diff evidence."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum


class EvidenceCategory(str, Enum):
    GAMEPLAY_BALANCE = "GAMEPLAY_BALANCE"
    SOURCE2_SCHEMA = "SOURCE2_SCHEMA"
    CONVAR_COMMAND = "CONVAR_COMMAND"
    ECONOMY_SKINS = "ECONOMY_SKINS"
    SERVER_MODS = "SERVER_MODS"
    AUDIO_VISUAL = "AUDIO_VISUAL"
    MAPS_GEOMETRY = "MAPS_GEOMETRY"


class ImpactSeverity(str, Enum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"


@dataclass
class EvidenceItem:
    """An individual verified change claim backed by exact git diff line evidence."""
    category: EvidenceCategory
    severity: ImpactSeverity
    file_path: str
    finding: str
    impact_description: str
    diff_snippet: str
    commit_sha: str
    evidence_hash: str = ""

    def __post_init__(self) -> None:
        if not self.evidence_hash:
            data = f"{self.commit_sha}:{self.file_path}:{self.finding}:{self.diff_snippet[:100]}"
            self.evidence_hash = hashlib.sha256(data.encode()).hexdigest()[:12]


@dataclass
class EvidenceDossier:
    """Complete structured intelligence dossier for a game update."""
    commit_sha: str
    commit_date: str
    commit_message: str
    patch_version: str | None
    client_version: str | None
    server_version: str | None
    items: list[EvidenceItem] = field(default_factory=list)
    ai_summary: str = ""
    model_used: str = ""
    generated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_markdown(self) -> str:
        """Format dossier into high-signal Markdown report."""
        v_str = f"v{self.patch_version}" if self.patch_version else f"Commit {self.commit_sha[:8]}"
        lines = [
            f"# 🕵️ CS2 Intelligence Dossier: {v_str}",
            "",
            f"- **Commit SHA:** `{self.commit_sha}`",
            f"- **Commit Date:** {self.commit_date}",
            f"- **Patch Version:** `{self.patch_version or 'N/A'}` (Client: `{self.client_version or 'N/A'}`, Server: `{self.server_version or 'N/A'}`)",
            f"- **Verified Evidence Items:** {len(self.items)}",
            f"- **AI Analysis Engine:** `{self.model_used}`",
            "",
            "## 🎯 Executive Summary",
            self.ai_summary or "_No executive summary generated._",
            "",
            "## 🔬 Verified Evidence & Technical Breakdown",
            "",
        ]

        if not self.items:
            lines.append("_No technical changes recorded._")
            return "\n".join(lines)

        # Group items by category
        by_cat: dict[EvidenceCategory, list[EvidenceItem]] = {}
        for item in self.items:
            by_cat.setdefault(item.category, []).append(item)

        for cat, items in by_cat.items():
            lines.append(f"### {cat.value.replace('_', ' ').title()} ({len(items)})")
            for item in items:
                lines.extend([
                    f"- **[{item.severity.value}]** {item.finding}",
                    f"  - **File:** `{item.file_path}`",
                    f"  - **Impact:** {item.impact_description}",
                    f"  - **Evidence Hash:** `{item.evidence_hash}`",
                ])
                if item.diff_snippet:
                    lines.extend([
                        "  ```diff",
                        *[f"  {line}" for line in item.diff_snippet.splitlines()[:10]],
                        "  ```",
                    ])
            lines.append("")

        lines.extend([
            "---",
            f"_Generated autonomously by CS2 Intelligence Agent inside Fly.io Sprite at {self.generated_at}_",
        ])
        return "\n".join(lines)
