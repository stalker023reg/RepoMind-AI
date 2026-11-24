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


@main.command(name="check-compatibility")
@click.option("--commit", "-c", default=None, help="Specific commit SHA to audit. If omitted, uses latest.")
def check_compatibility(commit: str | None) -> None:
    """Run compatibility audit of CS2 update against cs2-instant-alert."""
    async def _run() -> None:
        from cs2_agent.compatibility.checker import BotCompatibilityChecker
        gh = GitHubService()
        checker = BotCompatibilityChecker(github_service=gh)

        target_sha = commit
        if not target_sha:
            commits = await gh.get_latest_commits(per_page=1)
            if not commits:
                click.echo("❌ No commits found in GameTracking-CS2")
                return
            target_sha = commits[0]["sha"]

        click.echo(f"🛡️ Auditing commit {target_sha} against cs2-instant-alert baseline...")
        commit_detail = await gh.get_commit(target_sha)
        report = await checker.audit_commit(commit_detail)

        click.echo("\n" + "=" * 60)
        click.echo(f"✅ Compatibility Audit Completed for Commit: {report.commit_sha[:8]}")
        click.echo(f"📦 Patch Version: {report.patch_version or 'N/A'}")
        click.echo(f"🚨 Overall Status: {report.status.value}")
        click.echo(f"🔍 Findings Count: {len(report.findings)}")
        click.echo("=" * 60)
        for i, f in enumerate(report.findings, 1):
            click.echo(f"[{f.severity.value}] {f.finding} -> {f.affected_file}")
        click.echo(f"\n📄 Full audit report saved to docs/evidence/COMPATIBILITY_{report.commit_sha[:8]}.md")

    asyncio.run(_run())


@main.command(name="audit-bot")
@click.option("--repo", "-r", default="stalker023reg/cs2-instant-alert", help="Target repository in owner/name format.")
@click.option("--branch", "-b", default="main", help="Branch to inspect.")
def audit_bot(repo: str, branch: str) -> None:
    """Run full 7-stage read-only static audit of CS2 Instant Alert inside Sprite."""
    async def _run() -> None:
        from cs2_agent.audit.auditor import AutonomousBotAuditor
        click.echo(f"🔍 Starting 7-Stage Static Audit of {repo}@{branch} via Sprites Connectors...")
        auditor = AutonomousBotAuditor()
        res = await auditor.run_full_audit(repo=repo, branch=branch)
        click.echo("\n" + "=" * 60)
        click.echo(f"✅ Audit ID: {res['audit_id']}")
        click.echo(f"📂 Inspected Files: {res['inspected_files_count']} / {res['total_files_in_repo']}")
        click.echo(f"🚨 Verified Findings: {res['verified_findings_count']}")
        click.echo("=" * 60)
        click.echo("📄 Trace saved to reports/RAW_AGENT_AUDIT_TRACE.json")

    asyncio.run(_run())


if __name__ == "__main__":
    main()
