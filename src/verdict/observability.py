"""Безопасные структурированные события P7.

Логируем только сгенерированные идентификаторы и фиксированные коды.
Не логируем тела, заголовки, URL, тексты исключений и строки подключения.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

LOGGER_NAME = "verdict.events"
logger = logging.getLogger(LOGGER_NAME)
logger.setLevel(logging.INFO)


def configure_runtime_logging() -> None:
    """JSON Lines в stdout; caplog может перехватывать события create_app в тестах."""
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.propagate = False
    # httpx INFO содержит полный URL внешней зависимости.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def event(name: str, operation: str, correlation_id: str, *,
          job_id: str | None = None, outcome: str | None = None,
          error_code: str | None = None, http_status: int | None = None,
          level: int = logging.INFO) -> None:
    data = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": logging.getLevelName(level),
        "event": name,
        "operation": operation,
        "correlation_id": correlation_id,
        "job_id": job_id,
    }
    if outcome is not None:
        data["outcome"] = outcome
    if error_code is not None:
        data["error_code"] = error_code
    if http_status is not None:
        data["http_status"] = http_status
    logger.log(level, json.dumps(data, ensure_ascii=False))
