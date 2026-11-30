"""Autonomous Project Discovery Engine powered by Sprites Connectors & Gemini Function Calling."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
from typing import Any

from repomind.connectors.gateway import SpritesGatewayError
from repomind.connectors.gemini import GeminiConnectorClient
from repomind.connectors.github import GitHubConnectorClient
from repomind.core.config import settings
from repomind.core.logging import get_logger
from repomind.discovery.architecture_detector import ArchitectureDetector
from repomind.discovery.dependency_detector import DependencyDetector
from repomind.discovery.framework_detector import FrameworkDetector
from repomind.discovery.language_detector import LanguageDetector
from repomind.discovery.models import EntryPointInfo, ProjectDiscoveryResult
from repomind.memory.store import MemoryStore
from repomind.tools.manager import ToolManager

logger = get_logger("discovery.engine")
_DISCOVERY_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

DISCOVERY_SYSTEM_INSTRUCTION = """You are RepoMind AI's Project Discovery Engine.
You are inspecting a software repository strictly READ-ONLY through GitHub Connector tools.
Do NOT guess architecture or entry points without verifying files using the provided tools.

Workflow:
1. Review the deterministic discovery snapshot (languages, manifests, frameworks, top-level folders).
2. Use `list_directory_files` or `search_repo_paths` to inspect source directories and verify where core logic, entry points, and tests live.
3. Call `read_repo_file` on 1-3 key source/entry/CI files (small line ranges) to verify how the project is structured and started.
4. Optionally call `confirm_discovery_finding` if you verify additional entry points, refine layout_type, or refine recommended_profile.
5. Finish concisely with a structured engineering summary grounded ONLY in files and manifests you observed."""


def _build_discovery_tools() -> list[dict[str, Any]]:
    """Build Gemini Function Calling declarations for read-only repository discovery."""
    return [
        {
            "functionDeclarations": [
                {
                    "name": "list_directory_files",
                    "description": "List file paths inside a directory of the repository from the already-indexed Git tree.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "directory": {
                                "type": "STRING",
                                "description": "Directory prefix (e.g., 'src', 'app', 'contracts', or '' for root files).",
                            },
                            "limit": {
                                "type": "INTEGER",
                                "description": "Max files to return (default 40, max 100).",
                            },
                        },
                        "required": ["directory"],
                    },
                },
                {
                    "name": "search_repo_paths",
                    "description": "Search repository file paths by case-insensitive substring.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "query": {
                                "type": "STRING",
                                "description": "Substring to match in file paths (e.g. 'cli', 'test', 'router', 'workflow').",
                            },
                            "limit": {
                                "type": "INTEGER",
                                "description": "Max matching paths to return (default 30).",
                            },
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": "read_repo_file",
                    "description": "Read a bounded line range of a repository file via GitHub Connector.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "path": {
                                "type": "STRING",
                                "description": "Exact repository file path.",
                            },
                            "start_line": {
                                "type": "INTEGER",
                                "description": "1-based start line (default 1).",
                            },
                            "end_line": {
                                "type": "INTEGER",
                                "description": "1-based end line (default 120, max 200 lines per call).",
                            },
                        },
                        "required": ["path"],
                    },
                },
                {
                    "name": "confirm_discovery_finding",
                    "description": "Record verified architecture profile, layout type, or additional confirmed entry points.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "recommended_profile": {
                                "type": "STRING",
                                "description": "Primary technology profile (e.g. python, typescript, solidity, go, rust, generic).",
                            },
                            "layout_type": {
                                "type": "STRING",
                                "description": "Layout classification: single_package, monorepo, multi_service, smart_contract_suite, or generic.",
                            },
                            "verified_entry_points": {
                                "type": "ARRAY",
                                "items": {"type": "STRING"},
                                "description": "Verified entry-point file paths observed via read_repo_file.",
                            },
                            "notes": {
                                "type": "STRING",
                                "description": "Short verified observation summary.",
                            },
                        },
                    },
                },
            ]
        }
    ]


class ProjectDiscoveryEngine:
    """Universal read-only Project Discovery Engine for arbitrary GitHub repositories."""

    def __init__(
        self,
        github: GitHubConnectorClient | None = None,
        gemini: GeminiConnectorClient | None = None,
        memory_store: MemoryStore | None = None,
        tool_manager: ToolManager | None = None,
    ) -> None:
        self.github = github or GitHubConnectorClient()
        self.gemini = gemini or GeminiConnectorClient()
        self.memory_store = memory_store or MemoryStore()
        self.tool_manager = tool_manager or ToolManager()
        self.language_detector = LanguageDetector()
        self.dependency_detector = DependencyDetector()
        self.framework_detector = FrameworkDetector()
        self.architecture_detector = ArchitectureDetector()

    async def discover(
        self,
        repo: str,
        branch: str | None = None,
        use_ai: bool = True,
        save_report: bool = True,
        reports_dir: str = "reports",
        include_tool_plan: bool = True,
        analysis_task: str = "full_audit",
        commit_sha: str | None = None,
    ) -> ProjectDiscoveryResult:
        """
        Discover repository technologies, dependencies, CI/CD, entry points, and architecture.

        Executes zero third-party code; reads metadata/tree/manifests selectively via GitHub Connector
        (or a sanitized snapshot adapter) and verifies key paths autonomously with Gemini Function Calling.
        When commit_sha is supplied, pins execution strictly to that immutable 40-hex commit.
        """
        if commit_sha is not None and not _DISCOVERY_COMMIT_SHA_RE.match(commit_sha):
            raise ValueError(f"commit_sha must be immutable 40-hex SHA, got: {commit_sha!r}")

        logger.info(
            "discovery_started",
            repo=repo,
            branch=commit_sha or branch or "default",
            use_ai=use_ai,
        )

        repo_meta = await self.github.get_repo_metadata(repo)
        target_ref = commit_sha or branch or repo_meta.default_branch
        resolved_ref, blob_items, truncated = await self.github.get_repo_tree(repo, ref=target_ref)
        if commit_sha is not None and resolved_ref != commit_sha:
            raise ValueError(
                f"Discovery tree ref mismatch: expected commit {commit_sha!r}, got {resolved_ref!r}"
            )
        file_paths = [str(item["path"]) for item in blob_items if item.get("path")]

        # 1. Deterministic Language Detection
        languages = self.language_detector.detect(file_paths)

        # 2. Selective Manifest Fetch & Dependency Parsing
        manifest_paths = self.dependency_detector.select_manifests_to_fetch(
            file_paths,
            limit=settings.max_discovery_manifest_files,
        )
        manifest_contents: dict[str, str] = {}
        manifest_meta: dict[str, Any] = {}
        dependencies = []
        manifest_entry_points: list[EntryPointInfo] = []

        for path in manifest_paths:
            try:
                raw = await self.github.get_raw_file(path, repo=repo, ref=resolved_ref)
                bounded = raw[: settings.max_discovery_file_chars]
                manifest_contents[path] = bounded
                deps, eps, meta = self.dependency_detector.parse_manifest(path, bounded)
                dependencies.extend(deps)
                manifest_entry_points.extend(eps)
                if meta:
                    manifest_meta[path] = meta
            except SpritesGatewayError as exc:
                logger.warning("manifest_fetch_failed", repo=repo, path=path, error=str(exc))

        # 3. Framework, CI/CD, Entry Point & Preliminary Architecture Detection
        frameworks, test_frameworks = self.framework_detector.detect(dependencies, file_paths, manifest_meta)
        ci_configs = self.architecture_detector.detect_ci_configs(file_paths, manifest_contents)
        entry_points = self.architecture_detector.detect_entry_points(file_paths, manifest_entry_points, ci_configs)
        architecture = self.architecture_detector.detect_architecture(
            file_paths=file_paths,
            languages=languages,
            frameworks=frameworks,
            test_frameworks=test_frameworks,
            entry_points=entry_points,
            ci_configs=ci_configs,
            manifest_meta=manifest_meta,
        )

        # 4. Budgeted Gemini Function Calling Verification
        inspected_files_during_ai: list[str] = []
        tool_calls_log: list[dict[str, Any]] = []
        model_used = ""

        if use_ai:
            ai_outcome = await self._run_ai_discovery_loop(
                repo=repo,
                branch=resolved_ref,
                description=repo_meta.description,
                file_paths=file_paths,
                languages=languages,
                frameworks=frameworks,
                test_frameworks=test_frameworks,
                dependencies=dependencies,
                entry_points=entry_points,
                ci_configs=ci_configs,
                architecture=architecture,
                manifest_contents=manifest_contents,
            )
            model_used = ai_outcome["model_used"]
            tool_calls_log = ai_outcome["tool_calls_log"]
            inspected_files_during_ai = ai_outcome["inspected_files"]
            architecture.ai_architecture_notes = ai_outcome["notes"]

            # Apply any verified updates recorded by confirm_discovery_finding
            overrides = ai_outcome["overrides"]
            if overrides.get("recommended_profile"):
                architecture.recommended_profile = overrides["recommended_profile"]
            if overrides.get("layout_type"):
                architecture.layout_type = overrides["layout_type"]
            existing_ep_paths = {ep.path for ep in entry_points}
            for verified_path in overrides.get("verified_entry_points", []):
                if verified_path in file_paths and verified_path not in existing_ep_paths:
                    entry_points.append(
                        EntryPointInfo(
                            path=verified_path,
                            kind="ai_verified_entry",
                            evidence="Verified by Gemini Function Calling inspection",
                        )
                    )
                    existing_ep_paths.add(verified_path)

        result = ProjectDiscoveryResult(
            repo=repo_meta.full_name,
            branch=resolved_ref,
            description=repo_meta.description,
            html_url=repo_meta.html_url,
            total_files=len(file_paths),
            tree_truncated=truncated,
            languages=languages,
            dependencies=dependencies,
            frameworks=frameworks,
            test_frameworks=test_frameworks,
            ci_configs=ci_configs,
            entry_points=entry_points,
            architecture=architecture,
            inspected_manifests=list(manifest_contents.keys()),
            inspected_files_during_ai=inspected_files_during_ai,
            tool_calls_log=tool_calls_log,
            model_used=model_used,
            commit_sha=commit_sha,
        )

        if include_tool_plan:
            result.tool_plan = self.tool_manager.plan_tools(
                result,
                analysis_task=analysis_task,
            ).to_dict()

        if save_report:
            self.memory_store.save_discovery(result)
            self._write_reports(result, reports_dir=reports_dir)

        logger.info(
            "discovery_completed",
            repo=result.repo,
            total_files=result.total_files,
            profile=architecture.recommended_profile,
            tool_calls=len(tool_calls_log),
            model_used=model_used,
        )
        return result

    async def _run_ai_discovery_loop(
        self,
        *,
        repo: str,
        branch: str,
        description: str,
        file_paths: list[str],
        languages: list[Any],
        frameworks: list[Any],
        test_frameworks: list[Any],
        dependencies: list[Any],
        entry_points: list[EntryPointInfo],
        ci_configs: list[Any],
        architecture: Any,
        manifest_contents: dict[str, str],
    ) -> dict[str, Any]:
        """Run Gemini Function Calling loop over read-only repository inspection tools."""
        inspected_files: list[str] = []
        file_cache: dict[str, list[str]] = {
            path: content.splitlines() for path, content in manifest_contents.items()
        }
        overrides: dict[str, Any] = {}
        file_set = set(file_paths)

        async def _tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == "list_directory_files":
                directory = str(args.get("directory", "")).strip().strip("/")
                limit = min(max(int(args.get("limit", 40)), 1), 100)
                if not directory:
                    matches = [p for p in file_paths if "/" not in p]
                    if not matches:
                        matches = sorted({PurePosixPath(p).parts[0] + "/" for p in file_paths if "/" in p})
                else:
                    prefix = directory + "/"
                    matches = [p for p in file_paths if p.startswith(prefix)]
                return {
                    "directory": directory or "(root)",
                    "total_matches": len(matches),
                    "files": matches[:limit],
                    "truncated": len(matches) > limit,
                }

            if name == "search_repo_paths":
                query = str(args.get("query", "")).strip().lower()
                limit = min(max(int(args.get("limit", 30)), 1), 80)
                if not query:
                    return {"error": "Empty query"}
                matches = [p for p in file_paths if query in p.lower()]
                return {
                    "query": query,
                    "total_matches": len(matches),
                    "matches": matches[:limit],
                }

            if name == "read_repo_file":
                path = str(args.get("path", "")).strip()
                if not path:
                    return {"error": "Path is required"}
                if path not in file_set and path not in file_cache:
                    return {"error": f"Path not found in repository tree: {path}"}

                start_line = max(1, int(args.get("start_line", 1)))
                requested_end = int(args.get("end_line", start_line + 119))
                end_line = min(requested_end, start_line + 199)

                if path not in file_cache:
                    try:
                        raw = await self.github.get_raw_file(path, repo=repo, ref=branch)
                        file_cache[path] = raw[: settings.max_discovery_file_chars].splitlines()
                    except SpritesGatewayError as exc:
                        return {"error": f"Failed to read {path}: {exc}"}

                if path not in inspected_files:
                    inspected_files.append(path)

                lines = file_cache[path]
                s_idx = min(len(lines), start_line - 1)
                e_idx = min(len(lines), end_line)
                numbered = [f"L{idx + 1}: {lines[idx]}" for idx in range(s_idx, e_idx)]
                return {
                    "path": path,
                    "total_lines": len(lines),
                    "start_line": s_idx + 1 if lines else 0,
                    "end_line": e_idx,
                    "content": "\n".join(numbered),
                }

            if name == "confirm_discovery_finding":
                if args.get("recommended_profile"):
                    overrides["recommended_profile"] = str(args["recommended_profile"])
                if args.get("layout_type"):
                    overrides["layout_type"] = str(args["layout_type"])
                if isinstance(args.get("verified_entry_points"), list):
                    overrides["verified_entry_points"] = [str(p) for p in args["verified_entry_points"]]
                return {"status": "recorded", "overrides": overrides}

            return {"error": f"Unknown tool: {name}"}

        snapshot_context = {
            "repo": repo,
            "branch": branch,
            "description": description,
            "total_files": len(file_paths),
            "top_languages": [
                {"name": l.name, "files": l.file_count, "share_percent": l.share_percent}
                for l in languages[:6]
            ],
            "detected_frameworks": [f.name for f in frameworks],
            "detected_test_frameworks": [t.name for t in test_frameworks],
            "dependency_count": len(dependencies),
            "sample_dependencies": [f"{d.name} ({d.ecosystem})" for d in dependencies[:20]],
            "preliminary_entry_points": [{"path": e.path, "kind": e.kind} for e in entry_points[:12]],
            "ci_configs": [{"provider": c.provider, "path": c.file_path} for c in ci_configs],
            "preliminary_architecture": {
                "layout_type": architecture.layout_type,
                "recommended_profile": architecture.recommended_profile,
                "top_level_modules": architecture.top_level_modules,
            },
            "inspected_manifests": list(manifest_contents.keys()),
        }

        prompt = (
            "Perform read-only Project Discovery verification on this GitHub repository.\n\n"
            f"Deterministic Pre-Scan Summary:\n```json\n{json.dumps(snapshot_context, indent=2)}\n```\n\n"
            "Instructions:\n"
            "1. Explore at least 1-2 source directories (`list_directory_files` or `search_repo_paths`) "
            "and read 1-3 key files (`read_repo_file`) such as the main entry point, README, or core library module.\n"
            "2. Verify what the project actually does, confirm or refine the recommended profile/layout via "
            "`confirm_discovery_finding` if needed, and write a concise 4-6 bullet engineering architecture summary.\n"
            "3. Only cite file paths, symbols, and configurations you directly observed."
        )

        outcome = await self.gemini.execute_function_calling_loop(
            initial_prompt=prompt,
            tools=_build_discovery_tools(),
            tool_executor=_tool_executor,
            system_instruction=DISCOVERY_SYSTEM_INSTRUCTION,
            max_turns=settings.max_discovery_turns,
            max_tool_calls=settings.max_discovery_tool_calls,
        )

        return {
            "model_used": outcome.get("model_used", ""),
            "tool_calls_log": outcome.get("tool_calls_executed", []),
            "inspected_files": inspected_files,
            "notes": outcome.get("text", ""),
            "overrides": overrides,
        }

    @staticmethod
    def _write_reports(result: ProjectDiscoveryResult, reports_dir: str = "reports") -> tuple[Path, Path]:
        """Write JSON and Markdown discovery reports under reports_dir."""
        out_dir = Path(reports_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        slug = result.repo.replace("/", "__")

        json_path = out_dir / f"DISCOVERY_{slug}.json"
        md_path = out_dir / f"DISCOVERY_{slug}.md"

        json_path.write_text(json.dumps(result.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        md_path.write_text(result.to_markdown(), encoding="utf-8")
        return json_path, md_path
