"""Extensible catalog of development, testing, linting, and security tools."""

from __future__ import annotations

from typing import Sequence

from repomind.tools.models import (
    DetectionRule,
    InstallationSpec,
    ResourceRequirements,
    ToolDefinition,
    VersionStrategy,
)


def build_default_tools() -> list[ToolDefinition]:
    """Build the initial structured Stage B catalog covering Python, TS/JS, Solidity, and General tools."""
    return [
        # --- Python ---
        ToolDefinition(
            tool_id="python.pytest",
            name="Pytest",
            category="test_runner",
            supported_languages=("Python",),
            supported_profiles=("python",),
            detection_rules=DetectionRule(
                dependency_names=("pytest", "pytest-asyncio", "pytest-cov"),
                framework_names=("Pytest",),
                manifest_filenames=("pytest.ini", "conftest.py"),
                languages=("Python",),
            ),
            installation=InstallationSpec(
                package_manager="pip",
                package_name="pytest",
                install_command_template="pip install pytest",
                source_url="https://docs.pytest.org/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="pytest",
                version_args=("--version",),
                parse_regex=r"pytest\s+([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="junit_xml",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=256,
                estimated_disk_mb=40,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("pytest", "-q"),
            default_priority=10,
            safety_notes="Executes repository test code; strictly requires Stage C sandbox.",
        ),
        ToolDefinition(
            tool_id="python.ruff",
            name="Ruff",
            category="linter",
            supported_languages=("Python",),
            supported_profiles=("python",),
            detection_rules=DetectionRule(
                dependency_names=("ruff",),
                framework_names=("Ruff",),
                manifest_filenames=("ruff.toml", ".ruff.toml"),
                languages=("Python",),
            ),
            installation=InstallationSpec(
                package_manager="pip",
                package_name="ruff",
                install_command_template="pip install ruff",
                source_url="https://docs.astral.sh/ruff/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="ruff",
                version_args=("--version",),
                parse_regex=r"ruff\s+([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=128,
                estimated_disk_mb=35,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("ruff", "check", "--output-format=json", "."),
            default_priority=20,
            safety_notes="Reads untrusted repository files and pyproject/ruff config.",
        ),
        ToolDefinition(
            tool_id="python.mypy",
            name="Mypy",
            category="type_checker",
            supported_languages=("Python",),
            supported_profiles=("python",),
            detection_rules=DetectionRule(
                dependency_names=("mypy",),
                framework_names=("Mypy",),
                manifest_filenames=("mypy.ini", ".mypy.ini"),
                languages=("Python",),
            ),
            installation=InstallationSpec(
                package_manager="pip",
                package_name="mypy",
                install_command_template="pip install mypy",
                source_url="https://mypy-lang.org/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="mypy",
                version_args=("--version",),
                parse_regex=r"mypy\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="text",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=384,
                estimated_disk_mb=60,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("mypy", "--no-error-summary", "."),
            default_priority=30,
            safety_notes="Static type analysis; plugins in mypy config can load Python modules.",
        ),
        ToolDefinition(
            tool_id="python.bandit",
            name="Bandit",
            category="security_scanner",
            supported_languages=("Python",),
            supported_profiles=("python",),
            detection_rules=DetectionRule(
                dependency_names=("bandit",),
                framework_names=("Bandit",),
                manifest_filenames=(".bandit", "bandit.yaml"),
                languages=("Python",),
            ),
            installation=InstallationSpec(
                package_manager="pip",
                package_name="bandit",
                install_command_template="pip install bandit",
                source_url="https://bandit.readthedocs.io/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="bandit",
                version_args=("--version",),
                parse_regex=r"bandit\s+([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=192,
                estimated_disk_mb=30,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("bandit", "-r", ".", "-f", "json"),
            default_priority=25,
            safety_notes="Parses Python AST from untrusted source trees.",
        ),
        # --- TypeScript / JavaScript ---
        ToolDefinition(
            tool_id="ts.tsc",
            name="TypeScript Compiler (tsc)",
            category="compiler",
            supported_languages=("TypeScript",),
            supported_profiles=("typescript",),
            detection_rules=DetectionRule(
                dependency_names=("typescript",),
                framework_names=("TypeScript Compiler (tsc)",),
                manifest_filenames=("tsconfig.json",),
                languages=("TypeScript",),
            ),
            installation=InstallationSpec(
                package_manager="npm",
                package_name="typescript",
                install_command_template="npm install --save-dev typescript",
                source_url="https://www.typescriptlang.org/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="tsc",
                version_args=("--version",),
                parse_regex=r"Version\s+([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="text",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=512,
                estimated_disk_mb=80,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("tsc", "--noEmit"),
            default_priority=15,
            safety_notes="Type-checking requires isolated workspace and node_modules.",
        ),
        ToolDefinition(
            tool_id="ts.vitest",
            name="Vitest",
            category="test_runner",
            supported_languages=("TypeScript", "JavaScript"),
            supported_profiles=("typescript",),
            detection_rules=DetectionRule(
                dependency_names=("vitest",),
                framework_names=("Vitest",),
                manifest_filenames=("vitest.config.ts", "vitest.config.js", "vitest.config.mts"),
                require_explicit_signal=True,
            ),
            installation=InstallationSpec(
                package_manager="npm",
                package_name="vitest",
                install_command_template="npm install --save-dev vitest",
                source_url="https://vitest.dev/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="vitest",
                version_args=("--version",),
                parse_regex=r"vitest/([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=512,
                estimated_disk_mb=150,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("vitest", "run", "--reporter=json"),
            default_priority=10,
            safety_notes="Executes TypeScript/JS repository code; strictly requires Stage C sandbox.",
        ),
        ToolDefinition(
            tool_id="ts.jest",
            name="Jest",
            category="test_runner",
            supported_languages=("TypeScript", "JavaScript"),
            supported_profiles=("typescript",),
            detection_rules=DetectionRule(
                dependency_names=("jest", "ts-jest"),
                framework_names=("Jest",),
                manifest_filenames=("jest.config.js", "jest.config.ts", "jest.config.mjs"),
                require_explicit_signal=True,
            ),
            installation=InstallationSpec(
                package_manager="npm",
                package_name="jest",
                install_command_template="npm install --save-dev jest",
                source_url="https://jestjs.io/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="jest",
                version_args=("--version",),
                parse_regex=r"([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=512,
                estimated_disk_mb=150,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("jest", "--json"),
            default_priority=12,
            safety_notes="Executes TypeScript/JS repository code; strictly requires Stage C sandbox.",
        ),
        ToolDefinition(
            tool_id="ts.eslint",
            name="ESLint",
            category="linter",
            supported_languages=("TypeScript", "JavaScript"),
            supported_profiles=("typescript",),
            detection_rules=DetectionRule(
                dependency_names=("eslint", "@typescript-eslint/parser", "@typescript-eslint/eslint-plugin"),
                framework_names=("ESLint",),
                manifest_filenames=("eslint.config.js", "eslint.config.mjs", ".eslintrc.json"),
                languages=("TypeScript", "JavaScript"),
            ),
            installation=InstallationSpec(
                package_manager="npm",
                package_name="eslint",
                install_command_template="npm install --save-dev eslint",
                source_url="https://eslint.org/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="eslint",
                version_args=("--version",),
                parse_regex=r"v?([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=384,
                estimated_disk_mb=90,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("eslint", "--format", "json", "."),
            default_priority=22,
            safety_notes="ESLint configs/plugins execute JS modules; requires Stage C sandbox.",
        ),
        ToolDefinition(
            tool_id="ts.prettier",
            name="Prettier",
            category="formatter",
            supported_languages=("TypeScript", "JavaScript"),
            supported_profiles=("typescript",),
            detection_rules=DetectionRule(
                dependency_names=("prettier",),
                framework_names=("Prettier",),
                manifest_filenames=(".prettierrc", ".prettierrc.json", "prettier.config.js"),
            ),
            installation=InstallationSpec(
                package_manager="npm",
                package_name="prettier",
                install_command_template="npm install --save-dev prettier",
                source_url="https://prettier.io/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="prettier",
                version_args=("--version",),
                parse_regex=r"([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="text",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=256,
                estimated_disk_mb=50,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("prettier", "--check", "."),
            default_priority=45,
            safety_notes="JS-based prettier config files can execute code; run inside sandbox.",
        ),
        # --- Solidity ---
        ToolDefinition(
            tool_id="solidity.forge",
            name="Forge (Foundry)",
            category="test_runner",
            supported_languages=("Solidity",),
            supported_profiles=("solidity",),
            detection_rules=DetectionRule(
                dependency_names=("foundry",),
                framework_names=("Foundry (Forge/Cast)", "Forge Test (Solidity)"),
                manifest_filenames=("foundry.toml",),
                languages=("Solidity",),
            ),
            installation=InstallationSpec(
                package_manager="foundryup",
                package_name="foundry",
                install_command_template=None,
                source_url="https://book.getfoundry.sh/getting-started/installation",
                verification_status="UNVERIFIED_OS_SPECIFIC",
                notes="Foundry installation uses foundryup shell installer; Stage B avoids auto-installing remote scripts.",
            ),
            version_strategy=VersionStrategy(
                executable="forge",
                version_args=("--version",),
                parse_regex=r"forge\s+(?:Version:\s*)?([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=512,
                estimated_disk_mb=120,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("forge", "test", "--json"),
            default_priority=10,
            safety_notes="Compiles and executes EVM tests and FFI cheatcodes if enabled; strictly sandboxed.",
        ),
        ToolDefinition(
            tool_id="solidity.solc",
            name="Solidity Compiler (solc)",
            category="compiler",
            supported_languages=("Solidity",),
            supported_profiles=("solidity",),
            detection_rules=DetectionRule(
                dependency_names=("solc", "foundry", "hardhat"),
                framework_names=("Foundry (Forge/Cast)", "Hardhat"),
                manifest_filenames=("foundry.toml", "hardhat.config.ts", "hardhat.config.js"),
                languages=("Solidity",),
            ),
            installation=InstallationSpec(
                package_manager="manual",
                package_name="solc",
                install_command_template=None,
                source_url="https://docs.soliditylang.org/en/latest/installing-solidity.html",
                verification_status="UNVERIFIED_OS_SPECIFIC",
                notes="Multiple compiler versions often managed per-project by solc-select or Foundry.",
            ),
            version_strategy=VersionStrategy(
                executable="solc",
                version_args=("--version",),
                parse_regex=r"Version:\s*([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=256,
                estimated_disk_mb=50,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("solc", "--version"),
            default_priority=35,
            safety_notes="Compiler invocation on untrusted contracts belongs inside Stage C sandbox.",
        ),
        ToolDefinition(
            tool_id="solidity.slither",
            name="Slither",
            category="security_scanner",
            supported_languages=("Solidity",),
            supported_profiles=("solidity",),
            detection_rules=DetectionRule(
                dependency_names=("slither-analyzer",),
                framework_names=("Slither", "Foundry (Forge/Cast)", "Hardhat"),
                manifest_filenames=("foundry.toml", "hardhat.config.ts", "slither.config.json"),
                languages=("Solidity",),
            ),
            installation=InstallationSpec(
                package_manager="pip",
                package_name="slither-analyzer",
                install_command_template="pip install slither-analyzer",
                source_url="https://github.com/crytic/slither",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="slither",
                version_args=("--version",),
                parse_regex=r"([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=512,
                estimated_disk_mb=100,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("slither", ".", "--json", "-"),
            default_priority=18,
            safety_notes="Invokes solc/crytic-compile over untrusted contracts; requires Stage C sandbox.",
        ),
        # --- General / Cross-Profile ---
        ToolDefinition(
            tool_id="general.git",
            name="Git",
            category="vcs",
            supported_languages=("*",),
            supported_profiles=("*",),
            detection_rules=DetectionRule(always_relevant=True),
            installation=InstallationSpec(
                package_manager="manual",
                package_name="git",
                install_command_template=None,
                source_url="https://git-scm.com/downloads",
                verification_status="UNVERIFIED_OS_SPECIFIC",
                notes="System VCS binary provided by OS package manager or preinstalled image.",
            ),
            version_strategy=VersionStrategy(
                executable="git",
                version_args=("--version",),
                parse_regex=r"git version\s+([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="text",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=64,
                estimated_disk_mb=40,
                requires_network_for_install=False,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("git", "status", "--short"),
            default_priority=5,
            safety_notes="Cloning/checkout of untrusted repos (hooks, filters) must run in isolated workspace.",
        ),
        ToolDefinition(
            tool_id="general.semgrep",
            name="Semgrep",
            category="security_scanner",
            supported_languages=("Python", "TypeScript", "JavaScript", "Solidity", "Go", "Rust", "Java"),
            supported_profiles=("python", "typescript", "solidity", "go", "rust", "java", "generic"),
            detection_rules=DetectionRule(
                manifest_filenames=(".semgrep.yml", ".semgrep.yaml"),
                languages=("Python", "TypeScript", "JavaScript", "Solidity", "Go", "Rust", "Java"),
                always_relevant=True,
            ),
            installation=InstallationSpec(
                package_manager="pip",
                package_name="semgrep",
                install_command_template="pip install semgrep",
                source_url="https://semgrep.dev/docs/getting-started/",
                verification_status="VERIFIED_STANDARD",
            ),
            version_strategy=VersionStrategy(
                executable="semgrep",
                version_args=("--version",),
                parse_regex=r"([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin"),
            requires_sandbox=True,
            expected_output_format="sarif",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=512,
                estimated_disk_mb=180,
                metadata_status="ESTIMATED",
            ),
            planned_command_template=("semgrep", "scan", "--config", "auto", "--json"),
            default_priority=32,
            safety_notes="Native Windows unsupported without WSL; static rule scan should run isolated.",
        ),
        ToolDefinition(
            tool_id="general.trivy",
            name="Trivy",
            category="security_scanner",
            supported_languages=("*",),
            supported_profiles=("*",),
            detection_rules=DetectionRule(
                manifest_filenames=("Dockerfile", "docker-compose.yml", "package.json", "pyproject.toml", "go.mod", "Cargo.toml"),
                always_relevant=True,
            ),
            installation=InstallationSpec(
                package_manager="manual",
                package_name="trivy",
                install_command_template=None,
                source_url="https://aquasecurity.github.io/trivy/latest/getting-started/installation/",
                verification_status="UNVERIFIED_OS_SPECIFIC",
                notes="OS/arch-specific binary release from Aqua Security.",
            ),
            version_strategy=VersionStrategy(
                executable="trivy",
                version_args=("--version",),
                parse_regex=r"Version:\s*([0-9]+\.[0-9]+\.[0-9]+)",
            ),
            supported_os=("linux", "darwin", "windows"),
            requires_sandbox=True,
            expected_output_format="json",
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=None,
                estimated_disk_mb=None,
                metadata_status="UNKNOWN",
            ),
            planned_command_template=("trivy", "fs", "--format", "json", "."),
            default_priority=38,
            safety_notes="RAM/disk footprint depends on vulnerability DB cache (UNKNOWN fixed cap; optional recommendation only).",
        ),
    ]


class ToolCatalog:
    """Extensible registry of structured tool definitions."""

    def __init__(self, tools: Sequence[ToolDefinition] | None = None) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        for tool in (tools if tools is not None else build_default_tools()):
            self.register(tool)

    def register(self, tool: ToolDefinition, overwrite: bool = False) -> None:
        """Register a tool definition; prevents silent duplicates unless overwrite=True."""
        if not overwrite and tool.tool_id in self._tools:
            raise ValueError(f"Duplicate tool_id in catalog: {tool.tool_id}")
        self._tools[tool.tool_id] = tool

    def get(self, tool_id: str) -> ToolDefinition | None:
        """Look up a tool by ID."""
        return self._tools.get(tool_id)

    def list_all(self) -> list[ToolDefinition]:
        """Return all registered tools in deterministic tool_id order."""
        return [self._tools[k] for k in sorted(self._tools.keys())]

    def filter_by_profile(self, profile: str) -> list[ToolDefinition]:
        """Return tools supporting the requested profile or wildcard '*'."""
        prof = profile.lower()
        return [
            t for t in self.list_all()
            if "*" in t.supported_profiles or prof in t.supported_profiles
        ]
