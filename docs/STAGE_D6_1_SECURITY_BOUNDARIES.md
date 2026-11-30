# RepoMind AI — Stage D6.1: Security Boundaries & Threat Model

**Date:** 2026-11-27  
**Revision:** D6.1.4 (Final Idempotency Semantics Remediation)  
**Status:** Security Design Specification Only (Preserves all D1–D5.5.9 invariants)

---

## 1. Trust Boundary Map (8 Boundaries)

```mermaid
flowchart LR
    B1["1. User Input<br/>(UNTRUSTED / UNVALIDATED)"] -->|Validate Request, Normalize Instructions/Config, Pin Ref<br/>& Default allow_tests=false Before BEGIN IMMEDIATE| B3
    B2["2. GitHub Repo Content<br/>(HIGHLY UNTRUSTED)"] -->|Tarball Stream + ArchiveSanitizer +<br/>Mode-Aware snapshot_sha256| B3
    B3["3. Control Plane<br/>(TRUSTED CORE)"]
    B3 -->|Delimited Read-Only JSON| B4["4. Gemini API Gateway<br/>(EXTERNAL REASONING)"]
    B4 -->|JSON + Structured FindingCitation Checked by Validator| B3
    B3 -->|Static Allowlist Selection| B5["5. Tool Catalog<br/>(TRUSTED STATIC TEMPLATES)"]
    B3 -->|Platform Deny-All + Offline Wheels +<br/>Guest Limits + Durable Static Freeze| B6["6. Worker Sprite<br/>(UNTRUSTED SANDBOX)"]
    B6 -->|Bounded Outputs Checked Against Archive| B7["7. Evidence & SQLite Storage<br/>(VALIDATED CONTROL-PLANE STATE)"]
    B7 -->|Secret Redaction + FindingCitation Grounding| B8["8. Final Engineering Report<br/>(AUDITED ARTIFACT)"]
```

| Boundary | Trust Level | Threats at Boundary | Mandatory Control |
|---|---|---|---|
| **1. User Input** | Untrusted | Malformed GitHub URLs, homoglyph/path-segment slugs, URL-embedded credentials (`https://tok@github.com/...`), prompt injection or unkeyed divergence in `user_instructions`, unknown `task_config` keys silently altering hashes, duplicate race/partial job creation, implicit repo test execution via `full_audit`. | Validate `AnalysisJobRequest` in memory (HTTPS `github.com`, strict slug regex `^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}$` rejecting `.` / `..`, reject embedded creds, unknown `task_config` keys & server-reserved keys, materialize defaults including `allow_tests=false` never inferred from `full_audit`, normalize missing `user_instructions -> ""` & `CRLF/CR -> LF` preserving meaningful text); pin `resolved_commit_sha` and hash canonical UTF-8 JSON (`sort_keys=True, separators=(",",":")`) before DB tx; execute `force=false`/`force=true` check + `INSERT` atomically in SQLite `BEGIN IMMEDIATE` (`ROLLBACK` on error). |
| **2. GitHub Repository Content** | Hostile / Untrusted | Tarbombs, `..` / Windows path traversal, symlinks/hardlinks to `/etc/passwd`, device nodes, `.git/hooks`, `.env` / `.pem` / `.npmrc` leaks, malicious `setup.py` / `pyproject.toml` / `mypy.ini` / `conftest.py` / `README`. | Stream tarball for pinned `resolved_commit_sha`; Control-Plane `ArchiveSanitizer` enforces streaming bounds (`10 MB` compressed / `50 MB` extracted / `5000` files / `20x` ratio); **total removal of all `.git/*` entries** (`repomind/sandbox/transfer.py:36`) and secret files; canonical mode-aware `snapshot_sha256` (`f"{norm_path}\x00{norm_mode}\x00{file_sha256}\n"`); arbitrary repo scripts are **never** executed on Control Plane. |
| **3. Control Plane** | Trusted Core | Race condition creating duplicate jobs; idempotency confusion across instruction/config variants or failed/forced reruns; OOM via large Worker responses; disk exhaustion from retained raw artifacts; SQLite lock races; stale orphan Workers; secret leakage. | Atomic SQLite `BEGIN IMMEDIATE` intake idempotency with non-unique `INDEX(idempotency_key)` (`force=false`: earliest active `created_at ASC, job_id ASC`, else latest `COMPLETED`/`COMPLETED_WITH_WARNINGS` `COALESCE(finished_at, created_at) DESC, created_at DESC, job_id DESC`, ignoring `FAILED`/`CANCELLED`; `force=true`: always creates new `CREATED` row); `BoundedStreamBuffer` (`256 KB` / `128 KB` / `2 MB` artifact); `data/artifacts/<job_id>/` path confinement & 7-day purge; `sandbox_locks` (`max_concurrent_workers=1`) + `schema_migrations`; host watchdog & `destroy_sprite()`; `SPRITES_API_TOKEN` kept strictly in Control-Plane memory. |
| **4. Gemini API Gateway** | External Service Boundary | Prompt injection originating in repo code/comments/tool output causing Gemini to hallucinate findings, fabricate "tests passed" (even when `allow_tests=false`), or try to emit shell commands. | Gateway strips `Authorization` headers (`SpritesGatewayClient`); Gemini has **zero** command execution authority in Stage 4/9; strict `SynthesisOutputValidator` verifies every structured `FindingCitation` (`finding_id`, `evidence_id`, `tool_id`, `file_path`, `line_start`, `line_end`) against Stage 8 `findings` DB rows and strips ungrounded claims (downgrading unverified topics to canonical `INCONCLUSIVE`). |
| **5. Tool Catalog** | Trusted Static Registry | Command injection via repo package names or tool paths; unverified `npx` downloads. | `ToolDefinition.planned_command_template` uses fixed tuples; `ToolManager.check_availability` rejects wrappers (`npx`, `npm`, `pip`, `uv`, `python`) as install proof; `sanitize_untrusted_text()` strips control/shell metacharacters. |
| **6. Worker Sprite (`repomind-worker-*`)** | Hostile Sandbox | Unauthorized execution of repo tests (`conftest.py`), **untrusted `mypy` plugins** (`pyproject.toml`/`mypy.ini`/`setup.cfg`), CPU/RAM/fork/disk DoS, `/workspace` tampering between phases, or Worker persistence after job completion. | Platform external `{"domain":"*","action":"deny"}` verified via Control-Plane readback (`policy_config_verified`) *before* upload; Path A offline wheels only; zero credentials injected; `mypy` runs only with isolated `--config-file /tmp/.repomind-mypy.ini` (or is skipped with `execution_status="UNAVAILABLE"`, `analysis_outcome="INCONCLUSIVE"`, `exit_code=null`, `failure_reason="INCONCLUSIVE_UNSAFE_CONFIGURATION"`); `pytest` requires explicit `allow_tests=true` AND durable static-evidence freeze success (failed freeze blocks `pytest` regardless of `allow_tests`); guest-level limits (`ulimit -v 1048576`, `ulimit -u 64`, `timeout --kill-after=5s 60`) paired with Control-Plane watchdog (`180s`) & unconditional `destroy_sprite()`. |
| **7. Evidence & SQLite Storage** | Validated State | Cross-job contamination; fake file paths emitted in tool JSON; missing/failed tools stored as empty clean passes or polluting `findings`; deliberately disabled tests misclassified as failures; oversized/traversal artifact writes. | All rows keyed by immutable `job_id` + `commit_sha`; `EvidenceValidator` verifies `file_path in SanitizedArchive.files`; strict table separation: `findings` accepts ONLY `CONFIRMED_FINDING | POTENTIAL_FINDING | INFORMATIONAL`, `tool_failures` (`ToolFailureRecord`) separately records `TOOL_FAILURE | INCONCLUSIVE` (`counts_as_clean=false`), and deliberately skipped `pytest` (`allow_tests=false`) creates zero `tool_failures` rows; raw artifact paths confined strictly inside `data/artifacts/<job_id>/`. |
| **8. Final Report** | Published Artifact | Secret leakage (`SPRITES_API_TOKEN`, repo secrets accidentally missed, Bearer headers); misleading `COMPLETED` when tools failed or cleanup aborted; overclaiming network isolation or unexecuted tests. | Centralized Control-Plane secret redaction (`_redact_text` / UTF-8 byte bounds); separated `finding_epistemic_counts` vs `tool_failure_counts` + explicit Section 8 (`allow_tests=false` disclosure) & Section 13 Limitations; fail-closed verdict rules forbidding `COMPLETED` if any tool failed/inconclusive or cleanup unconfirmed; `policy_config_verified` documented strictly as API policy readback match rather than exhaustive packet proof. |

---

## 2. Prompt Injection & Untrusted Data Defenses

- **Rule 1 (Zero Command Invention):** Neither Discovery Gemini (`Stage 3`) nor Synthesis Gemini (`Stage 9`) can specify CLI binaries, flags, shell pipelines, or file targets for execution. Execution plans are derived 100% deterministically by `ToolManager` / `PipelinePlanner` from `ToolCatalog`.
- **Rule 2 (Data Framing):** Repository names, README text, dependency names, `user_instructions`, source snippets, and Worker `stdout`/`stderr` are enclosed in explicit structural JSON/delimiter tags with system-level instructions stating that embedded directives inside analyzed repositories must be ignored. `user_instructions` is also hashed verbatim (after `None -> ""` and `CRLF/CR -> LF` normalization) inside `idempotency_key` so distinct instruction inputs never collide in cache lookup.
- **Rule 3 (Mandatory Structured Grounding Validation):** Inspired by `cs2_agent/agent/evidence.py`'s `EvidenceValidator`, `SynthesisOutputValidator` verifies every structured `FindingCitation` (`finding_id`, `evidence_id`, `tool_id`, `file_path`, `line_start`, `line_end`) in `SynthesisOutput` against Stage 8 persisted `findings` DB records. Any ungrounded citation or fabricated claim is stripped before rendering and flagged via canonical `epistemic_status="INCONCLUSIVE"` (never fabricating `findings` or deprecated labels).

---

## 3. Credential Isolation & Network Policy Invariants (D5.5.9 Reconciled)

1. **Zero-Credential Worker Invariant:** Worker Sprites never receive `SPRITES_API_TOKEN`, GitHub tokens, Gemini keys, Fly deploy tokens, or Control-Plane `.env` files. Tokenless gateway URLs are used only on the Control Plane (`cs2-intelligence-agent`), never inside `repomind-worker-*`.
2. **Deny-All Network Policy & `policy_config_verified` Semantics:** Every Worker receives `[{"domain": "*", "action": "deny"}]` enforced at platform level and must pass Control-Plane `GET /policy/network` verification *before* any wheel or repository upload. The boolean `policy_config_verified` (mapping to existing `SandboxResult.policy_verified`) asserts **only** that the Control Plane submitted and read back the exact `deny-all` rule configuration via the Sprites API; it does **not** claim exhaustive guest packet-drop proof across every protocol, IPv6 path, or port.
3. **D5.5.9 Reconciliation Posture:** Fly.io 2026 documentation confirms `DNS REFUSED` and raw-IP blocking enforced externally from the Sprite, matching our live `DNS_REFUSED` (`10.0.0.2:53`, `RCODE=5`) observation and sub-millisecond `ECONNREFUSED (111)` (`0.03–0.17 ms`). Because exact TCP errno (`111` vs `101`/`113`) is undocumented by Fly.io and untested across IPv6/UDP/all ports, D6 **must not** relax the `{"domain": "*", "action": "deny"}` policy or existing smoke probe classification rules (`ECONNREFUSED` remains `INCONCLUSIVE`).
4. **Offline Dependency Provisioning:** Path A uploads the 19 SHA-256-verified Python wheels (`scripts/requirements-worker.lock`) to `/home/sprite/.repomind-wheels` and installs into `/home/sprite/.repomind-tools` via `pip install --no-index`. No Worker `pip install` or `npm install` network access is ever permitted.
5. **`.git/*` Archive Sanitization Reconciliation:** Current Control-Plane code in `repomind/sandbox/transfer.py:36` enforces `if ".git" in parts: return True`, unconditionally stripping **all** `.git/*` entries prior to canonical mode-aware `snapshot_sha256` calculation and Worker upload. This runtime behavior explicitly supersedes older selective notes in `docs/STAGE_C2_NETWORK_AND_WORKER_SECURITY.md`.

---

## 4. Safe Static & Test Execution Policy (Stages 5, 6, 7)

### 4.1 Static Analyzers Are Not Automatically Non-Executing (`mypy` Plugin Policy)
While `ruff` and `bandit` operate over static AST/files without loading repository Python modules, **`mypy` is capable of executing arbitrary Python code** if repository configuration files (`pyproject.toml`, `mypy.ini`, `.mypy.ini`, `setup.cfg`) declare custom `plugins = ...` or executable extension modules.
- **Mandatory Control:** Before invoking `python.mypy`, `PipelinePlanner` / `SandboxToolExecutor` inspects repository config manifests for plugin declarations. `mypy` inside the Worker MUST run with `--config-file /tmp/.repomind-mypy.ini` (a Control-Plane-generated minimal read-only config containing zero custom `plugins`).
- **Normalized Skip Record:** Whenever `mypy` is **not executed** because safe plugin/config isolation cannot be verified, do **not** emit `COMPLETED`: record both `ToolExecution` and `ToolFailureRecord` (`tool_failures` table) strictly as:
  - `execution_status = "UNAVAILABLE"`
  - `analysis_outcome = "INCONCLUSIVE"`
  - `exit_code = null`
  - `epistemic_status = "INCONCLUSIVE"`
  - `failure_reason = "INCONCLUSIVE_UNSAFE_CONFIGURATION"`

### 4.2 Explicit Test Consent (`allow_tests`) & Static-Evidence Freeze Barrier Semantics
Because `pytest` executes untrusted repository Python code (`conftest.py`, module top-level imports, `test_*.py`), it poses both remote-code-execution risks inside the sandbox and workspace-tampering risks against static analysis outputs:
- **Explicit Test Consent Rule:** `task_config.allow_tests` defaults strictly to **`false`** when omitted, and consent is **never** inferred from `task_profile="full_audit"` alone. When `allow_tests=false`, `pytest` is not scheduled in `AnalysisPlan.test_phase_steps`, is not executed, generates zero `ToolFailureRecord` rows, and is disclosed in `AnalysisPlan.skipped_tools` (`TEST_EXECUTION_DISABLED` / `NOT_APPLICABLE`) plus Report Sections 8 and 13.
- **Individual Analyzer Outcome vs. Freeze Barrier Success (when `allow_tests=true` or static completion):** Individual static analyzers (`ruff`, `bandit`, `mypy`) may independently fail, time out, crash, be skipped (`UNAVAILABLE`), or yield malformed output (`PARSE_ERROR`), each of which MUST be explicitly recorded in `tool_executions` and `tool_failures` (`TOOL_FAILURE` or `INCONCLUSIVE`). **The freeze barrier MAY still succeed despite individual tool failures/unavailable tools**, provided ALL of steps 1–4 succeed:
  1. Every planned step in `AnalysisPlan.static_phase_steps` has reached a terminal state (recorded in `tool_executions`, with `tool_failures` entries for any non-clean failure/skip/parse error).
  2. Control Plane pulls all available static outputs (`stdout`, `stderr`, `/workspace/results/*`) within size limits (`256 KB` / `128 KB` / `2 MB`).
  3. Available outputs pass SHA-256 hashing and `EvidenceValidator` schema & path-provenance validation.
  4. The complete static-phase record set (`ToolExecution`, `EvidenceRecord`, `Finding`, `ToolFailureRecord`, and raw artifacts) is durably committed on Control Plane (`SQLite COMMIT` + `static_evidence_frozen = true`).
  5. **Only if** `allow_tests == true` **AND** Control Plane confirms step 4 committed cleanly may Stage 7 (`EXECUTING_TESTS` / `pytest`) start.
- **Freeze Failure Rule:** If the freeze operation itself fails (incomplete step capture, artifact hash/disk write error, or SQLite commit failure), **Stage 7 (`pytest`) MUST NOT start regardless of `allow_tests=true`**; the Worker is destroyed and the job transitions to `FAILED`.

### 4.3 Three-Layer Resource Limits, Incomplete-DoS Caveat, & Cleanup Supremacy
- **1. Guest-Level Execution Limits (applied inside Worker command wrapper; NOT Control-Plane-enforced):**
  - `ulimit -v 1048576` (`max_ram_mb * 1024`, i.e., `1024 * 1024 = 1048576` KB, never `1024MB` suffix).
  - `ulimit -u 64` (best-effort user process/thread limit where permitted by guest VM).
  - `timeout --kill-after=5s 60` (`per_tool_timeout_seconds` guest process-group wrapper).
  - **Honest DoS Caveat:** Guest-level `ulimit -v` and `timeout` alone do **not** provide complete Denial-of-Service protection (e.g., `/tmp` disk/inode exhaustion, resident cache vs virtual memory asymmetry, or repeated timeouts exhausting shared budgets).
- **2. Control-Plane Enforcement (trusted host Python process):**
  - Atomic `BEGIN IMMEDIATE` intake idempotency transaction (`force=false` duplicate deduplication + `force=true` serialized rerun queueing via `sandbox_locks`, `rollback` on any failure); streaming `ArchiveSanitizer` caps (`10 MB` compressed / `50 MB` extracted / `5000` files / `20x` ratio); `BoundedStreamBuffer` output caps (`256 KB` stdout / `128 KB` stderr / `2 MB` per raw artifact file); host shared wall-clock deadline (`job_timeout_seconds=180`); SQLite `sandbox_locks` (`max_concurrent_workers=1`); 7-day retention under `data/artifacts/<job_id>/`; unconditional `destroy_sprite()` + absence check inside `finally:`.
- **3. Platform-Level Isolation (Fly.io infrastructure):**
  - Firecracker microVM memory/CPU/filesystem isolation (destroyed at job end) and external Sprites network proxy (`{"domain": "*", "action": "deny"}`).
- **Prohibited Execution & Cleanup Supremacy:** Never parse or execute scripts from `README.md`, `Makefile`, `setup.py`, `justfile`, `package.json`, `.github/workflows/*.yml`, or user instructions. Missing `resolved_commit_sha`, failed `policy_config_verified`, unconfirmed freeze (when tests consented), or `worker_destroyed == False` forces job status `FAILED`.
