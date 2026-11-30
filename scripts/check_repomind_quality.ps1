$ErrorActionPreference = "Stop"

# Gate correctness, unused names/imports, and the two high-impact security checks.
# E741 is excluded as a naming-style rule; the broader Ruff inventory is tracked
# separately in FINAL_TEST_REPORT.md so the gate does not conceal workspace debt.
uv run --extra dev -- ruff check repomind --select E4,E7,E9,F,S102,S314 --ignore E741
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

uv run --extra dev --with mypy mypy --follow-imports=normal repomind
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
