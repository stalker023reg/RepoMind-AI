# Finding Identity

**Status:** implemented with additive SQLite migration v7.

## Persistent fingerprint

finding_fingerprint is SHA256 over normalized repository identity, detector/tool ID, rule ID, normalized repository-relative file path, category, title and description. Text uses Unicode NFKC, case folding and collapsed whitespace. Paths normalize slash direction and strip the Worker workspace prefix. Job, execution, commit, artifact hash, severity, confidence and line numbers are excluded.

This keeps an issue stable when an artifact is downloaded again, the same commit is audited in another job, or a line moves. A changed description or title intentionally creates a different fingerprint; the cross-audit comparator may pair one unique same-tool/rule candidate as CHANGED. If multiple candidates make that pairing ambiguous, it returns NEEDS_REVIEW.

## Occurrence identifier

finding_instance_id is a prefixed hash bound to job ID, execution ID, fingerprint, source artifact SHA256, normalized path and line range. It distinguishes observations while remaining stable on replay of the same execution.

The historical finding_id remains unchanged and available for compatibility.

## Migration and missing provenance

Migration v7 adds both fields transactionally and backfills only when repository, tool, rule, path, title, description, source commit, valid artifact SHA and execution provenance are available. Incomplete historical rows retain empty new identity fields; provenance is never fabricated.

## Trade-offs

Full descriptive text can change between scanner versions. A finding that lacks a stable rule or complete descriptive fields has no fingerprint and is not silently matched. Cross-audit comparison treats it as NEEDS_REVIEW. Line numbers remain occurrence metadata rather than primary identity.
