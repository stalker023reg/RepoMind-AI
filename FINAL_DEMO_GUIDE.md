# RepoMind AI — demo

## Local fixture

~~~sh
uv sync --locked --extra dev
uv run -- repomind verify-snapshot --json-output
~~~

Синтетический архив, без внешней сети и repository execution.

## Полный mock E2E / CLI

~~~sh
uv run --extra dev -- pytest -q tests/test_d6_10_runtime.py::test_composed_pipeline_completes_and_persists_retrievable_report
uv run --extra dev -- pytest -q tests/test_d6_10_runtime.py::test_analyze_cli_runs_safe_mock_workflow_and_cached_json_retry
~~~

Используется реальная production composition/SQLite, fake GitHub/Gemini и MockSpritesClient. Проверяются сохранённый report, Markdown/JSON retrieval, job-status/report CLI, подмена Markdown/JSON и отказ на повреждённых артефактах, policy-readback → upload → command → destroy → absence, отсутствие pytest по умолчанию и retry без нового Worker. Это mock integration, не live.

## Публичный репозиторий после разрешения

~~~sh
uv run -- repomind analyze https://github.com/OWNER/REPOSITORY --ref main --task-profile full_audit --wheel-dir scripts/worker-wheels --json-output
uv run -- repomind job-status JOB_ID
uv run -- repomind report JOB_ID --format markdown
~~~

Live workflow не выполнялся; credentials берите из secret store. Не добавляйте --allow-tests без отдельного разрешения.

Для отдельной авторизованной проверки Gemini из разрешённого Sprite: `uv run -- repomind gemini-smoke`. Команда не запускается тестами и не выполнялась в этой работе.
