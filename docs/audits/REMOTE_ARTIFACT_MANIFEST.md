# Remote Artifact Manifest

**Status:** implemented locally with bounded schema validation and SQLite persistence.

## Manifest contract

Schema version 1 contains schema_version, manifest_id, created_at, execution_id, job_id, worker_id, repository_id, commit_sha, tool_name, and an artifacts list. Entries contain artifact_name, remote_artifact_path, artifact_size, artifact_sha256 and artifact_type.

Allowed types are structured_result, junit_result, stdout and stderr. Artifact names and identifiers have strict character and length checks. The manifest must match the durable journal identity exactly.

The only accepted remote artifact directory is /workspace/results. RepoMind rejects traversal, noncanonical paths, duplicate names or paths, unrecognized types, malformed hashes, empty manifests, more than 32 entries, individual files over 10 MiB, aggregate content over 10 MiB and manifest JSON over 128 KiB.

## Publication and integrity

For artifacts retrieved during a normal run, RepoMind records their byte length and SHA256 in SQLite before writing a copy of the manifest to the named Worker. The remote manifest copy is useful recovery evidence; the local journal is authoritative for expected bytes and identity. Local files are atomically published and checked against size and SHA256 before the execution is marked VERIFIED.

If a process restarts after REMOTE_COMPLETED or COLLECTING but before a manifest exists, recovery can use only the expected paths already committed in the journal. It reads those paths with the existing filesystem API, creates a manifest, and verifies every artifact before local publication. It does not execute repository scripts or construct a shell command from manifest data.

Partial transfers are discarded and retried as bounded reads from the beginning. Existing matching local files are adopted after re-hashing; conflicting files are not overwritten.

## Link limitations

The inspected Sprite filesystem metadata exposes path, size, mode and modification time, but no reliable symlink or hardlink identity. RepoMind therefore restricts remote reads to fixed result paths and validates content and size, but cannot prove that a remote result path was not a symlink or hardlink. Local publication rejects symlink path components and never follows a database path outside the configured artifact root.

## Acknowledgment boundary

SQLite records local publication and verification acknowledgment. The adapter has no separate remote artifact acknowledgment operation. Worker cleanup is allowed only after all journal rows for that Worker are in a safe terminal state. Ambiguous or unverified executions retain the Worker.
