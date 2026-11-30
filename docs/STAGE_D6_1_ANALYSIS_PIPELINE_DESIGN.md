# RepoMind AI — Stage D6.1: Analysis Pipeline Architecture & Technical Design (Revised D6.1.4)

**Date:** 2026-11-27  
**Revision:** D6.1.4 (Final Idempotency Semantics Remediation)  
**Status:** Architecture & Design Specification Only (Zero production code, tests, DB, or infrastructure changes)  
**Baseline:** Stages A–D5.5.9 (`c9bd6d2` + local D5.5.7 diagnostics)

---

## 1. Executive Summary & Preliminary Repository Audit

RepoMind AI currently possesses verified independent building blocks—**Stage A** (read-only GitHub/Gemini discovery engine), **Stage B** (15-tool catalog and deterministic non-executing planner), and **Stage C/D** (ephemeral Fly.io Sprite lifecycle, streaming `ArchiveSanitizer`, offline Path A Python wheel bundle, `SandboxToolExecutor`, SQLite cross-process lock, and network diagnostics)—but **no end-to-end orchestrator connecting Intake -> Snapshot -> Discovery -> Planning -> Safety Gate -> Static Phase (Collect & Freeze) -> Test Phase -> Evidence Normalization -> Gemini Synthesis -> Engineering Report**.

### 1.1 Preliminary Repository Audit (Actual vs. Assumed State)

| Artifact / Area | Audit Finding (Verified in Workspace) |
|---|---|
| **Root docs (`PRD.md`, `ARCHITECTURE.md`, `DOMAIN_RULES.md`, `DATABASE.md`, `IMPLEMENTATION_PLAN.md`, `OPEN_QUESTIONS.md`, `AGENTS.md`)** | **Do not exist at repo root.** Architectural documentation lives in `docs/STAGE_*.md`, `docs/TOOL_MANAGER_AND_SAFETY.md`, `TASKS.md`, and `HACKSGIVING_REQUIREMENTS.md`. `README.md` still reflects `cs2_agent`, which coexists cleanly in `pyproject.toml` and shares `data/agent_memory.db`. |
| **Stage A (`repomind/discovery/`)** | **Implemented:** `ProjectDiscoveryEngine`, `LanguageDetector`, `DependencyDetector`, `FrameworkDetector`, `ArchitectureDetector`, `ProjectDiscoveryResult`, `discovery_snapshots` SQLite persistence, and CLI `preflight` / `discover`. **Gap:** `ProjectDiscoveryResult` stores mutable `branch` ref rather than immutable 40-hex `commit_sha`; `GitHubConnectorClient` (`repomind/connectors/github.py`) has no tarball download endpoint. |
| **Stage B (`repomind/tools/`)** | **Implemented:** 15 tools in `ToolCatalog` (Python/TS/Solidity/General), `ToolManager.plan_tools()`, strict binary checks rejecting `npx`/wrappers, task profiles (`full_audit`, `security_audit`, `test_only`, `static_analysis`), and CLI `repomind plan`. **Gap:** Only Python has an offline Path A wheel bundle (`scripts/requirements-worker.lock`, 19 wheels); TS/Solidity/General offline bundles are **unprovisioned**. |
| **Stage C/D (`repomind/sandbox/`)** | **Implemented:** `SandboxLifecycleManager`, `ArchiveSanitizer` (`repomind/sandbox/transfer.py:36` strips **all** `.git/*` entries), `SpriteTransferManager`, `SandboxToolExecutor` (guest `ulimit -v {max_ram_mb * 1024}`), `SandboxWatchdog`, `OrphanSweeper`, `WheelBundleManager`, `SpritesPyAdapter`, `MockSpritesClient`, `diagnostics.py`. **Gaps:** `SanitizedArchive` currently stores `files: dict[str, bytes]` without tar file modes (D6.3 extends it with `file_modes`); `_extract_evidence_from_payload()` only handles generic lists and `dict["results"]`; no per-tool `execution_status` / `analysis_outcome` separation; no `mypy` plugin isolation policy yet; no `analyze`/`job-status`/`report` CLI commands. |
| **Stage D5.5.9 Network Isolation & Budget Baseline** | Control-Plane `GET /policy/network` (`policy_config_verified`) and UDP `DNS_REFUSED` (`RCODE=5`, `10.0.0.2:53`) are confirmed live. Direct TCP/443 returned `ECONNREFUSED (111)` (`0.03–0.17 ms`), which is compatible with 2026 Fly.io raw-IP blocking docs though undocumented as a guaranteed errno and kept `INCONCLUSIVE`. Latest D5.4 repeat smoke run recorded **`82.25s`** total elapsed out of `180s`. |

### 1.2 Implementation Status Matrix

| Capability | Status | Exact Basis / Proposed Scope |
|---|---|---|
| GitHub/Gemini tokenless gateway clients (`SpritesGatewayClient`) | **Already Implemented** | `repomind/connectors/` |
| Read-only Stage A Discovery & SQLite `discovery_snapshots` | **Already Implemented** | `repomind/discovery/`, `repomind/memory/store.py` |
| Deterministic 15-tool Catalog & `ToolManager.plan_tools()` | **Already Implemented** | `repomind/tools/` |
| Fail-closed Ephemeral Sprite Lifecycle, `ArchiveSanitizer`, `WheelBundleManager`, SQLite `sandbox_jobs` & `sandbox_locks` | **Already Implemented** | `repomind/sandbox/`, `repomind/memory/store.py` |
| `SandboxToolExecutor` static-first sorting & `ruff`/`bandit` basic JSON extraction | **Partially Implemented** | `repomind/sandbox/executor.py` (needs two-phase collect-and-freeze barrier + `mypy` config isolation) |
| Request/Job/Result model split (`AnalysisJobRequest`, `AnalysisJob`, `AnalysisJobResult`), state machine & Safety Gate | **Proposed for D6** | New `repomind/jobs/`, `repomind/pipeline/` |
| Immutable `commit_sha` pinning, deterministic `snapshot_sha256`, & GitHub tarball download | **Proposed for D6** | Extend `GitHubConnectorClient` + new `repomind/pipeline/snapshot.py` |
| Two-stage Evidence Normalization (`execution_status` vs `analysis_outcome`) & `EvidenceValidator` | **Proposed for D6** | New `repomind/evidence/`, extended `repomind/memory/store.py` |
| Structured Citation-Validated Gemini Synthesis & 13-Section Engineering Report | **Proposed for D6** | New `repomind/reports/` + `repomind/cli.py` |
| Private GitHub Repo Auth / Non-Python Toolchains / Multi-Worker Concurrency (`> 1`) | **Deferred to Later Stage** | Out of D6 Path A scope |

---

## 2. End-to-End Pipeline Architecture (10 Logical Stages)

### 2.1 End-to-End Pipeline Diagram

```mermaid
flowchart LR
    S1["Stage 1<br/>Request Validation, Ref Pinning,<br/>Idempotency & AnalysisJob Creation"] --> S2["Stage 2<br/>Immutable Snapshot &<br/>ArchiveSanitizer (Mode-Aware Hash)"]
    S2 --> S3["Stage 3<br/>Discovery Engine<br/>(Stage A Reuse)"]
    S3 --> S4["Stage 4<br/>Deterministic Planner<br/>(Stage B Reuse)"]
    S4 --> S5{"Stage 5<br/>Pre-Execution<br/>Safety Gate"}
    S5 -- "FAIL (Fail-Closed)" --> ABORT["FAILED / POLICY_ABORTED<br/>Zero Worker Side Effects"]
    S5 -- "PASS" --> S6["Stage 6<br/>Static Phase +<br/>Collect & Freeze Record Set"]
    S6 -- "Freeze Succeeded" --> S7["Stage 7<br/>Test Phase<br/>(After Static Freeze Only)"]
    S6 -- "Freeze Failed" --> ABORT_FREEZE["FAILED (Skip Tests +<br/>Destroy Worker)"]
    S7 --> S8["Stage 8<br/>Full Evidence Normalization &<br/>Provenance Validation"]
    S8 --> S9["Stage 9<br/>Gemini AI Synthesis<br/>(Structured Citations Only)"]
    S9 --> S10["Stage 10<br/>Engineering Report<br/>(Markdown + JSON -> AnalysisJobResult)"]
```

### 2.2 Control Plane / Worker Isolation Architecture

```mermaid
flowchart TB
    subgraph CP ["Trusted Control Plane (cs2-intelligence-agent / local host)"]
        Intake["repomind/jobs/<br/>Request -> AnalysisJob & State"]
        Pipe["repomind/pipeline/<br/>Orchestrator & Safety Gate"]
        GH["GitHubConnectorClient<br/>(Sprites Gateway, zero raw token)"]
        GEM["GeminiConnectorClient<br/>(Sprites Gateway, zero raw token)"]
        Disc["Stage A: ProjectDiscoveryEngine"]
        Plan["Stage B: ToolManager + ToolCatalog"]
        San["ArchiveSanitizer (In-Memory)"]
        Whl["WheelBundleManager (19 SHA-256 wheels)"]
        Life["Stage D: SandboxLifecycleManager"]
        Ev["repomind/evidence/<br/>Normalizer, Artifact Store & EvidenceValidator"]
        Rep["repomind/reports/<br/>GeminiReportSynthesizer & ReportRenderer"]
        DB[("SQLite: data/agent_memory.db<br/>schema_migrations + v2 D6 tables")]
        ArtDir["Control-Plane Artifacts<br/>data/artifacts/{job_id}/ (bounded <= 2MB/file)"]

        Intake --> Pipe --> GH
        Pipe --> Disc --> Plan --> Life
        GH --> San --> Life
        Whl --> Life
        Life --> Ev --> ArtDir
        Ev --> GEM --> Rep
        Intake <--> DB
        Ev <--> DB
        Rep <--> DB
    end

    subgraph WK ["Untrusted Ephemeral Worker: repomind-worker-{job_id}"]
        Net["External Sprites Policy<br/>{domain: '*', action: 'deny'}"]
        WDir["/workspace (Sanitized Source Files Only)"]
        Tools["/home/sprite/.repomind-tools<br/>(Offline Python 3.13 Wheels)"]
        Res["/workspace/results/*.{json,xml}"]
        WDir --> Tools --> Res
    end

    Life -->|"1. create -> deny-all -> API config readback"| WK
    Life -->|"2. upload 19 wheels + sha256 + offline install"| WK
    Life -->|"3. upload sanitized /workspace"| WDir
    Life -->|"4. Static cmds -> Collect, Validate & Freeze complete record set"| Res
    Life -->|"5. Test cmds (only after Freeze Succeeded) -> Read bounded"| Res
    Life -->|"6. destroy & verify absence (always in finally)"| WK
```

### 2.3 Stage-by-Stage Technical Specification

#### Stage 1 — Job Intake, Ref Pinning, Canonical Fingerprint & Atomic `force` Semantics
- **Canonical Request Fingerprint (`idempotency_key`) Specification:**
  1. **Validate & materialize `AnalysisJobRequest` before hashing:**
     - `repo`: validated canonical `OWNER/REPO` stripped of `https://github.com/` prefix and optional `.git` suffix (`OWNER` `1–39` chars `[A-Za-z0-9-]` without leading/trailing `-` or `--`; `REPO` `1–100` chars `[A-Za-z0-9_.-]` excluding `.` / `..`). Reject embedded credentials, ports, query strings, fragments, whitespace, and server-reserved top-level keys (`job_id`, `status`, `worker_name`, `resolved_commit_sha`, `idempotency_key`).
     - `resolved_commit_sha`: immutable 40-hex lowercase SHA resolved via `GET /repos/{repo}/commits/{ref}` **before** opening SQLite `BEGIN IMMEDIATE`.
     - `task_profile`: normalized profile string (`full_audit | security_audit | test_only | static_analysis`).
     - **`user_instructions` normalization:** missing / `None` normalizes to `""` (empty string, identical to explicit `""`); normalize line endings (`"\r\n"` and `"\r"` -> `"\n"`); enforce `<= 1000` chars and reject null/control characters while **preserving meaningful instruction content verbatim** (never silently rewrite or discard meaningful text).
     - **`task_config` canonicalization:** reject unknown, unsupported, or reserved configuration keys rather than silently ignoring them; validate supported value types; **apply and materialize all documented defaults prior to serialization** (`allow_tests: false`, `use_ai_discovery: true`, `use_ai_synthesis: true`, `max_job_timeout_seconds: 180` clamped to `SandboxLimits`). Omitted `allow_tests` therefore materializes explicitly as `"allow_tests": false`. Exclude submission directive `force` from the fingerprint object.
  2. **Unambiguous JSON serialization & SHA-256:**
     - Construct one canonical dictionary `{"repo": ..., "resolved_commit_sha": ..., "task_profile": ..., "user_instructions": ..., "task_config": {...}}` (avoiding ad-hoc delimiter ambiguity).
     - Serialize via `json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")` so key ordering never alters output.
     - Compute `idempotency_key = hashlib.sha256(canonical_json_bytes).hexdigest()` (lowercase 64-hex).
- **Atomic Intake & SQLite Transaction Contract (`JobIntakeService.submit(request, force=False)`):**
  1. **Pre-transaction validation & ref pinning:** execute request validation, `requested_ref -> resolved_commit_sha` lookup, and `EMPTY_REPOSITORY`/`401`/`403`/`404` checks **before opening any SQLite transaction**. Reject failures synchronously with zero persisted `AnalysisJob` rows.
  2. **Compute deterministic `idempotency_key`** using the canonical JSON fingerprint above.
  3. **Start `BEGIN IMMEDIATE` transaction.**
  4. **In-transaction duplicate lookup & deterministic selection (`same` transaction):**
     - *Active statuses:* `("CREATED", "SNAPSHOTTING", "DISCOVERING", "PLANNING", "SAFETY_CHECK", "QUEUED", "EXECUTING_STATIC", "EXECUTING_TESTS", "COLLECTING_EVIDENCE", "AI_SYNTHESIS", "REPORTING")`.
     - *Eligible completed statuses:* `("COMPLETED", "COMPLETED_WITH_WARNINGS")`.
     - *Ignored historical terminal statuses:* `("FAILED", "CANCELLED")` are never reused as duplicate or cached matches.
  5. **Deterministic `force` policy:**
     - **`force = false`:**
       1. Query active matches (`WHERE idempotency_key = ? AND status IN active_statuses ORDER BY created_at ASC, job_id ASC LIMIT 1`). If present, return the **earliest-created active matching job** (`DUPLICATE_IN_FLIGHT`) without inserting a row.
       2. Otherwise query completed matches (`WHERE idempotency_key = ? AND status IN ('COMPLETED', 'COMPLETED_WITH_WARNINGS') ORDER BY COALESCE(finished_at, created_at) DESC, created_at DESC, job_id DESC LIMIT 1`). If present, return the **most recently completed matching job** (cached `AnalysisJobResult`) without inserting a row.
       3. Otherwise (no matches, or only `FAILED` / `CANCELLED` history), proceed to Step 6.
     - **`force = true`:** **Always** proceed to Step 6 and mint/insert a new `AnalysisJob`, **even when matching active or completed jobs already exist** (runtime Worker execution remains safely serialized by `max_concurrent_workers = 1` via `sandbox_locks`).
  6. **Insert `AnalysisJob` (`CREATED`):** mint `job_id = uuid4().hex[:12]` and `worker_name = f"repomind-worker-{job_id}"` and `INSERT` the complete server-generated `AnalysisJob` in initial state `CREATED`.
  7. **Commit:** issue `COMMIT` on the single transaction holding both lookup and insert.
  8. **Rollback:** issue `ROLLBACK` on any failure so partial/orphan `AnalysisJob` rows are never left behind.
  - **Atomicity Invariant:** Duplicate lookup and `INSERT INTO analysis_jobs` MUST NEVER be separate transactions. `analysis_jobs` uses a non-unique `INDEX(idempotency_key)` rather than a global `UNIQUE` constraint so explicitly authorized `force=true` reruns are allowed while concurrent `force=false` race conditions are prevented by `BEGIN IMMEDIATE`.
- **Strict Model Separation:**
  - `AnalysisJobRequest`: user-controlled input ONLY (`requested_url`, `requested_ref`, `task_profile`, `user_instructions`, clamped `task_config` with `allow_tests` defaulting to `false`). **Never** accepts `job_id`, `status`, `worker_name`, `resolved_commit_sha`, or `idempotency_key`.
  - `AnalysisJob`: server-generated persisted entity inserted exclusively at Step 6 of the atomic `BEGIN IMMEDIATE` transaction.
  - `AnalysisJobResult`: final output descriptor holding `job_id`, `status`, `overall_verdict`, `report_id`, `markdown_path`, `json_path`, `policy_config_verified`, `worker_destroyed`, `error_code`, `error_summary`.

#### Stage 2 — Repository Snapshot & Canonical Hash Specification
- **Tarball Sanitization & Existing `.git` Reconciliation:** Stream `GET /repos/{repo}/tarball/{resolved_commit_sha}` (already pinned in Stage 1) via `GitHubConnectorClient` (`SpritesGatewayClient`) into `ArchiveSanitizer.sanitize_tarball()` (`repomind/sandbox/transfer.py:36`). Reject `0` blobs or streaming limit breaches (`EMPTY_REPOSITORY`, `REPO_EXCEEDS_ARCHIVE_LIMIT`).
  - **Implemented `.git` Policy:** Verified in `repomind/sandbox/transfer.py:36` (`if ".git" in parts: return True`) that `ArchiveSanitizer` unconditionally strips **all** `.git/*` entries alongside `.aws/credentials`, `.env*`, `.npmrc`, `.pypirc`, `.netrc`, `credentials`, `id_rsa*`, `id_ed25519*`, `*.pem`, `*.key`, `*.p12`, and `*.pfx`. This supersedes earlier selective `.git/hooks`/`.git/config` phrasing in `docs/STAGE_C2_NETWORK_AND_WORKER_SECURITY.md:109`.
  - **Retained Entry Modes (D6.3 Extension):** Current `SanitizedArchive` (`repomind/sandbox/models.py`) stores only `files: dict[str, bytes]`; D6.3 additively introduces `file_modes: dict[str, str]` preserving executable vs. regular POSIX permissions for reproducibility.
- **Canonical `snapshot_sha256` Algorithm (Single System-Wide Definition):**
  1. **Filter:** Include only regular files retained by `ArchiveSanitizer` (directories, symlinks, hardlinks, device nodes, `.git/*`, and secrets excluded).
  2. **Path normalization:** relative POSIX UTF-8 path (`PurePosixPath(rel).as_posix()`), no leading `/`, no trailing `/`, no `./`.
  3. **Mode normalization:** map tar `member.mode` strictly to canonical Git-style regular mode strings: `"100755"` when `(member.mode & 0o111) != 0`, otherwise `"100644"` (synthetic fixtures omitting modes default to `"100644"`).
  4. **Sorting order:** strictly ascending UTF-8 byte order of `norm_path` (`sorted(files.items(), key=lambda kv: kv[0].encode("utf-8"))`).
  5. **File hash representation:** lowercase 64-hex `hashlib.sha256(file_bytes).hexdigest()`.
  6. **Canonical serialization & manifest hash:** for each sorted entry, serialize UTF-8 bytes `f"{norm_path}\x00{norm_mode}\x00{file_sha256}\n".encode("utf-8")` (`\x00` field separator, `\n` terminator). Compute `snapshot_sha256 = hashlib.sha256(b"".join(records)).hexdigest()`.
  7. **Empty archive behavior:** if `len(files) == 0` after sanitization, `snapshot_sha256` is `sha256(b"")` (`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`) AND Stage 2 rejects the snapshot as `EMPTY_SANITIZED_ARCHIVE` (`FAILED`) before scheduling any Worker.

#### Stage 3 — Discovery (Reuse Stage A)
- Invoke `ProjectDiscoveryEngine.discover()` (`repomind/discovery/engine.py`) pinned to `resolved_commit_sha` rather than mutable branch names. Does **not** duplicate detectors or Stage A models.

#### Stage 4 — Analysis Planning & Explicit Test Consent (`allow_tests`)
- `PipelinePlanner` consumes `ProjectDiscoveryResult`, `RepositorySnapshot`, `task_profile`, `task_config.allow_tests`, and the active Worker runtime profile (`path_a_python_3_13_offline`), calling `ToolManager.plan_tools()`.
- **Zero Arbitrary LLM Commands:** All executables and flags derive strictly from static `ToolCatalog` entries.
- **Explicit Test Execution Consent (`task_config.allow_tests`):**
  - **Safe Default:** `allow_tests = false` when omitted. Consent to run repository tests MUST **never** be inferred from `task_profile = "full_audit"` alone (or any other profile).
  - **`allow_tests = false`:** `python.pytest` is **not scheduled** in `AnalysisPlan.test_phase_steps` (`test_phase_steps = []`) and **not executed**. Instead, `AnalysisPlan.skipped_tools` records `python.pytest` with `reason_code = "TEST_EXECUTION_DISABLED"` and `analysis_outcome = "NOT_APPLICABLE"`. No runtime `ToolExecution` is executed and **zero `ToolFailureRecord` entries** are persisted (a deliberately disabled test phase is never classified as a tool failure).
  - **`allow_tests = true`:** `python.pytest` may be scheduled in `AnalysisPlan.test_phase_steps`, but executes **ONLY** after the Control Plane confirms Stage 6 static-evidence freeze committed cleanly. A failed static freeze **always** blocks `pytest`, regardless of `allow_tests = true`.
- **Tool Availability Mapping:** Non-Python catalog tools (`tsc`, `eslint`, `prettier`, `vitest`, `jest`, `forge`, `solc`, `slither`, `semgrep`, `trivy`) mark `execution_status = "UNAVAILABLE"` / `analysis_outcome = "NOT_APPLICABLE"` (`DEFERRED_UNPROVISIONED_TOOLCHAIN`) until dedicated offline bundles are approved in a later stage.

#### Stage 5 — Pre-Execution Safety Gate (Fail-Closed Design)

```mermaid
sequenceDiagram
    autonumber
    participant Or as PipelineOrchestrator
    participant SG as PreExecutionSafetyGate
    participant LC as SandboxLifecycleManager
    participant SP as Sprites API
    participant WK as Worker Sprite

    Or->>SG: verify_pre_create(job, snapshot, plan, limits)
    alt Any pre-create invariant fails
        SG-->>Or: DENY -> Job FAILED (0 Sprites created)
    else Pre-create passed
        Or->>LC: list_sprites("repomind-worker-") -> 0, create_sprite
        LC->>SP: set_network_policy(deny *) + get_network_policy()
        alt policy_config_verified == False
            LC->>SP: destroy_sprite [bounded finally]
            LC-->>Or: POLICY_ABORTED (0 workspace files uploaded)
        else policy_config_verified == True
            LC->>WK: Upload 19 wheels -> sha256sum -> offline install -> verify tools
            LC->>WK: Upload sanitized /workspace
            Note over LC,WK: Stage 6: Run static tools -> collect, record & freeze COMPLETE static record set
            alt Static freeze succeeded
                Note over LC,WK: Stage 7: Run pytest ONLY after Control Plane confirms freeze
            else Static freeze failed
                Note over LC,WK: Skip Stage 7 completely -> bounded destroy_sprite
            end
            LC->>SP: destroy_sprite + verify absent
            LC-->>Or: SandboxResult
        end
    end
```

Pre-execution checklist enforces: pinned 40-hex `commit_sha`, `ArchiveSanitizer` pass, static allowlist templates, `mypy` safe-config policy check, `SandboxLimits` validity, zero Worker credentials, `sandbox_locks` lease held, `0` pre-existing workers, and `policy_config_verified == True` before any file upload.

#### Stage 6 — Static Analysis & Untrusted Tool Config Policy
- **Not All Static Analyzers Are Inherently Non-Executing:** Tools like **`mypy`** (via `plugins` in `mypy.ini` / `.mypy.ini` / `pyproject.toml` / `setup.cfg`) or project-local extensions can execute arbitrary Python code inside the Worker when parsing repository config files.
- **Safe `mypy` Execution Policy:**
  1. Never load repository-defined `mypy` plugins.
  2. Never trust repository `mypy` config automatically. Execute `mypy` only with a RepoMind-controlled hardened configuration (e.g. `--config-file /tmp/.repomind-mypy.ini` containing `plugins =`, `--no-incremental`, `--ignore-missing-imports`).
  3. If `mypy` is **not executed** because safe isolation of its configuration/plugins cannot be verified, do **not** emit `COMPLETED`: record a skipped `ToolExecution` + `ToolFailureRecord` strictly as:
     - `execution_status = "UNAVAILABLE"`
     - `analysis_outcome = "INCONCLUSIVE"`
     - `exit_code = None` (`null`)
     - `failure_reason = "INCONCLUSIVE_UNSAFE_CONFIGURATION"`
     - `epistemic_status = "INCONCLUSIVE"`
- **Static Evidence Freeze Sequence & Semantics (Mandatory Before Stage 7):**
  - Distinguish **individual analyzer outcome** from **freeze barrier outcome**:
    - Individual static analyzers (`ruff`, `bandit`, `mypy`) may independently end as `COMPLETED`, `TIMED_OUT`, `CRASHED`, `UNAVAILABLE` (e.g., `INCONCLUSIVE_UNSAFE_CONFIGURATION`), or return malformed output (`PARSE_ERROR` -> `INCONCLUSIVE`). Each such event MUST be captured as a terminal `ToolExecution` record plus a `ToolFailureRecord` (`TOOL_FAILURE` or `INCONCLUSIVE`).
    - **The freeze barrier MAY SUCCEED even when an individual static tool fails, times out, or is unavailable**, provided ALL of steps 1–4 below succeed cleanly:
  1. Ensure every planned step in `AnalysisPlan.static_phase_steps` has reached a terminal status (executed or marked `UNAVAILABLE`/`CANCELLED`).
  2. Immediately pull all available static outputs (`/workspace/results/*`, bounded `stdout`/`stderr`) into the Control Plane within size limits (`256 KB` / `128 KB` / `2 MB`).
  3. Validate byte bounds, compute SHA-256 artifact digests, and run `EvidenceValidator` schema & path-provenance validation (recording malformed payloads explicitly as `ToolFailureRecord` entries rather than discarding them).
  4. Durably persist and **freeze** the complete static-phase record set (`ToolExecution`, `EvidenceRecord`, `Finding`, `ToolFailureRecord`, and Control-Plane raw artifacts) in SQLite (`COMMIT` + `static_evidence_frozen = true`).
  5. **Only after** the Control Plane confirms step 4 committed cleanly may Stage 7 (`EXECUTING_TESTS` / `pytest`) start.
  - **If the freeze operation itself fails** (e.g. incomplete step capture, artifact hash/disk write failure, or SQLite commit failure), **Stage 7 (`pytest`) MUST NOT start**; the Worker is unconditionally destroyed and the job ends as `FAILED`.

#### Stage 7 — Test Analysis (Explicit Consent + Freeze-Gated)
- Executes ONLY when **both** conditions hold: (1) `task_config.allow_tests == true` (never inferred from `task_profile="full_audit"`), AND (2) Control Plane confirms the Stage 6 static-phase record set is durably frozen.
- When `allow_tests == false`, `test_phase_steps` is empty (`[]`), Stage 7 is omitted cleanly (recorded in `AnalysisPlan.skipped_tools` and Report Section 8/13 as `NOT_APPLICABLE` / `TEST_EXECUTION_DISABLED`, with zero `ToolFailureRecord` rows). If `allow_tests == true` and the static freeze operation fails, `EXECUTING_TESTS` is forbidden (`CANCELLED` / job `FAILED`).
- **Safe Test Execution Policy:** Only registered `test_runner` templates (`python.pytest`); never `Makefile`, `setup.py`, `package.json` scripts, or `README` snippets.
- **`pytest` Exit Mapping:**
  - `exit_code == 0` -> `execution_status = "COMPLETED"`, `analysis_outcome = "CLEAN"`.
  - `exit_code == 1` (tests failed with valid parsed summary) -> `execution_status = "COMPLETED"`, `analysis_outcome = "FINDINGS"`.
  - `exit_code == 5` (no tests collected) -> `execution_status = "COMPLETED"`, `analysis_outcome = "NO_TESTS_COLLECTED"`, captured as an `INCONCLUSIVE` / `ToolFailureRecord` limitation (`counts_as_clean = false`), never `CLEAN`.
  - `exit_code == 2` / `3` / `4` (collection/usage/internal error, e.g. missing project runtime deps under `deny-all`) -> `execution_status = "COMPLETED"` or `"CRASHED"`, `analysis_outcome = "INCONCLUSIVE"`, `ToolFailureRecord` (`INCONCLUSIVE` or `TOOL_FAILURE`).
  - Timeout (`124`) -> `execution_status = "TIMED_OUT"`, `analysis_outcome = "INCONCLUSIVE"`, `ToolFailureRecord` (`INCONCLUSIVE`).

#### Stage 8 — Execution Status, Outcome & Strict `Finding` vs. `ToolFailureRecord` Separation

1. **Separated Tool Runtime vs. Analysis Fields (on every `ToolExecution`):**
   - `execution_status`: `COMPLETED | TIMED_OUT | CRASHED | UNAVAILABLE | CANCELLED`
   - `analysis_outcome`: `CLEAN | FINDINGS | NO_TESTS_COLLECTED | INCONCLUSIVE | NOT_APPLICABLE`
   - `exit_code`: `int | None` (`null` when not executed / `UNAVAILABLE`)
   - Example: Ruff (`exit_code = 1`) with 14 valid lint items -> `execution_status = "COMPLETED"`, `analysis_outcome = "FINDINGS"`, `exit_code = 1` (never classified as `TOOL_FAILURE`).
2. **Canonical Epistemic Taxonomy (5 non-overlapping system values across two separated entities):**
   - **Code / Security Findings (`Finding` model & `findings` SQLite table ONLY):**
     - `CONFIRMED_FINDING`
     - `POTENTIAL_FINDING`
     - `INFORMATIONAL`
   - **Tool Errors / Non-Execution / Coverage Gaps (`ToolFailureRecord` model & `tool_failures` SQLite table ONLY):**
     - `TOOL_FAILURE`
     - `INCONCLUSIVE`
3. **Record Roles & Non-Mixing Boundary:**
   - `ToolExecution`: operational attempt metadata (`execution_status`, `analysis_outcome`, `exit_code`, timings, bounded Control-Plane artifact path + SHA-256).
   - `EvidenceRecord`: verified snippet/payload slice tied to `execution_id`, `snapshot_sha256`, and normalized source path (or `/workspace/results/*` tool provenance).
   - `Finding` (`findings` table): normalized code/security finding strictly restricted to `CONFIRMED_FINDING | POTENTIAL_FINDING | INFORMATIONAL` and backed by `EvidenceRecord`. **Never** mixes tool crashes, timeouts, or skipped analyzers into `findings`.
   - `ToolFailureRecord` (`tool_failures` table): separate entity emitted whenever `execution_status in {"TIMED_OUT", "CRASHED", "UNAVAILABLE", "CANCELLED"}` or `analysis_outcome in {"INCONCLUSIVE", "NO_TESTS_COLLECTED"}`, strictly carrying `TOOL_FAILURE` or `INCONCLUSIVE` with `counts_as_clean = false`.
4. **Raw Artifact Storage & Lifecycle:**
   - Worker generates raw tool files strictly inside `/workspace/results/<safe_tool_id>.{json,xml}` (separated from repository files).
   - Control Plane reads bounded slices (`<= 2 MB` per file, `<= 256 KB` stdout, `<= 128 KB` stderr) into validated local paths `data/artifacts/<job_id>/<execution_id>_<safe_tool_id>.<ext>` (path containment verified via `Path.resolve().is_relative_to(...)`; repo strings never used in host filesystem paths).
   - Worker artifacts vanish upon Worker destruction; Control-Plane raw artifacts have bounded retention (`artifact_retention_days = 7`, purged on schedule or restart recovery after crashes).

#### Stage 9 — Gemini AI Analysis & Synthesis (Structured Citation Validation)
- Runs on Control Plane via `GeminiConnectorClient` (`SpritesGatewayClient`).
- Emits structured `SynthesisOutput` containing `executive_summary`, `architecture_synthesis`, `correlated_findings` (each carrying structured `FindingCitation`: `finding_id`, `evidence_id`, `tool_id`, `file_path`, `line_start`, `line_end`), `recommendations` (linked strictly to validated `finding_id`s), and `hypotheses` (always labeled strictly with canonical `epistemic_status: "INCONCLUSIVE"`).
- `SynthesisOutputValidator` checks every `FindingCitation` field against persisted Stage 8 records and verifies free-text prose does not assert ungrounded `file_path`, `line`, or tool pass claims; unverified claims are stripped and affected synthesis statements are downgraded to canonical `epistemic_status: "INCONCLUSIVE"`.

#### Stage 10 — Final Engineering Report
- Renders `EngineeringReport` (JSON + 13-section Markdown) into `reports/ANALYSIS_{owner}__{repo}_{job_id}.{json,md}` and `AnalysisJobResult`. Section 8 (`Test Results`) and Section 13 (`Limitations`) explicitly note when tests were skipped by consent policy (`allow_tests=false`, `NOT_APPLICABLE`, never counted in `tool_failures`). Section 13 also explicitly reports all `TOOL_FAILURE` / `INCONCLUSIVE` records and network policy limitations (`policy_config_verified` != packet-level isolation proof).

---

## 3. Proposed Module Structure & Diagrams

```text
repomind/
├── jobs/                     # [NEW D6.2] AnalysisJobRequest, AnalysisJob, AnalysisJobResult, intake & state
├── pipeline/                 # [NEW D6.2-D6.6] SnapshotBuilder, PipelinePlanner, SafetyGate, Orchestrator
├── evidence/                 # [NEW D6.7] ToolExecution, EvidenceRecord, Finding, ToolFailureRecord, Validator
├── reports/                  # [NEW D6.8-D6.9] GeminiReportSynthesizer, SynthesisOutputValidator, ReportRenderer
├── connectors/github.py      # [EXTEND D6.3] resolve_commit_sha() & download_tarball()
├── discovery/engine.py       # [EXTEND D6.3] Pinned commit_sha alignment
├── sandbox/                  # [EXISTING - D6.5/D6.6 phase filter + safe mypy config hook]
├── memory/store.py           # [EXTEND D6.2-D6.9] schema_migrations (v1 baseline + additive v2 tables)
└── cli.py                    # [EXTEND D6.2/D6.10] analyze, job-status, report
```

### 3.1 Execution Sequence Diagram

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant CLI as repomind CLI
    participant Jobs as JobIntakeService
    participant Pipe as PipelineOrchestrator
    participant Snap as SnapshotBuilder
    participant Disc as Stage A Discovery
    participant Plan as PipelinePlanner
    participant Gate as SafetyGate
    participant Sbx as Stage D LifecycleManager
    participant Ev as EvidenceNormalizer
    participant Gem as GeminiSynthesizer
    participant Rep as ReportRenderer

    User->>CLI: repomind analyze (AnalysisJobRequest)
    CLI->>Jobs: validate request, normalize user_instructions/task_config & resolve commit_sha (BEFORE DB tx)
    Jobs->>Jobs: compute canonical JSON idempotency_key -> BEGIN IMMEDIATE -> select match or INSERT CREATED -> COMMIT
    Jobs-->>Pipe: run(AnalysisJob)
    Pipe->>Snap: download tarball + ArchiveSanitizer + mode-aware snapshot_sha256 (SNAPSHOTTING)
    Snap-->>Pipe: RepositorySnapshot + SanitizedArchive
    Pipe->>Disc: discover(repo, resolved_commit_sha)
    Disc-->>Pipe: ProjectDiscoveryResult (DISCOVERING)
    Pipe->>Plan: plan(discovery, snapshot, task_profile, allow_tests)
    Plan-->>Pipe: AnalysisPlan (PLANNING)
    Pipe->>Gate: verify_pre_create(...)
    Gate-->>Pipe: PASS (SAFETY_CHECK -> QUEUED)
    Pipe->>Sbx: create -> deny-all -> verify policy_config_verified -> install wheels -> upload workspace
    Sbx->>Sbx: EXECUTING_STATIC (ruff, bandit, safe mypy)
    Sbx-->>Ev: Collect, validate & FREEZE complete static record set
    alt Static freeze succeeded AND allow_tests == true
        Sbx->>Sbx: EXECUTING_TESTS (pytest ONLY after Control-Plane freeze confirmed)
    else Static freeze succeeded AND allow_tests == false
        Sbx-->>Ev: Skip Stage 7 cleanly (AnalysisPlan.skipped_tools, zero ToolFailureRecord)
    else Static freeze failed
        Sbx--xEv: Block EXECUTING_TESTS regardless of allow_tests -> destroy Worker -> FAILED
    end
    Sbx-->>Pipe: SandboxResult (destroy & verify absent in finally)
    Pipe->>Ev: normalize full EvidenceBundle (Findings separate from ToolFailureRecords)
    Ev-->>Pipe: EvidenceBundle (COLLECTING_EVIDENCE)
    Pipe->>Gem: synthesize(EvidenceBundle) + validate FindingCitations
    Gem-->>Pipe: SynthesisOutput (AI_SYNTHESIS)
    Pipe->>Rep: render 13-section JSON + Markdown -> AnalysisJobResult
    Rep-->>CLI: COMPLETED / COMPLETED_WITH_WARNINGS / FAILED
```

### 3.2 Evidence-to-Report Flow Diagram

```mermaid
flowchart TB
    Exec["Worker ToolExecution<br/>(execution_status, analysis_outcome, exit_code, raw artifacts)"] --> Gate{"Static Freeze Barrier &<br/>Provenance/Size Check"}
    Gate -- "Invalid / Missing / Timed Out / Crashed / UNAVAILABLE" --> FailRec["ToolFailureRecord -> tool_failures<br/>(epistemic=TOOL_FAILURE or INCONCLUSIVE)<br/>Freeze succeeds ONLY if recorded durably"]
    Gate -- "Valid Output + Path in SanitizedArchive" --> Parse["Per-Tool Normalizer<br/>(ruff/bandit/mypy/pytest)"]
    Parse --> EvRec["EvidenceRecord (raw_ref, snapshot_sha256, lines)"]
    EvRec --> Fnd["Finding -> findings table ONLY<br/>(CONFIRMED_FINDING / POTENTIAL_FINDING / INFORMATIONAL)"]
    Fnd --> Gem["Gemini Synthesis<br/>(Bounded Input, Zero Command Authority)"]
    FailRec --> Sec13["Report Section 13:<br/>Limitations & Inconclusive Results"]
    Gem --> CitVal{"Citation Validator:<br/>finding_id + evidence_id + tool_id +<br/>file_path + line_start..line_end verified?"}
    CitVal -- "Verified" --> Rep["13-Section EngineeringReport<br/>(JSON + Markdown)"]
    CitVal -- "Ungrounded" --> Strip["Strip & flag INCONCLUSIVE"] --> Rep
    Sec13 --> Rep
```

---

## 4. Job Lifecycle & Failure Model

### 4.1 Job State Machine Diagram

```mermaid
stateDiagram-v2
    [*] --> CREATED: request_valid_ref_pinned_idempotent_new
    CREATED --> SNAPSHOTTING: start_snapshot
    CREATED --> CANCELLED: cancel_before_start
    SNAPSHOTTING --> FAILED: empty_or_size_limit_or_archive_sanitization_error
    SNAPSHOTTING --> DISCOVERING: snapshot_verified
    DISCOVERING --> FAILED: connector_fatal_error
    DISCOVERING --> PLANNING: discovery_complete
    PLANNING --> SAFETY_CHECK: plan_created
    SAFETY_CHECK --> FAILED: safety_gate_denied
    SAFETY_CHECK --> QUEUED: gate_passed
    QUEUED --> FAILED: worker_lock_timeout / preflight_orphan_present
    QUEUED --> EXECUTING_STATIC: worker_created_policy_config_verified
    EXECUTING_STATIC --> COLLECTING_EVIDENCE: static_freeze_ok_and_allow_tests_false_or_empty
    EXECUTING_STATIC --> EXECUTING_TESTS: static_freeze_ok_and_allow_tests_true
    EXECUTING_STATIC --> FAILED: policy_abort / static_freeze_failed / cleanup_failed
    EXECUTING_TESTS --> COLLECTING_EVIDENCE: tests_done_and_worker_destroyed
    EXECUTING_TESTS --> FAILED: cleanup_failed / fatal_sandbox_error
    COLLECTING_EVIDENCE --> AI_SYNTHESIS: evidence_normalized
    AI_SYNTHESIS --> REPORTING: synthesis_complete_or_degraded
    REPORTING --> COMPLETED: all_tools_completed_clean_or_findings_and_cleanup_ok
    REPORTING --> COMPLETED_WITH_WARNINGS: any_inconclusive_or_tool_failure_or_unprovisioned
    REPORTING --> FAILED: report_write_error_or_cleanup_unverified
    EXECUTING_STATIC --> CANCELLED: user_cancel_after_bounded_destroy
    EXECUTING_TESTS --> CANCELLED: user_cancel_after_bounded_destroy
    COMPLETED --> [*]
    COMPLETED_WITH_WARNINGS --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

- **Pre-Creation & Atomic Intake Rule:** Invalid URLs/slugs, unknown `task_config` keys, inaccessible repositories (`401`/`403`/`404`), missing refs, or empty repositories (`HTTP 409`) fail synchronously inside `JobIntakeService` *before* opening SQLite `BEGIN IMMEDIATE` or creating any `AnalysisJob` row. Deterministic duplicate lookup (Priority 1 earliest active `created_at ASC, job_id ASC`; Priority 2 most recent `COMPLETED`/`COMPLETED_WITH_WARNINGS` `COALESCE(finished_at, created_at) DESC, created_at DESC, job_id DESC`; `FAILED`/`CANCELLED` ignored; `force=true` always inserts new `CREATED`) and `INSERT INTO analysis_jobs` execute inside a **single** `BEGIN IMMEDIATE` transaction (`INDEX(idempotency_key)` intentionally non-unique).
- **Cleanup Supremacy:** If `worker_destroyed == False`, `AnalysisJob.status` and `AnalysisJobResult.overall_verdict` **MUST** be `FAILED` (`CLEANUP_NOT_CONFIRMED`), overriding any passing analysis results.

---

## 5. SQLite Database Design (`data/agent_memory.db`)

- **Existing Tables Preserved Untouched:** `discovery_snapshots`, `sandbox_jobs`, `sandbox_locks`, plus all `cs2_agent` tables.
- **Initial Migration Baseline Clarification:** When `MemoryStore` runs against an existing pre-D6 database (`discovery_snapshots`/`sandbox_jobs` already present without `schema_migrations`), it creates `schema_migrations(version TEXT PK, applied_at TEXT NOT NULL)` idempotently, records baseline `v1_pre_d6_baseline` without altering existing tables, and applies `v2_d6_pipeline_tables` via `CREATE TABLE IF NOT EXISTS` with `PRAGMA foreign_keys = ON;`.

| Table | Primary Key | Key Columns & Foreign Keys | Indexes / Constraints |
|---|---|---|---|
| `analysis_jobs` | `job_id TEXT PK` | `repo`, `requested_ref`, `resolved_commit_sha`, `worker_name`, `task_profile`, `status`, `idempotency_key`, `snapshot_id FK`, `sandbox_job_id FK`, `overall_verdict`, `policy_config_verified`, `worker_destroyed`, `error_code`, `error_summary`, `created_at`, `updated_at`, `started_at`, `finished_at` | `INDEX(status)`, `INDEX(repo, resolved_commit_sha)`, non-unique `INDEX(idempotency_key)` (`BEGIN IMMEDIATE` enforces `force=false` uniqueness while preserving `force=true` reruns) |
| `repository_snapshots` | `snapshot_id TEXT PK` | `repo`, `commit_sha`, `snapshot_sha256`, `compressed_bytes`, `extracted_bytes`, `file_count`, `stripped_count`, `manifest_json`, `created_at` | `UNIQUE(repo, commit_sha, snapshot_sha256)` |
| `analysis_plans` | `plan_id TEXT PK` | `job_id FK -> analysis_jobs`, `discovery_snapshot_id FK -> discovery_snapshots`, `task_profile`, `plan_json`, `static_tool_count`, `test_tool_count`, `unavailable_count`, `created_at` | `UNIQUE(job_id)` |
| `tool_executions` | `execution_id TEXT PK` | `job_id FK -> analysis_jobs`, `tool_id`, `tool_version`, `phase` (`static` \| `test`), `execution_status`, `analysis_outcome`, `exit_code`, `duration_ms`, `stdout_truncated`, `stderr_truncated`, `artifact_path`, `artifact_sha256`, `started_at`, `finished_at` | `INDEX(job_id, phase)` |
| `evidence_items` | `evidence_id TEXT PK` | `job_id FK -> analysis_jobs`, `execution_id FK -> tool_executions`, `tool_id`, `file_path`, `line_start`, `line_end`, `raw_ref`, `normalized_json`, `created_at` | `INDEX(job_id, file_path)` |
| `findings` | `finding_id TEXT PK` | `job_id FK -> analysis_jobs`, `evidence_id FK -> evidence_items`, `category`, `severity`, `confidence`, `epistemic_status`, `title`, `description`, `file_path`, `line_start`, `line_end`, `rule_id`, `created_at` | `CHECK(epistemic_status IN ('CONFIRMED_FINDING', 'POTENTIAL_FINDING', 'INFORMATIONAL'))`, `INDEX(job_id, severity)`, `INDEX(job_id, epistemic_status)` |
| `tool_failures` | `failure_id TEXT PK` | `job_id FK -> analysis_jobs`, `execution_id FK -> tool_executions`, `tool_id`, `phase`, `execution_status`, `analysis_outcome`, `exit_code`, `epistemic_status`, `failure_reason`, `counts_as_clean`, `created_at` | `CHECK(epistemic_status IN ('TOOL_FAILURE', 'INCONCLUSIVE'))`, `UNIQUE(execution_id)`, `INDEX(job_id, epistemic_status)` |
| `analysis_reports` | `report_id TEXT PK` | `job_id FK -> analysis_jobs`, `overall_verdict`, `report_json`, `markdown_path`, `json_path`, `synthesis_model`, `report_sha256`, `created_at` | `UNIQUE(job_id)` |

---

## 6. Resource Limits, Enforcement Layers & Concurrency Model

- **Concurrency:** `max_concurrent_workers = 1` enforced via Control-Plane `asyncio.Lock` and atomic SQLite `BEGIN IMMEDIATE` `sandbox_locks`.
- **Clear Separation of Enforcement Layers (never conflating guest `ulimit` with Control-Plane checks):**
  1. **Guest-Level Execution Limits (injected into Worker command wrapper by `SandboxToolExecutor`, subject to Linux guest kernel behavior):**
     - **Virtual address space cap:** `max_ram_mb = 1024`, passed to guest `sh -c` strictly as numeric KB **`ulimit -v 1048576`** (`max_ram_mb * 1024`, matching `repomind/sandbox/executor.py:167,178`, never `1024MB`).
     - **Process cap:** `ulimit -u 64` (best-effort user process/thread limit inside guest where permitted by VM ulimits).
     - **Guest command timeout wrapper:** `timeout --kill-after=5s {per_tool_timeout_seconds}` sending `SIGKILL` to the wrapped process on expiration.
     - **Explicit Limitation:** **Guest-level `ulimit -v` and `timeout` alone do NOT provide complete DoS protection** (Linux `RLIMIT_AS` constrains virtual address mappings rather than page cache/disk/temp I/O, and userland limits rely on VM kernel enforcement).
  2. **Control-Plane Enforcement (executed by the trusted host Python process):**
     - **Archive streaming bounds (`ArchiveSanitizer`):** `<= 10 MB` compressed tarball, `<= 50 MB` extracted content, `<= 5000` files, `<= 20x` compression ratio.
     - **Bounded reads & artifact caps (`BoundedStreamBuffer`):** `<= 256 KB` stdout, `<= 128 KB` stderr, `<= 2 MB` per raw JSON/XML artifact file read from `/workspace/results/*` via `stat()` + bounded read, and bounded 7-day retention under `data/artifacts/<job_id>/`.
     - **Shared deadline & lifecycle watchdog:** `job_timeout_seconds = 180s` host-side wall-clock budget (`create=20s`, `policy=15s`, `transfer=60s`, `install=60s`, `verify=15s`, `per_tool=60s`, `cleanup=15s` in independent `finally` deadline; latest D5.4 repeat live smoke test consumed `82.25s` before repo upload/tools per `OQ-07`), paired with unconditional `destroy_sprite()` + absence verification + `OrphanSweeper`.
  3. **Platform-Level Isolation (enforced externally by Fly.io infrastructure):**
     - Firecracker microVM hardware/hypervisor CPU, RAM, and ephemeral root filesystem isolation (destroyed at job end; Worker caches max `~150 MB` wheels/venv + `<= 50 MB` workspace + `<= 20 MB` cumulative tool outputs while alive).
     - External Sprites network proxy enforcing `{"domain": "*", "action": "deny"}` outside the guest VM.

---

## 7. Security Boundaries, Network Policy Semantics & Testing Strategy

- **`policy_config_verified` Semantics:** Confirms **only** that Control-Plane `GET /policy/network` returned `[{"domain": "*", "action": "deny"}]`. It does **not** prove packet-level L3 isolation; D5.5.9 conservative probe classification (`ECONNREFUSED -> INCONCLUSIVE`) stays untouched.
- Full trust boundaries and 4-level offline testing pyramid remain specified in [docs/STAGE_D6_1_SECURITY_BOUNDARIES.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D6_1_SECURITY_BOUNDARIES.md) and [docs/STAGE_D6_1_IMPLEMENTATION_ROADMAP.md](file:///d:/Work/Vibe%20Code/CS2%20Agent/docs/STAGE_D6_1_IMPLEMENTATION_ROADMAP.md).
