# P7 — разбор отказа источника

## Воспроизведение

Из чистого клона после установки зависимостей:

```sh
python -m pytest -s tests/test_p7_diagnostics.py::test_source_failure_logged_without_secrets
```

Fake на httpx.MockTransport возвращает HTTP 500 на каждый вызов. Паузы
заменены внедряемой функцией, поэтому реальная сеть не используется.
Тест создаёт через POST /reports Job, выполняет её, затем получает состояние GET.

## Безопасный фрагмент фактического прогона

```json
{"timestamp": "2026-12-19T22:44:36.908574+00:00", "level": "INFO", "event": "job_created", "operation": "create_report", "correlation_id": "fb0ca985406c4068a46da45cd342b325", "job_id": "rep_004ef25682", "outcome": "created"}
{"timestamp": "2026-12-19T22:44:36.909139+00:00", "level": "INFO", "event": "request_completed", "operation": "create_report", "correlation_id": "fb0ca985406c4068a46da45cd342b325", "job_id": "rep_004ef25682", "outcome": "ok", "http_status": 201}
{"timestamp": "2026-12-19T22:44:36.909334+00:00", "level": "INFO", "event": "job_started", "operation": "run_report", "correlation_id": "fb0ca985406c4068a46da45cd342b325", "job_id": "rep_004ef25682", "outcome": "started"}
{"timestamp": "2026-12-19T22:44:36.922909+00:00", "level": "WARNING", "event": "job_finished", "operation": "run_report", "correlation_id": "fb0ca985406c4068a46da45cd342b325", "job_id": "rep_004ef25682", "outcome": "failed", "error_code": "source_unavailable"}
```

В тесте fake зафиксировал девять вызовов (по три попытки первых трёх страниц);
GET подтвердил `status=failed`, `reason=source_unavailable`. Отдельный тест
проверяет успешное выполнение, различные correlation ID POST и GET,
общий job_id и отсутствие искусственного секрета в журнале.

## Интерпретация

Факты, видимые в журнале: запрос создания принят, фоновая обработка
началась, результат сохранён со статусом failed и кодом source_unavailable;
все события связаны с одним job_id и correlation ID исходного POST.
Количество вызовов и HTTP 500 подтверждены именно управляемым fake в тесте,
а не выведены из производственного журнала.

Гипотезы для реального отказа: временная перегрузка источника, сбой сети,
неверная конфигурация или нарушение контракта. Одного кода source_unavailable
недостаточно, чтобы определить первопричину. Для проверки нужны безопасные
счётчики попыток, длительности и категорий ответов; проверка доступности
источника, его метрики и журнал, где нет токенов или отзывов. Не логируем
содержимое ответа, ключи, строки подключения и необработанные исключения.
