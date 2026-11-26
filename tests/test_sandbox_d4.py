"""Unit tests for Stage D Phase D4 (SandboxToolExecutor, Tool Catalog integration, Evidence mapping)."""

from __future__ import annotations

import json

import pytest

from repomind.discovery.models import ArchitectureSummary, LanguageStat, ProjectDiscoveryResult
from repomind.memory.store import MemoryStore
from repomind.sandbox.client import MockSpritesClient
from repomind.sandbox.executor import SandboxToolExecutor
from repomind.sandbox.lifecycle import SandboxLifecycleManager
from repomind.sandbox.models import SandboxJobRequest, SandboxLimits, SanitizedArchive
from repomind.tools.catalog import ToolCatalog
from repomind.tools.manager import ToolManager
from repomind.tools.models import PlannedToolEntry, ResourceRequirements, ToolAvailability, ToolPlan, InstallationSpec


def _python_discovery() -> ProjectDiscoveryResult:
    return ProjectDiscoveryResult(
        repo="owner/demo-py",
        branch="main",
        description="Demo Python repo",
        html_url="https://github.com/owner/demo-py",
        total_files=5,
        tree_truncated=False,
        languages=[LanguageStat(name="Python", file_count=5, share_percent=100.0)],
        architecture=ArchitectureSummary(layout_type="single_package", recommended_profile="python"),
    )


@pytest.mark.asyncio
async def test_executor_runs_stage_b_plan_sequentially_and_validates_evidence(tmp_path) -> None:
    client = MockSpritesClient()
    store = MemoryStore(db_path=str(tmp_path / "e2e.sqlite"))
    mgr = SandboxLifecycleManager(client=client, store=store)
    executor = SandboxToolExecutor(client=client)

    # Generate real Stage B ToolPlan (full_audit includes ruff + bandit)
    plan = ToolManager(catalog=ToolCatalog()).plan_tools(
        discovery=_python_discovery(),
        analysis_task="full_audit",
        target_os="linux",
    )
    archive = SanitizedArchive(
        repo="owner/demo-py",
        commit_sha="c" * 40,
        files={"src/app.py": b"import os\n"},
        compressed_bytes=40,
        extracted_bytes=10,
    )

    # Mock ruff returning one valid path and one fabricated/hallucinated path
    client.command_outputs["ruff"] = (
        1,
        json.dumps([
            {"filename": "/workspace/src/app.py", "location": {"row": 1}, "code": "F401", "message": "unused import"},
            {"filename": "/workspace/nonexistent.py", "location": {"row": 99}, "code": "F999", "message": "hallucinated"},
        ]),
        "",
    )
    client.command_outputs["bandit"] = (
        0,
        json.dumps({"results": [{"filename": "src/app.py", "line_number": 1, "test_id": "B101", "issue_severity": "LOW", "issue_text": "assert"}]}),
        "",
    )

    req = SandboxJobRequest(
        job_id="e2e00001",
        repo="owner/demo-py",
        commit_sha="c" * 40,
        tool_plan=plan,
        limits=SandboxLimits(max_ram_mb=1024),
    )

    async def _run(sprite_name: str, r: SandboxJobRequest):
        return await executor.execute_plan(sprite_name=sprite_name, request=r, archive=archive)

    res = await mgr.run_job(request=req, archive=archive, executor_fn=_run)
    assert res.worker_destroyed is True
    assert res.policy_verified is True

    ruff_res = next(r for r in res.tool_results if r.tool_id == "python.ruff")
    assert len(ruff_res.evidence_items) == 1
    assert ruff_res.evidence_items[0]["file_path"] == "src/app.py"
    assert ruff_res.evidence_items[0]["commit_sha"] == "c" * 40

    bandit_res = next(r for r in res.tool_results if r.tool_id == "python.bandit")
    assert bandit_res.status == "PASSED"
    assert len(bandit_res.evidence_items) == 1


@pytest.mark.asyncio
async def test_executor_skips_unknown_or_over_budget_tools_and_truncates_outputs() -> None:
    client = MockSpritesClient()
    await client.create_sprite("repomind-worker-cap00001")

    # Plan containing UNKNOWN-RAM trivy, over-budget mypy (384MB > 256MB cap), and ruff (128MB <= 256MB)
    dummy_avail = ToolAvailability("x", "NOT_AVAILABLE", False, False, None, True, "linux")
    dummy_inst = InstallationSpec("pip", "x", None, "https://example.com")
    plan = ToolPlan(
        repo="owner/repo",
        branch="main",
        detected_profile="python",
        analysis_task="full_audit",
        selected_tools=[
            PlannedToolEntry("general.trivy", "Trivy", "security_scanner", 38, 10, [], dummy_avail, True, "PLAN", "OPTIONAL", False, dummy_inst, ["trivy"], "json", ResourceRequirements(None, None, False, "UNKNOWN")),
            PlannedToolEntry("python.mypy", "Mypy", "type_checker", 30, 10, [], dummy_avail, True, "PLAN", "BUDGETED", False, dummy_inst, ["mypy"], "text", ResourceRequirements(384, 60, False, "ESTIMATED")),
            PlannedToolEntry("python.ruff", "Ruff", "linter", 20, 10, [], dummy_avail, True, "PLAN", "BUDGETED", False, dummy_inst, ["ruff"], "json", ResourceRequirements(128, 35, False, "ESTIMATED")),
        ],
    )

    client.command_outputs["ruff"] = (0, "X" * 500, "E" * 500)

    limits = SandboxLimits(max_ram_mb=256, max_stdout_bytes=100, max_stderr_bytes=80, max_result_json_bytes=50)
    req = SandboxJobRequest(job_id="cap00001", repo="owner/repo", commit_sha="d" * 40, tool_plan=plan, limits=limits)
    executor = SandboxToolExecutor(client=client, limits=limits)

    results = await executor.execute_plan(sprite_name="repomind-worker-cap00001", request=req)
    assert results[0].status == "SKIPPED_RESOURCE_LIMIT"  # trivy UNKNOWN
    assert results[1].status == "SKIPPED_RESOURCE_LIMIT"  # mypy 384 > 256
    assert results[2].truncated_stdout is True
    assert results[2].truncated_stderr is True
    assert results[2].truncated_result is True
    assert results[2].status == "PARSE_ERROR"
