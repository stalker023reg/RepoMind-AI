from repomind.analysis.identity import finding_fingerprint, finding_instance_id


def finding(**overrides):
    value = {
        "job_id": "job_20261130_abcdef1234",
        "tool_id": "python.bandit",
        "rule_id": "B602",
        "category": "security",
        "title": "Unsafe shell",
        "description": "Shell receives tainted input.",
        "file_path": "src/a.py",
        "line_start": 10,
        "line_end": 10,
    }
    value.update(overrides)
    return value


def test_fingerprint_is_stable_across_jobs_commits_artifact_downloads_and_line_shifts():
    first = finding()
    fp = finding_fingerprint(first, repository_id="Owner/Repo")
    replay = finding_fingerprint(
        finding(job_id="job_20261130_abcdef5678", line_start=99, line_end=101),
        repository_id="owner/repo",
    )
    assert fp == replay
    assert fp != finding_fingerprint(
        finding(file_path="src/b.py"), repository_id="owner/repo"
    )
    assert fp != finding_fingerprint(
        finding(description="Different issue"), repository_id="owner/repo"
    )
    assert fp != finding_fingerprint(first, repository_id="other/repo")


def test_instance_id_is_stable_on_replay_but_unique_per_job_execution_and_artifact():
    item = finding()
    fp = finding_fingerprint(item, repository_id="owner/repo")
    instance = finding_instance_id(item, fingerprint=fp, execution_id="exec_aaaaaaaa")
    assert instance == finding_instance_id(
        item, fingerprint=fp, execution_id="exec_aaaaaaaa"
    )
    assert instance != finding_instance_id(
        item, fingerprint=fp, execution_id="exec_bbbbbbbb"
    )
    assert instance != finding_instance_id(
        finding(job_id="job_20261130_abcdef5678"),
        fingerprint=fp,
        execution_id="exec_aaaaaaaa",
    )
    assert instance != finding_instance_id(
        item,
        fingerprint=fp,
        execution_id="exec_aaaaaaaa",
        source_artifact_sha256="a" * 64,
    )


def test_legacy_finding_without_enough_provenance_is_not_fingerprinted():
    legacy = {"tool_id": "python.bandit", "rule_id": "B602", "file_path": "src/a.py"}
    assert finding_fingerprint(legacy, repository_id="owner/repo") == ""
    assert (
        finding_instance_id(legacy, fingerprint="", execution_id="exec_aaaaaaaa") == ""
    )
