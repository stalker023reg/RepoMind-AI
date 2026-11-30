# RepoMind AI

Принимает GitHub URL, закрепляет анализ за commit SHA, проверяет snapshot, строит безопасный план, запускает разрешённые инструменты в Worker и сохраняет инженерный отчёт.

## Быстрый старт

Требуются Python 3.11+ и uv.

~~~sh
uv sync --locked --extra dev
uv run -- repomind --help
uv run -- repomind verify-snapshot --json-output
uv run --extra dev -- pytest -q
~~~

verify-snapshot использует синтетический архив без GitHub, Worker и исполнения repository code.

## Gemini provider

Синтез отчёта использует Sprites Gemini Gateway. В deployment environment задаётся `SPRITES_GEMINI_CONNECTOR_ID`; `GEMINI_MODEL` по умолчанию — `gemini-3.5-flash-lite`. Google API key RepoMind не требуется. Переменные retry и отдельная live smoke-команда описаны в `FINAL_DEPLOYMENT_GUIDE.md`.

## Архитектура

~~~text
URL → immutable SHA → verified snapshot → discovery/planner/safety gate
→ Worker → deny-all policy/readback → transfer/offline install
→ static analysis/freeze → optional consented tests
→ evidence validation → Gemini synthesis → report/SQLite/retrieval
→ destroy/absence readback
~~~

Composition: repomind/pipeline/runtime.py. Orchestration: repomind/pipeline/orchestrator.py. CLI: repomind/cli.py.

## Модель безопасности

- Содержимое репозитория — недоверенные данные; на Control Plane оно не исполняется.
- Snapshot проверяется по commit SHA, manifest и SHA файлов; опасные archive entries отклоняются, известные секретные файлы исключаются.
- Перед upload применяется deny-all policy с API readback. Несовпадение блокирует передачу.
- Worker tools устанавливаются из locked wheel bundle офлайн.
- Тесты выключены по умолчанию; --allow-tests требует явного согласия и freeze static evidence.
- Cleanup подтверждается проверкой отсутствия Worker.

Policy readback подтверждает конфигурацию API, но не доказывает абсолютную egress isolation.

## Статус и ограничения

Локальный mock request-to-report E2E, Gemini Gateway client с MockTransport, Linux x86_64 / CPython 3.13 bundle, offline install, 449 pytest tests, 316 D6 tests, RepoMind quality gate и mypy 59 файлов проверены. Полный Ruff inventory не нулевой; fault matrix неполная; live Gemini/Sprite/Gateway и egress probe не запускались. Вердикт выпуска: **NOT READY**.

Mock E2E не доказывает внешний контракт. Gemini citation IDs проверяются структурно, но семантическая истинность не гарантируется. Смотрите FINAL_TEST_REPORT.md, FINAL_SECURITY_AUDIT.md, FINAL_RELEASE_REPORT.md и FINAL_DEMO_GUIDE.md.
