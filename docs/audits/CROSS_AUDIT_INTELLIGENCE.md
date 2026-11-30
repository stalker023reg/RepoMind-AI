# Cross-Audit Intelligence

**Status:** implemented as a deterministic local service and explicit CLI command.

## Invocation

    repomind compare-audits --baseline-job JOB_ID --current-job JOB_ID --reports-dir reports
    repomind compare-audits --latest-compatible-baseline --current-job JOB_ID --reports-dir reports

The explicit form compares two selected jobs. The opt-in latest-compatible form scans earlier jobs for the newest successful same-repository audit with verified reports/snapshots and the same complete scanner versions and canonical commands. The CLI also reads earlier same-repository jobs only as history evidence for REAPPEARED. It writes paired CROSS_AUDIT JSON and Markdown files under the report directory and records the selected baseline job and commit.

## Input integrity and coverage

Before comparison, stored Markdown/JSON report artifacts are checked with the existing report integrity verifier. Snapshot coverage is accepted only when persisted snapshot identity agrees with the job, the sanitizer passed, per-file records are canonical and sorted, and the canonical SHA256 recomputes from the stored file hashes and modes.

For Ruff, Bandit and Mypy, scanner coverage requires a completed execution, a supported successful parser status, SHA256-verified artifact output, a verified snapshot, and the exact canonical command for that scanner. Comparison compatibility requires the same tool version and command signature. A finding's normalized file path must be in the scanner's snapshot coverage.

The current implementation does not claim coverage for other scanners or targeted custom rule sets. Missing or incompatible coverage prevents NEW/RESOLVED claims where an audit could not establish absence.

## Categories

- NEW: current finding absent from a compatible, successful baseline scan.
- PERSISTING: the stable fingerprint and comparison fields match.
- RESOLVED: baseline finding absent from compatible successful current coverage of the same file.
- REAPPEARED: prior verified history contains the finding, a later compatible audit verifies its absence, and it is present again.
- CHANGED: a matching fingerprint has changed severity, confidence, location or evidence, or one unique same-tool/rule finding is a plausible changed observation.
- NEEDS_REVIEW: incomplete identity, duplicate candidates, failed scanner, missing coverage, unverified report/snapshot, incompatible baseline or ambiguous relationship.

Severity/confidence changes are listed in changed_fields independently of whether the item is categorized CHANGED. The report records explicit baseline/current job IDs and commits, category counts, coverage comparison, scanner compatibility and reasons. JSON is canonical and embedded in Markdown so both outputs contain the same complete payload.

## Safety boundary

The comparator is local and read-only with respect to the audit database. It does not call GitHub, Gemini or Sprites. It never claims RESOLVED based only on absence from a findings table.
