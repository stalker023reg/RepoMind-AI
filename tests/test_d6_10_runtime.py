"""D6.10 production adapter and CLI preflight integration regressions."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from repomind.cli import main
from repomind.jobs.models import AnalysisJob, TaskProfile
from repomind.memory.store import MemoryStore
from repomind.pipeline import runtime
from repomind.pipeline.runtime import (
    SpriteWorkerCleanup,
    SpriteWorkerProvisioner,
    _wheel_supports_linux_x86_64_cp313,
    build_job_intake,
    build_production_pipeline,
    load_verified_worker_bundle,
)
from repomind.sandbox.client import MockSpritesClient
from repomind.sandbox.wheels import VerifiedWheelFile, WheelBundle, WheelLockEntry

SHA = "a" * 40
NOW = datetime.now(UTC).isoformat()


def _job() -> AnalysisJob:
    job_id = "job_runtime_01"
    return AnalysisJob(
        job_id=job_id,
        worker_name=f"repomind-worker-{job_id}",
        repo="owner/project",
        requested_ref="main",
        resolved_commit_sha=SHA,
        task_profile=TaskProfile.FULL_AUDIT,
        idempotency_key=hashlib.sha256(job_id.encode()).hexdigest(),
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.mark.asyncio
async def test_provisioner_applies_and_reads_back_policy_before_transfer(
    tmp_path,
) -> None:
    store = MemoryStore(db_path=str(tmp_path / "jobs.db"))
    client = MockSpritesClient()
    output = await SpriteWorkerProvisioner(client, store).create_and_apply_policy(
        _job()
    )
    assert output.policy_config_verified is True
    assert client.call_log[:3] == [
        "create_sprite:repomind-worker-job_runtime_01",
        "set_network_policy:repomind-worker-job_runtime_01",
        "get_network_policy:repomind-worker-job_runtime_01",
    ]
    assert not any(item.startswith("write_file:") for item in client.call_log)
    assert await SpriteWorkerCleanup(client, store).cleanup_worker(_job()) is True
    assert not client.sprites


@pytest.mark.asyncio
async def test_policy_readback_mismatch_fails_before_any_upload(tmp_path) -> None:
    store = MemoryStore(db_path=str(tmp_path / "jobs.db"))
    client = MockSpritesClient()
    client.corrupt_verified_policy = [{"domain": "*", "action": "allow"}]
    with pytest.raises(RuntimeError, match="readback"):
        await SpriteWorkerProvisioner(client, store).create_and_apply_policy(_job())
    assert not any(item.startswith("write_file:") for item in client.call_log)
    assert await SpriteWorkerCleanup(client, store).cleanup_worker(_job()) is True
    assert not client.sprites


def test_analyze_rejects_missing_wheel_bundle_before_external_requests(
    tmp_path,
) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "analyze",
            "https://github.com/owner/project",
            "--wheel-dir",
            str(tmp_path / "missing-wheels"),
        ],
    )
    assert result.exit_code != 0
    assert "Wheel directory not found" in result.output


class _FakeGitHub:
    async def resolve_commit_sha(self, repo: str, requested_ref: str) -> str:
        assert repo == "owner/project"
        assert requested_ref == "main"
        return SHA

    async def download_tarball(self, **kwargs):
        return SimpleNamespace(
            repo=kwargs["repo"],
            commit_sha=kwargs["commit_sha"],
            verified_commit_sha=kwargs["commit_sha"],
            raw_bytes=_tarball(),
            source_url="https://example.invalid/mock.tar.gz",
            headers={},
        )

    async def get_repo_metadata(self, repo: str):
        return SimpleNamespace(
            description="mock repository",
            html_url=f"https://github.com/{repo}",
            default_branch="main",
        )


class _FakeGemini:
    def __init__(self) -> None:
        self.calls = 0

    async def generate_content(self, *args, **kwargs):
        self.calls += 1
        return {
            "text": (
                '{"repository_overview":"Mock repository analyzed.",'
                '"architecture_analysis":"A small Python module.",'
                '"dependency_analysis":"No dependency manifests found.",'
                '"insights":[],"recommendations":[],"limitations":[]}'
            ),
            "model_used": "deterministic-test-fake",
            "usage_metadata": {
                "prompt_token_count": 21,
                "candidate_token_count": 13,
                "total_token_count": 34,
                "model_version": "deterministic-test-fake",
                "finish_reason": "STOP",
            },
        }

def _tarball() -> bytes:
    data = b"def main():\n    return 0\n"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("project-123/src/app.py")
        info.size = len(data)
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _mock_bundle() -> WheelBundle:
    """Make opaque test bytes for MockSpritesClient only; these are not installable wheels."""
    data = b"mock-only-data-never-installed"
    digest = hashlib.sha256(data).hexdigest()
    return WheelBundle(
        lock_entries=(WheelLockEntry("ruff", "0.0.0", digest),),
        lockfile_bytes=f"ruff==0.0.0 --hash=sha256:{digest}\n".encode(),
        wheels=(
            VerifiedWheelFile(
                filename="ruff-0.0.0-py3-none-any.whl",
                package_name="ruff",
                version="0.0.0",
                sha256=digest,
                data=data,
            ),
        ),
        total_bytes=len(data),
    )


def test_real_worker_bundle_is_complete_and_platform_compatible() -> None:
    bundle = load_verified_worker_bundle(
        wheel_dir="scripts/worker-wheels",
        lock_path="scripts/requirements-worker.lock",
    )
    assert len(bundle.wheels) == len(bundle.lock_entries) == 19
    assert bundle.total_bytes == sum(len(wheel.data) for wheel in bundle.wheels)
    assert all(
        _wheel_supports_linux_x86_64_cp313(wheel.filename)
        for wheel in bundle.wheels
    )


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("example-1.0-py3-none-any.whl", True),
        ("example-1.0-cp313-cp313-manylinux_2_17_x86_64.whl", True),
        ("example-1.0-cp39-abi3-manylinux2014_x86_64.whl", True),
        ("example-1.0-cp311-cp311-win_amd64.whl", False),
        ("example-1.0-cp313-cp313-macosx_14_0_arm64.whl", False),
    ],
)
def test_worker_wheel_tags_are_checked_for_linux_python313(
    filename: str, expected: bool
) -> None:
    assert _wheel_supports_linux_x86_64_cp313(filename) is expected


@pytest.mark.asyncio
async def test_composed_pipeline_policy_failure_cleans_worker_before_transfer(
    tmp_path,
) -> None:
    store = MemoryStore(db_path=str(tmp_path / "jobs.db"))
    github = _FakeGitHub()
    intake = build_job_intake(store=store, ref_resolver=github)
    submission = await intake.submit(
        {
            "requested_url": "https://github.com/owner/project",
            "task_config": {"use_ai_discovery": False, "use_ai_synthesis": False},
        }
    )
    assert submission.created_new

    sprites = MockSpritesClient()
    sprites.corrupt_verified_policy = [{"domain": "*", "action": "allow"}]
    pipeline = build_production_pipeline(
        store=store,
        sprites_client=sprites,
        wheel_bundle=_mock_bundle(),
        github_client=github,  # type: ignore[arg-type]
        report_dir=tmp_path / "reports",
    )

    result = await pipeline.run_job(submission.job)

    assert result.status.value == "FAILED"
    assert result.policy_config_verified is False
    assert result.worker_destroyed is True
    assert not any(call.startswith("write_file:") for call in sprites.call_log)
    assert "destroy_sprite:" + submission.job.worker_name in sprites.call_log
    assert not sprites.sprites


@pytest.mark.asyncio
async def test_composed_pipeline_completes_and_persists_retrievable_report(
    tmp_path,
) -> None:
    db_path = tmp_path / "jobs.db"
    report_dir = tmp_path / "reports"
    store = MemoryStore(db_path=str(db_path))
    github = _FakeGitHub()
    gemini = _FakeGemini()
    intake = build_job_intake(store=store, ref_resolver=github)
    request = {
        "requested_url": "https://github.com/owner/project",
        "requested_ref": "main",
        "task_config": {"use_ai_discovery": False, "use_ai_synthesis": True},
    }
    submission = await intake.submit(request)
    sprites = MockSpritesClient()
    sprites.command_files = {
        "ruff check": {
            "/workspace/results/python_ruff.json": b"[]",
        },
        "bandit": {
            "/workspace/results/python_bandit.json": b'{"results": []}',
        },
    }
    pipeline = build_production_pipeline(
        store=store,
        sprites_client=sprites,
        wheel_bundle=_mock_bundle(),
        github_client=github,  # type: ignore[arg-type]
        gemini_client=gemini,  # type: ignore[arg-type]
        report_dir=report_dir,
        artifact_dir=tmp_path / "artifacts",
    )

    result = await pipeline.run_job(submission.job)

    assert result.status.value in {"COMPLETED", "COMPLETED_WITH_WARNINGS"}
    assert result.report_id
    assert result.policy_config_verified is True
    assert result.worker_destroyed is True
    persisted_job = store.get_analysis_job(submission.job.job_id)
    persisted_report = store.get_analysis_report(submission.job.job_id)
    assert persisted_job is not None
    assert persisted_job.resolved_commit_sha == SHA
    assert persisted_job.static_evidence_frozen is True
    assert persisted_job.worker_destroyed is True
    assert persisted_report is not None
    report_markdown = Path(persisted_report["markdown_path"]).read_text(encoding="utf-8")
    report_json = json.loads(Path(persisted_report["json_path"]).read_text(encoding="utf-8"))
    assert "owner/project" in report_markdown
    assert SHA in report_markdown
    assert report_json["repo"] == "owner/project"
    assert report_json["commit_sha"] == SHA
    assert report_json["report_sha256"]
    assert report_json["synthesis_status"] == "NO_FINDINGS"
    assert report_json["synthesis_usage_metadata"] == {}
    assert persisted_report["report"]["synthesis_usage_metadata"] == {}
    assert "AI synthesis status: NO_FINDINGS" in report_markdown
    assert "AI finding coverage: 0/0 findings across 0 groups" in report_markdown
    assert "AI usage metadata: {}" in report_markdown
    assert gemini.calls == 0
    assert not sprites.sprites

    read_report = CliRunner().invoke(
        main,
        [
            "report",
            submission.job.job_id,
            "--database",
            str(db_path),
            "--report-dir",
            str(report_dir),
        ],
    )
    read_status = CliRunner().invoke(
        main,
        ["job-status", submission.job.job_id, "--database", str(db_path)],
    )
    assert read_report.exit_code == 0, read_report.output
    assert "owner/project" in read_report.output
    assert read_status.exit_code == 0
    assert submission.job.job_id in read_status.output
    read_report_json = CliRunner().invoke(
        main,
        [
            "report",
            submission.job.job_id,
            "--format",
            "json",
            "--database",
            str(db_path),
            "--report-dir",
            str(report_dir),
        ],
    )
    assert read_report_json.exit_code == 0
    assert json.loads(read_report_json.output)["report_sha256"] == report_json["report_sha256"]

    markdown_path = Path(persisted_report["markdown_path"])
    json_path = Path(persisted_report["json_path"])
    original_markdown = markdown_path.read_text(encoding="utf-8")
    original_json = json_path.read_text(encoding="utf-8")
    markdown_path.write_text(original_markdown + "tampered", encoding="utf-8")
    corrupted_markdown = CliRunner().invoke(
        main,
        [
            "report",
            submission.job.job_id,
            "--database",
            str(db_path),
            "--report-dir",
            str(report_dir),
        ],
    )
    assert corrupted_markdown.exit_code != 0
    assert corrupted_markdown.output.strip() == (
        "Error: Persisted report integrity verification failed"
    )
    markdown_path.write_text(original_markdown, encoding="utf-8")

    modified_report = json.loads(original_json)
    modified_report["overall_verdict"] = "TAMPERED"
    json_path.write_text(json.dumps(modified_report), encoding="utf-8")
    tampered_json = CliRunner().invoke(
        main,
        [
            "report",
            submission.job.job_id,
            "--format",
            "json",
            "--database",
            str(db_path),
            "--report-dir",
            str(report_dir),
        ],
    )
    assert tampered_json.exit_code != 0
    assert tampered_json.output.strip() == (
        "Error: Persisted report integrity verification failed"
    )

    json_path.write_text("{corrupted JSON", encoding="utf-8")
    corrupted_json = CliRunner().invoke(
        main,
        [
            "report",
            submission.job.job_id,
            "--format",
            "json",
            "--database",
            str(db_path),
            "--report-dir",
            str(report_dir),
        ],
    )
    assert corrupted_json.exit_code != 0
    assert corrupted_json.output.strip() == (
        "Error: Persisted report integrity verification failed"
    )
    json_path.write_text(original_json, encoding="utf-8")

    sprite_creates_before_retry = sum(
        call.startswith("create_sprite:") for call in sprites.call_log
    )
    repeated = await intake.submit(request)
    assert not repeated.created_new
    assert repeated.job.job_id == submission.job.job_id
    assert repeated.cached_result is not None
    assert sum(call.startswith("create_sprite:") for call in sprites.call_log) == sprite_creates_before_retry

    calls = sprites.call_log
    policy_read = next(i for i, call in enumerate(calls) if call.startswith("get_network_policy:"))
    first_upload = next(i for i, call in enumerate(calls) if call.startswith("write_file:"))
    first_command = next(i for i, call in enumerate(calls) if call.startswith("run_command:"))
    repository_file_upload = next(
        i for i, call in enumerate(calls) if call.endswith(":/workspace/src/app.py")
    )
    destroy = next(i for i, call in enumerate(calls) if call.startswith("destroy_sprite:"))
    absence_readback = next(i for i, call in enumerate(calls) if call.startswith("list_sprites:"))
    assert (
        policy_read
        < first_upload
        < repository_file_upload
        < first_command
        < destroy
        < absence_readback
    )
    assert not any("pytest -q" in call for call in calls)


def test_analyze_cli_runs_safe_mock_workflow_and_cached_json_retry(
    tmp_path, monkeypatch
) -> None:
    github = _FakeGitHub()
    sprites = MockSpritesClient()
    sprites.command_files = {
        "ruff check": {"/workspace/results/python_ruff.json": b"[]"},
        "bandit": {"/workspace/results/python_bandit.json": b'{"results": []}'},
    }
    gemini = _FakeGemini()
    real_build_intake = runtime.build_job_intake
    real_build_pipeline = runtime.build_production_pipeline
    monkeypatch.setattr(runtime, "create_sprites_client", lambda: sprites)
    monkeypatch.setattr(
        runtime,
        "build_job_intake",
        lambda *, store: real_build_intake(store=store, ref_resolver=github),
    )

    def build_pipeline(**kwargs):
        return real_build_pipeline(
            **kwargs, github_client=github, gemini_client=gemini
        )

    monkeypatch.setattr(runtime, "build_production_pipeline", build_pipeline)
    args = [
        "analyze",
        "https://github.com/owner/project",
        "--no-ai",
        "--wheel-dir",
        "scripts/worker-wheels",
        "--database",
        str(tmp_path / "cli.db"),
        "--report-dir",
        str(tmp_path / "cli-reports"),
    ]
    runner = CliRunner()

    first = runner.invoke(main, args)

    assert first.exit_code == 0, first.output
    assert "RepoMind job" in first.output
    assert "COMPLETED" in first.output
    assert len([x for x in sprites.call_log if x.startswith("create_sprite:")]) == 1

    second = runner.invoke(main, [*args, "--json-output"])

    assert second.exit_code == 0, second.output
    cached_payload = json.loads(second.output)
    assert cached_payload["status"] in {"COMPLETED", "COMPLETED_WITH_WARNINGS"}
    assert cached_payload["report_id"]
    assert len([x for x in sprites.call_log if x.startswith("create_sprite:")]) == 1
    assert gemini.calls == 0  # --no-ai disables discovery and report synthesis
