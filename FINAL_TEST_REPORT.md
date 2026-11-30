# RepoMind AI — test report

Старые количества 404/405 и 295/296 заменены актуальными прогонами текущего dirty tree.

| Команда | Exit / результат |
|---|---|
| uv run --extra dev -- pytest -q | 0 — 449 passed, 43.50s |
| uv run --extra dev -- pytest -q tests/test_d6_7_9_evidence_reports.py tests/test_d6_6_test_execution.py tests/test_d6_5_static_analysis.py tests/test_d6_4_analysis_planner.py tests/test_d6_3_snapshot_and_discovery.py tests/test_d6_2_state_and_orchestrator.py tests/test_d6_2_sqlite_idempotency.py tests/test_d6_2_models_and_config.py tests/test_d6_10_runtime.py | 0 — 316 passed, 37.73s |
| ./scripts/check_repomind_quality.ps1 | 0 — Ruff configured gate; mypy success, 59 production files |
| uv run --extra dev -- ruff check repomind/evidence repomind/reports repomind/pipeline/interfaces.py tests/test_d6_7_9_evidence_reports.py tests/test_d6_10_runtime.py tests/test_d6_6_test_execution.py | 0 |
| uv run --extra dev -- pytest -q tests/test_gemini_gateway.py | 0 — 24 passed, 0.51s |
| repomind --help / analyze --help | 0 |
| repomind verify-snapshot --json-output | 0 — status OK |
| uv run --extra dev -- ruff check repomind | 1 — 78 |
| uv run --extra dev -- ruff check . | 1 — 222 workspace |
| uv run --extra dev -- ruff check repomind --select S | 1 — 6 triaged messages |

Отдельный свежий env: uv sync --locked --extra dev, import CPython 3.11.15, CLI help и fixture verification прошли.

## Ruff findings

RepoMind: BLE001 19, I001 11, TRY004 10, SIM102 9, UP035 4, FURB188 4, PIE810 4, RUF022 4, ISC004 3, RUF059 2, SIM114 2, PLR1711/PYI061/RET501/UP012/SIM103/TRY203 по 1.

Классификация: error handling/reliability — BLE001, TRY004, TRY203 (30); imports/typing import modernization — I001, UP035 (15); style/readability simplifications — SIM102, FURB188, PIE810, RUF022, ISC004, SIM114 (26); прочие variable/interface/return simplifications — RUF059 (2) и ещё пять единичных правил. Критических security issues в этом Ruff inventory не выявлено; это не заменяет security review.

Исторический workspace baseline из старого отчёта — 272; текущий workspace — 222. Это сравнение не полностью атрибутируется: исходное дерево уже было dirty. RepoMind quality gate проходит, но полный Ruff inventory нет.

Security S scan: S105 enum PASS false positive; 3×S608 — generated placeholder count, bind parameters; 2×S108 — hardened mypy config path в ephemeral /tmp Worker, Sprite FS не проверялась. S110 silent catches заменены diagnostics/logging.

## Worker bundle

Linux/amd64 CPython 3.13.18; base image digest python@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7. 19 wheels, 31,466,517 bytes. Manifest SHA-256 C5DD6E02F6D8371C87E0449CD9AC6B14F5C1EF75B8724DB060E5E41A8101F5D1. Offline Docker pip install used network none, no-index, hashes; pip check and ruff/bandit/mypy/pytest versions passed. Это generic Docker, не реальный Sprite.

D6 test includes success composition E2E and CLI cached retry: SQLite persisted report, Markdown/JSON/report/job-status retrieval, artifact tampering and malformed JSON rejection with a generic error, usage metadata persistence, policy-before-upload order, no default pytest, cleanup/absence and no extra Worker on retry. External adapters fake. `tests/test_gemini_gateway.py` adds 24 MockTransport cases. No live Gemini request, Sprite, network probe or repository code run.
