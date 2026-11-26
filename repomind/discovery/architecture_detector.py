"""Preliminary architecture, CI/CD, and entry-point detector."""

from __future__ import annotations

from collections import Counter
from pathlib import PurePosixPath
from typing import Any

from repomind.discovery.models import (
    ArchitectureSummary,
    CIConfigInfo,
    EntryPointInfo,
    FrameworkMatch,
    LanguageStat,
)


class ArchitectureDetector:
    """Infers CI/CD configs, executable/contract entry points, and repo layout."""

    def detect_ci_configs(self, file_paths: list[str], manifest_contents: dict[str, str] | None = None) -> list[CIConfigInfo]:
        """Identify CI workflows, Dockerfiles, and deployment configs from the tree."""
        configs: list[CIConfigInfo] = []
        manifest_contents = manifest_contents or {}

        for path in file_paths:
            low = path.lower()
            name = PurePosixPath(path).name.lower()

            if low.startswith(".github/workflows/") and name.endswith((".yml", ".yaml")):
                summary = ""
                raw = manifest_contents.get(path, "")
                if raw:
                    jobs_hint = [line.strip() for line in raw.splitlines() if line.strip().startswith("runs-on:")]
                    summary = f"{len(jobs_hint)} job(s)" if jobs_hint else "GitHub Actions workflow"
                configs.append(CIConfigInfo(provider="GitHub Actions", file_path=path, summary=summary or "Workflow"))
            elif name == ".gitlab-ci.yml":
                configs.append(CIConfigInfo(provider="GitLab CI", file_path=path, summary="Pipeline configuration"))
            elif low == ".circleci/config.yml":
                configs.append(CIConfigInfo(provider="CircleCI", file_path=path, summary="CircleCI config"))
            elif name == "dockerfile" or name.startswith("dockerfile."):
                configs.append(CIConfigInfo(provider="Docker", file_path=path, summary="Container image definition"))
            elif name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
                configs.append(CIConfigInfo(provider="Docker Compose", file_path=path, summary="Multi-container orchestration"))
            elif name == "fly.toml":
                configs.append(CIConfigInfo(provider="Fly.io", file_path=path, summary="Fly.io app deployment"))

        return configs

    def detect_entry_points(
        self,
        file_paths: list[str],
        manifest_entry_points: list[EntryPointInfo],
        ci_configs: list[CIConfigInfo],
    ) -> list[EntryPointInfo]:
        """Combine manifest entry points with canonical file-tree entry-point patterns."""
        entries: dict[tuple[str, str], EntryPointInfo] = {}
        for ep in manifest_entry_points:
            entries[(ep.path, ep.kind)] = ep

        common_app_names = {
            "main.py",
            "app.py",
            "cli.py",
            "__main__.py",
            "manage.py",
            "index.ts",
            "index.js",
            "main.ts",
            "app.ts",
            "server.ts",
            "main.go",
            "main.rs",
            "lib.rs",
        }

        for path in file_paths:
            p = PurePosixPath(path)
            name = p.name.lower()
            parts_low = [part.lower() for part in p.parts]

            if name in common_app_names and len(p.parts) <= 4:
                kind = "cli_script" if name in ("cli.py", "__main__.py") else (
                    "library_root" if name in ("lib.rs", "index.ts", "index.js") and "src" in parts_low else "app_entry"
                )
                entries.setdefault(
                    (path, kind),
                    EntryPointInfo(path=path, kind=kind, evidence=f"Canonical entry filename '{p.name}'"),
                )
            elif name.endswith(".sol") and (
                parts_low[0] in ("src", "contracts")
                and "test" not in parts_low
                and "interfaces" not in parts_low
                and not name.startswith("i")
            ):
                entries.setdefault(
                    (path, "smart_contract"),
                    EntryPointInfo(path=path, kind="smart_contract", evidence="Primary Solidity contract in src/contracts"),
                )

        for ci in ci_configs:
            if ci.provider == "GitHub Actions":
                entries.setdefault(
                    (ci.file_path, "workflow"),
                    EntryPointInfo(path=ci.file_path, kind="workflow", evidence="CI automation workflow"),
                )

        return list(entries.values())

    def detect_architecture(
        self,
        file_paths: list[str],
        languages: list[LanguageStat],
        frameworks: list[FrameworkMatch],
        test_frameworks: list[FrameworkMatch],
        entry_points: list[EntryPointInfo],
        ci_configs: list[CIConfigInfo],
        manifest_meta: dict[str, Any],
    ) -> ArchitectureSummary:
        """Summarize layout type, top-level modules, and recommended analysis profile."""
        top_counter: Counter[str] = Counter()
        has_tests = bool(test_frameworks)

        for path in file_paths:
            parts = PurePosixPath(path).parts
            top = parts[0] if len(parts) > 1 else "(root)"
            top_counter[top] += 1
            low_parts = {part.lower() for part in parts}
            if low_parts & {"test", "tests", "__tests__", "spec", "specs"}:
                has_tests = True

        # Detect monorepo / workspace vs single package vs smart contract suite
        has_workspace = any(
            isinstance(meta, dict)
            and bool(meta.get("has_workspaces") or meta.get("npm_workspaces") or meta.get("cargo_workspace"))
            for meta in manifest_meta.values()
        )
        package_manifests = [
            p for p in file_paths
            if PurePosixPath(p).name in ("pyproject.toml", "package.json", "Cargo.toml", "go.mod", "foundry.toml")
        ]
        top_names = set(top_counter.keys())
        fw_categories = {fw.category for fw in frameworks}

        if has_workspace or "packages" in top_names or "apps" in top_names or len(package_manifests) >= 3:
            layout_type = "monorepo"
        elif "smart_contract" in fw_categories or any(l.name == "Solidity" for l in languages[:2]):
            layout_type = "smart_contract_suite"
        elif "services" in top_names or sum(1 for c in ci_configs if c.provider.startswith("Docker")) >= 2:
            layout_type = "multi_service"
        elif file_paths:
            layout_type = "single_package"
        else:
            layout_type = "unknown"

        recommended_profile = self._recommend_profile(languages, frameworks)
        has_ci = any(c.provider in ("GitHub Actions", "GitLab CI", "CircleCI") for c in ci_configs)
        has_docker = any(c.provider in ("Docker", "Docker Compose") for c in ci_configs)

        sorted_modules = dict(top_counter.most_common(15))
        return ArchitectureSummary(
            layout_type=layout_type,
            recommended_profile=recommended_profile,
            top_level_modules=sorted_modules,
            has_tests=has_tests,
            has_ci=has_ci,
            has_docker=has_docker,
        )

    @staticmethod
    def _recommend_profile(languages: list[LanguageStat], frameworks: list[FrameworkMatch]) -> str:
        """Select primary analysis profile; remains extensible via generic fallback."""
        if not languages:
            return "generic"
        lang_names = [lang.name for lang in languages[:3]]
        fw_names = {fw.name for fw in frameworks}

        if "Foundry (Forge/Cast)" in fw_names or "Hardhat" in fw_names or lang_names[0] == "Solidity":
            return "solidity"
        if lang_names[0] in ("TypeScript", "JavaScript"):
            return "typescript"
        if lang_names[0] == "Python":
            return "python"
        if lang_names[0] == "Go":
            return "go"
        if lang_names[0] == "Rust":
            return "rust"
        return "generic"
