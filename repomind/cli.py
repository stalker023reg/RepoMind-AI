"""Command-line interface for RepoMind AI."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import click

from repomind.analysis.cross_audit import (
    choose_most_recent_compatible_baseline,
    compare_audits,
    load_audit_snapshot,
    write_cross_audit,
)
from repomind.connectors.gateway import SpritesGatewayError
from repomind.connectors.gemini import GeminiConnectorClient
from repomind.connectors.github import GitHubConnectorClient
from repomind.core.config import settings
from repomind.core.logging import setup_logging
from repomind.discovery.engine import ProjectDiscoveryEngine
from repomind.discovery.models import ProjectDiscoveryResult
from repomind.jobs.models import JobStatus, TaskProfile
from repomind.memory.store import MemoryStore
from repomind.pipeline.interfaces import CancellationToken
from repomind.reports.renderer import verify_report_artifacts
from repomind.snapshots.discovery_adapter import _SnapshotReadOnlyGitHubAdapter
from repomind.snapshots.models import RepositorySnapshot
from repomind.snapshots.sanitizer import SnapshotSanitizer
from repomind.tools.manager import ToolManager


@click.group()
@click.option(
    "--log-level", default=None, help="Override log level (INFO, DEBUG, WARNING)"
)
def main(log_level: str | None) -> None:
    """RepoMind AI — Autonomous AI Intelligence for Software Projects."""
    setup_logging(log_level)


@main.command()
def preflight() -> None:
    """Verify Sprites Gateway GitHub and Gemini connectors."""

    async def _run() -> None:
        gh = GitHubConnectorClient()
        gem = GeminiConnectorClient()

        user = await gh.get_authenticated_user()
        models = await gem.list_models()
        gen = await gem.generate_content(
            prompt="Respond with exactly: REPOMIND_OK",
            model=settings.gemini_model,
            temperature=0.0,
        )

        click.echo(
            json.dumps(
                {
                    "status": "OK",
                    "github_user": user.get("login"),
                    "gemini_models_count": len(models),
                    "gemini_model_used": gen.get("model_used"),
                    "gemini_response": gen.get("text"),
                },
                indent=2,
            )
        )

    asyncio.run(_run())


@main.command("compare-audits")
@click.option("--baseline-job", help="Explicit baseline RepoMind Job ID")
@click.option(
    "--latest-compatible-baseline",
    is_flag=True,
    help="Select the newest earlier successful compatible audit for this repository",
)
@click.option("--current-job", required=True, help="Explicit current RepoMind Job ID")
@click.option("--reports-dir", default="reports", show_default=True, type=click.Path(path_type=Path))
def compare_audits_command(
    baseline_job: str | None,
    latest_compatible_baseline: bool,
    current_job: str,
    reports_dir: Path,
) -> None:
    """Compare two persisted audits of the same repository using verified evidence."""
    store = MemoryStore()
    try:
        if bool(baseline_job) == latest_compatible_baseline:
            raise ValueError(
                "Provide exactly one of --baseline-job or --latest-compatible-baseline"
            )
        current = load_audit_snapshot(store, current_job, report_root=reports_dir)
        current_record = store.get_analysis_job(current_job)
        if current_record is None:
            raise ValueError(f"Audit job {current_job!r} does not exist")
        candidate_jobs = [
            job
            for job in store.list_analysis_jobs(limit=5000)
            if job.job_id != current_job
            and job.repo.casefold() == current.repository_id.casefold()
            and job.created_at < current_record.created_at
        ]
        candidate_jobs.sort(key=lambda item: (item.created_at, item.job_id), reverse=True)
        if baseline_job:
            baseline = load_audit_snapshot(
                store, baseline_job, report_root=reports_dir
            )
        else:
            candidates = [
                load_audit_snapshot(store, job.job_id, report_root=reports_dir)
                for job in candidate_jobs
            ]
            baseline = choose_most_recent_compatible_baseline(candidates, current)
        baseline_record = store.get_analysis_job(baseline.job_id)
        history = []
        if baseline_record is not None:
            prior_jobs = [
                job
                for job in candidate_jobs
                if job.job_id != baseline.job_id
                and job.repo.casefold() == current.repository_id.casefold()
                and job.created_at < baseline_record.created_at
            ]
            for prior_job in sorted(prior_jobs, key=lambda item: (item.created_at, item.job_id)):
                history.append(
                    load_audit_snapshot(
                        store, prior_job.job_id, report_root=reports_dir
                    )
                )
        report = compare_audits(baseline, current, history=history)
        markdown_path, json_path = write_cross_audit(report, reports_dir)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(
        json.dumps(
            {
                "baseline_job_id": report.baseline_job_id,
                "current_job_id": report.current_job_id,
                "summary": report.to_dict()["summary"],
                "markdown_report": str(markdown_path),
                "json_report": str(json_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@main.command("gemini-smoke")
def gemini_smoke() -> None:
    """Send one minimal live request through the configured Sprites Gemini Gateway."""

    async def _run() -> dict[str, object]:
        response = await GeminiConnectorClient().generate_content(
            "Reply with the exact text: REPOMIND_GEMINI_SMOKE_OK",
            model=settings.gemini_model,
            temperature=0.0,
            max_output_tokens=32,
        )
        return {
            "http_status": response.get("http_status"),
            "configured_model": settings.gemini_model,
            "model_used": response.get("model_used"),
            "model_version": response.get("model_version"),
            "finish_reason": response.get("finish_reason"),
            "usage_metadata": response.get("usage_metadata", {}),
        }

    try:
        click.echo(json.dumps(asyncio.run(_run()), indent=2, ensure_ascii=False))
    except SpritesGatewayError as exc:
        raise click.ClickException(str(exc)) from None


@main.command()
@click.option("--repo", required=True, help="Target GitHub repository (OWNER/REPO)")
@click.option("--branch", default=None, help="Optional branch/ref override")
@click.option(
    "--no-ai",
    is_flag=True,
    help="Run deterministic discovery without Gemini Function Calling",
)
@click.option(
    "--json-output", is_flag=True, help="Print full JSON result instead of summary"
)
def discover(repo: str, branch: str | None, no_ai: bool, json_output: bool) -> None:
    """Discover languages, frameworks, dependencies, CI/CD, entry points, and architecture."""

    async def _run() -> None:
        engine = ProjectDiscoveryEngine()
        result = await engine.discover(
            repo=repo, branch=branch, use_ai=not no_ai, save_report=True
        )

        if json_output:
            click.echo(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
            return

        slug = result.repo.replace("/", "__")
        click.echo(
            f"\n[RepoMind AI] Discovery Complete: {result.repo} ({result.branch})"
        )
        click.echo(
            f"Files: {result.total_files} | Profile: {result.architecture.recommended_profile if result.architecture else 'generic'}"
        )
        if result.languages:
            top_langs = ", ".join(
                f"{l.name} ({l.share_percent:.1f}%)" for l in result.languages[:4]
            )
            click.echo(f"Languages: {top_langs}")
        if result.frameworks:
            click.echo(
                f"Frameworks: {', '.join(f.name for f in result.frameworks[:8])}"
            )
        if result.test_frameworks:
            click.echo(
                f"Test Tools: {', '.join(t.name for t in result.test_frameworks)}"
            )
        click.echo(
            f"Dependencies parsed: {len(result.dependencies)} | CI configs: {len(result.ci_configs)}"
        )
        click.echo(
            f"AI Model: {result.model_used or 'deterministic-only'} | Tool calls: {len(result.tool_calls_log)}"
        )
        if result.tool_plan:
            planned_cnt = len(result.tool_plan.get("selected_tools", []))
            click.echo(f"Proposed Tools (Stage B Plan-Only): {planned_cnt}")
        click.echo(
            f"Reports saved: reports/DISCOVERY_{slug}.md & reports/DISCOVERY_{slug}.json\n"
        )

    asyncio.run(_run())


@main.command()
@click.option("--repo", required=True, help="Target GitHub repository (OWNER/REPO)")
@click.option(
    "--task",
    default="full_audit",
    type=click.Choice(["full_audit", "test_only", "security_audit", "static_analysis"]),
    help="Analysis task profile for tool selection",
)
@click.option(
    "--from-cache",
    is_flag=True,
    help="Plan from latest stored discovery snapshot instead of re-fetching",
)
@click.option(
    "--no-ai",
    is_flag=True,
    help="Skip Gemini Function Calling if running fresh discovery",
)
@click.option(
    "--target-os",
    default=None,
    type=click.Choice(["linux", "darwin", "windows"]),
    help="Override host OS check",
)
@click.option("--json-output", is_flag=True, help="Print full JSON plan")
def plan(
    repo: str,
    task: str,
    from_cache: bool,
    no_ai: bool,
    target_os: str | None,
    json_output: bool,
) -> None:
    """Generate a non-executing Stage B tool installation and execution plan."""

    async def _run() -> None:
        store = MemoryStore()
        discovery: ProjectDiscoveryResult | None = None

        if from_cache:
            cached = store.get_latest_discovery(repo)
            if not cached:
                raise click.ClickException(
                    f"No cached discovery snapshot found for '{repo}'. Run 'repomind discover' first."
                )
            discovery = ProjectDiscoveryResult.from_dict(cached)
        else:
            engine = ProjectDiscoveryEngine(memory_store=store)
            discovery = await engine.discover(
                repo=repo, use_ai=not no_ai, save_report=True, include_tool_plan=False
            )

        manager = ToolManager()
        tool_plan = manager.plan_tools(
            discovery, analysis_task=task, target_os=target_os
        )

        out_dir = Path("reports")
        out_dir.mkdir(parents=True, exist_ok=True)
        slug = discovery.repo.replace("/", "__")
        json_path = out_dir / f"TOOL_PLAN_{slug}.json"
        md_path = out_dir / f"TOOL_PLAN_{slug}.md"
        json_path.write_text(
            json.dumps(tool_plan.to_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        md_path.write_text(tool_plan.to_markdown(), encoding="utf-8")

        if json_output:
            click.echo(json.dumps(tool_plan.to_dict(), indent=2, ensure_ascii=False))
            return

        click.echo(
            f"\n[RepoMind AI] Stage B Tool Plan Complete: {tool_plan.repo} (profile={tool_plan.detected_profile})"
        )
        click.echo(
            f"Sandbox Implemented: {tool_plan.sandbox_implemented} | "
            f"Budgeted: {len(tool_plan.selected_tools)} | "
            f"Optional (UNKNOWN RAM): {len(tool_plan.optional_recommendations)} | "
            f"Not Available: {len(tool_plan.unavailable_tools)}"
        )
        click.echo(f"Reports saved: {md_path} & {json_path}\n")

    asyncio.run(_run())


@main.command()
@click.argument("github_repository_url")
@click.option("--ref", "requested_ref", default="main", show_default=True)
@click.option(
    "--task-profile",
    type=click.Choice([item.value for item in TaskProfile]),
    default=TaskProfile.FULL_AUDIT.value,
    show_default=True,
)
@click.option(
    "--instructions", default="", help="Analysis request (max 1000 characters)."
)
@click.option(
    "--allow-tests",
    is_flag=True,
    default=False,
    help="Explicitly authorize allowlisted repository tests inside a verified isolated Worker.",
)
@click.option("--no-ai", is_flag=True, help="Disable Gemini discovery and synthesis.")
@click.option(
    "--json-output", is_flag=True, help="Print the terminal job result as JSON."
)
@click.option("--database", type=click.Path(dir_okay=False), default=None)
@click.option("--report-dir", type=click.Path(file_okay=False), default="reports")
@click.option(
    "--wheel-dir", type=click.Path(file_okay=False), default="scripts/worker-wheels"
)
@click.option(
    "--wheel-lock",
    type=click.Path(exists=True, dir_okay=False),
    default="scripts/requirements-worker.lock",
)
def analyze(
    github_repository_url: str,
    requested_ref: str,
    task_profile: str,
    instructions: str,
    allow_tests: bool,
    no_ai: bool,
    json_output: bool,
    database: str | None,
    report_dir: str,
    wheel_dir: str,
    wheel_lock: str,
) -> None:
    """Run a commit-pinned engineering analysis of a GitHub repository."""

    async def _run() -> None:
        from repomind.pipeline.runtime import (
            build_job_intake,
            build_production_pipeline,
            create_sprites_client,
            load_verified_worker_bundle,
        )

        try:
            # Bundle validation happens before GitHub requests or any Sprite operation.
            wheel_bundle = load_verified_worker_bundle(
                wheel_dir=wheel_dir, lock_path=wheel_lock
            )
            sprites_client = create_sprites_client()
            store = MemoryStore(db_path=database or settings.database_path)
            intake = build_job_intake(store=store)
            submission = await intake.submit(
                {
                    "requested_url": github_repository_url,
                    "requested_ref": requested_ref,
                    "task_profile": task_profile,
                    "user_instructions": instructions,
                    "task_config": {
                        "allow_tests": allow_tests,
                        "use_ai_discovery": not no_ai,
                        "use_ai_synthesis": not no_ai,
                    },
                }
            )
            if not submission.created_new:
                cached = submission.cached_result
                result_payload = (
                    cached.model_dump(mode="json")
                    if cached is not None
                    else {
                        "job_id": submission.job.job_id,
                        "status": submission.job.status.value,
                        "outcome": submission.outcome,
                    }
                )
                if json_output:
                    click.echo(
                        json.dumps(result_payload, indent=2, ensure_ascii=False)
                    )
                else:
                    click.echo(
                        f"RepoMind job {result_payload.get('job_id', submission.job.job_id)}: "
                        f"{result_payload.get('status', submission.job.status.value)} "
                        f"({submission.outcome})"
                    )
                return

            pipeline = build_production_pipeline(
                store=store,
                sprites_client=sprites_client,
                wheel_bundle=wheel_bundle,
                report_dir=report_dir,
            )
            result = await pipeline.run_job(
                submission.job, cancellation_token=CancellationToken()
            )
            if json_output:
                click.echo(
                    json.dumps(
                        result.model_dump(mode="json"), indent=2, ensure_ascii=False
                    )
                )
            else:
                click.echo(
                    f"RepoMind job {result.job_id}: {result.status.value}"
                    + (f" — report: {result.markdown_path}" if result.markdown_path else "")
                    + (f" — {result.error_summary}" if result.error_summary else "")
                )
            if result.status not in (
                JobStatus.COMPLETED,
                JobStatus.COMPLETED_WITH_WARNINGS,
            ):
                raise click.exceptions.Exit(1)
        except click.exceptions.Exit:
            raise
        except Exception as exc:
            raise click.ClickException(str(exc)) from exc

    asyncio.run(_run())


@main.command("job-status")
@click.argument("job_id")
@click.option("--database", type=click.Path(dir_okay=False), default=None)
def job_status(job_id: str, database: str | None) -> None:
    """Show the persisted RepoMind job lifecycle and report references."""
    store = MemoryStore(db_path=database or settings.database_path)
    job = store.get_analysis_job(job_id)
    if job is None:
        raise click.ClickException(f"Unknown RepoMind job: {job_id}")
    report = store.get_analysis_report(job_id)
    click.echo(
        json.dumps(
            {
                "job": job.model_dump(mode="json"),
                "report": (
                    {
                        k: report.get(k)
                        for k in (
                            "report_id",
                            "overall_verdict",
                            "markdown_path",
                            "json_path",
                            "report_sha256",
                        )
                    }
                    if report
                    else None
                ),
            },
            indent=2,
            ensure_ascii=False,
        )
    )


@main.command("report")
@click.argument("job_id")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["markdown", "json"]),
    default="markdown",
)
@click.option("--database", type=click.Path(dir_okay=False), default=None)
@click.option("--report-dir", type=click.Path(file_okay=False), default="reports")
def show_report(
    job_id: str, output_format: str, database: str | None, report_dir: str
) -> None:
    """Print a previously generated engineering report."""
    store = MemoryStore(db_path=database or settings.database_path)
    record = store.get_analysis_report(job_id)
    if record is None:
        raise click.ClickException(f"No persisted report for job {job_id}")
    try:
        markdown, json_text = verify_report_artifacts(record, report_root=report_dir)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(markdown if output_format == "markdown" else json_text, nl=False)


def _build_reference_fixture_tarball() -> bytes:
    """Build deterministic D6.1.4 non-executing 3-file + stripped-secret mock tarball."""
    buf = io.BytesIO()
    entries = [
        ("example-org-sample-python-cli-8d4c7f3/README.md", b"# Example Repo\n", 0o644),
        (
            "example-org-sample-python-cli-8d4c7f3/bin/run.sh",
            b"#!/bin/sh\necho ok\n",
            0o755,
        ),
        (
            "example-org-sample-python-cli-8d4c7f3/src/app.py",
            b"def main() -> int:\n    return 0\n",
            0o644,
        ),
        (
            "example-org-sample-python-cli-8d4c7f3/.git/HEAD",
            b"ref: refs/heads/main\n",
            0o644,
        ),
        ("example-org-sample-python-cli-8d4c7f3/.env", b"SECRET=mock\n", 0o644),
    ]
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, mode in entries:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@main.command("verify-snapshot")
@click.option(
    "--tarball",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    default=None,
    help="Optional local .tar.gz fixture path (read-only sanitized; never executed)",
)
@click.option(
    "--repo",
    default="example-org/sample-python-cli",
    help="Fixture OWNER/REPO identifier",
)
@click.option(
    "--commit-sha",
    default="8d4c7f3b9a1e2f0a4b5c6d7e8f9a0b1c2d3e4f5a",
    help="Pinned 40-hex commit SHA for fixture verification",
)
@click.option("--json-output", is_flag=True, help="Print full verification JSON output")
def verify_snapshot(
    tarball: str | None,
    repo: str,
    commit_sha: str,
    json_output: bool,
) -> None:
    """Safely verify D6.3 snapshot sanitization and deterministic Stage A discovery on a mock fixture."""

    async def _run() -> None:
        raw_bytes = (
            Path(tarball).read_bytes()
            if tarball
            else _build_reference_fixture_tarball()
        )
        bundle = SnapshotSanitizer().sanitize_tarball(
            repo=repo,
            commit_sha=commit_sha,
            raw_tarball_bytes=raw_bytes,
            strip_top_dir=True,
        )
        snapshot = RepositorySnapshot(
            snapshot_id=f"snap_{commit_sha[:8]}_{bundle.manifest.snapshot_sha256[:8]}",
            job_id="cli_fixture",
            repo=repo,
            commit_sha=commit_sha,
            snapshot_sha256=bundle.manifest.snapshot_sha256,
            compressed_bytes=bundle.archive.compressed_bytes,
            extracted_bytes=bundle.archive.extracted_bytes,
            file_count=bundle.manifest.file_count,
            stripped_count=len(bundle.archive.stripped_entries),
            stripped_entries=bundle.manifest.stripped_entries,
            file_modes=dict(bundle.file_modes),
            sanitization_passed=True,
            manifest=bundle.manifest,
            created_at=datetime.now(UTC).isoformat(),
            html_url=f"https://github.com/{repo}",
            files=dict(bundle.archive.files),
        )
        adapter = _SnapshotReadOnlyGitHubAdapter(snapshot)
        engine = ProjectDiscoveryEngine(github=adapter)  # type: ignore[arg-type]
        discovery = await engine.discover(
            repo=repo,
            branch=commit_sha,
            commit_sha=commit_sha,
            use_ai=False,
            save_report=False,
            include_tool_plan=False,
        )
        profile = (
            discovery.architecture.recommended_profile
            if discovery.architecture
            else "generic"
        )
        stripped_list = list(snapshot.stripped_entries)
        summary = {
            "status": "OK",
            "repo": discovery.repo,
            "commit_sha": discovery.commit_sha,
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_sha256": snapshot.snapshot_sha256,
            "file_count": snapshot.file_count,
            "stripped_entries": stripped_list,
            "detected_profile": profile,
            "languages": [lang.name for lang in discovery.languages],
        }
        if json_output:
            click.echo(json.dumps(summary, indent=2, ensure_ascii=False))
        else:
            click.echo(
                f"[RepoMind AI] D6.3 Fixture Verified: {discovery.repo}@{commit_sha[:10]} "
                f"sha256={snapshot.snapshot_sha256[:16]}... files={snapshot.file_count} "
                f"stripped={len(stripped_list)} profile={profile}"
            )

    asyncio.run(_run())


if __name__ == "__main__":
    main()
