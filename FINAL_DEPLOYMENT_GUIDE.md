# RepoMind AI — установка

## Локальная установка

Нужны Python 3.11+ и uv.

~~~sh
uv sync --locked --extra dev
uv run -- repomind --help
uv run --extra dev -- pytest -q
~~~

Настройки берутся из environment или локального .env. Не коммитьте .env; используйте secret store.

| Переменная | Назначение |
|---|---|
| GATEWAY_GITHUB_URL | GitHub gateway URL |
| SPRITES_GEMINI_CONNECTOR_ID | Обязательный Gemini connector ID из deployment environment; значения в репозитории нет |
| GEMINI_MODEL | Модель синтеза; default `gemini-3.5-flash-lite` |
| FALLBACK_GEMINI_MODELS | Необязательный JSON-массив явно настроенных fallback-моделей; default пустой |
| GEMINI_TEMPERATURE | Temperature, 0–2; default 0.1 |
| GEMINI_MAX_OUTPUT_TOKENS | Лимит ответа, 1–8192; default 8192 |
| GEMINI_MAX_RETRIES | Дополнительные retry, 0–5; default 3 |
| GEMINI_RETRY_MAX_DURATION_SECONDS | Общий retry deadline; default 40 секунд |
| GEMINI_RETRY_MAX_DELAY_SECONDS | Верхняя граница exponential backoff; default 8 секунд |
| SPRITES_API_TOKEN | Control Plane credential; не передаётся Worker |
| DATABASE_PATH | SQLite path |
| SANDBOX_MAX_CONCURRENT_WORKERS | Worker concurrency |
| SANDBOX_JOB_TIMEOUT_SECONDS | Job timeout |
| SANDBOX_MAX_RAM_MB | RAM limit |

Gemini connector ID обязателен при фактическом AI-запросе и не отображается CLI. Сырой Google API key не нужен. Gateway access policy должна разрешать имя Sprite, из которого выполняется запрос.

## Build Linux CPython 3.13 wheels

Lock: scripts/requirements-worker.lock. Verified image digest:

~~~text
python@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
~~~

~~~powershell
$root = (Get-Location).Path
docker run --rm --platform linux/amd64 --mount "type=bind,source=$root,target=/work" --workdir /work python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 python scripts/build_worker_wheels.py --lock scripts/requirements-worker.lock --output scripts/worker-wheels
~~~

Builder использует lock hashes, no-deps и binary-only. Текущий каталог содержит 19 locked wheels. Runtime проверяет sha256, manifest и compatible tags до Worker creation.

## Offline install check

~~~powershell
$root = (Get-Location).Path
docker run --rm --platform linux/amd64 --network none --mount "type=bind,source=$root,target=/work" --workdir /work python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 bash -lc 'set -eu; python -V; python -m venv /tmp/repomind-worker-venv; /tmp/repomind-worker-venv/bin/python -m pip install --disable-pip-version-check --no-index --require-hashes --no-deps --find-links=/work/scripts/worker-wheels -r /work/scripts/requirements-worker.lock; /tmp/repomind-worker-venv/bin/python -m pip check; /tmp/repomind-worker-venv/bin/ruff --version; /tmp/repomind-worker-venv/bin/bandit --version; /tmp/repomind-worker-venv/bin/mypy --version; /tmp/repomind-worker-venv/bin/pytest --version'
~~~

Проверено на generic Linux Docker с network disabled; это не Sprite verification.

## Safe demo / live analyze

~~~sh
uv run -- repomind verify-snapshot --json-output
uv run --extra dev -- pytest -q tests/test_d6_10_runtime.py::test_composed_pipeline_completes_and_persists_retrievable_report
uv run -- repomind analyze https://github.com/OWNER/REPOSITORY --ref main --task-profile full_audit --wheel-dir scripts/worker-wheels --json-output
uv run -- repomind job-status JOB_ID
uv run -- repomind report JOB_ID --format markdown
~~~

Последние три команды требуют настроенный Gateway/Sprite и отдельного разрешения на live infrastructure. --allow-tests требует отдельного разрешения на исполнение repository tests.

### Отдельный Gemini live smoke (только после явного разрешения)

Настроить `SPRITES_GEMINI_CONNECTOR_ID` и при необходимости `GEMINI_MODEL` в окружении разрешённого Sprite, затем вручную выполнить:

~~~sh
uv run -- repomind gemini-smoke
~~~

Команда отправляет один короткий prompt и печатает только HTTP status, выбранную модель, model version, finish reason и token usage. Запрос может расходовать API quota. Live smoke в этой работе не запускался.

## Совместимость API

Реализация следует обязательному для этой задачи `generateContent` endpoint. В актуальной документации Google этот интерфейс обозначен как legacy, а Interactions API — как рекомендуемый для новых интеграций. Переход не выполнялся, чтобы сохранить заданный Gateway endpoint и существующий function-calling контракт.
