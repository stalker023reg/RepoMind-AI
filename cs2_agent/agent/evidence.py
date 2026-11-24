"""Evidence Engine — validates that every finding is backed by verified diff evidence."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any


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


class EpistemicStatus(str, Enum):
    CONFIRMED_FACT = "CONFIRMED_FACT"              # Direct git diff line match
    TECHNICAL_INFERENCE = "TECHNICAL_INFERENCE"    # Direct C++ schema / asset type deduction
    HYPOTHESIZED_IMPACT = "HYPOTHESIZED_IMPACT"    # Hypothesized gameplay / meta effect (unverified)
    UNCONFIRMED_SPECULATION = "UNCONFIRMED_SPECULATION" # Third-party / community tooling speculation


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
    is_verified: bool = True
    verification_error: str | None = None
    epistemic_status: EpistemicStatus = EpistemicStatus.CONFIRMED_FACT

    def __post_init__(self) -> None:
        if not self.evidence_hash:
            data = f"{self.commit_sha}:{self.file_path}:{self.finding}:{self.diff_snippet[:100]}"
            self.evidence_hash = hashlib.sha256(data.encode()).hexdigest()[:12]


class EvidenceValidator:
    """Validates that evidence claims correspond to real files and actual git diffs."""

    @staticmethod
    def validate_item(item: EvidenceItem, commit_files: list[Any]) -> bool:
        """
        Validate an evidence item against the commit's actual modified files:
        1. File path must exist in the commit's modified file list.
        2. Diff snippet lines must actually appear in the file's patch diff.
        3. Commit SHA must not be empty.
        """
        if not item.commit_sha or not item.file_path:
            item.is_verified = False
            item.verification_error = "Missing commit SHA or file path"
            return False

        matching_file = next(
            (f for f in commit_files if getattr(f, "filename", None) == item.file_path or (isinstance(f, dict) and f.get("filename") == item.file_path)),
            None,
        )

        if not matching_file:
            item.is_verified = False
            item.verification_error = f"File '{item.file_path}' does not exist in commit modified files"
            return False

        patch_text = getattr(matching_file, "patch", "") if not isinstance(matching_file, dict) else matching_file.get("patch", "")

        # Verify that snippet lines actually exist in the patch
        if item.diff_snippet and patch_text:
            snippet_lines = [
                line.strip() for line in item.diff_snippet.splitlines()
                if line.strip() and not line.strip().startswith(("---", "+++"))
            ]
            # At least the core snippet lines must be present in the file's patch
            if snippet_lines:
                matched_lines = sum(1 for line in snippet_lines if line in patch_text or line.lstrip("+- ").strip() in patch_text)
                if matched_lines == 0:
                    item.is_verified = False
                    item.verification_error = "Diff snippet does not match actual patch content (potential hallucination)"
                    return False

        item.is_verified = True
        item.verification_error = None
        return True

    @classmethod
    def validate_dossier(cls, dossier: EvidenceDossier, commit_files: list[Any]) -> list[EvidenceItem]:
        """Validate all items in a dossier, returning only verified items."""
        verified: list[EvidenceItem] = []
        for item in dossier.items:
            if cls.validate_item(item, commit_files):
                verified.append(item)
        dossier.items = verified
        return verified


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

        by_cat: dict[EvidenceCategory, list[EvidenceItem]] = {}
        for item in self.items:
            by_cat.setdefault(item.category, []).append(item)

        for cat, items in by_cat.items():
            lines.append(f"### {cat.value.replace('_', ' ').title()} ({len(items)})")
            for item in items:
                lines.extend([
                    f"- **[{item.severity.value}]** {item.finding}",
                    f"  - **Epistemic Status:** `{item.epistemic_status.value}`",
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
