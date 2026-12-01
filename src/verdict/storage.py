"""Интерфейс хранилища отчётов (практика 3, ядро).

Ядро знает только этот интерфейс; реализация в памяти остаётся
для модульных тестов, SQL-реализация живёт в verdict.db.repo.
"""
from __future__ import annotations

from typing import Protocol

from .job import Job


class ReportStore(Protocol):
    def save(self, job: Job) -> None:
        """Сохранить Job целиком: состояние, вердикт и историю переходов
        в одной транзакции. Применяется всё или ничего."""
        ...

    def get(self, report_id: str) -> Job | None:
        ...

    def active_ids(self) -> list[str]:
        """Незавершённые отчёты: для восстановления после перезапуска (К9)."""
        ...


class IdempotencyStore(Protocol):
    def get(self, key: str) -> tuple[str, str] | None:
        """(report_id, body_hash) по ключу либо None."""
        ...

    def bind(self, key: str, report_id: str, body_hash: str) -> bool:
        """Связать ключ с отчётом. False, если ключ уже занят."""
        ...


class InMemoryStore:
    """Реализация для модульных тестов и быстрого старта."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._keys: dict[str, tuple[str, str]] = {}

    def save(self, job: Job) -> None:
        self._jobs[job.id] = job

    def get(self, report_id: str) -> Job | None:
        return self._jobs.get(report_id)

    def active_ids(self) -> list[str]:
        return [job.id for job in self._jobs.values() if not job.finished]

    def get_key(self, key: str) -> tuple[str, str] | None:
        return self._keys.get(key)

    def bind(self, key: str, report_id: str, body_hash: str) -> bool:
        if key in self._keys:
            return False
        self._keys[key] = (report_id, body_hash)
        return True
