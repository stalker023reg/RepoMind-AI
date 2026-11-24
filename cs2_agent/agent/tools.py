"""Agent Tools and Inspection Registry."""

from __future__ import annotations

import re
from typing import Any

from cs2_agent.connectors.github_service import CommitDetail, CommitFileInfo, GitHubService
from cs2_agent.core.logging import get_logger

logger = get_logger("tools")


class AgentToolRegistry:
    """High-signal inspection tools for CS2 files."""

    def __init__(self, github_service: GitHubService | None = None) -> None:
        self.github = github_service or GitHubService()

    @staticmethod
    def extract_convar_diffs(files: list[CommitFileInfo]) -> list[dict[str, Any]]:
        """Parse DumpSource2/convars.txt to extract convar name, default value, and flags."""
        convars_file = next(
            (f for f in files if "convars.txt" in f.filename or "commands.txt" in f.filename),
            None,
        )
        if not convars_file or not convars_file.patch:
            return []

        changes: list[dict[str, Any]] = []
        for line in convars_file.patch.splitlines():
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
                op = "added" if line.startswith("+") else "removed"
                text = line[1:].strip()
                if not text:
                    continue
                parts = text.split()
                cvar_name = parts[0] if parts else "unknown"
                changes.append({
                    "operation": op,
                    "convar": cvar_name,
                    "raw": text,
                })
        return changes

    @staticmethod
    def extract_schema_diffs(files: list[CommitFileInfo]) -> list[dict[str, Any]]:
        """Parse DumpSource2/schemas/*.h diffs to detect modified C++ entity fields."""
        schema_files = [f for f in files if "schemas/" in f.filename and f.filename.endswith(".h")]
        results: list[dict[str, Any]] = []

        for f in schema_files:
            class_name = f.filename.split("/")[-1].replace(".h", "")
            added_fields = []
            removed_fields = []
            for line in f.patch.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    clean = line[1:].strip()
                    if clean.startswith(("//", "/*", "#")):
                        continue
                    if clean and ";" in clean:
                        added_fields.append(clean)
                elif line.startswith("-") and not line.startswith("---"):
                    clean = line[1:].strip()
                    if clean and ";" in clean:
                        removed_fields.append(clean)

            if added_fields or removed_fields:
                results.append({
                    "class_name": class_name,
                    "file": f.filename,
                    "added_fields": added_fields[:10],
                    "removed_fields": removed_fields[:10],
                })
        return results

    @staticmethod
    def summarize_pak01(files: list[CommitFileInfo]) -> dict[str, list[str]]:
        """Analyze game/csgo/pak01_dir.txt for added/modified assets."""
        pak_file = next((f for f in files if "pak01_dir.txt" in f.filename), None)
        if not pak_file or not pak_file.patch:
            return {}

        categories: dict[str, list[str]] = {
            "animations": [],
            "models_materials": [],
            "sounds": [],
            "particles": [],
            "ui_panorama": [],
            "maps": [],
            "other": [],
        }

        for line in pak_file.patch.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                path = line[1:].strip()
                if not path:
                    continue
                path_lower = path.lower()
                if any(x in path_lower for x in ("vnmclip", "vanim", "animation", "anims")):
                    if len(categories["animations"]) < 15:
                        categories["animations"].append(path)
                elif any(x in path_lower for x in ("vsnd", "soundevents", "soundstacks")):
                    if len(categories["sounds"]) < 15:
                        categories["sounds"].append(path)
                elif any(x in path_lower for x in ("vpcf", "particles")):
                    if len(categories["particles"]) < 15:
                        categories["particles"].append(path)
                elif any(x in path_lower for x in ("panorama", ".css", ".xml", ".js")):
                    if len(categories["ui_panorama"]) < 15:
                        categories["ui_panorama"].append(path)
                elif any(x in path_lower for x in ("vmdl", "vmat", "vtex", "models/", "materials/")):
                    if len(categories["models_materials"]) < 15:
                        categories["models_materials"].append(path)
                elif "maps/" in path_lower:
                    if len(categories["maps"]) < 15:
                        categories["maps"].append(path)

        return {k: v for k, v in categories.items() if v}
