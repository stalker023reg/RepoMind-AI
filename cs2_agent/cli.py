"""Command line interface for CS2 Intelligence Agent."""

from __future__ import annotations

import asyncio
import click

from cs2_agent.agent.runner import AutonomousAgent
from cs2_agent.connectors.gemini_service import GeminiService
from cs2_agent.connectors.github_service import GitHubService
from cs2_agent.core.config import settings
from cs2_agent.core.logging import get_logger, setup_logging

setup_logging()
logger = get_logger("cli")


@click.group()
def main() -> None:
    """CS2 Intelligence Agent CLI."""
    pass


@main.command()
def preflight() -> None:
    """Run pre-flight diagnostics on Sprites Connectors."""
    async def _run() -> None:
        click.echo("🔍 Running Sprites Connectors Diagnostics...")
        gh = GitHubService()
        gem = GeminiService()

        # 1. GitHub
        try:
            user = await gh.get_authenticated_user()
            click.echo(f"✅ GitHub Connector: OK (User: {user.get('login')})")
        except Exception as e:
            click.echo(f"❌ GitHub Connector Failed: {e}")

        # 2. Gemini
        try:
            res = await gem.generate_content(
                prompt="Respond in 3 words: GATEWAY_VERIFIED",
                model=settings.primary_gemini_model,
            )
            click.echo(f"✅ Gemini Connector: OK (Model: {res['model_used']}, Output: {res['text']})")
        except Exception as e:
            click.echo(f"❌ Gemini Connector Failed: {e}")

    asyncio.run(_run())


@main.command()
@click.option("--commit", "-c", default=None, help="Specific commit SHA to investigate. If omitted, uses latest.")
def investigate(commit: str | None) -> None:
    """Run autonomous investigation of a CS2 GameTracking commit."""
    async def _run() -> None:
        agent = AutonomousAgent()
        if commit:
            click.echo(f"🚀 Investigating specific commit: {commit}")
            dossier = await agent.investigate_commit(commit)
        else:
            click.echo("🚀 Identifying and investigating latest CS2 commit...")
            dossier = await agent.investigate_latest()

        click.echo("\n" + "=" * 60)
        click.echo(f"✅ Investigation Complete for Commit: {dossier.commit_sha[:8]}")
        click.echo(f"📦 Patch Version: {dossier.patch_version or 'N/A'}")
        click.echo(f"🔬 Verified Evidence Items: {len(dossier.items)}")
        click.echo(f"🤖 Model: {dossier.model_used}")
        click.echo("=" * 60)
        click.echo(f"📄 Report written to docs/evidence/INVESTIGATION_{dossier.commit_sha[:8]}.md")

    asyncio.run(_run())


if __name__ == "__main__":
    main()
