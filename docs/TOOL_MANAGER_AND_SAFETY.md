# RepoMind AI — Tool Catalog & Tool Manager (Stage B)

## Overview

Stage B introduces a structured, extensible **Tool Catalog** (`repomind/tools/catalog.py`) and **Tool Manager** (`repomind/tools/manager.py`) that translate a `ProjectDiscoveryResult` into a deterministic, auditable **ToolPlan** (`repomind/tools/models.py`).

**Stage B is strictly plan-only.** It does NOT install dependencies, run shell commands, or execute repository code. Isolated execution and dependency provisioning belong to Stage C after an isolated sandbox runtime is designed and verified.

---

## Tool Catalog Architecture

Every tool registered in `ToolCatalog` carries explicit typed metadata:

- `tool_id` & `name`: unique identifier (e.g., `python.pytest`, `ts.vitest`, `solidity.slither`, `general.semgrep`)
- `category`: `test_runner | linter | formatter | type_checker | security_scanner | compiler | vcs`
- `supported_languages` & `supported_profiles` (extensible beyond `python`, `typescript`, `solidity` to `go`, `rust`, `java`, `generic`, or `*`)
- `detection_rules`: declarative rules matching frameworks, dependencies, config/manifest filenames, and significant languages
- `installation`: package manager, package name, install template (or `None` when OS-specific/manual), source URL, and explicit `verification_status` (`VERIFIED_STANDARD` vs `UNVERIFIED_OS_SPECIFIC`)
- `version_strategy`: primary executable, declarative `--version` flags, regex parser, and fallback executables
- `supported_os`: `linux`, `darwin`, `windows`
- `requires_sandbox`: whether execution requires Stage C sandbox isolation
- `expected_output_format`: `json`, `sarif`, `junit_xml`, `text`
- `resource_requirements`: estimated RAM/disk footprint (`VERIFIED`, `ESTIMATED`, or `UNKNOWN`). Tools with `UNKNOWN` resource requirements are placed in `optional_recommendations` and are **never** included in the guaranteed execution budget.

### Initial Catalog Coverage

| Category / Profile | Tools |
| :--- | :--- |
| **Python** | `python.pytest`, `python.ruff`, `python.mypy`, `python.bandit` |
| **TypeScript / JS** | `ts.tsc`, `ts.vitest`, `ts.jest`, `ts.eslint`, `ts.prettier` |
| **Solidity** | `solidity.forge`, `solidity.solc`, `solidity.slither` |
| **General** | `general.git`, `general.semgrep`, `general.trivy` |

---

## Deterministic Selection & Resource Limits

`ToolManager.plan_tools(discovery, analysis_task=...)` follows strict deterministic rules:

1. **Sanitization of Untrusted Metadata:** Repository identifiers, branch names, dependency names, and manifest paths are sanitized via `sanitize_untrusted_text()` to strip control characters and shell metacharacters. Planned commands are always constructed solely from trusted static catalog templates — never interpolated with untrusted repository strings.
2. **Evidence Scoring:** Candidates are scored deterministically based on matched frameworks (+40), dependencies (+30), config/manifest files (+20), primary project profile (+15), significant language presence (+10, requiring >= 5% share or primary language so stray helper scripts do not pollute a plan), and baseline rules (+15). Ties are broken deterministically by `default_priority` and lexicographical `tool_id`.
3. **Task-Aware Dynamic Selection:** `full_audit`, `test_only`, `security_audit`, and `static_analysis` apply task-specific category priority weights (`TASK_CATEGORY_PRIORITY`) rather than a single fixed order. Excluded categories are logged under `incompatible_or_skipped` with `TASK_MISMATCH`.
4. **Duplicate Elimination:** Duplicate `tool_id`s are prevented in `ToolCatalog.register()` and filtered out in `ToolManager.plan_tools()` with `DUPLICATE_TOOL`.
5. **OS Compatibility & Strict Binary Availability Check (Zero Subprocesses / Zero `npx`):** `check_availability()` verifies `target_os in tool.supported_os` and locates the **actual executable** without wrapper fallbacks like `npx`:
   - `AVAILABLE_GLOBAL`: exact executable found on PATH via `shutil.which()`.
   - `AVAILABLE_PROJECT`: exact executable found in project-local directories (`node_modules/.bin`, `.venv/bin`, etc.) via `Path.is_file()`.
   - `NOT_AVAILABLE`: checked environment does not contain the actual binary.
   - `UNKNOWN`: cross-OS planning (`target_os != host_os`) or invalid executable where local PATH cannot verify the target environment without execution.
6. **Budget Enforcement:** Configurable `max_planned_tools` (default `10`) and `max_tool_plan_memory_mb` (default `2048` MB) apply strictly to `VERIFIED`/`ESTIMATED` tools (`selected_tools`). `UNKNOWN`-resource tools are surfaced separately in `optional_recommendations` and never silently consume 0 MB. Overflow tools are recorded with `TOOL_LIMIT_EXCEEDED` or `MEMORY_BUDGET_EXCEEDED`.

---

## Safety Boundaries (Stage B)

- **No arbitrary shell execution:** `ToolManager` never invokes `subprocess`, `os.system`, or shell evaluation.
- **No package installation:** Missing binaries produce non-executed entries in `install_steps` (`executed: false`).
- **No execution of repository code:** All tools marked `requires_sandbox=True` emit `execution_status="DEFERRED_NO_SANDBOX"` whenever `settings.sandbox_available` is `False`.
- **No false sandbox claims:** Every `ToolPlan` explicitly sets `sandbox_implemented=False`, `execution_performed=False`, `installation_performed=False`.
- **Read-only connector boundary:** Connectors remain isolated through `SpritesGatewayClient`; Stage B never reads or exposes gateway credentials.
