"""Stage D6.4 unit and security tests for deterministic PipelinePlanner."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import shutil
import subprocess
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from repomind.discovery.models import (
    ArchitectureSummary,
    CIConfigInfo,
    DependencyInfo,
    EntryPointInfo,
    FrameworkMatch,
    LanguageStat,
    ProjectDiscoveryResult,
)
from repomind.jobs import (
    AnalysisJob,
    AnalysisOutcome,
    ExecutionStatus,
    JobStatus,
    TaskConfig,
    TaskProfile,
)
from repomind.pipeline.models import AnalysisPlan, UnavailableToolEntry
from repomind.pipeline.interfaces import SnapshotOutput
from repomind.pipeline.planner import (
    PATH_A_CAPABILITIES,
    PATH_A_WORKER_PROFILE,
    PipelinePlanner,
    PlannerError,
    WorkerProfileCapabilities,
    inspect_mypy_configurations,
    serialize_plan_canonical,
)
from repomind.pipeline.safety_gate import HARDENED_MYPY_COMMAND, PreExecutionSafetyGate
from repomind.sandbox.models import SandboxLimits, SanitizedArchive
from repomind.snapshots.manifest import build_snapshot_manifest
from repomind.snapshots.models import RepositorySnapshot
from repomind.tools.catalog import ToolCatalog, build_default_tools
from repomind.tools.manager import ToolManager
from repomind.tools.models import (
    AVAILABILITY_GLOBAL,
    RESOURCE_UNKNOWN,
    PlannedToolEntry,
    ResourceRequirements,
    ToolAvailability,
    ToolPlan,
)

SHA_A = "8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a"
SHA_B = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"
TS_1 = "2026-11-29T08:00:00+00:00"
TS_2 = "2026-11-29T09:15:30+00:00"


def _make_job(
    *,
    job_id: str = "job123456789",
    repo: str = "pallets/click",
    commit_sha: str = SHA_A,
    task_profile: TaskProfile = TaskProfile.FULL_AUDIT,
    allow_tests: bool = False,
    max_job_timeout_seconds: int = 180,
) -> AnalysisJob:
    return AnalysisJob(
        job_id=job_id,
        worker_name=f"repomind-worker-{job_id}",
        repo=repo,
        requested_ref="main",
        resolved_commit_sha=commit_sha,
        task_profile=task_profile,
        task_config=TaskConfig(
            allow_tests=allow_tests,
            max_job_timeout_seconds=max_job_timeout_seconds,
        ),
        idempotency_key=hashlib.sha256(f"{repo}:{commit_sha}:{allow_tests}".encode()).hexdigest(),
        status=JobStatus.PLANNING,
        snapshot_id="snap_1",
        created_at=TS_1,
        updated_at=TS_1,
    )


def _make_snapshot(
    job: AnalysisJob,
    files: dict[str, bytes] | None = None,
    *,
    omit_payload: bool = False,
) -> SnapshotOutput:
    if omit_payload:
        digest = hashlib.sha256(f"{job.repo}:{job.resolved_commit_sha}".encode()).hexdigest()
        return SnapshotOutput(snapshot_id="snap_1", snapshot_sha256=digest, payload=None)

    snapshot_files = files if files is not None else {"src/app.py": b"print('ok')\n"}
    manifest = build_snapshot_manifest(
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        files=snapshot_files,
        stripped_entries=(),
    )
    repo_snap = RepositorySnapshot(
        snapshot_id="snap_1",
        job_id=job.job_id,
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        snapshot_sha256=manifest.snapshot_sha256,
        compressed_bytes=128,
        extracted_bytes=sum(len(v) for v in snapshot_files.values()),
        file_count=manifest.file_count,
        stripped_count=0,
        stripped_entries=(),
        file_modes={entry.path: entry.mode for entry in manifest.entries},
        sanitization_passed=True,
        manifest=manifest,
        created_at=TS_1,
        files=dict(snapshot_files),
    )
    return SnapshotOutput(
        snapshot_id=repo_snap.snapshot_id,
        snapshot_sha256=repo_snap.snapshot_sha256,
        payload=repo_snap,
    )


def _python_discovery(
    *,
    repo: str = "pallets/click",
    commit_sha: str = SHA_A,
    discovered_at: str = TS_1,
    has_tests: bool = True,
    extra_languages: list[LanguageStat] | None = None,
    profile: str = "python",
) -> ProjectDiscoveryResult:
    langs = [LanguageStat(name="Python", file_count=12, share_percent=100.0, extensions=[".py"])]
    if extra_languages:
        langs = extra_languages
    return ProjectDiscoveryResult(
        repo=repo,
        branch="main",
        commit_sha=commit_sha,
        html_url=f"https://github.com/{repo}",
        description="Test repository",
        total_files=14,
        tree_truncated=False,
        languages=langs,
        dependencies=[
            DependencyInfo(name="pytest", specifier=">=8.0", ecosystem="pypi", group="dev", source_file="pyproject.toml"),
            DependencyInfo(name="ruff", specifier=">=0.6", ecosystem="pypi", group="dev", source_file="pyproject.toml"),
            DependencyInfo(name="mypy", specifier=">=1.10", ecosystem="pypi", group="dev", source_file="pyproject.toml"),
            DependencyInfo(name="bandit", specifier=">=1.7", ecosystem="pypi", group="dev", source_file="pyproject.toml"),
        ],
        frameworks=[FrameworkMatch(name="Pytest", category="testing", confidence="HIGH", evidence="pyproject.toml")],
        test_frameworks=[
            FrameworkMatch(name="Pytest", category="testing", confidence="HIGH", evidence="pytest.ini")
        ]
        if has_tests
        else [],
        ci_configs=[CIConfigInfo(provider="github-actions", file_path=".github/workflows/ci.yml")],
        entry_points=[EntryPointInfo(path="src/app.py", kind="module", evidence="main script")],
        architecture=ArchitectureSummary(
            layout_type="src-layout",
            has_tests=has_tests,
            has_ci=True,
            has_docker=False,
            top_level_modules={"src": 10, "tests": 4},
            recommended_profile=profile,
        ),
        inspected_manifests=["pyproject.toml", "pytest.ini"],
        discovered_at=discovered_at,
    )


def _ts_discovery(*, repo: str = "acme/webapp", commit_sha: str = SHA_A) -> ProjectDiscoveryResult:
    return ProjectDiscoveryResult(
        repo=repo,
        branch="main",
        description="TypeScript webapp",
        html_url=f"https://github.com/{repo}",
        commit_sha=commit_sha,
        total_files=10,
        tree_truncated=False,
        languages=[LanguageStat(name="TypeScript", file_count=10, share_percent=100.0, extensions=[".ts"])],
        dependencies=[
            DependencyInfo(name="typescript", specifier="^5.0", ecosystem="npm", group="dev", source_file="package.json"),
            DependencyInfo(name="eslint", specifier="^9.0", ecosystem="npm", group="dev", source_file="package.json"),
            DependencyInfo(name="vitest", specifier="^2.0", ecosystem="npm", group="dev", source_file="package.json"),
        ],
        test_frameworks=[
            FrameworkMatch(name="Vitest", category="testing", confidence="HIGH", evidence="package.json")
        ],
        architecture=ArchitectureSummary(
            layout_type="standard",
            has_tests=True,
            recommended_profile="typescript",
        ),
        inspected_manifests=["package.json", "tsconfig.json"],
        discovered_at=TS_1,
    )


def _solidity_discovery(*, repo: str = "acme/contracts", commit_sha: str = SHA_A) -> ProjectDiscoveryResult:
    return ProjectDiscoveryResult(
        repo=repo,
        branch="main",
        description="Solidity contracts",
        html_url=f"https://github.com/{repo}",
        commit_sha=commit_sha,
        total_files=6,
        tree_truncated=False,
        languages=[LanguageStat(name="Solidity", file_count=6, share_percent=100.0, extensions=[".sol"])],
        frameworks=[FrameworkMatch(name="Foundry", category="blockchain", confidence="HIGH", evidence="foundry.toml")],
        test_frameworks=[FrameworkMatch(name="Foundry", category="testing", confidence="HIGH", evidence="foundry.toml")],
        architecture=ArchitectureSummary(
            layout_type="foundry",
            has_tests=True,
            recommended_profile="solidity",
        ),
        inspected_manifests=["foundry.toml"],
        discovered_at=TS_1,
    )


# --- Scenarios 1, 2, 3: Python + allow_tests control ---


async def test_scenario_01_python_allow_tests_false() -> None:
    job = _make_job(task_profile=TaskProfile.FULL_AUDIT, allow_tests=False)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n", "pytest.ini": b"[pytest]\n"})
    discovery = _python_discovery()

    plan = await PipelinePlanner().plan(job, discovery, snap)

    assert plan.worker_toolchain_profile == PATH_A_WORKER_PROFILE
    assert plan.allow_tests is False
    assert [s.tool_id for s in plan.static_phase_steps] == ["python.ruff", "python.bandit", "python.mypy"]
    assert plan.test_phase_steps == []
    assert all(s.tool_id != "python.pytest" for s in plan.static_phase_steps)

    assert [s.tool_id for s in plan.skipped_tools] == ["python.pytest"]
    skipped = plan.skipped_tools[0]
    assert skipped.reason_code == "TEST_EXECUTION_DISABLED"
    assert skipped.analysis_outcome == AnalysisOutcome.NOT_APPLICABLE
    assert skipped.counts_as_tool_failure is False

    # Passes Safety Gate cleanly
    decision = PreExecutionSafetyGate().verify_pre_create(
        job=job, snapshot=snap, plan=plan, limits=SandboxLimits()
    )
    assert decision.passed is True


async def test_scenario_02_python_allow_tests_true() -> None:
    job = _make_job(task_profile=TaskProfile.FULL_AUDIT, allow_tests=True)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n", "tests/test_app.py": b"def test_x(): assert True\n"})
    discovery = _python_discovery()

    plan = await PipelinePlanner().plan(job, discovery, snap)

    assert plan.allow_tests is True
    assert [s.tool_id for s in plan.static_phase_steps] == ["python.ruff", "python.bandit", "python.mypy"]
    assert [s.tool_id for s in plan.test_phase_steps] == ["python.pytest"]
    assert plan.skipped_tools == []

    pytest_step = plan.test_phase_steps[0]
    assert pytest_step.requires_static_evidence_frozen is True
    assert pytest_step.requires_allow_tests_true is True
    assert pytest_step.command == ("pytest", "-q")
    assert pytest_step.max_ram_mb == 256
    assert pytest_step.ulimit_v_kb == 262144

    decision = PreExecutionSafetyGate().verify_pre_create(
        job=job, snapshot=snap, plan=plan, limits=SandboxLimits()
    )
    assert decision.passed is True


async def test_scenario_03_full_audit_never_infers_allow_tests() -> None:
    job = _make_job(task_profile=TaskProfile.FULL_AUDIT, allow_tests=False)
    snap = _make_snapshot(
        job,
        {
            "src/app.py": b"x = 1\n",
            "pytest.ini": b"[pytest]\naddopts = -v\n",
            "tests/test_sample.py": b"def test_ok(): pass\n",
        },
    )
    discovery = _python_discovery(has_tests=True)

    plan = await PipelinePlanner().plan(job, discovery, snap)

    assert plan.task_profile == TaskProfile.FULL_AUDIT
    assert plan.allow_tests is False
    assert plan.test_phase_steps == []
    assert any(
        s.tool_id == "python.pytest" and s.reason_code == "TEST_EXECUTION_DISABLED"
        for s in plan.skipped_tools
    )


# --- Scenarios 4, 5, 6: TypeScript, Solidity, Mixed Python+TS ---


async def test_scenario_04_typescript_marked_unavailable() -> None:
    job = _make_job(repo="acme/webapp", allow_tests=False)
    snap = _make_snapshot(job, {"package.json": b'{"name": "webapp"}\n', "src/index.ts": b"export const x = 1;\n"})
    discovery = _ts_discovery()

    plan = await PipelinePlanner().plan(job, discovery, snap)

    assert plan.static_phase_steps == []
    assert plan.test_phase_steps == []
    unavail_by_id = {u.tool_id: u for u in plan.unavailable_tools}
    for ts_id in ("ts.tsc", "ts.eslint"):
        assert ts_id in unavail_by_id
        assert unavail_by_id[ts_id].execution_status == ExecutionStatus.UNAVAILABLE
        assert unavail_by_id[ts_id].analysis_outcome == AnalysisOutcome.NOT_APPLICABLE
        assert unavail_by_id[ts_id].reason_code == "DEFERRED_UNPROVISIONED_TOOLCHAIN"
        assert unavail_by_id[ts_id].exit_code is None


async def test_scenario_05_solidity_marked_unavailable() -> None:
    job = _make_job(repo="acme/contracts", allow_tests=False)
    snap = _make_snapshot(job, {"foundry.toml": b"[profile.default]\n", "src/Token.sol": b"pragma solidity ^0.8.0;\n"})
    discovery = _solidity_discovery()

    plan = await PipelinePlanner().plan(job, discovery, snap)

    assert plan.static_phase_steps == []
    assert plan.test_phase_steps == []
    unavail_ids = {u.tool_id for u in plan.unavailable_tools}
    assert {"solidity.solc", "solidity.slither"} <= unavail_ids
    assert any(s.tool_id == "solidity.forge" and s.reason_code == "TEST_EXECUTION_DISABLED" for s in plan.skipped_tools)
    for entry in plan.unavailable_tools:
        assert entry.execution_status == ExecutionStatus.UNAVAILABLE
        assert entry.analysis_outcome == AnalysisOutcome.NOT_APPLICABLE
        assert entry.reason_code == "DEFERRED_UNPROVISIONED_TOOLCHAIN"

    # Even when allow_tests=True, solidity.forge remains unavailable in Path A Python Worker
    job_tests = _make_job(repo="acme/contracts", allow_tests=True)
    snap_tests = _make_snapshot(
        job_tests,
        {"foundry.toml": b"[profile.default]\n", "src/Token.sol": b"pragma solidity ^0.8.0;\n"},
    )
    plan_tests = await PipelinePlanner().plan(job_tests, discovery, snap_tests)
    assert plan_tests.test_phase_steps == []
    assert {"solidity.forge", "solidity.solc", "solidity.slither"} <= {
        u.tool_id for u in plan_tests.unavailable_tools
    }


async def test_scenario_06_mixed_python_and_typescript() -> None:
    job = _make_job(repo="acme/polyglot", allow_tests=True)
    snap = _make_snapshot(
        job,
        {
            "app.py": b"print('hi')\n",
            "web/index.ts": b"export const y = 2;\n",
            "package.json": b'{"devDependencies": {"eslint": "^9.0"}}\n',
            "pyproject.toml": b"[project]\nname='polyglot'\n",
        },
    )
    discovery = _python_discovery(
        repo="acme/polyglot",
        extra_languages=[
            LanguageStat(name="TypeScript", file_count=10, share_percent=55.0, extensions=[".ts"]),
            LanguageStat(name="Python", file_count=8, share_percent=45.0, extensions=[".py"]),
        ],
        profile="typescript",
    )

    plan = await PipelinePlanner().plan(job, discovery, snap)

    assert [s.tool_id for s in plan.static_phase_steps] == ["python.ruff", "python.bandit", "python.mypy"]
    assert [s.tool_id for s in plan.test_phase_steps] == ["python.pytest"]

    unavail_ids = {u.tool_id for u in plan.unavailable_tools}
    assert "ts.eslint" in unavail_ids
    assert "ts.tsc" in unavail_ids
    for entry in plan.unavailable_tools:
        assert entry.reason_code == "DEFERRED_UNPROVISIONED_TOOLCHAIN"
        assert entry.execution_status == ExecutionStatus.UNAVAILABLE


# --- Scenarios 7 & 8: Mypy security config inspection ---


@pytest.mark.parametrize(
    "config_path,content",
    [
        ("mypy.ini", b"[mypy]\nplugins = evil_plugin\n"),
        (".mypy.ini", b"[mypy]\nstrict = True\nplugins = pkg.custom_plugin\n"),
        ("setup.cfg", b"[mypy]\nplugins = setup_evil_plugin\n"),
        ("setup.cfg", b"[mypy-mymodule.*]\nplugins = mod_plugin\n"),
        ("pyproject.toml", b'[tool.mypy]\nstrict = true\nplugins = ["malicious:Plugin"]\n'),
        (
            "pyproject.toml",
            b'[tool.mypy]\n[[tool.mypy.overrides]]\nmodule = "x"\nplugins = ["nested.plugin"]\n',
        ),
        ("nested/mypy.ini", b"[mypy]\npython_executable = /tmp/fake-python\n"),
        ("pyproject.toml", b"[tool.mypy\nbroken_toml = ["),
        ("mypy.ini", b"\xff\xfe[mypy]\ninvalid_utf8 = 1\n"),
    ],
)
async def test_scenario_07_unsafe_or_unparseable_mypy_config_blocks_mypy(
    config_path: str, content: bytes
) -> None:
    job = _make_job(allow_tests=False)
    snap = _make_snapshot(job, {"src/app.py": b"x: int = 1\n", config_path: content})
    discovery = _python_discovery()

    plan = await PipelinePlanner().plan(job, discovery, snap)

    # Other safe python tools still execute; mypy MUST NOT
    assert [s.tool_id for s in plan.static_phase_steps] == ["python.ruff", "python.bandit"]
    assert all(s.tool_id != "python.mypy" for s in plan.static_phase_steps)

    mypy_entries = [u for u in plan.unavailable_tools if u.tool_id == "python.mypy"]
    assert len(mypy_entries) == 1
    mypy_entry = mypy_entries[0]
    assert mypy_entry.execution_status == ExecutionStatus.UNAVAILABLE
    assert mypy_entry.analysis_outcome == AnalysisOutcome.INCONCLUSIVE
    assert mypy_entry.exit_code is None
    assert mypy_entry.reason_code == "INCONCLUSIVE_UNSAFE_CONFIGURATION"

    # Must still satisfy Safety Gate cleanly
    decision = PreExecutionSafetyGate().verify_pre_create(
        job=job, snapshot=snap, plan=plan, limits=SandboxLimits()
    )
    assert decision.passed is True


async def test_scenario_07b_missing_snapshot_payload_fails_closed() -> None:
    job = _make_job(allow_tests=False)
    snap = _make_snapshot(job, omit_payload=True)
    discovery = _python_discovery()

    with pytest.raises(PlannerError, match="SnapshotOutput payload is missing"):
        await PipelinePlanner().plan(job, discovery, snap)


async def test_scenario_08_safe_mypy_config_uses_isolated_hardened_policy() -> None:
    job = _make_job(allow_tests=False)
    snap = _make_snapshot(
        job,
        {
            "src/app.py": b"def f(x: int) -> int: return x\n",
            "mypy.ini": b"[mypy]\nstrict = True\nwarn_return_any = True\n",
            "pyproject.toml": (
                b'[project]\nname = "click"\n'
                b"[tool.mypy]\npython_version = \"3.13\"\nplugins = []\n"
            ),
            "setup.cfg": b"[metadata]\nname = click\n[mypy]\nignore_missing_imports = true\n",
        },
    )
    discovery = _python_discovery()

    plan = await PipelinePlanner().plan(job, discovery, snap)
    mypy_steps = [s for s in plan.static_phase_steps if s.tool_id == "python.mypy"]
    assert len(mypy_steps) == 1
    mypy_step = mypy_steps[0]
    assert mypy_step.command == HARDENED_MYPY_COMMAND
    assert mypy_step.config_policy == "REPOMIND_CONTROLLED_NO_PLUGINS"
    assert mypy_step.max_ram_mb == 384
    assert mypy_step.ulimit_v_kb == 393216

    decision = PreExecutionSafetyGate().verify_pre_create(
        job=job, snapshot=snap, plan=plan, limits=SandboxLimits()
    )
    assert decision.passed is True


# --- Scenarios 9 & 10: Empty discovery & Unknown profile ---


async def test_scenario_09_empty_discovery() -> None:
    job = _make_job(repo="acme/empty", allow_tests=False)
    snap = _make_snapshot(job, {"README.md": b"# Empty repo\n"})
    discovery = ProjectDiscoveryResult(
        repo="acme/empty",
        branch="main",
        description="Empty repo",
        html_url="https://github.com/acme/empty",
        commit_sha=SHA_A,
        total_files=1,
        tree_truncated=False,
        architecture=None,
        discovered_at=TS_1,
    )

    plan = await PipelinePlanner().plan(job, discovery, snap)
    assert plan.detected_profile == "generic"
    assert plan.static_phase_steps == []
    assert plan.test_phase_steps == []
    assert plan.skipped_tools == []
    assert all(u.reason_code == "DEFERRED_UNPROVISIONED_TOOLCHAIN" for u in plan.unavailable_tools)


async def test_scenario_10_unknown_detected_profile() -> None:
    job = _make_job(repo="acme/exotic", allow_tests=True)
    snap = _make_snapshot(job, {"main.zig": b"const std = @import(\"std\");\n"})
    discovery = ProjectDiscoveryResult(
        repo="acme/exotic",
        branch="main",
        description="Zig exotic repo",
        html_url="https://github.com/acme/exotic",
        commit_sha=SHA_A,
        total_files=1,
        tree_truncated=False,
        languages=[LanguageStat(name="Zig", file_count=1, share_percent=100.0, extensions=[".zig"])],
        architecture=ArchitectureSummary(
            layout_type="custom",
            recommended_profile="custom_zig_exotic\n;evil",
        ),
        discovered_at=TS_1,
    )

    plan = await PipelinePlanner().plan(job, discovery, snap)
    assert "\n" not in plan.detected_profile
    assert ";" not in plan.detected_profile
    assert plan.static_phase_steps == []
    assert plan.test_phase_steps == []


# --- Scenarios 11, 12, 13: Resource budgets & unknown resources ---


async def test_scenario_11_ram_budget_exceeded() -> None:
    job = _make_job(allow_tests=True)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n"})
    discovery = _python_discovery()

    # Cap Worker RAM to 200 MB: ruff (128 MB) & bandit (192 MB) fit; mypy (384 MB) & pytest (256 MB) exceed
    tight_limits = SandboxLimits(max_ram_mb=200)
    plan = await PipelinePlanner(limits=tight_limits).plan(job, discovery, snap)

    assert [s.tool_id for s in plan.static_phase_steps] == ["python.ruff", "python.bandit"]
    assert plan.test_phase_steps == []
    unavail = {u.tool_id: u for u in plan.unavailable_tools}
    assert unavail["python.mypy"].reason_code == "RESOURCE_BUDGET_EXCEEDED"
    assert unavail["python.pytest"].reason_code == "RESOURCE_BUDGET_EXCEEDED"

    # Also fail-closed when catalog tool asks for >1024 MB even under default 1024 MB limits
    oversized_tools = [
        replace(
            t,
            resource_requirements=ResourceRequirements(
                estimated_ram_mb=2048,
                estimated_disk_mb=100,
                metadata_status="VERIFIED",
            ),
        )
        if t.tool_id == "python.ruff"
        else t
        for t in build_default_tools()
    ]
    planner_oversized = PipelinePlanner(catalog=ToolCatalog(oversized_tools))
    plan_oversized = await planner_oversized.plan(job, discovery, snap)
    assert all(s.tool_id != "python.ruff" for s in plan_oversized.static_phase_steps)
    ruff_unavail = next(u for u in plan_oversized.unavailable_tools if u.tool_id == "python.ruff")
    assert ruff_unavail.reason_code == "RESOURCE_BUDGET_EXCEEDED"


async def test_scenario_12_timeout_budget_enforced_and_exceeded() -> None:
    # 1) Job timeout smaller than default per-tool 60s -> steps capped at job timeout (never exceed job budget)
    short_job = _make_job(allow_tests=True, max_job_timeout_seconds=25)
    snap = _make_snapshot(short_job, {"src/app.py": b"x = 1\n"})
    discovery = _python_discovery()

    planner_tight = PipelinePlanner(
        required_tool_timeouts={"python.mypy": 45, "python.ruff": 10},
    )
    plan = await planner_tight.plan(short_job, discovery, snap)

    ruff_step = next(s for s in plan.static_phase_steps if s.tool_id == "python.ruff")
    assert ruff_step.timeout_seconds == 25
    assert ruff_step.timeout_seconds <= short_job.task_config.max_job_timeout_seconds

    unavail = {u.tool_id: u for u in plan.unavailable_tools}
    assert unavail["python.mypy"].reason_code == "RESOURCE_BUDGET_EXCEEDED"

    # 2) Worker limits exceeding hard D6.1.4 ceiling (per_tool > 60s or job > 180s) rejected fail-closed
    with pytest.raises(PlannerError, match="per_tool_timeout_seconds"):
        PipelinePlanner(limits=SandboxLimits(per_tool_timeout_seconds=61))
    with pytest.raises(PlannerError, match="job_timeout_seconds"):
        PipelinePlanner(limits=SandboxLimits(job_timeout_seconds=181))


async def test_scenario_13_missing_or_incomplete_resource_info_rejected() -> None:
    job = _make_job(allow_tests=False)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n"})
    discovery = _python_discovery()

    patched_tools = []
    for t in build_default_tools():
        if t.tool_id == "python.ruff":
            patched_tools.append(
                replace(
                    t,
                    resource_requirements=ResourceRequirements(
                        estimated_ram_mb=None,
                        estimated_disk_mb=None,
                        metadata_status=RESOURCE_UNKNOWN,
                    ),
                )
            )
        elif t.tool_id == "python.bandit":
            patched_tools.append(
                replace(
                    t,
                    resource_requirements=ResourceRequirements(
                        estimated_ram_mb=0,
                        estimated_disk_mb=10,
                        metadata_status="ESTIMATED",
                    ),
                )
            )
        elif t.tool_id == "python.mypy":
            patched_tools.append(
                replace(
                    t,
                    resource_requirements=ResourceRequirements(
                        estimated_ram_mb=-64,
                        estimated_disk_mb=10,
                        metadata_status="ESTIMATED",
                    ),
                )
            )
        else:
            patched_tools.append(t)

    plan = await PipelinePlanner(catalog=ToolCatalog(patched_tools)).plan(job, discovery, snap)
    assert plan.static_phase_steps == []
    unavail = {u.tool_id: u for u in plan.unavailable_tools}
    for tid in ("python.ruff", "python.bandit", "python.mypy"):
        assert unavail[tid].execution_status == ExecutionStatus.UNAVAILABLE
        assert unavail[tid].reason_code == "RESOURCE_BUDGET_UNKNOWN"


# --- Scenario 14: Duplicate candidates deduplication ---


async def test_scenario_14_duplicate_tool_candidates_deduplicated() -> None:
    job = _make_job(allow_tests=True)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n"})
    discovery = _python_discovery()

    catalog = ToolCatalog()
    ruff_def = catalog.get("python.ruff")
    pytest_def = catalog.get("python.pytest")
    assert ruff_def is not None and pytest_def is not None

    avail = ToolAvailability(
        tool_id="python.ruff",
        availability_status=AVAILABILITY_GLOBAL,
        available_on_path=True,
        available_in_project=False,
        executable_path="/home/sprite/.repomind-tools/bin/ruff",
        os_supported=True,
        current_os="linux",
    )
    dup_ruff = PlannedToolEntry(
        tool_id="python.ruff",
        name="Ruff",
        category="linter",
        priority=20,
        task_score=50,
        selection_reasons=["Python"],
        availability=avail,
        requires_sandbox=True,
        execution_status="DEFERRED_NO_SANDBOX",
        budget_status="BUDGETED",
        install_needed=False,
        installation=ruff_def.installation,
        planned_command=list(ruff_def.planned_command_template),
        expected_output_format="json",
        resource_requirements=ruff_def.resource_requirements,
    )
    dup_pytest = PlannedToolEntry(
        tool_id="python.pytest",
        name="Pytest",
        category="test_runner",
        priority=10,
        task_score=60,
        selection_reasons=["Python"],
        availability=avail,
        requires_sandbox=True,
        execution_status="DEFERRED_NO_SANDBOX",
        budget_status="BUDGETED",
        install_needed=False,
        installation=pytest_def.installation,
        planned_command=list(pytest_def.planned_command_template),
        expected_output_format="junit_xml",
        resource_requirements=pytest_def.resource_requirements,
    )
    mock_manager = MagicMock(spec=ToolManager)
    mock_manager.plan_tools.return_value = ToolPlan(
        repo=job.repo,
        branch="main",
        detected_profile="python",
        analysis_task="full_audit",
        sandbox_implemented=True,
        execution_performed=False,
        installation_performed=False,
        selected_tools=[dup_ruff, dup_ruff, dup_pytest],
        optional_recommendations=[dup_ruff, dup_pytest],
    )

    plan = await PipelinePlanner(catalog=catalog, tool_manager=mock_manager).plan(job, discovery, snap)
    assert [s.tool_id for s in plan.static_phase_steps] == ["python.ruff"]
    assert [s.tool_id for s in plan.test_phase_steps] == ["python.pytest"]


# --- Scenarios 15, 16, 17, 18: Determinism & canonicalization ---


async def test_scenario_15_deterministic_plan_id_and_byte_identical_json() -> None:
    job = _make_job(allow_tests=True)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n", "pyproject.toml": b"[project]\nname='x'\n"})
    d1 = _python_discovery(discovered_at=TS_1)
    d2 = _python_discovery(discovered_at=TS_2)

    planner = PipelinePlanner()
    plan_1 = await planner.plan(job, d1, snap)
    plan_2 = await planner.plan(job, d2, snap)

    assert plan_1.plan_id == plan_2.plan_id
    assert serialize_plan_canonical(plan_1) == serialize_plan_canonical(plan_2)
    assert plan_1.model_dump_json() == plan_2.model_dump_json()


async def test_scenario_16_allow_tests_change_changes_plan_and_plan_id() -> None:
    job_no = _make_job(allow_tests=False)
    job_yes = _make_job(allow_tests=True)
    snap = _make_snapshot(job_no, {"src/app.py": b"x = 1\n"})
    discovery = _python_discovery()

    planner = PipelinePlanner()
    plan_no = await planner.plan(job_no, discovery, snap)
    plan_yes = await planner.plan(job_yes, discovery, snap)

    assert plan_no.plan_id != plan_yes.plan_id
    assert serialize_plan_canonical(plan_no) != serialize_plan_canonical(plan_yes)
    assert plan_no.test_phase_steps == []
    assert [s.tool_id for s in plan_yes.test_phase_steps] == ["python.pytest"]


async def test_scenario_17_commit_sha_change_changes_plan_identity() -> None:
    job_a = _make_job(commit_sha=SHA_A, allow_tests=False)
    job_b = _make_job(commit_sha=SHA_B, allow_tests=False)
    snap_a = _make_snapshot(job_a, {"src/app.py": b"x = 1\n"})
    snap_b = _make_snapshot(job_b, {"src/app.py": b"x = 1\n"})
    disc_a = _python_discovery(commit_sha=SHA_A)
    disc_b = _python_discovery(commit_sha=SHA_B)

    planner = PipelinePlanner()
    plan_a = await planner.plan(job_a, disc_a, snap_a)
    plan_b = await planner.plan(job_b, disc_b, snap_b)

    assert plan_a.plan_id != plan_b.plan_id
    assert plan_a.commit_sha == SHA_A
    assert plan_b.commit_sha == SHA_B


async def test_scenario_18_input_file_and_json_key_order_independent() -> None:
    job = _make_job(allow_tests=True)
    snap_1 = _make_snapshot(
        job,
        {"b.py": b"b = 2\n", "a.py": b"a = 1\n", "mypy.ini": b"[mypy]\nstrict = True\n"},
    )
    snap_2 = _make_snapshot(
        job,
        {"mypy.ini": b"[mypy]\nstrict = True\n", "a.py": b"a = 1\n", "b.py": b"b = 2\n"},
    )

    disc_dict_1: dict[str, Any] = {
        "repo": "pallets/click",
        "branch": "main",
        "commit_sha": SHA_A,
        "languages": [
            {"name": "Python", "file_count": 10, "share_percent": 90.0, "extensions": [".py"]},
            {"name": "TypeScript", "file_count": 2, "share_percent": 10.0, "extensions": [".ts"]},
        ],
        "dependencies": [
            {"name": "ruff", "ecosystem": "pypi", "specifier": "", "source_file": "pyproject.toml"},
            {"name": "pytest", "ecosystem": "pypi", "specifier": "", "source_file": "pyproject.toml"},
        ],
        "architecture": {
            "layout_type": "src",
            "has_tests": True,
            "recommended_profile": "python",
            "top_level_modules": {"b": 2, "a": 1},
        },
        "inspected_manifests": ["b.toml", "a.toml"],
        "discovered_at": TS_1,
    }
    disc_dict_2: dict[str, Any] = {
        "discovered_at": TS_2,
        "inspected_manifests": ["a.toml", "b.toml"],
        "architecture": {
            "top_level_modules": {"a": 1, "b": 2},
            "recommended_profile": "python",
            "has_tests": True,
            "layout_type": "src",
        },
        "dependencies": [
            {"source_file": "pyproject.toml", "specifier": "", "ecosystem": "pypi", "name": "pytest"},
            {"source_file": "pyproject.toml", "specifier": "", "ecosystem": "pypi", "name": "ruff"},
        ],
        "languages": [
            {"extensions": [".ts"], "share_percent": 10.0, "file_count": 2, "name": "TypeScript"},
            {"extensions": [".py"], "share_percent": 90.0, "file_count": 10, "name": "Python"},
        ],
        "commit_sha": SHA_A,
        "branch": "main",
        "repo": "pallets/click",
    }

    planner = PipelinePlanner()
    plan_1 = await planner.plan(job, disc_dict_1, snap_1)
    plan_2 = await planner.plan(job, disc_dict_2, snap_2)

    assert plan_1.plan_id == plan_2.plan_id
    assert serialize_plan_canonical(plan_1) == serialize_plan_canonical(plan_2)


# --- Pydantic strict validation & Zero execution guarantees ---


async def test_strict_pydantic_validation_roundtrip_and_unavailable_outcomes() -> None:
    job = _make_job(allow_tests=True)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n", "mypy.ini": b"[mypy]\nplugins = x\n"})
    plan = await PipelinePlanner().plan(job, _python_discovery(), snap)

    validated = AnalysisPlan.model_validate_json(plan.model_dump_json())
    assert validated == plan

    # Reject invalid outcome on UnavailableToolEntry
    with pytest.raises(ValidationError):
        UnavailableToolEntry(
            tool_id="python.mypy",
            analysis_outcome=AnalysisOutcome.CLEAN,  # type: ignore[arg-type]
            explanation="Invalid outcome",
        )


async def test_planner_performs_zero_subprocess_or_host_which_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Planner must never invoke subprocess or host shutil.which")

    monkeypatch.setattr(subprocess, "Popen", _forbid)
    monkeypatch.setattr(subprocess, "run", _forbid)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbid)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", _forbid)
    monkeypatch.setattr(shutil, "which", _forbid)

    job = _make_job(allow_tests=True)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n"})
    plan = await PipelinePlanner().plan(job, _python_discovery(), snap)
    assert len(plan.static_phase_steps) == 3
    assert len(plan.test_phase_steps) == 1


async def test_path_a_capabilities_and_direct_mypy_inspector_helpers() -> None:
    assert PATH_A_CAPABILITIES.profile_id == PATH_A_WORKER_PROFILE
    assert PATH_A_CAPABILITIES.python_version == "3.13"
    assert PATH_A_CAPABILITIES.supported_tool_ids == frozenset(
        {"python.ruff", "python.bandit", "python.mypy", "python.pytest"}
    )

    safe_res = inspect_mypy_configurations(
        {"mypy.ini": b"[mypy]\nplugins =\nstrict = True\n"}
    )
    assert safe_res.safe is True
    assert safe_res.inspected_files == ("mypy.ini",)

    # Custom narrower capability set excludes bandit while preserving ruff
    narrow_caps = WorkerProfileCapabilities(
        profile_id="path_a_custom_minimal",
        python_version="3.13",
        os_name="linux",
        supported_tool_ids=frozenset({"python.ruff"}),
        binary_paths={"ruff": "/home/sprite/.repomind-tools/bin/ruff"},
        result_files={"python.ruff": "/workspace/results/python_ruff.json"},
    )
    job = _make_job(allow_tests=False)
    snap = _make_snapshot(job, {"src/app.py": b"x = 1\n"})
    plan = await PipelinePlanner(capabilities=narrow_caps).plan(job, _python_discovery(), snap)
    assert [s.tool_id for s in plan.static_phase_steps] == ["python.ruff"]
    assert any(
        u.tool_id == "python.bandit" and u.reason_code == "DEFERRED_UNPROVISIONED_TOOLCHAIN"
        for u in plan.unavailable_tools
    )


# --- Stage D6.4.1 Audit Remediation Tests: MEDIUM-01, MEDIUM-02, and LOW ---


async def test_d6_4_1_medium01_strict_snapshot_validation() -> None:
    job = _make_job(allow_tests=False)
    discovery = _python_discovery()

    # 1. Valid RepositorySnapshot accepted
    valid_snap = _make_snapshot(job, {"src/app.py": b"print('ok')\n"})
    plan = await PipelinePlanner().plan(job, discovery, valid_snap)
    assert plan.repo == job.repo
    assert plan.commit_sha == job.resolved_commit_sha

    # 2. Missing payload rejected
    missing_payload_snap = SnapshotOutput(
        snapshot_id="snap_1",
        snapshot_sha256=valid_snap.snapshot_sha256,
        payload=None,
    )
    with pytest.raises(PlannerError, match="SnapshotOutput payload is missing") as exc_info:
        await PipelinePlanner().plan(job, discovery, missing_payload_snap)
    assert exc_info.value.error_code == "MISSING_SNAPSHOT_PAYLOAD"

    # 3. Raw Mapping rejected
    mapping_payload_snap = SnapshotOutput(
        snapshot_id="snap_1",
        snapshot_sha256=valid_snap.snapshot_sha256,
        payload={"files": {"src/app.py": b"print('ok')\n"}},
    )
    with pytest.raises(PlannerError, match="must be a verified RepositorySnapshot") as exc_info:
        await PipelinePlanner().plan(job, discovery, mapping_payload_snap)
    assert exc_info.value.error_code == "UNSUPPORTED_SNAPSHOT_PAYLOAD"

    # 4. SanitizedArchive without verified manifest rejected
    archive = SanitizedArchive(
        repo=job.repo,
        commit_sha=job.resolved_commit_sha,
        files={"src/app.py": b"print('ok')\n"},
        compressed_bytes=100,
        extracted_bytes=100,
    )
    archive_snap = SnapshotOutput(
        snapshot_id="snap_1",
        snapshot_sha256=valid_snap.snapshot_sha256,
        payload=archive,
    )
    with pytest.raises(PlannerError, match="must be a verified RepositorySnapshot") as exc_info:
        await PipelinePlanner().plan(job, discovery, archive_snap)
    assert exc_info.value.error_code == "UNSUPPORTED_SNAPSHOT_PAYLOAD"

    # 5. Wrong snapshot hash rejected
    assert valid_snap.payload is not None
    corrupt_hash_snap = SnapshotOutput(
        snapshot_id="snap_1",
        snapshot_sha256="0" * 64,  # Mismatches payload.snapshot_sha256
        payload=valid_snap.payload,
    )
    with pytest.raises(PlannerError, match="identity or digest diverges") as exc_info:
        await PipelinePlanner().plan(job, discovery, corrupt_hash_snap)
    assert exc_info.value.error_code == "SNAPSHOT_IDENTITY_MISMATCH"

    # 5b. Manifest hash failure rejected (files tampered)
    tampered_repo_snap = valid_snap.payload.model_copy(
        update={"files": {"src/app.py": b"tampered_content"}}
    )
    tampered_snap = SnapshotOutput(
        snapshot_id="snap_1",
        snapshot_sha256=valid_snap.snapshot_sha256,
        payload=tampered_repo_snap,
    )
    with pytest.raises(PlannerError, match="manifest verification failed") as exc_info:
        await PipelinePlanner().plan(job, discovery, tampered_snap)
    assert exc_info.value.error_code == "SNAPSHOT_INTEGRITY_FAILED"

    # 6. Mismatched repo rejected
    wrong_repo_snap = _make_snapshot(
        _make_job(job_id=job.job_id, repo="other/repo"),
        {"src/app.py": b"print('ok')\n"},
    )
    with pytest.raises(PlannerError, match="Snapshot repo .* mismatches job repo") as exc_info:
        await PipelinePlanner().plan(job, discovery, wrong_repo_snap)
    assert exc_info.value.error_code == "SNAPSHOT_REPO_MISMATCH"

    # 7. Mismatched commit SHA rejected
    wrong_sha_snap = _make_snapshot(
        _make_job(job_id=job.job_id, commit_sha=SHA_B),
        {"src/app.py": b"print('ok')\n"},
    )
    with pytest.raises(PlannerError, match="Snapshot commit SHA .* mismatches job commit") as exc_info:
        await PipelinePlanner().plan(job, discovery, wrong_sha_snap)
    assert exc_info.value.error_code == "COMMIT_SHA_MISMATCH"


async def test_d6_4_1_medium02_mandatory_discovery_commit_sha() -> None:
    job = _make_job(allow_tests=False, commit_sha=SHA_A)
    snap = _make_snapshot(job, {"src/app.py": b"print('ok')\n"})

    # 1. Matching SHA accepted
    disc_valid = _python_discovery(commit_sha=SHA_A)
    plan = await PipelinePlanner().plan(job, disc_valid, snap)
    assert plan.commit_sha == SHA_A

    # 2. None rejected
    disc_none = _python_discovery(commit_sha=None)  # type: ignore[arg-type]
    with pytest.raises(PlannerError, match="Discovery commit SHA is required and cannot be empty") as exc_info:
        await PipelinePlanner().plan(job, disc_none, snap)
    assert exc_info.value.error_code == "DISCOVERY_MISSING_COMMIT_SHA"

    # 3. Empty string rejected
    disc_empty = _python_discovery(commit_sha="")
    with pytest.raises(PlannerError, match="Discovery commit SHA is required and cannot be empty") as exc_info:
        await PipelinePlanner().plan(job, disc_empty, snap)
    assert exc_info.value.error_code == "DISCOVERY_MISSING_COMMIT_SHA"

    # 4. Invalid SHA format rejected
    for bad_sha in ("not-a-sha", "1234", SHA_A.upper(), SHA_A[:-1] + "z"):
        disc_invalid = _python_discovery(commit_sha=bad_sha)
        with pytest.raises(PlannerError, match="Discovery commit SHA has invalid format") as exc_info:
            await PipelinePlanner().plan(job, disc_invalid, snap)
        assert exc_info.value.error_code == "DISCOVERY_INVALID_COMMIT_SHA"

    # 5. Different valid SHA rejected
    disc_other = _python_discovery(commit_sha=SHA_B)
    with pytest.raises(PlannerError, match="Discovery commit SHA .* mismatches job commit SHA") as exc_info:
        await PipelinePlanner().plan(job, disc_other, snap)
    assert exc_info.value.error_code == "DISCOVERY_COMMIT_MISMATCH"


def test_d6_4_1_low_unavailable_tool_entry_exit_code_invariant() -> None:
    # Positive: exit_code is strictly None by default
    entry_default = UnavailableToolEntry(
        tool_id="python.mypy",
        explanation="Test explanation",
    )
    assert entry_default.exit_code is None
    assert entry_default.execution_status == ExecutionStatus.UNAVAILABLE
    assert entry_default.analysis_outcome == AnalysisOutcome.NOT_APPLICABLE
    assert entry_default.reason_code == "DEFERRED_UNPROVISIONED_TOOLCHAIN"

    # Positive: explicit exit_code=None with INCONCLUSIVE outcome
    entry_explicit = UnavailableToolEntry(
        tool_id="python.mypy",
        execution_status=ExecutionStatus.UNAVAILABLE,
        analysis_outcome=AnalysisOutcome.INCONCLUSIVE,
        exit_code=None,
        reason_code="INCONCLUSIVE_UNSAFE_CONFIGURATION",
        explanation="Plugin detected",
    )
    assert entry_explicit.exit_code is None
    assert entry_explicit.analysis_outcome == AnalysisOutcome.INCONCLUSIVE

    # Positive: serializes cleanly and round-trips
    serialized = entry_explicit.model_dump_json()
    roundtrip = UnavailableToolEntry.model_validate_json(serialized)
    assert roundtrip == entry_explicit
    assert roundtrip.exit_code is None

    # Negative: non-None exit_code values strictly rejected
    with pytest.raises(ValidationError):
        UnavailableToolEntry(
            tool_id="python.mypy",
            explanation="Unsafe",
            exit_code=0,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        UnavailableToolEntry(
            tool_id="python.mypy",
            explanation="Unsafe",
            exit_code=1,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        UnavailableToolEntry(
            tool_id="python.mypy",
            explanation="Unsafe",
            exit_code=-1,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        UnavailableToolEntry(
            tool_id="python.mypy",
            explanation="Unsafe",
            exit_code="0",  # type: ignore[arg-type]
        )

    # Negative: extra forbidden fields rejected
    with pytest.raises(ValidationError):
        UnavailableToolEntry(
            tool_id="python.mypy",
            explanation="Unsafe",
            unexpected_field="disallowed",  # type: ignore[call-arg]
        )
