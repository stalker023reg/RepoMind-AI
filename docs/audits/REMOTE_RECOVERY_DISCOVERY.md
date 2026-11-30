# Remote recovery and cross-audit discovery

**Date:** 2026-11-30. Inspection was local and read-only. No Sprite or external API was contacted.

## Current architecture inspected

The workspace has no root `ARCHITECTURE.md`. The previous reliability documents are in `docs/audits/`; they describe the local evidence pipeline but do not claim remote command replay. Relevant implementation is `repomind/sandbox/client.py`, `pipeline/static_executor.py`, `pipeline/test_executor.py`, `pipeline/orchestrator.py`, `pipeline/runtime.py`, `sandbox/lifecycle.py`, `sandbox/watchdog.py`, `pipeline/artifact_reconciler.py`, `evidence/collector.py`, `jobs/state_machine.py`, `pipeline/models.py`, and `memory/store.py`.

The existing lifecycle is: create a named Worker → apply and read back deny-all network policy → transfer the sanitized snapshot and verified offline wheels → run bounded commands → retrieve result files through the Sprite filesystem → atomically publish/hash-check files locally and commit execution/evidence records → destroy the Worker and confirm absence → aggregate Evidence and render reports. The static executor freezes its records before Worker destruction. The aggregate collector runs after destruction.

`SpritesClientProtocol` exposes create/destroy/list, network-policy, read/write-file, and synchronous `run_command`; it returns only `(exit_code, stdout, stderr)`. `SpritesPyAdapter` uses `sprites-py==0.7.2`; its `run_command` creates an `AsyncCmd`, awaits its WebSocket completion and returns bounded output. The command object has no returned durable operation ID and the adapter has no command-query/retrieve API. The SDK's `get_sprite()` fetches Sprite metadata; `list_sessions()` lists interactive sessions, not completed `AsyncCmd` records. No supported command execution ID, status query, or remote command-result retrieval method was found in the installed SDK surface inspected locally. This is not a claim about every Fly.io product API; RepoMind will not call undocumented endpoints.

Structured tools write known result files under `/workspace/results/`, which RepoMind reads while the Worker is alive. stdout/stderr are streamed into bounded in-memory buffers. There is no remote artifact manifest or local execution journal today. The Worker filesystem can be read by the existing adapter while that Sprite still exists; `destroy_sprite()` removes the Worker and therefore the only remote copy. The current normal path publishes execution artifacts before cleanup, but a local crash during a command or before local publication leaves an incomplete job and no durable remote command handle. `OrphanSweeper` can destroy inactive workers; it currently has no execution journal with which to distinguish a recoverable Worker.

SQLite schema markers through v5 contain jobs, plans, tool executions, evidence, findings, and reports. Execution IDs are generated before `run_command`, but are not persisted until a completed execution batch is saved. Finding identity is deterministic inside an audit and includes `job_id`/source artifact provenance; it therefore represents an occurrence rather than a cross-audit issue fingerprint. No baseline comparison service or coverage-aware resolution workflow exists.

## Failure windows and recovery opportunity

| Window | Durable state before crash | What restart can know | Safe action / guarantee |
|---|---|---|---|
| A. Before submit | Planned job only | No execution row if not journaled | Persist `CREATED` first; resume only if submission is known not to have begun. |
| B. Submit called, response not received | `SUBMITTING` journal row | Local command ID, Worker name, command fingerprint; no remote execution ID | Inspect only the named Worker and a RepoMind manifest if present. Otherwise mark `UNKNOWN`, do not blindly resubmit. Best effort. |
| C. Command running | `SUBMITTING` | No queryable SDK execution handle; Worker may remain | Retain Worker while unresolved, mark `UNKNOWN` if it cannot be reconciled. No guaranteed remote monitoring. |
| D. Command completed, result not transferred | Can be `REMOTE_COMPLETED` only if the return reached RepoMind and was committed | Known expected result paths and exit metadata; a remote manifest may exist | Retrieve bounded files if Worker remains; verify manifest when present. If no manifest exists, label provenance weaker and never claim remote hash verification. Best effort. |
| E. Transfer interrupted | `COLLECTING` / partial manifest | Existing Worker and manifest may remain | Restart full bounded read into a new temp artifact; publish only after size/hash validation. No append/resume of untrusted partial bytes. |
| F. File published, SQLite not committed | Local content-addressed/transaction-scoped artifact may exist, row remains `COLLECTING` | Can re-hash local artifact and reconcile descriptor | Idempotently adopt only if bytes and descriptor match; otherwise quarantine/fail. |
| G. SQLite committed, cleanup not run | `VERIFIED` / `CLEANUP_PENDING` | Local evidence is durable; Worker may remain | Retry only named Worker cleanup; local copy is already verified. |
| H. Cleanup interrupted | `CLEANUP_PENDING` | Worker presence can be checked by existing list API | Retry cleanup only after confirming all required artifacts are verified locally; never sweep an unresolved Worker. |

## Verified capability boundary

- **Available in the current adapter:** list named RepoMind Workers, read/write bounded files while a named Worker exists, run a new command and wait for its return, destroy a Worker, verify absence.
- **Not available in the current adapter/SDK command flow:** retrieve a prior command by ID, query a completed command after websocket disconnect, or query remote command status using a RepoMind-generated ID. A local operation UUID is not remote idempotency.
- **Remote filesystem:** result files remain readable while a Worker remains available. No guarantee was found that files survive Worker destruction. No explicit cross-audit archive or remote manifest service is present.
- **Checkpoint API:** the SDK exposes Sprite checkpoint methods, but the repository does not use them and no checkpoint semantics for this workflow were established. They are not treated as a recovery guarantee.

## Proposed additive design

1. Add SQLite v6 execution journal and artifact manifest tables in the existing database. Create/persist a local execution ID and immutable command fingerprint before invoking `run_command`; record transition history and timestamps transactionally. Do not imply that this UUID is accepted by Sprite.
2. Use explicit legal states and idempotent compare-and-transition operations. At startup reconcile only through existing `list_sprites`, `read_file`, and `write_file` APIs. If a call remained `SUBMITTING` with no independently verified remote completion manifest, mark `UNKNOWN`, retain the Worker, and prevent automatic duplicate execution.
3. Persist an artifact-intent manifest with allowlisted relative paths before submission. Once a result is returned, record remote path/size/hash and local publication/verification separately. On recovery, validate remote manifest schema, IDs, path containment, artifact counts/bytes, and checksums before publication. Distinguish a verified remote hash from a locally calculated hash where no remote manifest exists.
4. Gate Worker cleanup on durable local publication and SQLite verification for every required artifact. Recovery cleanup must consult journal state; the orphan sweeper must not destroy Workers associated with unresolved executions.
5. Add `finding_fingerprint` for issue identity (repository, normalized detector/rule, normalized path/content, with line location as supporting rather than sole identity) and `finding_instance_id` for job/execution/artifact occurrence. Preserve existing `finding_id` and do not backfill unknown provenance.
6. Add a pure cross-audit comparator that requires same repository and explicit/compatible baseline. Verify scanner/rule/file coverage before `RESOLVED`; otherwise return `NEEDS_REVIEW`. Record baseline/current job and commit in comparison output.
7. Extend reports with recovery and comparison status while preserving current schema and artifact integrity checks.

## Security implications

Remote names, paths, manifests and bytes are untrusted. Only deterministic Worker names and manifest paths beneath a fixed RepoMind directory may be read. Validate before any file retrieval; cap counts and byte totals; reject traversal, symlinks/hardlinks where discoverable, malformed IDs and hash mismatches. Do not interpolate untrusted fields into shell commands. Do not retry ambiguous `SUBMITTING` work or delete unresolved Workers. Continue to require deny-all policy readback and existing cleanup checks. SQLite updates and transition history must be transactional.

## Implementation plan

## Implemented outcome after discovery

The planned additive design is now implemented in the local source tree. SQLite migrations v6/v7 add the execution journal, artifact manifest, recovery leases and finding identity fields. Both analysis executors persist an execution identity before calling the synchronous Worker command. Startup reconciliation, Worker cleanup and orphan sweeping consult the journal. Cross-audit comparison is exposed through explicit baseline/current job IDs.

One safe recovery improvement is possible after the command has durably reached REMOTE_COMPLETED or COLLECTING: journaled expected result paths can be read and used to rebuild a missing manifest. A manifest is still not synthesized for ambiguous SUBMITTING/UNKNOWN work, and no command is resubmitted.

The companion journal, manifest, recovery, finding identity and cross-audit documents record actual behavior and boundaries. Remaining limitations are durable remote command retrieval, guaranteed access after Worker destruction, and remote symlink/hardlink identification.
