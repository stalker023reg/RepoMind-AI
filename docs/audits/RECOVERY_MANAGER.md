# Recovery Manager

**Status:** implemented as a best-effort reconciler over the existing Sprite client methods.

## Entry points

Production pipeline composition creates one RemoteExecutionJournal and one RemoteExecutionRecoveryManager. AnalysisPipelineOrchestrator invokes reconciliation before processing a new job. With no incomplete journal rows, reconciliation returns without contacting Sprites.

Recovery uses list_sprites, read_file and write_file. It never calls run_command and never resubmits an ambiguous operation. It validates worker ownership and manifest identity before accessing artifacts.

## Recovery sequence

1. Select incomplete SQLite rows and acquire a 180-second per-execution lease.
2. List RepoMind Workers through the existing adapter.
3. Mark pre-submit CREATED rows abandoned.
4. For a present Worker, read and validate its bounded manifest.
5. If a durable REMOTE_COMPLETED or COLLECTING row has expected result paths but no manifest, read those exact paths and construct a manifest.
6. Retrieve each artifact with per-file and aggregate bounds; compare size and SHA256.
7. Adopt an already-published local file only if it hashes to the same bytes; otherwise atomically publish it under the artifact root.
8. Commit manifest verification and the VERIFIED state.
9. Retry cleanup only when CLEANUP_PENDING was durably written after a safe terminal state; verify the Worker is absent.

## Retry and concurrency bounds

The manager caps recovery at four concurrent executions, five attempts and 24 hours of age. Per-execution leases prevent concurrent reconcilers. Retry delays use bounded exponential backoff with jitter. Error records include exception type, not raw exception text or credentials. Permanent corrupt data is not accepted; after the bound the row becomes EXPIRED.

UNKNOWN and EXPIRED do not authorize Worker deletion. OrphanSweeper receives protected names from the journal. Normal Worker cleanup similarly refuses to destroy a Worker with unresolved rows.

## Platform limitation

The current sprites-py 0.7.2 synchronous WebSocket command returns output only to the process that awaited it. It provides no durable remote command ID or lookup call. When a connection is lost before RepoMind records REMOTE_COMPLETED, recovery can only find an independently verifiable manifest; otherwise it marks UNKNOWN, preserves the Worker and avoids duplicate scans. Artifacts are recoverable only while the Worker still exists.
