"""Deterministic Tool Manager for RepoMind AI (Stage B — Plan Only, Zero Execution)."""

from __future__ import annotations

import platform
import re
import shutil
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from repomind.core.config import settings
from repomind.core.logging import get_logger
from repomind.discovery.models import ProjectDiscoveryResult
from repomind.tools.catalog import ToolCatalog
from repomind.tools.models import (
    AVAILABILITY_GLOBAL,
    AVAILABILITY_NOT_AVAILABLE,
    AVAILABILITY_PROJECT,
    AVAILABILITY_UNKNOWN,
    PlannedToolEntry,
    RejectedToolEntry,
    ToolAvailability,
    ToolDefinition,
    ToolPlan,
)

logger = get_logger("tools.manager")

TASK_ALLOWED_CATEGORIES: dict[str, set[str]] = {
    "full_audit": {"vcs", "test_runner", "linter", "formatter", "type_checker", "compiler", "security_scanner"},
    "test_only": {"vcs", "test_runner", "compiler"},
    "security_audit": {"vcs", "security_scanner", "compiler"},
    "static_analysis": {"vcs", "linter", "formatter", "type_checker", "compiler", "security_scanner"},
}

# Task-aware category prioritization weights (higher = prioritized first for that task)
TASK_CATEGORY_PRIORITY: dict[str, dict[str, int]] = {
    "full_audit": {
        "test_runner": 35,
        "compiler": 30,
        "type_checker": 28,
        "linter": 26,
        "security_scanner": 20,
        "vcs": 15,
        "formatter": 10,
    },
    "security_audit": {
        "security_scanner": 60,
        "compiler": 20,
        "vcs": 10,
    },
    "test_only": {
        "test_runner": 60,
        "compiler": 30,
        "vcs": 10,
    },
    "static_analysis": {
        "type_checker": 50,
        "compiler": 48,
        "linter": 45,
        "security_scanner": 25,
        "formatter": 18,
        "vcs": 10,
    },
}

# Package-runner binaries must NEVER be treated as evidence that a target tool is installed
_FORBIDDEN_WRAPPER_EXECUTABLES: frozenset[str] = frozenset(
    {"npx", "npm", "pnpm", "yarn", "bun", "bunx", "pip", "pipx", "uv", "uvx", "python", "python3"}
)

_UNSAFE_CHARS_RE = re.compile(r"[\x00-\x1f\x7f`$;&|<>]")


def sanitize_untrusted_text(value: str, max_len: int = 160) -> str:
    """Strip control characters and shell metacharacters from untrusted repository metadata."""
    cleaned = _UNSAFE_CHARS_RE.sub("", str(value or "")).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


class ToolManager:
    """
    Matches discovered repositories against the ToolCatalog and builds a safe,
    non-executing Stage B installation and Stage C execution plan.
    """

    def __init__(self, catalog: ToolCatalog | None = None) -> None:
        self.catalog = catalog or ToolCatalog()

    @staticmethod
    def detect_current_os(override_os: str | None = None) -> str:
        """Normalize OS platform name to linux | darwin | windows."""
        raw = (override_os or platform.system() or "linux").strip().lower()
        if raw.startswith("win"):
            return "windows"
        if raw == "darwin" or raw.startswith("mac"):
            return "darwin"
        return "linux"

    def check_availability(
        self,
        tool: ToolDefinition,
        *,
        target_os: str | None = None,
        workspace_path: str | Path | None = None,
        which_fn: Any = None,
    ) -> ToolAvailability:
        """
        Check exact executable availability without running subprocesses, npx, npm,
        or downloading packages.

        Returns one of:
        - AVAILABLE_GLOBAL: exact tool binary found on PATH
        - AVAILABLE_PROJECT: exact tool binary found in workspace local bin dir
        - NOT_AVAILABLE: target environment checked and exact binary not present
        - UNKNOWN: cross-OS target cannot be verified locally or resolver/binary unspecified
        """
        host_os = self.detect_current_os()
        current_os = self.detect_current_os(target_os)
        os_supported = current_os in tool.supported_os
        exe = (tool.version_strategy.executable or "").strip()

        if not exe or exe.lower() in _FORBIDDEN_WRAPPER_EXECUTABLES:
            return ToolAvailability(
                tool_id=tool.tool_id,
                availability_status=AVAILABILITY_UNKNOWN,
                available_on_path=False,
                available_in_project=False,
                executable_path=None,
                os_supported=os_supported,
                current_os=current_os,
                version_note="Executable name is missing or invalid wrapper reference.",
            )

        # Cross-OS host planning without mocked resolver cannot safely determine remote target PATH
        if which_fn is None and target_os is not None and current_os != host_os:
            return ToolAvailability(
                tool_id=tool.tool_id,
                availability_status=AVAILABILITY_UNKNOWN,
                available_on_path=False,
                available_in_project=False,
                executable_path=None,
                os_supported=os_supported,
                current_os=current_os,
                version_note=f"Host OS is '{host_os}'; cannot inspect '{current_os}' PATH without execution.",
            )

        candidates = [exe] + [
            fb for fb in tool.version_strategy.fallback_executables
            if fb and fb.lower() not in _FORBIDDEN_WRAPPER_EXECUTABLES
        ]

        # 1. Check global PATH via shutil.which (or injected resolver)
        resolver = which_fn or shutil.which
        try:
            for cand in candidates:
                found = resolver(cand)
                if found:
                    return ToolAvailability(
                        tool_id=tool.tool_id,
                        availability_status=AVAILABILITY_GLOBAL,
                        available_on_path=True,
                        available_in_project=False,
                        executable_path=str(found),
                        os_supported=os_supported,
                        current_os=current_os,
                    )
        except OSError as exc:
            return ToolAvailability(
                tool_id=tool.tool_id,
                availability_status=AVAILABILITY_UNKNOWN,
                available_on_path=False,
                available_in_project=False,
                executable_path=None,
                os_supported=os_supported,
                current_os=current_os,
                version_note=f"Global PATH check failed safely: {exc}",
            )

        # 2. Check project-local binary paths via filesystem stat (zero execution / zero npx)
        if workspace_path is not None:
            proj_bin = self._find_project_binary(Path(workspace_path), candidates, current_os=current_os)
            if proj_bin is not None:
                return ToolAvailability(
                    tool_id=tool.tool_id,
                    availability_status=AVAILABILITY_PROJECT,
                    available_on_path=False,
                    available_in_project=True,
                    executable_path=str(proj_bin),
                    os_supported=os_supported,
                    current_os=current_os,
                )

        return ToolAvailability(
            tool_id=tool.tool_id,
            availability_status=AVAILABILITY_NOT_AVAILABLE,
            available_on_path=False,
            available_in_project=False,
            executable_path=None,
            os_supported=os_supported,
            current_os=current_os,
        )

    @staticmethod
    def _find_project_binary(
        workspace_root: Path,
        executables: list[str],
        *,
        current_os: str,
    ) -> Path | None:
        """Inspect standard project-local binary directories via Path.is_file() only."""
        if not workspace_root.exists():
            return None

        node_bin = workspace_root / "node_modules" / ".bin"
        py_bins = [
            workspace_root / ".venv" / ("Scripts" if current_os == "windows" else "bin"),
            workspace_root / "venv" / ("Scripts" if current_os == "windows" else "bin"),
        ]

        for exe in executables:
            names = [f"{exe}.cmd", f"{exe}.exe", exe] if current_os == "windows" else [exe]
            for name in names:
                cand_node = node_bin / name
                if cand_node.is_file():
                    return cand_node
                for pbin in py_bins:
                    cand_py = pbin / name
                    if cand_py.is_file():
                        return cand_py
        return None

    def plan_tools(
        self,
        discovery: ProjectDiscoveryResult,
        *,
        analysis_task: str = "full_audit",
        max_tools: int | None = None,
        max_memory_mb: int | None = None,
        target_os: str | None = None,
        workspace_path: str | Path | None = None,
        which_fn: Any = None,
        extra_candidates: Sequence[ToolDefinition] | None = None,
    ) -> ToolPlan:
        """
        Deterministically select relevant tools and generate a structured install + execution plan.
        Zero tools are installed or executed.
        """
        if analysis_task not in TASK_ALLOWED_CATEGORIES:
            valid = ", ".join(sorted(TASK_ALLOWED_CATEGORIES))
            raise ValueError(f"Unsupported analysis_task '{analysis_task}'. Expected one of: {valid}")

        effective_max_tools = max(1, max_tools if max_tools is not None else settings.max_planned_tools)
        effective_max_mem = max(64, max_memory_mb if max_memory_mb is not None else settings.max_tool_plan_memory_mb)
        allowed_categories = TASK_ALLOWED_CATEGORIES[analysis_task]

        safe_repo = sanitize_untrusted_text(discovery.repo, max_len=120)
        safe_branch = sanitize_untrusted_text(discovery.branch, max_len=80)
        profile = sanitize_untrusted_text(
            discovery.architecture.recommended_profile if discovery.architecture else "generic",
            max_len=40,
        ).lower()

        dep_names = {sanitize_untrusted_text(d.name, 80).lower() for d in discovery.dependencies if d.name}
        fw_names = {
            sanitize_untrusted_text(f.name, 80).lower()
            for f in [*discovery.frameworks, *discovery.test_frameworks]
            if f.name
        }
        manifest_names = {
            PurePosixPath(sanitize_untrusted_text(p, 160)).name.lower()
            for p in [
                *discovery.inspected_manifests,
                *(c.file_path for c in discovery.ci_configs),
                *(e.path for e in discovery.entry_points),
            ]
            if p
        }
        significant_languages = {
            sanitize_untrusted_text(lang.name, 40)
            for lang in discovery.languages
            if lang.share_percent >= 5.0 or (lang.name == discovery.languages[0].name)
        }

        raw_pool = list(self.catalog.list_all())
        if extra_candidates:
            raw_pool.extend(extra_candidates)

        seen_ids: set[str] = set()
        candidates: list[tuple[int, int, str, ToolDefinition, list[str], int]] = []
        rejected: list[RejectedToolEntry] = []

        for tool in raw_pool:
            if tool.tool_id in seen_ids:
                rejected.append(
                    RejectedToolEntry(
                        tool_id=tool.tool_id,
                        name=tool.name,
                        reason_code="DUPLICATE_TOOL",
                        explanation=f"Duplicate entry for tool_id '{tool.tool_id}' eliminated.",
                    )
                )
                continue
            seen_ids.add(tool.tool_id)

            reasons, evidence_score = self._evaluate_relevance(
                tool=tool,
                profile=profile,
                dep_names=dep_names,
                fw_names=fw_names,
                manifest_names=manifest_names,
                significant_languages=significant_languages,
            )

            if not reasons:
                rejected.append(
                    RejectedToolEntry(
                        tool_id=tool.tool_id,
                        name=tool.name,
                        reason_code="PROFILE_MISMATCH",
                        explanation=(
                            f"No matching profile ('{profile}'), language, dependency, or manifest signals."
                        ),
                    )
                )
                continue

            if tool.category not in allowed_categories:
                rejected.append(
                    RejectedToolEntry(
                        tool_id=tool.tool_id,
                        name=tool.name,
                        reason_code="TASK_MISMATCH",
                        explanation=(
                            f"Category '{tool.category}' excluded by analysis_task='{analysis_task}'."
                        ),
                    )
                )
                continue

            task_bonus = self._compute_task_priority(tool, analysis_task)
            total_task_score = evidence_score + task_bonus
            reasons.append(
                f"Task '{analysis_task}' prioritization for category '{tool.category}' (+{task_bonus})"
            )
            candidates.append((-total_task_score, tool.default_priority, tool.tool_id, tool, reasons, total_task_score))

        # Deterministic sort: highest task+evidence score -> lowest default_priority -> lexicographical tool_id
        candidates.sort(key=lambda item: (item[0], item[1], item[2]))

        selected: list[PlannedToolEntry] = []
        optional_recommendations: list[PlannedToolEntry] = []
        install_steps: list[dict[str, Any]] = []
        execution_steps: list[dict[str, Any]] = []
        unavailable_tools: list[str] = []
        unknown_availability_tools: list[str] = []
        warnings: list[str] = []
        total_ram_mb = 0

        if not settings.sandbox_available:
            warnings.append(
                "No isolated sandbox runtime is available in Stage B (sandbox_implemented=False); "
                "all execution steps are strictly deferred to Stage C."
            )

        for _, _, _, tool, reasons, task_score in candidates:
            availability = self.check_availability(
                tool,
                target_os=target_os,
                workspace_path=workspace_path,
                which_fn=which_fn,
            )
            if not availability.os_supported:
                rejected.append(
                    RejectedToolEntry(
                        tool_id=tool.tool_id,
                        name=tool.name,
                        reason_code="UNSUPPORTED_OS",
                        explanation=(
                            f"Host OS '{availability.current_os}' not in supported_os {list(tool.supported_os)}."
                        ),
                    )
                )
                continue

            is_installed = availability.availability_status in (AVAILABILITY_GLOBAL, AVAILABILITY_PROJECT)
            install_needed = availability.availability_status == AVAILABILITY_NOT_AVAILABLE

            # Task 2: Tools with UNKNOWN/missing resource requirements NEVER enter guaranteed budget
            if not tool.resource_requirements.is_known_budget():
                warnings.append(
                    f"Tool '{tool.tool_id}' has resource status '{tool.resource_requirements.metadata_status}' "
                    "(or missing RAM estimate); added as optional recommendation outside guaranteed budget."
                )
                if availability.availability_status == AVAILABILITY_UNKNOWN:
                    unknown_availability_tools.append(tool.tool_id)
                elif install_needed:
                    unavailable_tools.append(tool.tool_id)

                optional_recommendations.append(
                    PlannedToolEntry(
                        tool_id=tool.tool_id,
                        name=tool.name,
                        category=tool.category,
                        priority=tool.default_priority,
                        task_score=task_score,
                        selection_reasons=reasons,
                        availability=availability,
                        requires_sandbox=tool.requires_sandbox,
                        execution_status="OPTIONAL_UNKNOWN_RESOURCES",
                        budget_status="OPTIONAL_UNKNOWN_RESOURCES",
                        install_needed=install_needed,
                        installation=tool.installation,
                        planned_command=list(tool.planned_command_template),
                        expected_output_format=tool.expected_output_format,
                        resource_requirements=tool.resource_requirements,
                    )
                )
                continue

            if len(selected) >= effective_max_tools:
                rejected.append(
                    RejectedToolEntry(
                        tool_id=tool.tool_id,
                        name=tool.name,
                        reason_code="TOOL_LIMIT_EXCEEDED",
                        explanation=f"Skipped because max_planned_tools={effective_max_tools} was reached.",
                    )
                )
                continue

            est_ram = int(tool.resource_requirements.estimated_ram_mb or 0)
            if (total_ram_mb + est_ram) > effective_max_mem:
                rejected.append(
                    RejectedToolEntry(
                        tool_id=tool.tool_id,
                        name=tool.name,
                        reason_code="MEMORY_BUDGET_EXCEEDED",
                        explanation=(
                            f"Adding {est_ram} MB would exceed max_tool_plan_memory_mb={effective_max_mem} MB "
                            f"(currently {total_ram_mb} MB)."
                        ),
                    )
                )
                continue

            total_ram_mb += est_ram

            if availability.availability_status == AVAILABILITY_UNKNOWN:
                unknown_availability_tools.append(tool.tool_id)
                warnings.append(
                    f"Availability of '{tool.tool_id}' is UNKNOWN on target OS '{availability.current_os}' "
                    "without execution."
                )
            elif not is_installed:
                unavailable_tools.append(tool.tool_id)
                install_steps.append(
                    {
                        "tool_id": tool.tool_id,
                        "name": tool.name,
                        "package_manager": tool.installation.package_manager,
                        "package_name": tool.installation.package_name,
                        "install_command": tool.installation.install_command_template,
                        "verification_status": tool.installation.verification_status,
                        "source_url": tool.installation.source_url,
                        "executed": False,
                    }
                )

            exec_status = (
                "DEFERRED_NO_SANDBOX"
                if (tool.requires_sandbox and not settings.sandbox_available)
                else "PLAN_ONLY_STAGE_B"
            )
            planned_cmd = list(tool.planned_command_template)
            selected.append(
                PlannedToolEntry(
                    tool_id=tool.tool_id,
                    name=tool.name,
                    category=tool.category,
                    priority=tool.default_priority,
                    task_score=task_score,
                    selection_reasons=reasons,
                    availability=availability,
                    requires_sandbox=tool.requires_sandbox,
                    execution_status=exec_status,
                    budget_status="BUDGETED",
                    install_needed=install_needed,
                    installation=tool.installation,
                    planned_command=planned_cmd,
                    expected_output_format=tool.expected_output_format,
                    resource_requirements=tool.resource_requirements,
                )
            )
            execution_steps.append(
                {
                    "tool_id": tool.tool_id,
                    "name": tool.name,
                    "planned_command": planned_cmd,
                    "expected_output_format": tool.expected_output_format,
                    "requires_sandbox": tool.requires_sandbox,
                    "status": exec_status,
                    "executed": False,
                }
            )

        plan = ToolPlan(
            repo=safe_repo,
            branch=safe_branch,
            detected_profile=profile,
            analysis_task=analysis_task,
            sandbox_implemented=settings.sandbox_available,
            execution_performed=False,
            installation_performed=False,
            selected_tools=selected,
            optional_recommendations=optional_recommendations,
            install_steps=install_steps,
            execution_steps=execution_steps,
            unavailable_tools=unavailable_tools,
            unknown_availability_tools=unknown_availability_tools,
            incompatible_or_skipped=rejected,
            limits_applied={
                "max_tools": effective_max_tools,
                "max_memory_mb": effective_max_mem,
                "guaranteed_budget_ram_mb": total_ram_mb,
                "total_estimated_ram_mb": total_ram_mb,
                "tools_selected_count": len(selected),
                "optional_recommendations_count": len(optional_recommendations),
                "tools_skipped_count": len(rejected),
            },
            warnings=warnings,
        )
        logger.info(
            "tool_plan_generated",
            repo=safe_repo,
            profile=profile,
            task=analysis_task,
            selected=len(selected),
            optional=len(optional_recommendations),
            unavailable=len(unavailable_tools),
            skipped=len(rejected),
        )
        return plan

    @staticmethod
    def _compute_task_priority(tool: ToolDefinition, analysis_task: str) -> int:
        """Compute task-aware priority bonus so selection order adapts to the requested task."""
        bonus = TASK_CATEGORY_PRIORITY.get(analysis_task, {}).get(tool.category, 0)
        if analysis_task == "security_audit" and tool.category == "security_scanner":
            # Favor language-specialized scanners (e.g. bandit, slither) over generic baseline scanners
            if "*" not in tool.supported_profiles:
                bonus += 15
        return bonus

    @staticmethod
    def _evaluate_relevance(
        *,
        tool: ToolDefinition,
        profile: str,
        dep_names: set[str],
        fw_names: set[str],
        manifest_names: set[str],
        significant_languages: set[str],
    ) -> tuple[list[str], int]:
        """Compute selection reasons and deterministic evidence score for a tool."""
        reasons: list[str] = []
        score = 0
        rules = tool.detection_rules

        matched_fws = sorted(fw for fw in rules.framework_names if fw.lower() in fw_names)
        if matched_fws:
            reasons.append(f"Matched detected framework(s): {', '.join(matched_fws)}")
            score += 40

        matched_deps = sorted(d for d in rules.dependency_names if d.lower() in dep_names)
        if matched_deps:
            reasons.append(f"Matched dependency manifest(s): {', '.join(matched_deps)}")
            score += 30

        matched_manifests = sorted(m for m in rules.manifest_filenames if m.lower() in manifest_names)
        if matched_manifests:
            reasons.append(f"Matched repository config/manifest file(s): {', '.join(matched_manifests)}")
            score += 20

        if rules.require_explicit_signal and not (matched_fws or matched_deps or matched_manifests):
            return [], 0

        if profile in tool.supported_profiles:
            reasons.append(f"Matches detected project profile '{profile}'")
            score += 15

        matched_sig_langs = sorted(l for l in rules.languages if l in significant_languages)
        if matched_sig_langs and not (matched_fws or matched_deps):
            reasons.append(f"Significant language presence: {', '.join(matched_sig_langs)}")
            score += 10

        if rules.always_relevant:
            if not rules.languages or any(l in significant_languages for l in rules.languages) or "*" in tool.supported_languages:
                reasons.append("Core baseline tool for repository analysis")
                score += 10

        return reasons, score
