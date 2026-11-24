"""Unit tests for tool registry and parser."""

from cs2_agent.agent.tools import AgentToolRegistry
from cs2_agent.connectors.github_service import CommitFileInfo, GitHubService


def test_convar_diff_extraction():
    patch = (
        "--- a/DumpSource2/convars.txt\n"
        "+++ b/DumpSource2/convars.txt\n"
        "+mp_freezetime 5 (default 7)\n"
        "-mp_round_restart_delay 5\n"
    )
    files = [CommitFileInfo(filename="DumpSource2/convars.txt", status="modified", patch=patch)]
    diffs = AgentToolRegistry.extract_convar_diffs(files)

    assert len(diffs) == 2
    assert diffs[0]["convar"] == "mp_freezetime"
    assert diffs[0]["operation"] == "added"
    assert diffs[1]["convar"] == "mp_round_restart_delay"
    assert diffs[1]["operation"] == "removed"


def test_schema_diff_extraction():
    patch = (
        "--- a/DumpSource2/schemas/client/C_BasePlayerPawn.h\n"
        "+++ b/DumpSource2/schemas/client/C_BasePlayerPawn.h\n"
        "+    bool m_bIsDefusing; // 0x1234\n"
        "+    float m_flFlashBangTime;\n"
    )
    files = [CommitFileInfo(filename="DumpSource2/schemas/client/C_BasePlayerPawn.h", status="modified", patch=patch)]
    diffs = AgentToolRegistry.extract_schema_diffs(files)

    assert len(diffs) == 1
    assert diffs[0]["class_name"] == "C_BasePlayerPawn"
    assert len(diffs[0]["added_fields"]) == 2


def test_pak01_summary():
    patch = (
        "+animation/anims/weapons/rifle_ak47/reload.vnmclip\n"
        "+sounds/weapons/awp/fire.vsnd\n"
        "+particles/weapons/muzzle.vpcf\n"
        "+panorama/styles/scoreboard.css\n"
        "+maps/de_dust2.vpk\n"
    )
    files = [CommitFileInfo(filename="game/csgo/pak01_dir.txt", status="modified", patch=patch)]
    summary = AgentToolRegistry.summarize_pak01(files)

    assert "animations" in summary
    assert "sounds" in summary
    assert "particles" in summary
    assert "ui_panorama" in summary
    assert "maps" in summary
