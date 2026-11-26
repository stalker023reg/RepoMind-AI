"""Command-line interface for RepoMind AI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import click

from repomind.connectors.gemini import GeminiConnectorClient
from repomind.connectors.github import GitHubConnectorClient
from repomind.core.config import settings
from repomind.core.logging import setup_logging
from repomind.discovery.engine import ProjectDiscoveryEngine
from repomind.discovery.models import ProjectDiscoveryResult
from repomind.memory.store import MemoryStore
from repomind.tools.manager import ToolManager


@click.group()
@click.option("--log-level", default=None, help="Override log level (INFO, DEBUG, WARNING)")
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
            model=settings.primary_gemini_model,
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


@main.command()
@click.option("--repo", required=True, help="Target GitHub repository (OWNER/REPO)")
@click.option("--branch", default=None, help="Optional branch/ref override")
@click.option("--no-ai", is_flag=True, help="Run deterministic discovery without Gemini Function Calling")
@click.option("--json-output", is_flag=True, help="Print full JSON result instead of summary")
def discover(repo: str, branch: str | None, no_ai: bool, json_output: bool) -> None:
    """Discover languages, frameworks, dependencies, CI/CD, entry points, and architecture."""

    async def _run() -> None:
        engine = ProjectDiscoveryEngine()
        result = await engine.discover(repo=repo, branch=branch, use_ai=not no_ai, save_report=True)

        if json_output:
            click.echo(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
            return

        slug = result.repo.replace("/", "__")
        click.echo(f"\n[RepoMind AI] Discovery Complete: {result.repo} ({result.branch})")
        click.echo(f"Files: {result.total_files} | Profile: {result.architecture.recommended_profile if result.architecture else 'generic'}")
        if result.languages:
            top_langs = ", ".join(f"{l.name} ({l.share_percent:.1f}%)" for l in result.languages[:4])
            click.echo(f"Languages: {top_langs}")
        if result.frameworks:
            click.echo(f"Frameworks: {', '.join(f.name for f in result.frameworks[:8])}")
        if result.test_frameworks:
            click.echo(f"Test Tools: {', '.join(t.name for t in result.test_frameworks)}")
        click.echo(f"Dependencies parsed: {len(result.dependencies)} | CI configs: {len(result.ci_configs)}")
        click.echo(f"AI Model: {result.model_used or 'deterministic-only'} | Tool calls: {len(result.tool_calls_log)}")
        if result.tool_plan:
            planned_cnt = len(result.tool_plan.get("selected_tools", []))
            click.echo(f"Proposed Tools (Stage B Plan-Only): {planned_cnt}")
        click.echo(f"Reports saved: reports/DISCOVERY_{slug}.md & reports/DISCOVERY_{slug}.json\n")

    asyncio.run(_run())


@main.command()
@click.option("--repo", required=True, help="Target GitHub repository (OWNER/REPO)")
@click.option(
    "--task",
    default="full_audit",
    type=click.Choice(["full_audit", "test_only", "security_audit", "static_analysis"]),
    help="Analysis task profile for tool selection",
)
@click.option("--from-cache", is_flag=True, help="Plan from latest stored discovery snapshot instead of re-fetching")
@click.option("--no-ai", is_flag=True, help="Skip Gemini Function Calling if running fresh discovery")
@click.option("--target-os", default=None, type=click.Choice(["linux", "darwin", "windows"]), help="Override host OS check")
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
                raise click.ClickException(f"No cached discovery snapshot found for '{repo}'. Run 'repomind discover' first.")
            discovery = ProjectDiscoveryResult.from_dict(cached)
        else:
            engine = ProjectDiscoveryEngine(memory_store=store)
            discovery = await engine.discover(repo=repo, use_ai=not no_ai, save_report=True, include_tool_plan=False)

        manager = ToolManager()
        tool_plan = manager.plan_tools(discovery, analysis_task=task, target_os=target_os)

        out_dir = Path("reports")
        out_dir.mkdir(parents=True, exist_ok=True)
        slug = discovery.repo.replace("/", "__")
        json_path = out_dir / f"TOOL_PLAN_{slug}.json"
        md_path = out_dir / f"TOOL_PLAN_{slug}.md"
        json_path.write_text(json.dumps(tool_plan.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        md_path.write_text(tool_plan.to_markdown(), encoding="utf-8")

        if json_output:
            click.echo(json.dumps(tool_plan.to_dict(), indent=2, ensure_ascii=False))
            return

        click.echo(f"\n[RepoMind AI] Stage B Tool Plan Complete: {tool_plan.repo} (profile={tool_plan.detected_profile})")
        click.echo(
            f"Sandbox Implemented: {tool_plan.sandbox_implemented} | "
            f"Budgeted: {len(tool_plan.selected_tools)} | "
            f"Optional (UNKNOWN RAM): {len(tool_plan.optional_recommendations)} | "
            f"Not Available: {len(tool_plan.unavailable_tools)}"
        )
        click.echo(f"Reports saved: {md_path} & {json_path}\n")

    asyncio.run(_run())


if __name__ == "__main__":
    main()
