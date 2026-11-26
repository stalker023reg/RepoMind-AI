"""Extensible framework, test runner, and tooling detector."""

from __future__ import annotations

from repomind.discovery.models import DependencyInfo, FrameworkMatch

# Rule table: (dependency_name_lower, display_name, category)
DEPENDENCY_FRAMEWORK_RULES: list[tuple[str, str, str]] = [
    # Python frameworks & tooling
    ("fastapi", "FastAPI", "web_framework"),
    ("django", "Django", "web_framework"),
    ("flask", "Flask", "web_framework"),
    ("aiohttp", "aiohttp", "web_framework"),
    ("pydantic", "Pydantic", "data_validation"),
    ("sqlalchemy", "SQLAlchemy", "orm_data"),
    ("alembic", "Alembic", "orm_data"),
    ("click", "Click", "cli"),
    ("typer", "Typer", "cli"),
    ("httpx", "HTTPX", "http_client"),
    ("python-telegram-bot", "python-telegram-bot", "bot_framework"),
    ("pytest", "Pytest", "test_framework"),
    ("pytest-asyncio", "pytest-asyncio", "test_framework"),
    ("ruff", "Ruff", "linter_static_analysis"),
    ("mypy", "Mypy", "linter_static_analysis"),
    ("bandit", "Bandit", "security_tool"),
    # TypeScript / JS frameworks & tooling
    ("next", "Next.js", "web_framework"),
    ("react", "React", "ui_framework"),
    ("vue", "Vue", "ui_framework"),
    ("hono", "Hono", "web_framework"),
    ("express", "Express", "web_framework"),
    ("@nestjs/core", "NestJS", "web_framework"),
    ("zod", "Zod", "data_validation"),
    ("typescript", "TypeScript Compiler (tsc)", "compiler"),
    ("vitest", "Vitest", "test_framework"),
    ("jest", "Jest", "test_framework"),
    ("mocha", "Mocha", "test_framework"),
    ("eslint", "ESLint", "linter_static_analysis"),
    ("prettier", "Prettier", "formatter"),
    # Solidity / Web3
    ("hardhat", "Hardhat", "smart_contract"),
    ("@nomicfoundation/hardhat-toolbox", "Hardhat Toolbox", "smart_contract"),
    ("foundry", "Foundry (Forge/Cast)", "smart_contract"),
    ("@openzeppelin/contracts", "OpenZeppelin Contracts", "smart_contract"),
    ("ethers", "ethers.js", "web3_sdk"),
    ("viem", "viem", "web3_sdk"),
    ("slither-analyzer", "Slither", "security_tool"),
    # Rust / Go
    ("axum", "Axum", "web_framework"),
    ("tokio", "Tokio", "async_runtime"),
    ("serde", "Serde", "serialization"),
    ("github.com/gin-gonic/gin", "Gin", "web_framework"),
    ("github.com/stretchr/testify", "Testify", "test_framework"),
]


class FrameworkDetector:
    """Detects frameworks, test runners, and static tools from manifests and tree markers."""

    def detect(
        self,
        dependencies: list[DependencyInfo],
        file_paths: list[str],
        manifest_meta: dict[str, dict],
    ) -> tuple[list[FrameworkMatch], list[FrameworkMatch]]:
        """
        Identify frameworks and test frameworks from parsed dependencies & tree files.

        Returns:
            (frameworks, test_frameworks)
        """
        frameworks: dict[str, FrameworkMatch] = {}
        test_frameworks: dict[str, FrameworkMatch] = {}

        dep_by_lower: dict[str, DependencyInfo] = {}
        for d in dependencies:
            dep_by_lower.setdefault(d.name.lower(), d)

        for dep_key, display_name, category in DEPENDENCY_FRAMEWORK_RULES:
            if dep_key in dep_by_lower:
                dep = dep_by_lower[dep_key]
                match = FrameworkMatch(
                    name=display_name,
                    category=category,
                    confidence="CONFIRMED",
                    evidence=f"Dependency '{dep.name}' in {dep.source_file}",
                )
                if category == "test_framework":
                    test_frameworks[display_name] = match
                else:
                    frameworks[display_name] = match

        # Tree / metadata marker checks
        paths_lower = [p.lower() for p in file_paths]
        if any(p.endswith("foundry.toml") for p in paths_lower):
            frameworks.setdefault(
                "Foundry (Forge/Cast)",
                FrameworkMatch(
                    name="Foundry (Forge/Cast)",
                    category="smart_contract",
                    confidence="CONFIRMED",
                    evidence="foundry.toml present",
                ),
            )
            if any(p.endswith(".t.sol") for p in paths_lower):
                test_frameworks.setdefault(
                    "Forge Test (Solidity)",
                    FrameworkMatch(
                        name="Forge Test (Solidity)",
                        category="test_framework",
                        confidence="CONFIRMED",
                        evidence="Found *.t.sol test contracts with foundry.toml",
                    ),
                )

        if any(p.endswith("go.mod") for p in paths_lower) and any(p.endswith("_test.go") for p in paths_lower):
            test_frameworks.setdefault(
                "go test",
                FrameworkMatch(
                    name="go test",
                    category="test_framework",
                    confidence="CONFIRMED",
                    evidence="Found *_test.go files",
                ),
            )

        if any(p.endswith("cargo.toml") for p in paths_lower) and any("/tests/" in f"/{p}" or p.endswith("_test.rs") for p in paths_lower):
            test_frameworks.setdefault(
                "cargo test",
                FrameworkMatch(
                    name="cargo test",
                    category="test_framework",
                    confidence="CONFIRMED",
                    evidence="Found Rust test modules",
                ),
            )

        # Check pyproject [tool.*] sections
        for m_meta in manifest_meta.values():
            py_tools = m_meta.get("python_tools", [])
            if "pytest" in py_tools and "Pytest" not in test_frameworks:
                test_frameworks["Pytest"] = FrameworkMatch(
                    name="Pytest",
                    category="test_framework",
                    confidence="CONFIRMED",
                    evidence="[tool.pytest*] section in pyproject.toml",
                )
            if "ruff" in py_tools and "Ruff" not in frameworks:
                frameworks["Ruff"] = FrameworkMatch(
                    name="Ruff",
                    category="linter_static_analysis",
                    confidence="CONFIRMED",
                    evidence="[tool.ruff] section in pyproject.toml",
                )
            if "mypy" in py_tools and "Mypy" not in frameworks:
                frameworks["Mypy"] = FrameworkMatch(
                    name="Mypy",
                    category="linter_static_analysis",
                    confidence="CONFIRMED",
                    evidence="[tool.mypy] section in pyproject.toml",
                )

        # Check npm scripts for test runners
        for fpath, m_meta in manifest_meta.items():
            scripts = m_meta.get("npm_scripts", {})
            if isinstance(scripts, dict):
                test_cmd = str(scripts.get("test", "")).lower()
                if "vitest" in test_cmd and "Vitest" not in test_frameworks:
                    test_frameworks["Vitest"] = FrameworkMatch(
                        name="Vitest", category="test_framework", confidence="CONFIRMED",
                        evidence=f"scripts.test in {fpath}",
                    )
                elif "jest" in test_cmd and "Jest" not in test_frameworks:
                    test_frameworks["Jest"] = FrameworkMatch(
                        name="Jest", category="test_framework", confidence="CONFIRMED",
                        evidence=f"scripts.test in {fpath}",
                    )

        return list(frameworks.values()), list(test_frameworks.values())
