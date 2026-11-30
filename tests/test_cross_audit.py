import json
import re

import pytest

from repomind.analysis.cross_audit import (
    AuditSnapshot,
    FindingChange,
    ScannerCoverage,
    _verify_manifest_metadata,
    choose_most_recent_compatible_baseline,
    compare_audits,
    render_cross_audit,
)
from repomind.analysis.identity import finding_fingerprint
from repomind.snapshots.manifest import build_snapshot_manifest

SHA_A = "a" * 40
SHA_B = "b" * 40


def finding(**overrides):
    value = {
        "finding_id": "f_1",
        "job_id": "job_20261130_abcdef1234",
        "tool_id": "python.bandit",
        "tool_version": "1.8.0",
        "rule_id": "B602",
        "category": "security",
        "severity": "HIGH",
        "confidence": "HIGH",
        "title": "Unsafe shell command",
        "description": "Subprocess invokes a shell with tainted input.",
        "file_path": "src/a.py",
        "line_start": 10,
        "line_end": 10,
        "evidence_id": "ev_1",
        "source_artifact_sha256": "c" * 64,
    }
    value.update(overrides)
    return value


def coverage(
    *,
    version="1.8.0",
    status="COMPLETED",
    parser="SUCCESS",
    integrity="SHA256_VERIFIED",
    paths=frozenset({"src/a.py"}),
):
    return ScannerCoverage(
        tool_id="python.bandit",
        tool_version=version,
        status=status,
        parser_status=parser,
        artifact_verification_status=integrity,
        scanned_paths=paths,
        coverage_complete=status == "COMPLETED"
        and parser == "SUCCESS"
        and integrity == "SHA256_VERIFIED",
    )


def audit(
    job,
    commit,
    findings=(),
    *,
    scanners=(),
    repo="owner/repo",
    status="COMPLETED",
    report_ok=True,
    snapshot_ok=True,
):
    values = []
    for item in findings:
        item = dict(item)
        item.setdefault(
            "finding_fingerprint", finding_fingerprint(item, repository_id=repo)
        )
        values.append(item)
    return AuditSnapshot(
        job_id=job,
        repository_id=repo,
        commit_sha=commit,
        status=status,
        findings=tuple(values),
        scanner_coverage=tuple(scanners),
        report_integrity_verified=report_ok,
        snapshot_integrity_verified=snapshot_ok,
    )


def categories(report):
    return [row.category for row in report.changes]


def test_new_persisting_changed_and_coverage_verified_resolved():
    old = audit("job_20261130_base00000001", SHA_A, [finding()], scanners=[coverage()])
    assert categories(
        compare_audits(
            old,
            audit(
                "job_20261130_same00000001", SHA_B, [finding()], scanners=[coverage()]
            ),
        )
    ) == [FindingChange.PERSISTING]
    changed = compare_audits(
        old,
        audit(
            "job_20261130_change000001",
            SHA_B,
            [finding(severity="CRITICAL")],
            scanners=[coverage()],
        ),
    )
    assert categories(changed) == [FindingChange.CHANGED]
    assert changed.changes[0].changed_fields == ("severity",)
    new_item = finding(rule_id="B603", title="Another rule")
    empty = audit("job_20261130_empty000001", SHA_A, [], scanners=[coverage()])
    assert categories(
        compare_audits(
            empty,
            audit("job_20261130_new00000001", SHA_B, [new_item], scanners=[coverage()]),
        )
    ) == [FindingChange.NEW]
    assert categories(
        compare_audits(
            old, audit("job_20261130_resolved001", SHA_B, [], scanners=[coverage()])
        )
    ) == [FindingChange.RESOLVED]


def test_changed_location_and_evidence_are_not_reported_as_resolved_plus_new():
    old_item = finding()
    moved = finding(file_path="src/b.py", line_start=25, line_end=25)
    report = compare_audits(
        audit("job_20261130_old00000001", SHA_A, [old_item], scanners=[coverage()]),
        audit(
            "job_20261130_moved000001",
            SHA_B,
            [moved],
            scanners=[coverage(paths=frozenset({"src/b.py"}))],
        ),
    )
    assert categories(report) == [FindingChange.CHANGED]
    assert "file_path" in report.changes[0].changed_fields
    changed_evidence = finding(source_artifact_sha256="d" * 64)
    report = compare_audits(
        audit("job_20261130_old00000002", SHA_A, [old_item], scanners=[coverage()]),
        audit(
            "job_20261130_evid000001", SHA_B, [changed_evidence], scanners=[coverage()]
        ),
    )
    assert categories(report) == [FindingChange.CHANGED]
    assert "source_artifact_sha256" in report.changes[0].changed_fields


def test_reappeared_requires_previous_presence_and_covered_absence():
    historical = audit(
        "job_20261130_hist000001", SHA_A, [finding()], scanners=[coverage()]
    )
    baseline = audit("job_20261130_base000002", SHA_B, [], scanners=[coverage()])
    current = audit(
        "job_20261130_curr000001", SHA_A, [finding()], scanners=[coverage()]
    )
    assert categories(compare_audits(baseline, current, history=[historical])) == [
        FindingChange.REAPPEARED
    ]
    incomplete_baseline = audit("job_20261130_base000003", SHA_B, [], scanners=[])
    assert categories(
        compare_audits(incomplete_baseline, current, history=[historical])
    ) == [FindingChange.NEEDS_REVIEW]


@pytest.mark.parametrize(
    "scanner",
    [
        (),
        (coverage(status="FAILED"),),
        (coverage(version="2.0"),),
        (coverage(paths=frozenset({"src/else.py"})),),
        (coverage(integrity="NOT_VERIFIED"),),
    ],
)
def test_incomplete_scanner_coverage_prevents_false_resolution(scanner):
    old = audit("job_20261130_old00000003", SHA_A, [finding()], scanners=[coverage()])
    current = audit("job_20261130_new00000003", SHA_B, [], scanners=scanner)
    assert categories(compare_audits(old, current)) == [FindingChange.NEEDS_REVIEW]


def test_invalid_audit_duplicate_legacy_and_repository_mismatch():
    old = audit("job_20261130_old00000004", SHA_A, [finding()], scanners=[coverage()])
    invalid = audit(
        "job_20261130_invalid0001",
        SHA_B,
        [finding()],
        scanners=[coverage()],
        report_ok=False,
    )
    assert categories(compare_audits(old, invalid)) == [FindingChange.NEEDS_REVIEW]
    duplicate = audit(
        "job_20261130_dupe000001", SHA_B, [finding(), finding()], scanners=[coverage()]
    )
    assert set(categories(compare_audits(old, duplicate))) == {
        FindingChange.NEEDS_REVIEW
    }
    legacy = audit(
        "job_20261130_legacy001",
        SHA_B,
        [{"tool_id": "python.bandit", "rule_id": "B602", "file_path": "src/a.py"}],
        scanners=[coverage()],
    )
    assert FindingChange.NEEDS_REVIEW in categories(compare_audits(old, legacy))
    with pytest.raises(ValueError, match="same repository"):
        compare_audits(old, audit("job_20261130_other0001", SHA_B, repo="someone/else"))


def test_markdown_and_json_contain_the_same_complete_report():
    report = compare_audits(
        audit("job_20261130_old00000005", SHA_A, [finding()], scanners=[coverage()]),
        audit("job_20261130_new00000005", SHA_B, [finding()], scanners=[coverage()]),
    )
    markdown, body = render_cross_audit(report)
    match = re.search(r"\x60\x60\x60json\n(.*)\n\x60\x60\x60", markdown, re.DOTALL)
    assert match
    assert json.loads(match.group(1)) == json.loads(body)


def test_latest_baseline_selection_skips_failed_or_incompatible_jobs():
    current = audit(
        "job_20261130_current0001", SHA_B, [finding()], scanners=[coverage()]
    )
    incompatible = audit(
        "job_20261130_incompat001", SHA_A, [], scanners=[coverage(version="2.0")]
    )
    invalid = audit(
        "job_20261130_failed0001",
        SHA_A,
        [],
        scanners=[coverage()],
        status="FAILED",
    )
    compatible = audit("job_20261130_compatible1", SHA_A, [], scanners=[coverage()])
    selected = choose_most_recent_compatible_baseline(
        [invalid, incompatible, compatible], current
    )
    assert selected.job_id == compatible.job_id


def test_snapshot_manifest_metadata_integrity_is_recomputed():
    manifest = build_snapshot_manifest(
        repo="owner/repo",
        commit_sha=SHA_A,
        files={"src/a.py": b"print('ok')\n", "README.md": b"repo\n"},
    ).model_dump(mode="json")
    assert _verify_manifest_metadata(manifest) is True
    manifest["entries"][0]["sha256"] = "0" * 64
    assert _verify_manifest_metadata(manifest) is False
