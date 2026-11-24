"""Unit tests for Evidence Engine hallucination prevention and validation."""

from cs2_agent.agent.evidence import (
    EvidenceCategory,
    EvidenceDossier,
    EvidenceItem,
    EvidenceValidator,
    ImpactSeverity,
)
from cs2_agent.connectors.github_service import CommitFileInfo


def test_evidence_validator_valid_claim():
    patch = (
        "--- a/DumpSource2/convars.txt\n"
        "+++ b/DumpSource2/convars.txt\n"
        "+mp_freezetime 5 (default 7)\n"
    )
    commit_files = [CommitFileInfo(filename="DumpSource2/convars.txt", status="modified", patch=patch)]

    item = EvidenceItem(
        category=EvidenceCategory.CONVAR_COMMAND,
        severity=ImpactSeverity.HIGH,
        file_path="DumpSource2/convars.txt",
        finding="mp_freezetime added",
        impact_description="Changes freeze time",
        diff_snippet="+mp_freezetime 5 (default 7)",
        commit_sha="test_sha_valid",
    )

    is_valid = EvidenceValidator.validate_item(item, commit_files)
    assert is_valid is True
    assert item.is_verified is True
    assert item.verification_error is None


def test_evidence_validator_rejects_hallucinated_file_path():
    """If AI invents a file that doesn't exist in the commit, validator must reject it."""
    commit_files = [CommitFileInfo(filename="game/csgo/steam.inf", status="modified", patch="+ClientVersion=2000950")]

    item = EvidenceItem(
        category=EvidenceCategory.SOURCE2_SCHEMA,
        severity=ImpactSeverity.CRITICAL,
        file_path="DumpSource2/schemas/fake/NonExistentClass.h",  # Hallucinated file
        finding="Invented Class Modified",
        impact_description="Fake impact",
        diff_snippet="+int m_fakeVariable;",
        commit_sha="test_sha_fake",
    )

    is_valid = EvidenceValidator.validate_item(item, commit_files)
    assert is_valid is False
    assert item.is_verified is False
    assert "does not exist in commit" in item.verification_error


def test_evidence_validator_rejects_hallucinated_diff_snippet():
    """If file exists but diff snippet is fabricated by AI, validator must reject it."""
    patch = (
        "--- a/DumpSource2/convars.txt\n"
        "+++ b/DumpSource2/convars.txt\n"
        "+mp_freezetime 5\n"
    )
    commit_files = [CommitFileInfo(filename="DumpSource2/convars.txt", status="modified", patch=patch)]

    item = EvidenceItem(
        category=EvidenceCategory.CONVAR_COMMAND,
        severity=ImpactSeverity.HIGH,
        file_path="DumpSource2/convars.txt",
        finding="sv_cheats toggled",
        impact_description="Fabricated cheat convar",
        diff_snippet="+sv_cheats_super_secret 1",  # Fabricated snippet not in patch
        commit_sha="test_sha_diff_fake",
    )

    is_valid = EvidenceValidator.validate_item(item, commit_files)
    assert is_valid is False
    assert item.is_verified is False
    assert "hallucination" in item.verification_error.lower()


def test_evidence_validator_rejects_empty_commit_sha():
    commit_files = [CommitFileInfo(filename="DumpSource2/convars.txt", status="modified", patch="+mp_freezetime 5")]

    item = EvidenceItem(
        category=EvidenceCategory.CONVAR_COMMAND,
        severity=ImpactSeverity.HIGH,
        file_path="DumpSource2/convars.txt",
        finding="mp_freezetime added",
        impact_description="Changes freeze time",
        diff_snippet="+mp_freezetime 5",
        commit_sha="",  # Empty SHA
    )

    is_valid = EvidenceValidator.validate_item(item, commit_files)
    assert is_valid is False
    assert item.is_verified is False


def test_dossier_validation_strips_hallucinations():
    """Ensure dossier validation removes invalid items and retains only verified ones."""
    patch = "+mp_freezetime 5"
    commit_files = [CommitFileInfo(filename="DumpSource2/convars.txt", status="modified", patch=patch)]

    valid_item = EvidenceItem(
        category=EvidenceCategory.CONVAR_COMMAND,
        severity=ImpactSeverity.HIGH,
        file_path="DumpSource2/convars.txt",
        finding="Valid item",
        impact_description="Valid",
        diff_snippet="+mp_freezetime 5",
        commit_sha="sha123",
    )
    fake_item = EvidenceItem(
        category=EvidenceCategory.SOURCE2_SCHEMA,
        severity=ImpactSeverity.HIGH,
        file_path="nonexistent.txt",
        finding="Fake item",
        impact_description="Fake",
        diff_snippet="+fake line",
        commit_sha="sha123",
    )

    dossier = EvidenceDossier(
        commit_sha="sha123",
        commit_date="2026-11-24T12:00:00Z",
        commit_message="Test",
        patch_version="1.40.5.0",
        client_version="2000950",
        server_version="2000950",
        items=[valid_item, fake_item],
    )

    verified = EvidenceValidator.validate_dossier(dossier, commit_files)
    assert len(verified) == 1
    assert len(dossier.items) == 1
    assert dossier.items[0].finding == "Valid item"
