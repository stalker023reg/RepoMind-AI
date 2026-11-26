"""Typed data models for RepoMind AI Tool Catalog and Tool Manager (Stage B)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

# Availability statuses (checked without subprocess/npx execution)
AVAILABILITY_GLOBAL = "AVAILABLE_GLOBAL"
AVAILABILITY_PROJECT = "AVAILABLE_PROJECT"
AVAILABILITY_NOT_AVAILABLE = "NOT_AVAILABLE"
AVAILABILITY_UNKNOWN = "UNKNOWN"

# Resource footprint verification statuses
RESOURCE_VERIFIED = "VERIFIED"
RESOURCE_ESTIMATED = "ESTIMATED"
RESOURCE_UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class InstallationSpec:
    """Declarative installation metadata (never executed in Stage B)."""

    package_manager: str  # pip, npm, foundryup, binary, apt, manual
    package_name: str
    install_command_template: str | None
    source_url: str
    verification_status: str = "VERIFIED_STANDARD"  # VERIFIED_STANDARD | UNVERIFIED_OS_SPECIFIC
    notes: str = ""


@dataclass(frozen=True)
class VersionStrategy:
    """Declarative binary and version detection strategy (checked without subprocess exec in Stage B)."""

    executable: str
    version_args: tuple[str, ...]
    parse_regex: str
    fallback_executables: tuple[str, ...] = ()


@dataclass(frozen=True)
class DetectionRule:
    """Evidence-based rules linking ProjectDiscoveryResult signals to a tool."""

    dependency_names: tuple[str, ...] = ()
    framework_names: tuple[str, ...] = ()
    manifest_filenames: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    always_relevant: bool = False
    require_explicit_signal: bool = False


@dataclass(frozen=True)
class ResourceRequirements:
    """Resource footprint with explicit VERIFIED | ESTIMATED | UNKNOWN status."""

    estimated_ram_mb: int | None
    estimated_disk_mb: int | None
    requires_network_for_install: bool = True
    metadata_status: str = RESOURCE_ESTIMATED  # VERIFIED | ESTIMATED | UNKNOWN

    def is_known_budget(self) -> bool:
        """Return True only when RAM footprint is VERIFIED or ESTIMATED (never UNKNOWN/None)."""
        return (
            self.metadata_status in (RESOURCE_VERIFIED, RESOURCE_ESTIMATED)
            and self.estimated_ram_mb is not None
        )


@dataclass(frozen=True)
class ToolDefinition:
    """Structured catalog entry describing a software analysis or build/test tool."""

    tool_id: str
    name: str
    category: str  # test_runner, linter, formatter, type_checker, security_scanner, compiler, vcs
    supported_languages: tuple[str, ...]
    supported_profiles: tuple[str, ...]
    detection_rules: DetectionRule
    installation: InstallationSpec
    version_strategy: VersionStrategy
    supported_os: tuple[str, ...]  # ("linux", "darwin", "windows")
    requires_sandbox: bool
    expected_output_format: str
    resource_requirements: ResourceRequirements
    planned_command_template: tuple[str, ...]
    default_priority: int = 50
    safety_notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize catalog entry to JSON-safe dict."""
        return asdict(self)


@dataclass
class ToolAvailability:
    """Read-only host/project availability check result (zero subprocess/npx execution)."""

    tool_id: str
    availability_status: str  # AVAILABLE_GLOBAL | AVAILABLE_PROJECT | NOT_AVAILABLE | UNKNOWN
    available_on_path: bool
    available_in_project: bool
    executable_path: str | None
    os_supported: bool
    current_os: str
    check_method: str = "shutil.which+project_bin_stat_no_exec"
    version_detected: str | None = None
    version_note: str = "Stage B prohibits subprocess/npx execution; actual binary paths checked only."


@dataclass
class PlannedToolEntry:
    """A tool included in either guaranteed budgeted execution plan or optional recommendations."""

    tool_id: str
    name: str
    category: str
    priority: int
    task_score: int
    selection_reasons: list[str]
    availability: ToolAvailability
    requires_sandbox: bool
    execution_status: str  # DEFERRED_NO_SANDBOX | OPTIONAL_UNKNOWN_RESOURCES | PLAN_ONLY_STAGE_B
    budget_status: str  # BUDGETED | OPTIONAL_UNKNOWN_RESOURCES
    install_needed: bool
    installation: InstallationSpec
    planned_command: list[str]
    expected_output_format: str
    resource_requirements: ResourceRequirements


@dataclass
class RejectedToolEntry:
    """A candidate tool excluded from the active plan with an explicit reason."""

    tool_id: str
    name: str
    reason_code: str  # UNSUPPORTED_OS | PROFILE_MISMATCH | TOOL_LIMIT_EXCEEDED | MEMORY_BUDGET_EXCEEDED | DUPLICATE_TOOL | TASK_MISMATCH
    explanation: str


@dataclass
class ToolPlan:
    """Structured, non-executing Stage B tool installation and execution plan."""

    repo: str
    branch: str
    detected_profile: str
    analysis_task: str
    sandbox_implemented: bool = False
    execution_performed: bool = False
    installation_performed: bool = False
    selected_tools: list[PlannedToolEntry] = field(default_factory=list)
    optional_recommendations: list[PlannedToolEntry] = field(default_factory=list)
    install_steps: list[dict[str, Any]] = field(default_factory=list)
    execution_steps: list[dict[str, Any]] = field(default_factory=list)
    unavailable_tools: list[str] = field(default_factory=list)
    unknown_availability_tools: list[str] = field(default_factory=list)
    incompatible_or_skipped: list[RejectedToolEntry] = field(default_factory=list)
    limits_applied: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    generated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Serialize full tool plan to JSON-safe dictionary."""
        return asdict(self)

    def to_markdown(self) -> str:
        """Render the Stage B tool plan as structured Markdown."""
        lines = [
            f"# Tool Plan (Stage B — Plan Only): `{self.repo}`",
            "",
            f"- **Repository:** `{self.repo}` (`{self.branch}`)",
            f"- **Detected Profile:** `{self.detected_profile}`",
            f"- **Analysis Task:** `{self.analysis_task}`",
            f"- **Sandbox Implemented:** `{self.sandbox_implemented}`",
            f"- **Execution Performed:** `{self.execution_performed}` | **Installation Performed:** `{self.installation_performed}`",
            f"- **Generated At (UTC):** `{self.generated_at}`",
            "",
            "## 1. Guaranteed Budgeted Tools",
        ]

        if self.selected_tools:
            for item in self.selected_tools:
                reasons = "; ".join(item.selection_reasons)
                lines.append(
                    f"- **{item.name}** (`{item.tool_id}`, `{item.category}`, task_score={item.task_score}, "
                    f"ram={item.resource_requirements.estimated_ram_mb}MB [{item.resource_requirements.metadata_status}]) — "
                    f"[{item.availability.availability_status}] | execution=`{item.execution_status}` | output=`{item.expected_output_format}`"
                )
                lines.append(f"  - *Why selected:* {reasons}")
        else:
            lines.append("- _No budgeted tools selected for this repository/task._")

        lines.extend(["", "## 2. Optional Recommendations (Excluded from Guaranteed Budget — UNKNOWN Resources)"])
        if self.optional_recommendations:
            for opt in self.optional_recommendations:
                reasons = "; ".join(opt.selection_reasons)
                lines.append(
                    f"- **{opt.name}** (`{opt.tool_id}`, `{opt.category}`, resource_status=`{opt.resource_requirements.metadata_status}`) — "
                    f"[{opt.availability.availability_status}] | `{opt.execution_status}`"
                )
                lines.append(f"  - *Why recommended:* {reasons}")
        else:
            lines.append("- _None._")

        lines.extend(["", "## 3. Installation Plan (Not Executed)"])
        if self.install_steps:
            for step in self.install_steps:
                lines.append(
                    f"- `{step['tool_id']}` via `{step['package_manager']}` "
                    f"(`{step['verification_status']}`): `{step['install_command'] or 'manual install required'}`"
                )
        else:
            lines.append("- _No missing tools require installation on the verified target environment._")

        lines.extend(["", "## 4. Proposed Stage C Execution Plan (Not Executed)"])
        if self.execution_steps:
            for step in self.execution_steps:
                cmd_str = " ".join(step["planned_command"])
                lines.append(
                    f"- `{step['tool_id']}` (`{step['status']}`): `{cmd_str}` -> `{step['expected_output_format']}`"
                )
        else:
            lines.append("- _No guaranteed execution steps planned._")

        lines.extend(["", "## 5. Incompatible or Skipped Tools"])
        if self.incompatible_or_skipped:
            for rej in self.incompatible_or_skipped:
                lines.append(f"- `{rej.tool_id}` ({rej.reason_code}): {rej.explanation}")
        else:
            lines.append("- _None._")

        lines.extend([
            "",
            "## 6. Resource Limits & Safety Warnings",
            f"- **Limits Applied:** `{self.limits_applied}`",
        ])
        for w in self.warnings:
            lines.append(f"- **Warning:** {w}")
        return "\n".join(lines)
