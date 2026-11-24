"""Unit tests for Evidence Engine and Memory Store."""

import os
from cs2_agent.agent.evidence import EvidenceCategory, EvidenceDossier, EvidenceItem, ImpactSeverity
from cs2_agent.memory.store import MemoryStore


def test_evidence_dossier_formatting():
    item = EvidenceItem(
        category=EvidenceCategory.CONVAR_COMMAND,
        severity=ImpactSeverity.HIGH,
        file_path="DumpSource2/convars.txt",
        finding="Added mp_freezetime",
        impact_description="Controls freeze time",
        diff_snippet="+mp_freezetime 5",
        commit_sha="abcdef123456",
    )
    dossier = EvidenceDossier(
        commit_sha="abcdef123456",
        commit_date="2026-11-24T12:00:00Z",
        commit_message="Test update",
        patch_version="1.40.5.0",
        client_version="2000950",
        server_version="2000950",
        items=[item],
        ai_summary="Test AI summary",
        model_used="gemini-3.5-flash-lite",
    )

    md = dossier.to_markdown()
    assert "CS2 Intelligence Dossier: v1.40.5.0" in md
    assert "mp_freezetime" in md
    assert item.evidence_hash in md


def test_memory_store_persistence(tmp_path):
    db_file = str(tmp_path / "test_memory.db")
    store = MemoryStore(db_path=db_file)

    item = EvidenceItem(
        category=EvidenceCategory.SOURCE2_SCHEMA,
        severity=ImpactSeverity.CRITICAL,
        file_path="DumpSource2/schemas/client/C_CSPlayerPawn.h",
        finding="New field",
        impact_description="Network change",
        diff_snippet="+int m_iHealth;",
        commit_sha="test_sha_999",
    )
    dossier = EvidenceDossier(
        commit_sha="test_sha_999",
        commit_date="2026-11-24T12:00:00Z",
        commit_message="Test update",
        patch_version="1.40.5.1",
        client_version="2000951",
        server_version="2000951",
        items=[item],
        ai_summary="Summary test",
        model_used="gemini-3.5-flash-lite",
    )

    store.save_dossier(dossier)
    stored = store.get_investigation("test_sha_999")

    assert stored is not None
    assert stored["sha"] == "test_sha_999"
    assert stored["patch_version"] == "1.40.5.1"
    assert stored["total_evidence_count"] == 1
