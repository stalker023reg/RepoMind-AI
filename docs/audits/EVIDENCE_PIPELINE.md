# RepoMind Evidence pipeline

**Scope:** artifact publication, execution records, finding provenance, SQLite persistence, collection, integrity handling, and Worker cleanup. Verified locally with temporary storage and MockSpritesClient; no live Sprite or target repository was used.

## Result lifecycle

1. Static and test executors collect raw tool files and bounded stdout/stderr separately. The raw structured result is preserved; parsing does not overwrite it.
2. `_atomic_write_artifact()` publishes through a unique temporary file and exclusive no-replace operation, then reads the published bytes back and verifies exact size and SHA256. Its caller must complete record persistence before considering that output durable.
3. Execution metadata records command/tool context, exit and termination state, output truncation, parser/schema status, source commit, and artifact descriptors. Static execution metadata is itself persisted as a descriptor artifact. Test execution records similarly retain stdout/stderr and JUnit metadata.
4. Findings and evidence have deterministic identities tied to repository, commit, job/tool, source artifact hash, rule, normalized file/location, and finding content. SQLite upsert paths update existing source/evidence references, supporting replay without random-ID duplicates.
5. Before a finding is exposed as verified Evidence, the collector checks execution artifacts, descriptor paths, containment within configured roots, symlink/path escape constraints, byte/size limits, hashes, source commit, source artifact association, and finding/evidence links.
6. A structural descriptor/path/provenance violation fails closed. If a committed artifact is missing or its bytes/size/hash no longer match, the collector records an integrity failure, marks the execution failed, and excludes findings/evidence from that execution. The report retains a diagnostic instead of describing the evidence as verified.
7. The orchestrator persists and freezes static results before Worker cleanup. Test JUnit and streams are persisted before cleanup as well. It then destroys the Worker and confirms absence; aggregate Evidence collection and report creation happen afterwards.

## Stored metadata

Execution records include tool and execution identifiers, status/outcome, exit and timeout/termination state, bounded output metadata, parser and integrity states, and artifact descriptors. Evidence/finding records include source commit SHA and artifact SHA256; source severity is kept separately from normalized RepoMind severity. The additive SQLite migrations add `tool_executions.execution_metadata_json` (v4) and finding source metadata (v5); older rows are read with defaults.

## Failure and recovery boundaries

- Tool failure does not erase other tool results. Partial structured output on abnormal exit is stored separately for diagnosis and is not parsed as a successful result.
- Artifact tampering after commit is visible to the collector and cannot enter Gemini's verified finding set.
- Atomic file publication and SQLite transaction boundaries reduce partial-write and duplicate risks, but they are not one distributed transaction with the remote Worker.
- A process crash after remote execution but before local transfer/publication cannot be guaranteed to recover that output. Watchdog/orphan cleanup protects resource lifecycle; it does not replay evidence.
- Worker cleanup remains shielded and absence is confirmed before Evidence aggregation. If required publication fails before cleanup, job status degrades/fails through existing orchestration and cleanup protections; successful report status is not inferred from an absent artifact.

## Regression coverage

The local suites cover atomic-write failure paths, SHA mismatch, path containment, malformed descriptors, duplicate/idempotent SQLite writes, source-commit/artifact provenance, stdout/stderr persistence, parser failure and partial output, and synthetic Worker cleanup. The integrity-tamper report test checks all of the following: failure is surfaced, affected evidence is excluded, tool status is `EXECUTION_FAILED`, synthesis is skipped for the invalid evidence, and the report names the integrity problem.

Full-suite result and lint limitations are recorded in [REGRESSION_TEST_REPORT.md](REGRESSION_TEST_REPORT.md). All evidence in this report is from mock/local tests; no production database, `.env`, secret, or external artifact was touched.
