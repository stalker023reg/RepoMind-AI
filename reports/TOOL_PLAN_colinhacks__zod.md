# Tool Plan (Stage B — Plan Only): `colinhacks/zod`

- **Repository:** `colinhacks/zod` (`main`)
- **Detected Profile:** `typescript`
- **Analysis Task:** `full_audit`
- **Sandbox Implemented:** `False`
- **Execution Performed:** `False` | **Installation Performed:** `False`
- **Generated At (UTC):** `2026-11-26T13:20:24.446124+00:00`

## 1. Guaranteed Budgeted Tools
- **TypeScript Compiler (tsc)** (`ts.tsc`, `compiler`, task_score=135, ram=512MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`text`
  - *Why selected:* Matched detected framework(s): TypeScript Compiler (tsc); Matched dependency manifest(s): typescript; Matched repository config/manifest file(s): tsconfig.json; Matches detected project profile 'typescript'; Task 'full_audit' prioritization for category 'compiler' (+30)
- **Vitest** (`ts.vitest`, `test_runner`, task_score=120, ram=512MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`json`
  - *Why selected:* Matched detected framework(s): Vitest; Matched dependency manifest(s): vitest; Matches detected project profile 'typescript'; Task 'full_audit' prioritization for category 'test_runner' (+35)
- **Prettier** (`ts.prettier`, `formatter`, task_score=95, ram=256MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`text`
  - *Why selected:* Matched detected framework(s): Prettier; Matched dependency manifest(s): prettier; Matches detected project profile 'typescript'; Task 'full_audit' prioritization for category 'formatter' (+10)
- **Semgrep** (`general.semgrep`, `security_scanner`, task_score=55, ram=512MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`sarif`
  - *Why selected:* Matches detected project profile 'typescript'; Significant language presence: TypeScript; Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'security_scanner' (+20)
- **Git** (`general.git`, `vcs`, task_score=25, ram=64MB [ESTIMATED]) — [AVAILABLE_GLOBAL] | execution=`DEFERRED_NO_SANDBOX` | output=`text`
  - *Why selected:* Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'vcs' (+15)

## 2. Optional Recommendations (Excluded from Guaranteed Budget — UNKNOWN Resources)
- **Trivy** (`general.trivy`, `security_scanner`, resource_status=`UNKNOWN`) — [NOT_AVAILABLE] | `OPTIONAL_UNKNOWN_RESOURCES`
  - *Why recommended:* Matched repository config/manifest file(s): package.json; Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'security_scanner' (+20)

## 3. Installation Plan (Not Executed)
- `ts.tsc` via `npm` (`VERIFIED_STANDARD`): `npm install --save-dev typescript`
- `ts.vitest` via `npm` (`VERIFIED_STANDARD`): `npm install --save-dev vitest`
- `ts.prettier` via `npm` (`VERIFIED_STANDARD`): `npm install --save-dev prettier`
- `general.semgrep` via `pip` (`VERIFIED_STANDARD`): `pip install semgrep`

## 4. Proposed Stage C Execution Plan (Not Executed)
- `ts.tsc` (`DEFERRED_NO_SANDBOX`): `tsc --noEmit` -> `text`
- `ts.vitest` (`DEFERRED_NO_SANDBOX`): `vitest run --reporter=json` -> `json`
- `ts.prettier` (`DEFERRED_NO_SANDBOX`): `prettier --check .` -> `text`
- `general.semgrep` (`DEFERRED_NO_SANDBOX`): `semgrep scan --config auto --json` -> `sarif`
- `general.git` (`DEFERRED_NO_SANDBOX`): `git status --short` -> `text`

## 5. Incompatible or Skipped Tools
- `python.bandit` (PROFILE_MISMATCH): No matching profile ('typescript'), language, dependency, or manifest signals.
- `python.mypy` (PROFILE_MISMATCH): No matching profile ('typescript'), language, dependency, or manifest signals.
- `python.pytest` (PROFILE_MISMATCH): No matching profile ('typescript'), language, dependency, or manifest signals.
- `python.ruff` (PROFILE_MISMATCH): No matching profile ('typescript'), language, dependency, or manifest signals.
- `solidity.forge` (PROFILE_MISMATCH): No matching profile ('typescript'), language, dependency, or manifest signals.
- `solidity.slither` (PROFILE_MISMATCH): No matching profile ('typescript'), language, dependency, or manifest signals.
- `solidity.solc` (PROFILE_MISMATCH): No matching profile ('typescript'), language, dependency, or manifest signals.
- `ts.jest` (PROFILE_MISMATCH): No matching profile ('typescript'), language, dependency, or manifest signals.
- `ts.eslint` (MEMORY_BUDGET_EXCEEDED): Adding 384 MB would exceed max_tool_plan_memory_mb=2048 MB (currently 1792 MB).

## 6. Resource Limits & Safety Warnings
- **Limits Applied:** `{'max_tools': 10, 'max_memory_mb': 2048, 'guaranteed_budget_ram_mb': 1856, 'total_estimated_ram_mb': 1856, 'tools_selected_count': 5, 'optional_recommendations_count': 1, 'tools_skipped_count': 9}`
- **Warning:** No isolated sandbox runtime is available in Stage B (sandbox_implemented=False); all execution steps are strictly deferred to Stage C.
- **Warning:** Tool 'general.trivy' has resource status 'UNKNOWN' (or missing RAM estimate); added as optional recommendation outside guaranteed budget.