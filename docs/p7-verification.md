# P7 — результаты локальной проверки

Запуск с настоящим PostgreSQL 17.12 и двумя процессами Uvicorn, не Docker.
Команды сценария в Docker приведены в README; `scripts/p7_demo.py` выполняет
эквивалентные проверки через Compose и проверяет StartedAt контейнера.
Сам Compose в среде подготовки не запускался (нет Docker).
Ниже — наблюдения фактического локального прогона на тестовых данных.

## Проверка состояния

После Alembic и запуска источника/приложения:

| Действие | Readiness | Liveness |
|---|---|---|
| БД запущена | HTTP 200 ready | HTTP 200 alive |
| `pg_ctl stop -m fast -w` | HTTP 503 not_ready | HTTP 200 alive |
| `pg_ctl start -w` | HTTP 200 ready | — |

Во всех шагах тот же процесс приложения (PID 22); локальный сценарий проверил,
что процесс не завершился. После восстановления приложение продолжило
принимать операции с PostgreSQL.

## Перенос тестовой Job

Сценарий `python scripts/migration_demo.py`: Alembic на временной SQLite,
создание Job через POST /reports и чтение GET, перенос в мигрированную
PostgreSQL, повторный GET и POST с прежним ключом. Затем создаётся новая
Job для проверки автоинкремента после импорта.

Фактический результат:

```json
{"job_id": "rep_d200402744", "before": "done", "after": "done", "history": ["collecting", "analyzing", "done"], "same_verdict": true, "same_id_on_retry": true, "new_job_after_migration": "done", "copied": {"organizations": 5, "reports": 1, "report_transitions": 3, "idempotency_keys": 1, "findings": 0}}
```

## Корреляция событий

Безопасные записи HTTP POST, фонового выполнения и GET новой Job из реального
прогона:

```json
{"timestamp": "2026-12-19T22:46:00.663717+00:00", "level": "INFO", "event": "job_created", "operation": "create_report", "correlation_id": "b8b4652d0fdd4d83baddd7f4c944f788", "job_id": "rep_19c0fe3dff", "outcome": "created"}
{"timestamp": "2026-12-19T22:46:00.664141+00:00", "level": "INFO", "event": "request_completed", "operation": "create_report", "correlation_id": "b8b4652d0fdd4d83baddd7f4c944f788", "job_id": "rep_19c0fe3dff", "outcome": "ok", "http_status": 201}
{"timestamp": "2026-12-19T22:46:00.664439+00:00", "level": "INFO", "event": "job_started", "operation": "run_report", "correlation_id": "b8b4652d0fdd4d83baddd7f4c944f788", "job_id": "rep_19c0fe3dff", "outcome": "started"}
{"timestamp": "2026-12-19T22:46:00.673669+00:00", "level": "INFO", "event": "request_completed", "operation": "get_report", "correlation_id": "bcce80a402a04fc2acf51d93aac5a2f3", "job_id": "rep_19c0fe3dff", "outcome": "ok", "http_status": 200}
{"timestamp": "2026-12-19T22:46:00.678633+00:00", "level": "INFO", "event": "job_finished", "operation": "run_report", "correlation_id": "b8b4652d0fdd4d83baddd7f4c944f788", "job_id": "rep_19c0fe3dff", "outcome": "done"}
{"timestamp": "2026-12-19T22:46:00.929775+00:00", "level": "INFO", "event": "request_completed", "operation": "get_report", "correlation_id": "01ad54d70e884b1ea0a46f71707ef28f", "job_id": "rep_19c0fe3dff", "outcome": "ok", "http_status": 200}
```

У POST и фоновой Job общий correlation_id; каждый GET имеет собственный
correlation_id при том же job_id. Журнал не содержит значений ключей,
тел отзывов или строк подключения.
