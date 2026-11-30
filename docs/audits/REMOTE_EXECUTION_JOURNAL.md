# Remote Execution Journal

**Status:** implemented locally, SQLite migration v6. This journal records a RepoMind-local execution identity. Sprites does not receive this identifier as an idempotency key.

## Persistence model

The journal is stored in the existing MemoryStore database. Migration v6 adds:

- remote_execution_journal: immutable work identity, state, timestamps, attempt count, error type and bounded metadata;
- remote_execution_transitions: append-only state transition history;
- remote_recovery_locks: expiring per-execution recovery leases;
- remote_artifact_manifests and remote_artifact_entries: artifact intent and verification state.

Execution identity includes job, RepoMind Worker name, repository, resolved commit, tool name/version, and a SHA256 command fingerprint. The command itself is not stored as the idempotency claim. The stored execution identifier is created and committed before the synchronous Worker command is called.

## State machine

Legal transitions are enforced transactionally by MemoryStore.transition_remote_execution. Each state change and transition-history insert share a SQLite transaction. A repeated transition to the same state is idempotent; illegal transitions raise ValueError.

    CREATED -> SUBMITTING -> SUBMITTED -> RUNNING -> REMOTE_COMPLETED
    REMOTE_COMPLETED -> COLLECTING -> ARTIFACTS_PUBLISHED -> VERIFIED
    CREATED / SUBMITTING / SUBMITTED / RUNNING / REMOTE_COMPLETED / COLLECTING
      -> FAILED, UNKNOWN, EXPIRED, or CANCELLED where allowed by the code graph
    VERIFIED / FAILED / CANCELLED -> CLEANUP_PENDING -> CLEANED
    CLEANUP_PENDING -> UNKNOWN when cleanup cannot be confirmed
    UNKNOWN -> REMOTE_COMPLETED / COLLECTING / EXPIRED

SUBMITTED and RUNNING are available states but the current synchronous SDK adapter does not expose those intermediate acknowledgments.

## Crash semantics

- CREATED means no command call was made; startup marks the record FAILED as abandoned.
- SUBMITTING or UNKNOWN is ambiguous. RepoMind does not execute the command again.
- REMOTE_COMPLETED and COLLECTING can recover only expected, bounded result files while the Worker remains.
- ARTIFACTS_PUBLISHED is re-hashed before the journal advances to VERIFIED.
- CLEANUP_PENDING is a durable authorization after a safe terminal state. Startup may retry cleanup and verifies absence through the existing Sprite listing API.
- UNKNOWN and EXPIRED Workers remain protected from automatic orphan sweeping. EXPIRED means automatic recovery stopped; it does not prove that remote files are disposable.

## Limits

The local execution identifier survives process restarts. It is not a remote execution ID. sprites-py 0.7.2 exposes no durable command ID, command status lookup, or prior WebSocket result retrieval. No guarantee of recovering a command after a lost WebSocket response is possible. In that window the execution remains UNKNOWN and the Worker is retained.
