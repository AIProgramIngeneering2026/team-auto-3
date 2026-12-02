"""Интерфейсы хранилища (практика 3, ядро).

Ядро знает только протокол ReportStore; реализация в памяти остаётся
для модульных тестов, SQL-реализация живёт в verdict.db.repo.
Отдельный ApiStore добавляет методы, которые нужны API-слою:
идемпотентные ключи и справочник организаций.
"""
from __future__ import annotations

from typing import Protocol

from .job import Job


class ReportStore(Protocol):
    def save(self, job: Job, expected_status=None) -> None:
        """Сохранить Job целиком: состояние, вердикт и историю переходов
        в одной транзакции. Применяется всё или ничего.

        expected_status защищает от гонки: если в базе статус уже другой
        (отчёт отменили параллельно), сохранение отклоняется.
        """
        ...

    def get(self, report_id: str) -> Job | None:
        ...

    def active_ids(self) -> list[str]:
        """Незавершённые отчёты: для восстановления после перезапуска (К9)."""
        ...


class ApiStore(Protocol):
    """Методы хранилища, на которые опирается API-слой."""

    def organization_exists(self, organization_id: str) -> bool: ...

    def key_info(self, key: str) -> tuple[str, str] | None:
        """(report_id, body_hash) по ключу либо None."""
        ...

    def create_with_key(self, job: Job, key: str, body_hash: str) -> tuple[str, str] | None:
        """Связать ключ с отчётом одной транзакцией.

        Возвращает (report_id, body_hash) уже связанного отчёта,
        если ключ занят, иначе None и новый отчёт создан.
        """
        ...

    def find_organizations(self, name: str | None, city: str | None, limit: int) -> list: ...

    def reports_count(self, organization_id: str) -> int: ...


class InMemoryStore:
    """Реализация для модульных тестов и быстрого старта."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._keys: dict[str, tuple[str, str]] = {}

    def save(self, job: Job, expected_status=None) -> None:
        current = self._jobs.get(job.id)
        if current is not None and expected_status is not None \
                and current.status is not expected_status:
            from .db.repo import ConcurrentUpdate
            raise ConcurrentUpdate(f"отчёт {job.id} изменился")
        self._jobs[job.id] = job

    def get(self, report_id: str) -> Job | None:
        return self._jobs.get(report_id)

    def active_ids(self) -> list[str]:
        return [job.id for job in self._jobs.values() if not job.finished]

    def key_info(self, key: str) -> tuple[str, str] | None:
        return self._keys.get(key)

    def create_with_key(self, job: Job, key: str, body_hash: str) -> tuple[str, str] | None:
        existing = self._keys.get(key)
        if existing is not None:
            return existing
        self._keys[key] = (job.id, body_hash)
        self.save(job)
        return None

    def reports_count(self, organization_id: str) -> int:
        return sum(1 for job in self._jobs.values()
                   if job.organization_id == organization_id)

    def organization_exists(self, organization_id: str) -> bool:
        return any(job.organization_id == organization_id for job in self._jobs.values())
