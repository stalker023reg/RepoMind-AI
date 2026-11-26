# Tool Plan (Stage B — Plan Only): `encode/httpx`

- **Repository:** `encode/httpx` (`master`)
- **Detected Profile:** `python`
- **Analysis Task:** `full_audit`
- **Sandbox Implemented:** `False`
- **Execution Performed:** `False` | **Installation Performed:** `False`
- **Generated At (UTC):** `2026-11-26T13:20:23.892914+00:00`

## 1. Guaranteed Budgeted Tools
- **Pytest** (`python.pytest`, `test_runner`, task_score=120, ram=256MB [ESTIMATED]) — [AVAILABLE_GLOBAL] | execution=`DEFERRED_NO_SANDBOX` | output=`junit_xml`
  - *Why selected:* Matched detected framework(s): Pytest; Matched dependency manifest(s): pytest; Matches detected project profile 'python'; Task 'full_audit' prioritization for category 'test_runner' (+35)
- **Mypy** (`python.mypy`, `type_checker`, task_score=113, ram=384MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`text`
  - *Why selected:* Matched detected framework(s): Mypy; Matched dependency manifest(s): mypy; Matches detected project profile 'python'; Task 'full_audit' prioritization for category 'type_checker' (+28)
- **Ruff** (`python.ruff`, `linter`, task_score=111, ram=128MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`json`
  - *Why selected:* Matched detected framework(s): Ruff; Matched dependency manifest(s): ruff; Matches detected project profile 'python'; Task 'full_audit' prioritization for category 'linter' (+26)
- **Semgrep** (`general.semgrep`, `security_scanner`, task_score=55, ram=512MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`sarif`
  - *Why selected:* Matches detected project profile 'python'; Significant language presence: Python; Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'security_scanner' (+20)
- **Bandit** (`python.bandit`, `security_scanner`, task_score=45, ram=192MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`json`
  - *Why selected:* Matches detected project profile 'python'; Significant language presence: Python; Task 'full_audit' prioritization for category 'security_scanner' (+20)
- **Git** (`general.git`, `vcs`, task_score=25, ram=64MB [ESTIMATED]) — [AVAILABLE_GLOBAL] | execution=`DEFERRED_NO_SANDBOX` | output=`text`
  - *Why selected:* Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'vcs' (+15)

## 2. Optional Recommendations (Excluded from Guaranteed Budget — UNKNOWN Resources)
- **Trivy** (`general.trivy`, `security_scanner`, resource_status=`UNKNOWN`) — [NOT_AVAILABLE] | `OPTIONAL_UNKNOWN_RESOURCES`
  - *Why recommended:* Matched repository config/manifest file(s): pyproject.toml; Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'security_scanner' (+20)

## 3. Installation Plan (Not Executed)
- `python.mypy` via `pip` (`VERIFIED_STANDARD`): `pip install mypy`
- `python.ruff` via `pip` (`VERIFIED_STANDARD`): `pip install ruff`
- `general.semgrep` via `pip` (`VERIFIED_STANDARD`): `pip install semgrep`
- `python.bandit` via `pip` (`VERIFIED_STANDARD`): `pip install bandit`

## 4. Proposed Stage C Execution Plan (Not Executed)
- `python.pytest` (`DEFERRED_NO_SANDBOX`): `pytest -q` -> `junit_xml`
- `python.mypy` (`DEFERRED_NO_SANDBOX`): `mypy --no-error-summary .` -> `text`
- `python.ruff` (`DEFERRED_NO_SANDBOX`): `ruff check --output-format=json .` -> `json`
- `general.semgrep` (`DEFERRED_NO_SANDBOX`): `semgrep scan --config auto --json` -> `sarif`
- `python.bandit` (`DEFERRED_NO_SANDBOX`): `bandit -r . -f json` -> `json`
- `general.git` (`DEFERRED_NO_SANDBOX`): `git status --short` -> `text`

## 5. Incompatible or Skipped Tools
- `solidity.forge` (PROFILE_MISMATCH): No matching profile ('python'), language, dependency, or manifest signals.
- `solidity.slither` (PROFILE_MISMATCH): No matching profile ('python'), language, dependency, or manifest signals.
- `solidity.solc` (PROFILE_MISMATCH): No matching profile ('python'), language, dependency, or manifest signals.
- `ts.eslint` (PROFILE_MISMATCH): No matching profile ('python'), language, dependency, or manifest signals.
- `ts.jest` (PROFILE_MISMATCH): No matching profile ('python'), language, dependency, or manifest signals.
- `ts.prettier` (PROFILE_MISMATCH): No matching profile ('python'), language, dependency, or manifest signals.
- `ts.tsc` (PROFILE_MISMATCH): No matching profile ('python'), language, dependency, or manifest signals.
- `ts.vitest` (PROFILE_MISMATCH): No matching profile ('python'), language, dependency, or manifest signals.

## 6. Resource Limits & Safety Warnings
- **Limits Applied:** `{'max_tools': 10, 'max_memory_mb': 2048, 'guaranteed_budget_ram_mb': 1536, 'total_estimated_ram_mb': 1536, 'tools_selected_count': 6, 'optional_recommendations_count': 1, 'tools_skipped_count': 8}`
- **Warning:** No isolated sandbox runtime is available in Stage B (sandbox_implemented=False); all execution steps are strictly deferred to Stage C.
- **Warning:** Tool 'general.trivy' has resource status 'UNKNOWN' (or missing RAM estimate); added as optional recommendation outside guaranteed budget.