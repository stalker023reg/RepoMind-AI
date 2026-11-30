"""Regression tests for Stage D4.1 Security Remediation (HIGH-01..03, MEDIUM-01..03, LOW-01)."""

from __future__ import annotations

import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from repomind.memory.store import MemoryStore
from repomind.sandbox.client import BoundedStreamBuffer, MockSpritesClient, SpritesPyAdapter
from repomind.sandbox.executor import SandboxToolExecutor
from repomind.sandbox.lifecycle import SandboxLifecycleManager
from repomind.sandbox.models import SandboxJobRequest, SandboxLimits, SanitizedArchive
from repomind.sandbox.transfer import ArchiveSanitizationError, ArchiveSanitizer
from repomind.tools.catalog import ToolCatalog
from repomind.tools.models import (
    InstallationSpec,
    PlannedToolEntry,
    ResourceRequirements,
    ToolAvailability,
    ToolPlan,
)


def _build_tar(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in entries:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_high01_bounded_stream_buffer_and_adapter_read_file_never_buffers_oversized() -> None:
    buf = BoundedStreamBuffer(max_bytes=5)
    buf.write(b"hello ")
    buf.write(b"world")
    assert buf.getvalue() == b"hello"
    assert buf.truncated is True


@pytest.mark.asyncio
async def test_high01_high02_sprites_py_adapter_uses_stat_and_head_on_large_files() -> None:
    import sprites

    assert hasattr(sprites, "AsyncSpritesClient")
    adapter = SpritesPyAdapter(token="dummy-control-plane-token")

    read_bytes_called = False
    head_cmd_called = False

    class _FakePath:
        async def stat(self):
            return SimpleNamespace(size=10_000_000)

        async def read_bytes(self) -> bytes:
            nonlocal read_bytes_called
            read_bytes_called = True
            return b"SHOULD NOT BE CALLED"

    class _FakeFS:
        def __truediv__(self, other: str) -> _FakePath:
            return _FakePath()

    class _FakeCmd:
        def __init__(self, stdout_buf: BoundedStreamBuffer) -> None:
            self._stdout = stdout_buf

        async def run(self) -> int:
            self._stdout.write(b'{"bounded": true}')
            return 0

    class _FakeSprite:
        def filesystem(self, root: str) -> _FakeFS:
            return _FakeFS()

        def command(self, *args, stdout=None, stderr=None, timeout=None):
            nonlocal head_cmd_called
            if args[:2] == ("head", "-c"):
                head_cmd_called = True
            return _FakeCmd(stdout)

    class _FakeClient:
        def sprite(self, name: str) -> _FakeSprite:
            return _FakeSprite()

    adapter._sdk_client = _FakeClient()
    data = await adapter.read_file("repomind-worker-1", "/workspace/results/out.json", max_bytes=1024)
    assert read_bytes_called is False
    assert head_cmd_called is True
    assert data == b'{"bounded": true}'


@pytest.mark.asyncio
async def test_high03_and_low01_static_analyzers_run_before_test_runner_and_strict_ulimit() -> None:
    client = MockSpritesClient()
    await client.create_sprite("repomind-worker-order01")

    dummy_avail = ToolAvailability("x", "NOT_AVAILABLE", False, False, None, True, "linux")
    dummy_inst = InstallationSpec("pip", "x", None, "https://example.com")
    # Put pytest FIRST in selected_tools to verify executor reorders static analyzers before test_runner
    plan = ToolPlan(
        repo="owner/repo",
        branch="main",
        detected_profile="python",
        analysis_task="full_audit",
        selected_tools=[
            PlannedToolEntry("python.pytest", "Pytest", "test_runner", 10, 50, [], dummy_avail, True, "PLAN", "BUDGETED", False, dummy_inst, ["pytest"], "junit_xml", ResourceRequirements(256, 40, False, "ESTIMATED")),
            PlannedToolEntry("python.ruff", "Ruff", "linter", 20, 40, [], dummy_avail, True, "PLAN", "BUDGETED", False, dummy_inst, ["ruff"], "json", ResourceRequirements(128, 35, False, "ESTIMATED")),
            PlannedToolEntry("python.bandit", "Bandit", "security_scanner", 25, 35, [], dummy_avail, True, "PLAN", "BUDGETED", False, dummy_inst, ["bandit"], "json", ResourceRequirements(192, 30, False, "ESTIMATED")),
        ],
    )
    req = SandboxJobRequest(job_id="order01", repo="owner/repo", commit_sha="a" * 40, tool_plan=plan)
    executor = SandboxToolExecutor(client=client, catalog=ToolCatalog())
    results = await executor.execute_plan(sprite_name="repomind-worker-order01", request=req)

    assert [r.tool_id for r in results] == ["python.ruff", "python.bandit", "python.pytest"]
    cmd_logs = [c for c in client.call_log if c.startswith("run_command:")]
    assert "ruff" in cmd_logs[0]
    assert "bandit" in cmd_logs[1]
    assert "pytest" in cmd_logs[2]
    # LOW-01: no '|| true' bypassing ulimit -v
    for cmd in cmd_logs:
        assert "ulimit -v 1048576 &&" in cmd
        assert "|| true" not in cmd


@pytest.mark.asyncio
async def test_medium01_large_valid_json_above_stdout_cap_succeeds_via_result_file() -> None:
    client = MockSpritesClient()
    await client.create_sprite("repomind-worker-json001")

    dummy_avail = ToolAvailability("x", "NOT_AVAILABLE", False, False, None, True, "linux")
    dummy_inst = InstallationSpec("pip", "x", None, "https://example.com")
    plan = ToolPlan(
        repo="owner/repo",
        branch="main",
        detected_profile="python",
        analysis_task="full_audit",
        selected_tools=[
            PlannedToolEntry("python.ruff", "Ruff", "linter", 20, 40, [], dummy_avail, True, "PLAN", "BUDGETED", False, dummy_inst, ["ruff"], "json", ResourceRequirements(128, 35, False, "ESTIMATED")),
        ],
    )
    # Generate ~2 KB valid JSON while setting max_stdout_bytes=128 and max_result_json_bytes=10000
    large_payload = json.dumps([{"filename": "/workspace/a.py", "location": {"row": i}, "code": "F401", "message": "x" * 20} for i in range(30)]).encode("utf-8")
    assert len(large_payload) > 128

    client.command_files["ruff"] = {"/workspace/results/python_ruff.json": large_payload}
    limits = SandboxLimits(max_stdout_bytes=128, max_result_json_bytes=10_000)
    req = SandboxJobRequest(job_id="json001", repo="owner/repo", commit_sha="a" * 40, tool_plan=plan, limits=limits)
    archive = SanitizedArchive(repo="owner/repo", commit_sha="a" * 40, files={"a.py": b"x=1\n"}, compressed_bytes=10, extracted_bytes=4)

    executor = SandboxToolExecutor(client=client, limits=limits)
    results = await executor.execute_plan(sprite_name="repomind-worker-json001", request=req, archive=archive)
    assert results[0].status == "PASSED"
    assert results[0].truncated_result is False
    assert isinstance(results[0].parsed_payload, list)
    assert len(results[0].parsed_payload) == 30


def test_medium02_git_only_archive_never_strips_dot_git_and_header_bomb_aborts() -> None:
    # 1) Archive containing ONLY .git/config and .git/hooks/pre-commit must strip all entries
    tb_git = _build_tar([
        (".git/config", b"[core]\n"),
        (".git/hooks/pre-commit", b"#!/bin/sh\n"),
    ])
    clean = ArchiveSanitizer().sanitize_tarball(repo="owner/repo", commit_sha="a" * 40, raw_tarball_bytes=tb_git)
    assert clean.files == {}
    assert ".git/config" in clean.stripped_entries
    assert ".git/hooks/pre-commit" in clean.stripped_entries

    # 2) Header-count limit aborts streaming early (max_files=1 -> max_headers=66)
    many = [(f"repo/f{i}.txt", b"a") for i in range(70)]
    tb_many = _build_tar(many)
    with pytest.raises(ArchiveSanitizationError, match="header count"):
        ArchiveSanitizer(SandboxLimits(max_files=1)).sanitize_tarball(
            repo="owner/repo", commit_sha="a" * 40, raw_tarball_bytes=tb_many
        )


def test_medium03_validation_rejects_bad_repo_and_lock_ttl_less_than_job_timeout() -> None:
    plan = ToolPlan(repo="owner/repo", branch="main", detected_profile="python", analysis_task="full_audit")

    with pytest.raises(ValueError, match="OWNER/REPO"):
        SandboxJobRequest(job_id="val00001", repo="not_a_repo", commit_sha="a" * 40, tool_plan=plan).validate()

    with pytest.raises(ValueError, match="lock_ttl_seconds"):
        SandboxJobRequest(
            job_id="val00001",
            repo="owner/repo",
            commit_sha="a" * 40,
            tool_plan=plan,
            limits=SandboxLimits(job_timeout_seconds=180, lock_ttl_seconds=120),
        ).validate()


@pytest.mark.asyncio
async def test_low01_ambiguous_create_sprite_failure_still_attempts_cleanup(tmp_path) -> None:
    client = MockSpritesClient()
    client.fail_on_create = TimeoutError("API response lost after create")
    store = MemoryStore(db_path=str(tmp_path / "ambig.sqlite"))
    mgr = SandboxLifecycleManager(client=client, store=store)

    plan = ToolPlan(repo="owner/repo", branch="main", detected_profile="python", analysis_task="full_audit")
    req = SandboxJobRequest(job_id="ambig001", repo="owner/repo", commit_sha="a" * 40, tool_plan=plan)
    archive = SanitizedArchive(repo="owner/repo", commit_sha="a" * 40, files={"a.py": b"x=1"}, compressed_bytes=10, extracted_bytes=3)

    async def _exec(sprite_name: str, r: SandboxJobRequest):
        return []

    res = await mgr.run_job(request=req, archive=archive, executor_fn=_exec)
    assert res.overall_status in ("FAILED", "TIMED_OUT")
    assert "destroy_sprite:repomind-worker-ambig001" in client.call_log
