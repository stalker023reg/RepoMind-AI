"""Selective dependency and configuration manifest parser."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import PurePosixPath
from typing import Any, Callable

from repomind.discovery.models import DependencyInfo, EntryPointInfo


def _normalize_pkg_name(raw_spec: str) -> tuple[str, str]:
    """Split 'httpx>=0.27.0,<1.0' or 'pytest[asyncio]>=8.0' into (name, spec)."""
    cleaned = raw_spec.strip().split(";")[0].strip()
    match = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]+\])?(.*)$", cleaned)
    if not match:
        return cleaned, ""
    return match.group(1), match.group(2).strip()


class DependencyDetector:
    """Parses fetched manifest files across ecosystems without running untrusted code."""

    # Ordered manifest file patterns to prioritize selective fetching
    PRIORITY_MANIFEST_PATTERNS: tuple[str, ...] = (
        "pyproject.toml",
        "requirements.txt",
        "requirements-dev.txt",
        "setup.cfg",
        "package.json",
        "tsconfig.json",
        "foundry.toml",
        "hardhat.config.ts",
        "hardhat.config.js",
        "go.mod",
        "Cargo.toml",
        "composer.json",
        "Gemfile",
        "pom.xml",
    )

    def select_manifests_to_fetch(self, file_paths: list[str], limit: int = 20) -> list[str]:
        """Select root and top-level manifest/CI/README files to fetch selectively."""
        selected: list[str] = []
        seen: set[str] = set()

        def _add(p: str) -> None:
            if p not in seen and len(selected) < limit:
                seen.add(p)
                selected.append(p)

        # 1. Root & workspace dependency manifests
        for target_name in self.PRIORITY_MANIFEST_PATTERNS:
            for p in file_paths:
                if PurePosixPath(p).name == target_name and p.count("/") <= 2:
                    _add(p)

        # 2. Root README / documentation & workflows (top few)
        for p in file_paths:
            low = p.lower()
            if low in ("readme.md", "readme.rst", "dockerfile", "docker-compose.yml", "fly.toml"):
                _add(p)
            elif low.startswith(".github/workflows/") and low.endswith((".yml", ".yaml")):
                _add(p)

        return selected

    def parse_manifest(
        self,
        file_path: str,
        content: str,
    ) -> tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]:
        """
        Dispatch manifest parsing by filename.

        Returns:
            (dependencies, entry_points, metadata)
        """
        fname = PurePosixPath(file_path).name
        parsers: dict[str, Callable[[str, str], tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]]] = {
            "pyproject.toml": self._parse_pyproject,
            "package.json": self._parse_package_json,
            "tsconfig.json": self._parse_tsconfig,
            "foundry.toml": self._parse_foundry_toml,
            "go.mod": self._parse_go_mod,
            "Cargo.toml": self._parse_cargo_toml,
        }

        if fname in parsers:
            return parsers[fname](file_path, content)
        if fname.startswith("requirements") and fname.endswith(".txt"):
            return self._parse_requirements_txt(file_path, content)
        return [], [], {}

    @staticmethod
    def _parse_pyproject(
        file_path: str, content: str
    ) -> tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]:
        deps: list[DependencyInfo] = []
        entries: list[EntryPointInfo] = []
        meta: dict[str, Any] = {}
        try:
            data = tomllib.loads(content)
        except tomllib.TOMLDecodeError:
            return deps, entries, {"pyproject_parse_error": "invalid_toml"}
        if not isinstance(data, dict):
            return deps, entries, {"pyproject_parse_error": "invalid_shape"}

        project = data.get("project", {})
        if isinstance(project, dict):
            meta["python_requires"] = project.get("requires-python")
            for raw in project.get("dependencies", []) or []:
                if isinstance(raw, str):
                    name, spec = _normalize_pkg_name(raw)
                    deps.append(DependencyInfo(name=name, specifier=spec, ecosystem="python", group="runtime", source_file=file_path))

            opt = project.get("optional-dependencies", {}) or {}
            if isinstance(opt, dict):
                for grp, items in opt.items():
                    if isinstance(items, list):
                        for raw in items:
                            if isinstance(raw, str):
                                name, spec = _normalize_pkg_name(raw)
                                deps.append(DependencyInfo(name=name, specifier=spec, ecosystem="python", group=grp, source_file=file_path))

            scripts = project.get("scripts", {}) or {}
            if isinstance(scripts, dict):
                for cmd_name, target in scripts.items():
                    entries.append(EntryPointInfo(path=str(target), kind="cli_script", evidence=f"[project.scripts] {cmd_name} in {file_path}"))

        # Poetry support
        poetry = data.get("tool", {}).get("poetry", {})
        if isinstance(poetry, dict):
            for name, val in (poetry.get("dependencies", {}) or {}).items():
                if name.lower() != "python":
                    deps.append(DependencyInfo(name=name, specifier=str(val), ecosystem="python", group="runtime", source_file=file_path))
            for name, val in (poetry.get("dev-dependencies", {}) or {}).items():
                deps.append(DependencyInfo(name=name, specifier=str(val), ecosystem="python", group="dev", source_file=file_path))

        tool_section = data.get("tool", {})
        if isinstance(tool_section, dict):
            meta["python_tools"] = sorted(tool_section.keys())

        return deps, entries, meta

    @staticmethod
    def _parse_requirements_txt(
        file_path: str, content: str
    ) -> tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]:
        deps: list[DependencyInfo] = []
        group = "dev" if "dev" in file_path.lower() or "test" in file_path.lower() else "runtime"
        for line in content.splitlines():
            clean = line.strip().split("#")[0].strip()
            if not clean or clean.startswith(("-", "--")):
                continue
            name, spec = _normalize_pkg_name(clean)
            if name:
                deps.append(DependencyInfo(name=name, specifier=spec, ecosystem="python", group=group, source_file=file_path))
        return deps, [], {}

    @staticmethod
    def _parse_package_json(
        file_path: str, content: str
    ) -> tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]:
        deps: list[DependencyInfo] = []
        entries: list[EntryPointInfo] = []
        meta: dict[str, Any] = {}
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            return deps, entries, {"package_json_parse_error": "invalid_json"}
        if not isinstance(data, dict):
            return deps, entries, {"package_json_parse_error": "invalid_shape"}

        for grp_key, grp_label in (
            ("dependencies", "runtime"),
            ("devDependencies", "dev"),
            ("peerDependencies", "peer"),
        ):
            block = data.get(grp_key, {})
            if isinstance(block, dict):
                for name, spec in block.items():
                    deps.append(DependencyInfo(name=name, specifier=str(spec), ecosystem="node", group=grp_label, source_file=file_path))

        if isinstance(data.get("main"), str):
            entries.append(EntryPointInfo(path=data["main"], kind="library_root", evidence=f"package.json main ({file_path})"))
        if isinstance(data.get("bin"), dict):
            for cmd, target in data["bin"].items():
                entries.append(EntryPointInfo(path=str(target), kind="cli_script", evidence=f"package.json bin.{cmd} ({file_path})"))
        elif isinstance(data.get("bin"), str):
            entries.append(EntryPointInfo(path=data["bin"], kind="cli_script", evidence=f"package.json bin ({file_path})"))

        scripts = data.get("scripts", {})
        if isinstance(scripts, dict):
            meta["npm_scripts"] = scripts
        if "workspaces" in data:
            meta["npm_workspaces"] = data["workspaces"]
        return deps, entries, meta

    @staticmethod
    def _parse_tsconfig(
        file_path: str, content: str
    ) -> tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]:
        # Strip JS comments carefully before JSON parse where possible
        stripped = re.sub(r"//.*?$", "", content, flags=re.MULTILINE)
        stripped = re.sub(r"/\*.*?\*/", "", stripped, flags=re.DOTALL)
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            return [], [], {"tsconfig_present": True, "tsconfig_parse_error": "invalid_json"}
        if not isinstance(data, dict):
            return [], [], {"tsconfig_present": True, "tsconfig_parse_error": "invalid_shape"}
        return [], [], {"tsconfig": data.get("compilerOptions", {})}

    @staticmethod
    def _parse_foundry_toml(
        file_path: str, content: str
    ) -> tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]:
        deps = [DependencyInfo(name="foundry", specifier="profile", ecosystem="solidity", group="dev", source_file=file_path)]
        meta: dict[str, Any] = {}
        try:
            data = tomllib.loads(content)
        except tomllib.TOMLDecodeError:
            meta["foundry_profile_parse_error"] = "invalid_toml"
        else:
            if isinstance(data, dict):
                meta["foundry_profile"] = data.get("profile", {})
            else:
                meta["foundry_profile_parse_error"] = "invalid_shape"
        return deps, [], meta

    @staticmethod
    def _parse_go_mod(
        file_path: str, content: str
    ) -> tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]:
        deps: list[DependencyInfo] = []
        meta: dict[str, Any] = {}
        in_require = False
        for line in content.splitlines():
            clean = line.strip()
            if clean.startswith("module "):
                meta["go_module"] = clean.split(maxsplit=1)[1]
            elif clean.startswith("go "):
                meta["go_version"] = clean.split(maxsplit=1)[1]
            elif clean.startswith("require ("):
                in_require = True
            elif clean == ")" and in_require:
                in_require = False
            elif clean.startswith("require ") or in_require:
                parts = clean.removeprefix("require ").split()
                if len(parts) >= 2 and not parts[0].startswith("//"):
                    deps.append(DependencyInfo(name=parts[0], specifier=parts[1], ecosystem="go", group="runtime", source_file=file_path))
        return deps, [], meta

    @staticmethod
    def _parse_cargo_toml(
        file_path: str, content: str
    ) -> tuple[list[DependencyInfo], list[EntryPointInfo], dict[str, Any]]:
        deps: list[DependencyInfo] = []
        meta: dict[str, Any] = {}
        try:
            data = tomllib.loads(content)
        except tomllib.TOMLDecodeError:
            return deps, [], {"cargo_parse_error": "invalid_toml"}
        if not isinstance(data, dict):
            return deps, [], {"cargo_parse_error": "invalid_shape"}
        for grp_key, grp_label in (("dependencies", "runtime"), ("dev-dependencies", "dev")):
            block = data.get(grp_key, {})
            if isinstance(block, dict):
                for name, val in block.items():
                    spec = val.get("version", "") if isinstance(val, dict) else str(val)
                    deps.append(DependencyInfo(name=name, specifier=spec, ecosystem="rust", group=grp_label, source_file=file_path))
        if "workspace" in data:
            meta["cargo_workspace"] = data["workspace"]
        return deps, [], meta
