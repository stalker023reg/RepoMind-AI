"""Structured data models for RepoMind Project Discovery Engine."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass
class LanguageStat:
    """Detected programming language statistics from repository file tree."""
    name: str
    file_count: int
    share_percent: float
    extensions: list[str] = field(default_factory=list)


@dataclass
class DependencyInfo:
    """Parsed package or library dependency from a repository manifest."""
    name: str
    specifier: str
    ecosystem: str
    group: str = "runtime"  # runtime, dev, test, peer
    source_file: str = ""


@dataclass
class FrameworkMatch:
    """Detected framework, test runner, or tooling match backed by concrete evidence."""
    name: str
    category: str  # web_framework, test_framework, linter_static_analysis, smart_contract, cli, orm_data, runtime
    confidence: str = "CONFIRMED"
    evidence: str = ""


@dataclass
class CIConfigInfo:
    """Detected CI/CD, containerization, or deployment configuration."""
    provider: str
    file_path: str
    summary: str = ""


@dataclass
class EntryPointInfo:
    """Detected executable, library, CLI, or contract entry point."""
    path: str
    kind: str  # cli_script, app_entry, library_root, smart_contract, workflow
    evidence: str = ""


@dataclass
class ArchitectureSummary:
    """Preliminary architecture and repository layout assessment."""
    layout_type: str  # single_package, monorepo, multi_service, smart_contract_suite, unknown
    recommended_profile: str
    top_level_modules: dict[str, int] = field(default_factory=dict)
    has_tests: bool = False
    has_ci: bool = False
    has_docker: bool = False
    ai_architecture_notes: str = ""


@dataclass
class ProjectDiscoveryResult:
    """Complete structured output of ProjectDiscoveryEngine."""
    repo: str
    branch: str
    description: str
    html_url: str
    total_files: int
    tree_truncated: bool
    languages: list[LanguageStat] = field(default_factory=list)
    dependencies: list[DependencyInfo] = field(default_factory=list)
    frameworks: list[FrameworkMatch] = field(default_factory=list)
    test_frameworks: list[FrameworkMatch] = field(default_factory=list)
    ci_configs: list[CIConfigInfo] = field(default_factory=list)
    entry_points: list[EntryPointInfo] = field(default_factory=list)
    architecture: ArchitectureSummary | None = None
    inspected_manifests: list[str] = field(default_factory=list)
    inspected_files_during_ai: list[str] = field(default_factory=list)
    tool_calls_log: list[dict[str, Any]] = field(default_factory=list)
    model_used: str = ""
    tool_plan: dict[str, Any] | None = None
    discovered_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    commit_sha: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProjectDiscoveryResult:
        """Reconstruct ProjectDiscoveryResult from a serialized dictionary."""
        arch_raw = data.get("architecture")
        arch = ArchitectureSummary(**arch_raw) if isinstance(arch_raw, dict) else None
        return cls(
            repo=data["repo"],
            branch=data["branch"],
            description=data.get("description", ""),
            html_url=data.get("html_url", ""),
            total_files=int(data.get("total_files", 0)),
            tree_truncated=bool(data.get("tree_truncated", False)),
            languages=[LanguageStat(**item) for item in data.get("languages", [])],
            dependencies=[DependencyInfo(**item) for item in data.get("dependencies", [])],
            frameworks=[FrameworkMatch(**item) for item in data.get("frameworks", [])],
            test_frameworks=[FrameworkMatch(**item) for item in data.get("test_frameworks", [])],
            ci_configs=[CIConfigInfo(**item) for item in data.get("ci_configs", [])],
            entry_points=[EntryPointInfo(**item) for item in data.get("entry_points", [])],
            architecture=arch,
            inspected_manifests=list(data.get("inspected_manifests", [])),
            inspected_files_during_ai=list(data.get("inspected_files_during_ai", [])),
            tool_calls_log=list(data.get("tool_calls_log", [])),
            model_used=data.get("model_used", ""),
            tool_plan=data.get("tool_plan"),
            discovered_at=data.get("discovered_at", datetime.now(UTC).isoformat()),
            commit_sha=data.get("commit_sha"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize discovery result to JSON-safe dictionary."""
        return asdict(self)

    def to_markdown(self) -> str:
        """Render discovery snapshot as a structured Markdown report."""
        lines = [
            f"# 🧭 RepoMind AI — Project Discovery Report: `{self.repo}`",
            "",
            f"- **Repository:** [{self.repo}]({self.html_url}) (`{self.branch}`)",
        ]
        if self.commit_sha:
            lines.append(f"- **Commit SHA:** `{self.commit_sha}`")
        lines.extend([
            f"- **Description:** {self.description or '_No description_'}",
            f"- **Total Files in Git Tree:** {self.total_files}"
            + (" *(Git tree truncated by GitHub API)*" if self.tree_truncated else ""),
            f"- **Recommended Profile:** `{self.architecture.recommended_profile if self.architecture else 'generic'}`",
            f"- **AI Model (Function Calling):** `{self.model_used or 'deterministic-only'}`",
            f"- **Discovered At (UTC):** `{self.discovered_at}`",
            "",
            "## 1. 💻 Detected Languages",
        ])

        if self.languages:
            for lang in self.languages[:10]:
                exts = ", ".join(lang.extensions[:5])
                lines.append(f"- **{lang.name}:** {lang.file_count} files ({lang.share_percent:.1f}%) `[{exts}]`")
        else:
            lines.append("- _No recognized source languages detected._")

        lines.extend(["", "## 2. 🧩 Frameworks, Libraries & Test Tools"])
        if self.frameworks:
            for fw in self.frameworks:
                lines.append(f"- **{fw.name}** (`{fw.category}`, {fw.confidence}) — _{fw.evidence}_")
        else:
            lines.append("- _No high-signal frameworks matched._")

        if self.test_frameworks:
            lines.append("")
            lines.append("### 🧪 Test Frameworks")
            for tf in self.test_frameworks:
                lines.append(f"- **{tf.name}** ({tf.confidence}) — _{tf.evidence}_")

        lines.extend(["", "## 3. 📦 Dependencies Summary"])
        if self.dependencies:
            by_eco: dict[str, list[DependencyInfo]] = {}
            for dep in self.dependencies:
                by_eco.setdefault(dep.ecosystem, []).append(dep)
            for eco, deps in by_eco.items():
                sample = ", ".join(f"`{d.name}`" for d in deps[:20])
                more = f" (+{len(deps) - 20} more)" if len(deps) > 20 else ""
                lines.append(f"- **{eco}** ({len(deps)} deps): {sample}{more}")
        else:
            lines.append("- _No dependency manifests parsed._")

        lines.extend(["", "## 4. 🚀 Entry Points & CI/CD"])
        if self.entry_points:
            for ep in self.entry_points[:15]:
                lines.append(f"- `{ep.path}` (`{ep.kind}`) — {ep.evidence}")
        else:
            lines.append("- _No explicit entry points detected._")

        if self.ci_configs:
            lines.append("")
            for ci in self.ci_configs:
                lines.append(f"- **CI/Deploy ({ci.provider}):** `{ci.file_path}`" + (f" — {ci.summary}" if ci.summary else ""))

        if self.architecture:
            lines.extend([
                "",
                "## 5. 🏗️ Preliminary Architecture",
                f"- **Layout Type:** `{self.architecture.layout_type}`",
                f"- **Tests Present:** `{self.architecture.has_tests}` | **CI Present:** `{self.architecture.has_ci}` | **Docker Present:** `{self.architecture.has_docker}`",
                f"- **Top-Level Modules:** {', '.join(f'`{k}` ({v} files)' for k, v in list(self.architecture.top_level_modules.items())[:12])}",
            ])
            if self.architecture.ai_architecture_notes:
                lines.extend(["", "### 🤖 Autonomous AI Synthesis", self.architecture.ai_architecture_notes])

        lines.extend([
            "",
            "## 6. 🔍 Inspection Trace",
            f"- **Manifests Fetched ({len(self.inspected_manifests)}):** {', '.join(f'`{m}`' for m in self.inspected_manifests) or '_None_'}",
            f"- **Files Read by AI ({len(self.inspected_files_during_ai)}):** {', '.join(f'`{f}`' for f in self.inspected_files_during_ai) or '_None_'}",
            f"- **Function Calls Executed:** {len(self.tool_calls_log)}",
        ])

        if self.tool_plan:
            selected = self.tool_plan.get("selected_tools", [])
            optional = self.tool_plan.get("optional_recommendations", [])
            unavail = self.tool_plan.get("unavailable_tools", [])
            lines.extend([
                "",
                "## 7. 🧰 Proposed Tool Plan (Stage B — Plan Only, Not Executed)",
                f"- **Analysis Task:** `{self.tool_plan.get('analysis_task', 'full_audit')}` | "
                f"**Sandbox Implemented:** `{self.tool_plan.get('sandbox_implemented', False)}`",
                f"- **Guaranteed Budgeted Tools ({len(selected)}):** "
                + (", ".join(f"`{t['tool_id']}`" for t in selected) or "_None_"),
                f"- **Optional Recommendations — UNKNOWN Resources ({len(optional)}):** "
                + (", ".join(f"`{t['tool_id']}`" for t in optional) or "_None_"),
                f"- **Unavailable ({len(unavail)}):** "
                + (", ".join(f"`{u}`" for u in unavail) or "_None_"),
            ])
        return "\n".join(lines)
