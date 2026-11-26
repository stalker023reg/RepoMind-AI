# Tool Plan (Stage B — Plan Only): `foundry-rs/forge-std`

- **Repository:** `foundry-rs/forge-std` (`master`)
- **Detected Profile:** `solidity`
- **Analysis Task:** `full_audit`
- **Sandbox Implemented:** `False`
- **Execution Performed:** `False` | **Installation Performed:** `False`
- **Generated At (UTC):** `2026-11-26T13:20:24.981320+00:00`

## 1. Guaranteed Budgeted Tools
- **Forge (Foundry)** (`solidity.forge`, `test_runner`, task_score=140, ram=512MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`json`
  - *Why selected:* Matched detected framework(s): Forge Test (Solidity), Foundry (Forge/Cast); Matched dependency manifest(s): foundry; Matched repository config/manifest file(s): foundry.toml; Matches detected project profile 'solidity'; Task 'full_audit' prioritization for category 'test_runner' (+35)
- **Solidity Compiler (solc)** (`solidity.solc`, `compiler`, task_score=135, ram=256MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`json`
  - *Why selected:* Matched detected framework(s): Foundry (Forge/Cast); Matched dependency manifest(s): foundry; Matched repository config/manifest file(s): foundry.toml; Matches detected project profile 'solidity'; Task 'full_audit' prioritization for category 'compiler' (+30)
- **Slither** (`solidity.slither`, `security_scanner`, task_score=95, ram=512MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`json`
  - *Why selected:* Matched detected framework(s): Foundry (Forge/Cast); Matched repository config/manifest file(s): foundry.toml; Matches detected project profile 'solidity'; Task 'full_audit' prioritization for category 'security_scanner' (+20)
- **Semgrep** (`general.semgrep`, `security_scanner`, task_score=55, ram=512MB [ESTIMATED]) — [NOT_AVAILABLE] | execution=`DEFERRED_NO_SANDBOX` | output=`sarif`
  - *Why selected:* Matches detected project profile 'solidity'; Significant language presence: Solidity; Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'security_scanner' (+20)
- **Git** (`general.git`, `vcs`, task_score=25, ram=64MB [ESTIMATED]) — [AVAILABLE_GLOBAL] | execution=`DEFERRED_NO_SANDBOX` | output=`text`
  - *Why selected:* Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'vcs' (+15)

## 2. Optional Recommendations (Excluded from Guaranteed Budget — UNKNOWN Resources)
- **Trivy** (`general.trivy`, `security_scanner`, resource_status=`UNKNOWN`) — [NOT_AVAILABLE] | `OPTIONAL_UNKNOWN_RESOURCES`
  - *Why recommended:* Matched repository config/manifest file(s): package.json; Core baseline tool for repository analysis; Task 'full_audit' prioritization for category 'security_scanner' (+20)

## 3. Installation Plan (Not Executed)
- `solidity.forge` via `foundryup` (`UNVERIFIED_OS_SPECIFIC`): `manual install required`
- `solidity.solc` via `manual` (`UNVERIFIED_OS_SPECIFIC`): `manual install required`
- `solidity.slither` via `pip` (`VERIFIED_STANDARD`): `pip install slither-analyzer`
- `general.semgrep` via `pip` (`VERIFIED_STANDARD`): `pip install semgrep`

## 4. Proposed Stage C Execution Plan (Not Executed)
- `solidity.forge` (`DEFERRED_NO_SANDBOX`): `forge test --json` -> `json`
- `solidity.solc` (`DEFERRED_NO_SANDBOX`): `solc --version` -> `json`
- `solidity.slither` (`DEFERRED_NO_SANDBOX`): `slither . --json -` -> `json`
- `general.semgrep` (`DEFERRED_NO_SANDBOX`): `semgrep scan --config auto --json` -> `sarif`
- `general.git` (`DEFERRED_NO_SANDBOX`): `git status --short` -> `text`

## 5. Incompatible or Skipped Tools
- `python.bandit` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.
- `python.mypy` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.
- `python.pytest` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.
- `python.ruff` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.
- `ts.eslint` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.
- `ts.jest` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.
- `ts.prettier` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.
- `ts.tsc` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.
- `ts.vitest` (PROFILE_MISMATCH): No matching profile ('solidity'), language, dependency, or manifest signals.

## 6. Resource Limits & Safety Warnings
- **Limits Applied:** `{'max_tools': 10, 'max_memory_mb': 2048, 'guaranteed_budget_ram_mb': 1856, 'total_estimated_ram_mb': 1856, 'tools_selected_count': 5, 'optional_recommendations_count': 1, 'tools_skipped_count': 9}`
- **Warning:** No isolated sandbox runtime is available in Stage B (sandbox_implemented=False); all execution steps are strictly deferred to Stage C.
- **Warning:** Tool 'general.trivy' has resource status 'UNKNOWN' (or missing RAM estimate); added as optional recommendation outside guaranteed budget.