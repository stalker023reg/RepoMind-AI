"""Tests for RepoMind AI Project Discovery Engine and universal core."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from cs2_agent.memory.store import MemoryStore as CS2MemoryStore
from repomind.connectors.gemini import GeminiConnectorClient
from repomind.connectors.github import RepoMetadata
from repomind.core.config import settings
from repomind.discovery import (
    ArchitectureDetector,
    DependencyDetector,
    FrameworkDetector,
    LanguageDetector,
    ProjectDiscoveryEngine,
)
from repomind.memory import MemoryStore as RepoMindMemoryStore


def test_language_detector_ranks_and_supports_custom_extension():
    detector = LanguageDetector()
    detector.register_extension(".cairo", "Cairo")

    files = [
        "src/app.py",
        "src/cli.py",
        "tests/test_app.py",
        "contracts/Vault.sol",
        "contracts/Token.cairo",
        "README.md",
    ]
    stats = detector.detect(files)

    assert stats[0].name == "Python"
    assert stats[0].file_count == 3
    assert stats[0].share_percent == 60.0
    names = {s.name: s.file_count for s in stats}
    assert names == {"Python": 3, "Solidity": 1, "Cairo": 1}


def test_language_detector_handles_go_rust_and_typescript():
    detector = LanguageDetector()
    stats = detector.detect(["cmd/server/main.go", "internal/api.go", "web/index.ts", "crate/src/lib.rs"])
    names = [s.name for s in stats]
    assert names[0] == "Go"
    assert "TypeScript" in names
    assert "Rust" in names


def test_dependency_detector_selective_manifests_and_parsers():
    detector = DependencyDetector()
    files = [
        "pyproject.toml",
        "package.json",
        "tsconfig.json",
        "foundry.toml",
        "go.mod",
        "Cargo.toml",
        "src/deep/nested/ignore.py",
        ".github/workflows/ci.yml",
        "README.md",
    ]
    selected = detector.select_manifests_to_fetch(files, limit=20)
    assert "pyproject.toml" in selected
    assert "package.json" in selected
    assert "foundry.toml" in selected
    assert ".github/workflows/ci.yml" in selected
    assert "src/deep/nested/ignore.py" not in selected

    py_deps, py_eps, py_meta = detector.parse_manifest(
        "pyproject.toml",
        """
[project]
name = "sample-py"
dependencies = ["fastapi>=0.115.0", "httpx>=0.27.0"]

[project.optional-dependencies]
dev = ["pytest>=8.0", "ruff>=0.7.0"]

[project.scripts]
sample-cli = "sample.cli:main"

[tool.pytest.ini_options]
testpaths = ["tests"]
""",
    )
    assert {d.name for d in py_deps} == {"fastapi", "httpx", "pytest", "ruff"}
    assert any(ep.path == "sample.cli:main" and ep.kind == "cli_script" for ep in py_eps)
    assert "pytest" in py_meta["python_tools"]

    ts_deps, _, ts_meta = detector.parse_manifest(
        "package.json",
        json.dumps({
            "name": "web-app",
            "dependencies": {"hono": "^4.0.0", "zod": "^3.23.0"},
            "devDependencies": {"vitest": "^2.0.0", "typescript": "^5.6.0"},
            "scripts": {"test": "vitest run", "build": "tsc"},
            "workspaces": ["packages/*"],
        }),
    )
    assert {d.name for d in ts_deps} == {"hono", "zod", "vitest", "typescript"}
    assert ts_meta["npm_workspaces"] == ["packages/*"]

    sol_deps, _, sol_meta = detector.parse_manifest(
        "foundry.toml",
        '[profile.default]\nsolc_version = "0.8.26"\nlibs = ["lib"]',
    )
    assert sol_deps[0].ecosystem == "solidity"
    assert "default" in sol_meta["foundry_profile"]

    go_deps, _, _ = detector.parse_manifest(
        "go.mod",
        "module example.com/app\nrequire (\n\tgithub.com/gin-gonic/gin v1.10.0\n)",
    )
    assert go_deps[0].name == "github.com/gin-gonic/gin"

    rust_deps, _, _ = detector.parse_manifest(
        "Cargo.toml",
        '[package]\nname = "demo"\n[dependencies]\naxum = "0.7"\ntokio = { version = "1.0" }\n',
    )
    assert {d.name for d in rust_deps} == {"axum", "tokio"}


def test_framework_and_architecture_detection_for_solidity_foundry():
    file_paths = [
        "foundry.toml",
        "src/Vault.sol",
        "src/interfaces/IVault.sol",
        "test/Vault.t.sol",
        ".github/workflows/test.yml",
        "Dockerfile",
    ]
    lang_stats = LanguageDetector().detect(file_paths)
    deps, eps, meta = DependencyDetector().parse_manifest("foundry.toml", "[profile.default]\nsrc = 'src'\n")
    fw, test_fw = FrameworkDetector().detect(deps, file_paths, {"foundry.toml": meta})

    arch_det = ArchitectureDetector()
    ci = arch_det.detect_ci_configs(file_paths)
    entry_points = arch_det.detect_entry_points(file_paths, eps, ci)
    arch = arch_det.detect_architecture(
        file_paths=file_paths,
        languages=lang_stats,
        frameworks=fw,
        test_frameworks=test_fw,
        entry_points=entry_points,
        ci_configs=ci,
        manifest_meta={"foundry.toml": meta},
    )

    assert any(f.name == "Foundry (Forge/Cast)" for f in fw)
    assert any(t.name == "Forge Test (Solidity)" for t in test_fw)
    assert any(e.path == "src/Vault.sol" and e.kind == "smart_contract" for e in entry_points)
    assert arch.layout_type == "smart_contract_suite"
    assert arch.recommended_profile == "solidity"
    assert arch.has_tests is True
    assert arch.has_ci is True
    assert arch.has_docker is True


def test_memory_store_coexists_with_cs2_agent_tables(tmp_path: Path):
    from cs2_agent.agent.evidence import EvidenceDossier
    from repomind.discovery.models import ArchitectureSummary, ProjectDiscoveryResult

    db_file = str(tmp_path / "shared.db")
    cs2_store = CS2MemoryStore(db_path=db_file)
    rm_store = RepoMindMemoryStore(db_path=db_file)

    dossier = EvidenceDossier(
        commit_sha="shared_sha_1",
        commit_date="2026-11-26T00:00:00Z",
        commit_message="Test",
        patch_version="1.40.5.1",
        client_version="2000951",
        server_version="2000951",
        items=[],
        ai_summary="OK",
        model_used="gemini-3.5-flash-lite",
    )
    cs2_store.save_dossier(dossier)
    assert cs2_store.get_investigation("shared_sha_1") is not None

    snap = ProjectDiscoveryResult(
        repo="acme/demo",
        branch="main",
        description="Demo repo",
        html_url="https://github.com/acme/demo",
        total_files=12,
        tree_truncated=False,
        architecture=ArchitectureSummary(layout_type="single_package", recommended_profile="python"),
        model_used="gemini-3.5-flash-lite",
    )
    snap_id = rm_store.save_discovery(snap)
    assert snap_id > 0
    latest = rm_store.get_latest_discovery("acme/demo")
    assert latest is not None
    assert latest["architecture"]["recommended_profile"] == "python"
    assert len(rm_store.list_discoveries("acme/demo")) == 1


@pytest.mark.asyncio
async def test_discovery_engine_end_to_end_with_mocked_function_calling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "sprites_gemini_connector_id", "synthetic-test-connector")
    # Mock GitHub Connector
    mock_gh = MagicMock()
    mock_gh.get_repo_metadata = AsyncMock(
        return_value=RepoMetadata(
            full_name="acme/ts-service",
            default_branch="main",
            description="TypeScript API service",
            primary_language="TypeScript",
            topics=["typescript", "api"],
            stars=42,
            html_url="https://github.com/acme/ts-service",
        )
    )
    tree = [
        {"path": "package.json", "type": "blob"},
        {"path": "tsconfig.json", "type": "blob"},
        {"path": "src/index.ts", "type": "blob"},
        {"path": "tests/index.test.ts", "type": "blob"},
        {"path": ".github/workflows/ci.yml", "type": "blob"},
    ]
    mock_gh.get_repo_tree = AsyncMock(return_value=("main", tree, False))

    raw_files = {
        "package.json": json.dumps({
            "name": "ts-service",
            "dependencies": {"hono": "^4.0.0"},
            "devDependencies": {"vitest": "^2.0.0", "typescript": "^5.6.0"},
            "scripts": {"test": "vitest run"},
        }),
        "tsconfig.json": '{"compilerOptions": {"strict": true, "target": "ES2022"}}',
        ".github/workflows/ci.yml": "jobs:\n  test:\n    runs-on: ubuntu-latest\n",
        "src/index.ts": "import { Hono } from 'hono';\nexport const app = new Hono();\n",
    }

    async def _fake_raw(path: str, repo: str, ref: str = "main") -> str:
        return raw_files[path]

    mock_gh.get_raw_file = AsyncMock(side_effect=_fake_raw)

    # Mock GeminiConnectorClient.client.post to simulate 3-turn Function Calling loop
    turn_responses = [
        {
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [
                        {"thoughtSignature": "sig-1"},
                        {"functionCall": {"name": "list_directory_files", "args": {"directory": "src"}}},
                    ],
                },
                "finishReason": "STOP",
            }]
        },
        {
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"name": "read_repo_file", "args": {"path": "src/index.ts", "start_line": 1, "end_line": 20}}},
                        {"functionCall": {"name": "confirm_discovery_finding", "args": {
                            "recommended_profile": "typescript",
                            "layout_type": "single_package",
                            "verified_entry_points": ["src/index.ts"],
                            "notes": "Verified Hono entry point.",
                        }}},
                    ],
                },
                "finishReason": "STOP",
            }]
        },
        {
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [{"text": "- TypeScript HTTP service built on Hono and tested with Vitest.\n- Primary entry point is `src/index.ts`."}],
                },
                "finishReason": "STOP",
            }]
        },
    ]

    mock_gw = MagicMock()
    mock_gw.post = AsyncMock(side_effect=[MagicMock(json=lambda r=r: r) for r in turn_responses])
    gemini_client = GeminiConnectorClient(client=mock_gw)

    store = RepoMindMemoryStore(db_path=str(tmp_path / "disc.db"))
    engine = ProjectDiscoveryEngine(github=mock_gh, gemini=gemini_client, memory_store=store)

    result = await engine.discover("acme/ts-service", use_ai=True, save_report=True, reports_dir=str(tmp_path / "reports"))

    assert result.repo == "acme/ts-service"
    assert result.architecture is not None
    assert result.architecture.recommended_profile == "typescript"
    assert any(f.name == "Hono" for f in result.frameworks)
    assert any(t.name == "Vitest" for t in result.test_frameworks)
    assert result.model_used == "gemini-3.5-flash-lite"
    assert [tc["tool"] for tc in result.tool_calls_log] == [
        "list_directory_files",
        "read_repo_file",
        "confirm_discovery_finding",
    ]
    assert "src/index.ts" in result.inspected_files_during_ai
    assert "Hono" in result.architecture.ai_architecture_notes
    assert (tmp_path / "reports" / "DISCOVERY_acme__ts-service.md").exists()
    assert (tmp_path / "reports" / "DISCOVERY_acme__ts-service.json").exists()


def test_repomind_cli_initializes_with_default_log_level(monkeypatch):
    from click.testing import CliRunner
    from repomind.cli import main
    from repomind.discovery.models import ArchitectureSummary, ProjectDiscoveryResult

    fake_result = ProjectDiscoveryResult(
        repo="acme/cli-demo",
        branch="main",
        description="CLI test",
        html_url="https://github.com/acme/cli-demo",
        total_files=5,
        tree_truncated=False,
        architecture=ArchitectureSummary(layout_type="single_package", recommended_profile="python"),
    )
    monkeypatch.setattr(ProjectDiscoveryEngine, "discover", AsyncMock(return_value=fake_result))

    runner = CliRunner()
    res = runner.invoke(main, ["discover", "--repo", "acme/cli-demo", "--no-ai"])
    assert res.exit_code == 0
    assert "acme/cli-demo" in res.output
