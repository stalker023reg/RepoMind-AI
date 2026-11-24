"""Unit tests for BotCompatibilityChecker against cs2-instant-alert."""

import pytest
from cs2_agent.compatibility.checker import AuditSeverity, BotCompatibilityChecker
from cs2_agent.connectors.github_service import CommitDetail, CommitFileInfo, SteamInfVersion


@pytest.mark.asyncio
async def test_compatibility_checker_depot_detection():
    checker = BotCompatibilityChecker()

    # Commit with untracked depot 730 and completely unknown depot 999999
    files = [
        CommitFileInfo(filename="manifests/manifest_730.txt", status="modified", patch="+manifest line"),
        CommitFileInfo(filename="manifests/manifest_999999.txt", status="added", patch="+manifest line"),
    ]
    commit = CommitDetail(
        sha="testsha_depot",
        date="2026-11-24T12:00:00Z",
        message="Depot update",
        files=files,
    )

    report = await checker.audit_commit(commit)

    depot_findings = [f for f in report.findings if "Depot" in f.category]
    assert len(depot_findings) >= 2
    assert any("730" in f.finding for f in depot_findings)
    assert any("999999" in f.finding for f in depot_findings)


@pytest.mark.asyncio
async def test_compatibility_checker_steam_inf_failure():
    checker = BotCompatibilityChecker()

    # steam.inf with corrupted format missing ClientVersion
    corrupted_steam_inf = SteamInfVersion(
        patch_version="1.40.5.0",
        client_version=None,
        server_version="2000950",
        raw_content="ClientVersionCorrupted\nServerVersion=2000950\nPatchVersion=1.40.5.0",
    )
    commit = CommitDetail(
        sha="testsha_steam_inf",
        date="2026-11-24T12:00:00Z",
        message="steam.inf update",
        files=[CommitFileInfo(filename="game/csgo/steam.inf", status="modified", patch="+corrupted")],
        steam_inf=corrupted_steam_inf,
    )

    report = await checker.audit_commit(commit)

    breaking_findings = [f for f in report.findings if f.severity == AuditSeverity.BREAKING]
    assert len(breaking_findings) >= 1
    assert any("ClientVersion" in f.finding for f in breaking_findings)
    assert report.status == AuditSeverity.BREAKING


@pytest.mark.asyncio
async def test_compatibility_checker_uncategorized_priority_patterns():
    checker = BotCompatibilityChecker()

    # Commit contains novel file extension not covered by PRIORITY_PATTERNS
    files = [
        CommitFileInfo(filename="game/csgo/cfg/autoexec.cfg", status="modified", patch="+mp_restart 1"),
        CommitFileInfo(filename="game/csgo/novel_ai_subsystem/config.unknown_ext", status="added", patch="+novel line"),
    ]
    commit = CommitDetail(
        sha="testsha_patterns",
        date="2026-11-24T12:00:00Z",
        message="Pattern test",
        files=files,
    )

    report = await checker.audit_commit(commit)

    pattern_findings = [f for f in report.findings if f.category == "Datamine Priority Patterns"]
    assert len(pattern_findings) == 1
    assert "unknown_ext" in pattern_findings[0].evidence


@pytest.mark.asyncio
async def test_compatibility_checker_schema_shift_and_de_cbble():
    checker = BotCompatibilityChecker()

    files = [
        CommitFileInfo(filename="DumpSource2/schemas/client/C_CSPlayerPawn.h", status="modified", patch="+int m_test;"),
        CommitFileInfo(filename="game/csgo/models/de_cbble/tower.vmdl", status="modified", patch="+asset"),
    ]
    commit = CommitDetail(
        sha="testsha_cbble",
        date="2026-11-24T12:00:00Z",
        message="Cbble test",
        files=files,
    )

    report = await checker.audit_commit(commit)

    schema_findings = [f for f in report.findings if f.category == "Source 2 Schemas"]
    cbble_findings = [f for f in report.findings if f.category == "AI Analysis Prompt"]
    assert len(schema_findings) == 1
    assert len(cbble_findings) == 1
    assert "de_cbble" in cbble_findings[0].evidence
