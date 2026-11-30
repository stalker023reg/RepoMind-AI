# RepoMind AI — Stage D6.3: Repository Snapshot & Discovery Integration

**Date:** 2026-11-27  
**Baseline:** Approved Stage D6.1.4 Architecture + Accepted Stage D6.2 (D6.2.1–D6.2.3)  
**Status:** Implemented — Awaiting Independent Audit (DO NOT START D6.4)  
**Scope:** Strictly Stage D6.3 (zero untrusted repository code execution, zero real Fly Sprites, zero modifications to `cs2_agent/` or Stage D1–D5)

---

## 1. Architecture & Data Flow

```mermaid
flowchart LR
    J["AnalysisJob (CREATED)<br/>immutable resolved_commit_sha"] --> T1["State: SNAPSHOTTING"]
    T1 --> GH["GitHubSnapshotProvider<br/>verify_commit_sha -> download_tarball(commit_sha)"]
    GH --> SAN["SnapshotSanitizer<br/>(Pre-scan + Stage D ArchiveSanitizer reuse)"]
    SAN --> MAN["Canonical Mode-Aware Manifest<br/>sorted POSIX UTF-8 -> snapshot_sha256"]
    MAN --> DB1[("SQLite v3 BEGIN IMMEDIATE<br/>repository_snapshots + analysis_job_snapshots")]
    DB1 --> T2["State: DISCOVERING"]
    T2 --> ADP["_SnapshotReadOnlyGitHubAdapter<br/>(In-memory sanitized snapshot only)"]
    ADP --> DISC["Stage A ProjectDiscoveryEngine<br/>(Deterministic + allowlisted Gemini FC)"]
    DISC --> DB2[("SQLite v3 BEGIN IMMEDIATE<br/>discovery_snapshots + analysis_job_discoveries")]
    DB2 --> RES["State: PLANNING / D63StageResult"]
```

Stage D6.3 connects job intake (`AnalysisJob`) to Stage A discovery strictly through a fail-closed, sanitized, immutable commit-pinned snapshot boundary:
1. Only `AnalysisJob.resolved_commit_sha` (40 lowercase hex chars) is accepted; mutable branch names and `HEAD` are forbidden.
2. `GitHubConnectorClient.verify_commit_sha()` + `download_tarball()` verify commit SHA agreement before/during streaming download within `SandboxLimits.max_compressed_bytes` (`10 MB`).
3. `SnapshotSanitizer` performs pre-scan checks (empty archive, archive header SHA consistency, duplicate member paths, POSIX mode extraction `"100644"` / `"100755"`) and delegates sanitization directly to Stage D `ArchiveSanitizer` without altering `repomind/sandbox/`.
4. `build_snapshot_manifest()` computes the reproducible D6.1.4 `snapshot_sha256` across sorted normalized entries.
5. `MemoryStore` persists deduplicated `repository_snapshots` and strictly FK-bound `analysis_job_snapshots` / `analysis_job_discoveries` via SQLite migration `v3_d6_3_snapshot_and_discovery`.
6. `SnapshotDiscoveryProvider` enforces job ownership (`snap.job_id == job.job_id`), commit match, and manifest integrity, then runs Stage A `ProjectDiscoveryEngine` strictly against `_SnapshotReadOnlyGitHubAdapter` in memory.

---

## 2. Implemented Components & Models

- **[repomind/snapshots/models.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/models.py):**
  - Exceptions with structured `error_code` + `redact_sensitive_text()`: `SnapshotError`, `CommitVerificationError`, `SnapshotArchiveError`, `SnapshotPersistenceError`, `DiscoveryExecutionError`.
  - Typed models (`ConfigDict(extra="forbid", strict=True)`): `ArchiveFetchResult`, `SnapshotFileEntry`, `SnapshotManifest`, `RepositorySnapshot`, `D63StageResult`.
- **[repomind/snapshots/provider.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/provider.py)** & **[repomind/snapshots/github_provider.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/github_provider.py):**
  - `SnapshotProviderProtocol` and `GitHubSnapshotProvider` bound to `GitHubConnectorClient`.
- **[repomind/snapshots/sanitizer.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/sanitizer.py)** & **[repomind/snapshots/manifest.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/manifest.py):**
  - `SnapshotSanitizer`, `SanitizedSnapshotBundle`, `compute_canonical_snapshot_hash()`, `build_snapshot_manifest()`, `verify_snapshot_manifest()`, `classify_snapshot_path()`.
- **[repomind/snapshots/service.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/service.py)** & **[repomind/snapshots/discovery_adapter.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/discovery_adapter.py):**
  - `RepositorySnapshotService` (`SnapshotBuilderProtocol`), `run_snapshot_and_discovery()`, `SnapshotDiscoveryProvider` (`DiscoveryProviderProtocol`), and `_SnapshotReadOnlyGitHubAdapter`.
- **Connector & Stage A Additive Extensions:**
  - [repomind/connectors/gateway.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/connectors/gateway.py): streaming byte-capped `get_bytes()`.
  - [repomind/connectors/github.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/connectors/github.py): `TarballDownloadResult`, `resolve_commit_sha()`, `verify_commit_sha()`, `download_tarball()`.
  - [repomind/discovery/models.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/discovery/models.py) & [repomind/discovery/engine.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/discovery/engine.py): additive `commit_sha` pinning on `ProjectDiscoveryEngine.discover()` and `ProjectDiscoveryResult`.

---

## 3. Canonical Snapshot Manifest & Hash

Per D6.1.4 specification:
- **Retained Scope:** regular files surviving `ArchiveSanitizer` ONLY (no directories, symlinks, hardlinks, device nodes, traversal, `.git/*`, or secrets).
- **Serialization per entry (ascending UTF-8 path order):**
  `f"{norm_path}\x00{norm_mode}\x00{file_sha256}\n".encode("utf-8")`
  where `norm_mode` is `"100755"` when `(member.mode & 0o111) != 0` else `"100644"`.
- **Excluded from `snapshot_sha256`:** timestamps (`created_at`), host temp paths, `job_id`, `snapshot_id`, and non-authoritative `category` labels.
- **Reference fixture digest (`README.md`, `bin/run.sh`, `src/app.py`):** `9e25fa85ac578dcb3531f65a065702c2555301c25fcb2e42f055938d9bba35e6`.

---

## 4. SQLite Migration (`v3_d6_3_snapshot_and_discovery`)

Applied idempotently inside [repomind/memory/store.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/memory/store.py) with `PRAGMA foreign_keys = ON` on every connection and `BEGIN IMMEDIATE` write transactions:
- Upgrades `repository_snapshots` preserving any pre-existing v2 rows, adding `job_id` FK (`REFERENCES analysis_jobs(job_id) ON DELETE SET NULL`), `sanitization_passed` (`CHECK(sanitization_passed IN (0, 1))`), `CHECK(length(commit_sha) = 40)`, `CHECK(length(snapshot_sha256) = 64)`, `CHECK(compressed_bytes >= 0)`, `CHECK(extracted_bytes >= 0)`, `CHECK(file_count > 0)`, `CHECK(stripped_count >= 0)`, `UNIQUE(repo, commit_sha, snapshot_sha256)`, and indices on `job_id` and `(repo, commit_sha)`.
- Adds `analysis_job_snapshots` (`job_id PK REFERENCES analysis_jobs(job_id) ON DELETE CASCADE`, `snapshot_id REFERENCES repository_snapshots(snapshot_id) ON DELETE CASCADE`) preventing snapshot duplication on `force=true` reruns while preserving strict per-job binding.
- Adds `analysis_job_discoveries` (`job_id PK REFERENCES analysis_jobs(job_id) ON DELETE CASCADE`, `discovery_snapshot_id REFERENCES discovery_snapshots(id) ON DELETE CASCADE`, `snapshot_id REFERENCES repository_snapshots(snapshot_id) ON DELETE CASCADE`).

---

## 5. Security Boundaries & Error Codes

- Zero repository code execution: never invokes `pytest`, `npm`, `pip`, `setup.py`, `Makefile`, shell scripts, or `Dockerfile`.
- Secrets stripped unconditionally: `.env*`, `.git/*` (including `.git/config` and `.git/hooks/*`), `.aws/credentials`, `.npmrc`, `.pypirc`, `.netrc`, `credentials`, `id_rsa*`, `id_ed25519*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`.
- Stage D caps preserved: `10 MB` compressed, `50 MB` extracted, `5000` files, `20x` compression ratio.
- Zero tokens forwarded downstream or emitted in `error_summary` (protected by `redact_sensitive_text()`).
- Cross-job snapshot reuse blocked in orchestrator, `SnapshotDiscoveryProvider`, `MemoryStore.get_snapshot_for_job()`, and `PreExecutionSafetyGate.verify_pre_create()`.
- **Canonical D6.3 error codes:** `INVALID_COMMIT_SHA`, `COMMIT_SHA_VERIFICATION_FAILED`, `COMMIT_SHA_MISMATCH`, `EMPTY_REPOSITORY`, `EMPTY_SANITIZED_ARCHIVE`, `DUPLICATE_ARCHIVE_PATH`, `REPO_EXCEEDS_ARCHIVE_LIMIT`, `ARCHIVE_COMPRESSION_RATIO_EXCEEDED`, `ARCHIVE_TOO_MANY_FILES`, `ARCHIVE_PATH_TRAVERSAL`, `ARCHIVE_LINK_FORBIDDEN`, `ARCHIVE_DEVICE_FORBIDDEN`, `INVALID_TAR_ARCHIVE`, `ARCHIVE_SANITIZATION_FAILED`, `SNAPSHOT_PERSISTENCE_ERROR`, `DISCOVERY_MISSING_SNAPSHOT`, `DISCOVERY_INVALID_SNAPSHOT`, `DISCOVERY_UNSANITIZED_SNAPSHOT`, `SNAPSHOT_JOB_MISMATCH`, `SNAPSHOT_REPO_MISMATCH`, `SNAPSHOT_INTEGRITY_FAILED`, `SNAPSHOT_NOT_FOUND`, `SNAPSHOT_PERSISTENCE_MISMATCH`, `DISCOVERY_AI_FAILED`, `DISCOVERY_EXECUTION_FAILED`, `DISCOVERY_PERSISTENCE_ERROR`.

---

## 6. CLI Diagnostic Support

Added read-only non-executing command `repomind verify-snapshot` in [repomind/cli.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/cli.py) to verify sanitization, canonical `snapshot_sha256`, and deterministic Discovery on the built-in D6.1.4 fixture or an optional local `.tar.gz` without executing any repository code. Existing `preflight`, `discover`, and `plan` remain unchanged.

---

## 7. Audit Remediation (Stages D6.3.1–D6.3.3) & Stage D Reference Scope

- **D6.3.1 Remediations Applied:**
  - `HIGH-01`: `v3_d6_3_snapshot_and_discovery` migration in [repomind/memory/store.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/memory/store.py) uses individual SQLite DDL/DML statements inside one explicit `BEGIN IMMEDIATE` ... `COMMIT` / `ROLLBACK` transaction without `executescript()`, recording the migration marker strictly last and verified via fault-injection tests at copy, drop, and rename stages.
  - `HIGH-02`: Removed fabricated `else 1` fallback in `run_snapshot_and_discovery()` ([repomind/snapshots/service.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/service.py)); missing persisted discovery fails closed with `DISCOVERY_PERSISTENCE_ERROR` and transitions `AnalysisJob` to `FAILED`.
  - `HIGH-03`: `MemoryStore.save_job_discovery()` enforces inside `BEGIN IMMEDIATE` before any `INSERT` that `job_id` exists, `snapshot_id` is bound to `job_id` via `analysis_job_snapshots`, and `repo`, `resolved_commit_sha`, `snapshot_sha256`, and `result` agree cleanly.
  - `MEDIUM-01`: `verify_snapshot_manifest()` ([repomind/snapshots/manifest.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/manifest.py)) & `SnapshotDiscoveryProvider` ([repomind/snapshots/discovery_adapter.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/discovery_adapter.py)) validate `manifest.repo`, `manifest.commit_sha`, `total_bytes`, normalized path uniqueness, `stripped_entries` consistency, per-file SHA-256, and POSIX modes before Discovery.
  - `MEDIUM-02`: `SpritesGatewayClient.get_bytes()` ([repomind/connectors/gateway.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/connectors/gateway.py)) validates every HTTP redirect hop manually (`follow_redirects=False`, `max_redirects=5`), allowing HTTPS `codeload.github.com` / `objects.githubusercontent.com` and configured gateway host while blocking arbitrary external domains, non-HTTPS schemes, `localhost`, `.internal`/`.local`, and all IP literals (including loopback, private, and `169.254.169.254` metadata), and stripping `Authorization` on every hop.

- **D6.3.2 & D6.3.3 Final Hardening Applied:**
  - `D6.3.2 MEDIUM-01`: `_validate_canonical_rel_posix_path()` in [repomind/snapshots/manifest.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/snapshots/manifest.py) validates every entry in `manifest.stripped_entries` (and `expected_stripped_entries`) against `..` traversal, `.` / `./` components, double slashes `//`, trailing `/`, Windows drive prefixes (`[A-Za-z]:`), backslashes, and leading `/` while preserving canonical sorting and uniqueness.
  - `D6.3.2 MEDIUM-02`: `_validate_strict_https_url()` & `SpritesGatewayClient.get_bytes()` ([repomind/connectors/gateway.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/connectors/gateway.py)) enforce standard HTTPS port `443` only (rejecting `:8443`, `:8080`, etc.), restrict initial URLs strictly to trusted gateway hosts (`get_trusted_gateway_hosts()` from `settings.gateway_github_url` / `settings.gateway_gemini_url`, never auto-trusting arbitrary initial hosts), and block attempts by callers to expand the redirect allowlist with untrusted external domains.
  - `D6.3.3 LOW`: `_validate_strict_https_url()` rejects ANY `@` delimiter or non-`None` `username`/`password` in `parsed.netloc` (`"@" in parsed.netloc or parsed.username is not None or parsed.password is not None`), blocking empty (`https://@api.sprites.dev/path`) and spoofed (`https://api.sprites.dev:@api.sprites.dev/path`) userinfo prior to opening HTTP connections.

- **Reused Stage D Read-Only Reference Files (Unmodified in D6.3/D6.3.1, Included for Independent Audit Package):**
  - [repomind/sandbox/transfer.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/transfer.py) (`ArchiveSanitizer`, path traversal/link/device/secret/ratio limits)
  - [repomind/sandbox/models.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/models.py) (`SandboxLimits`, `SanitizedArchive`, `COMMIT_SHA_PATTERN`)

---

## 8. Acceptance Criteria, Tests & Known Limits

- **Test Suite:** [tests/test_d6_3_snapshot_and_discovery.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/tests/test_d6_3_snapshot_and_discovery.py) covers all Snapshot, Persistence, Discovery, Pipeline, CLI, and D6.3.1 fault-injection / integrity / cross-job / redirect allowlist scenarios deterministically offline using mocked `GitHubConnectorClient` / `GeminiConnectorClient` / `httpx.AsyncClient` responses and stubbed Stage 4–10 handlers.
- **Known Limitations & Risks:**
  1. All Stage D6.3/D6.3.1 tests use mocked GitHub Gateway, Gemini API, and `httpx.AsyncClient` stream responses; live GitHub tarball `302` redirects over real network are not invoked during offline verification.
  2. Git repository submodules / LFS pointers (if present in real repos) are treated as regular gitlink/text entries and never fetched from external URLs under the air-gapped boundary.
  3. Downstream Planning/Worker stages (D6.4+) remain stubbed until Stage D6.4 begins after independent audit.
