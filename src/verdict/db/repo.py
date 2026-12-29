"""SQL-реализация хранилища отчётов (SQLite на прототипе, PostgreSQL к p7).

Смена состояния, вердикт, история и связка идемпотентного ключа пишутся
в одной транзакции сессии: применяется всё или ничего. Колонка version
даёт оптимистичную блокировку: затереть чужой save не выйдет.
"""
from __future__ import annotations

import hashlib

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from ..errors import DomainError
from ..job import Job, JobStatus, Transition
from .models import (Advice as AdviceRecord, Base, IdempotencyKey,
                     Organization, Report, ReportTransition)

ACTIVE_STATUSES = ("created", "collecting", "analyzing")


def make_engine(url: str):
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else (
        {"connect_timeout": 2} if url.startswith("postgresql") else {}
    )
    return create_engine(url, future=True, connect_args=connect_args, pool_pre_ping=True)


def body_hash(organization_id: str) -> str:
    return hashlib.sha256(organization_id.encode()).hexdigest()


def job_to_row(job: Job, row: Report) -> None:
    row.status = job.status.value
    row.reason = job.reason
    row.verdict = job.verdict


def row_to_job(row: Report, transitions: list[ReportTransition]) -> Job:
    job = Job(organization_id=row.organization_id, id=row.id)
    job.status = JobStatus(row.status)
    job.reason = row.reason
    job.verdict = row.verdict
    job.history = [
        Transition(at=t.at, from_status=JobStatus(t.from_status),
                   to_status=JobStatus(t.to_status), reason=t.reason)
        for t in transitions
    ]
    return job


class ConcurrentUpdate(DomainError):
    """Два писателя соревнуются за один отчёт: сохранение отклонено."""
    code = "concurrent_update"


class SqlStore:
    def __init__(self, session: Session) -> None:
        self._session = session

    def close(self) -> None:
        self._session.close()

    def check_ready(self) -> None:
        """Реальный запрос к БД и доступность обязательной таблицы."""
        with self._session.begin():
            self._session.execute(text("SELECT 1"))
            self._session.execute(select(Report.id).limit(1))

    def save(self, job: Job, expected_status: JobStatus | None = None) -> None:
        try:
            with self._session.begin():
                row = self._session.get(Report, job.id)
                if row is None:
                    row = Report(id=job.id, organization_id=job.organization_id)
                    self._session.add(row)
                elif expected_status is not None and row.status != expected_status.value:
                    raise ConcurrentUpdate(
                        f"отчёт {job.id} изменился, ожидался статус {expected_status.value}")
                job_to_row(job, row)
                self._session.flush()  # родитель до внешних ключей в PostgreSQL
                self._session.query(ReportTransition).filter(
                    ReportTransition.report_id == job.id).delete()
                for transition in job.history:
                    self._session.add(ReportTransition(
                        report_id=job.id,
                        at=transition.at,
                        from_status=transition.from_status.value,
                        to_status=transition.to_status.value,
                        reason=transition.reason,
                    ))
        except StaleDataError:
            raise ConcurrentUpdate(
                f"отчёт {job.id} изменился другим запросом") from None

    def get(self, report_id: str) -> Job | None:
        with self._session.begin():
            row = self._session.get(Report, report_id)
            if row is None:
                return None
            transitions = self._session.scalars(
                select(ReportTransition)
                .where(ReportTransition.report_id == report_id)
                .order_by(ReportTransition.id)
            ).all()
            return row_to_job(row, list(transitions))

    def active_ids(self) -> list[str]:
        with self._session.begin():
            rows = self._session.scalars(
                select(Report.id).where(Report.status.in_(ACTIVE_STATUSES))
            ).all()
            return list(rows)

    def create_with_key(self, job: Job, key: str, body_hash: str) -> tuple[str, str] | None:
        """Отчёт и ключ одной транзакцией; гонку двух одновременных
        запросов ловит unique-констрейнт, проигравший получает существующий отчёт."""
        try:
            with self._session.begin():
                existing = self._session.get(IdempotencyKey, key)
                if existing is not None:
                    return existing.report_id, existing.body_hash
                row = Report(id=job.id, organization_id=job.organization_id)
                job_to_row(job, row)
                self._session.add(row)
                self._session.flush()  # Report существует до IdempotencyKey
                for transition in job.history:
                    self._session.add(ReportTransition(
                        report_id=job.id, at=transition.at,
                        from_status=transition.from_status.value,
                        to_status=transition.to_status.value, reason=transition.reason,
                    ))
                self._session.add(IdempotencyKey(
                    key=key, report_id=job.id, body_hash=body_hash,
                ))
            return None
        except IntegrityError:
            self._session.rollback()
            with self._session.begin():
                row = self._session.get(IdempotencyKey, key)
                if row is not None:
                    return row.report_id, row.body_hash
                raise  # не маскируем другую ошибку целостности

    def key_info(self, key: str) -> tuple[str, str] | None:
        with self._session.begin():
            row = self._session.get(IdempotencyKey, key)
            if row is None:
                return None
            return row.report_id, row.body_hash

    def find_organizations(self, name: str | None, city: str | None, limit: int) -> list:
        # lower() в SQLite ASCII-only, ilike портит unicode-регистр (Café, Hôtel):
        # фильтруем на стороне Python, справочник маленький
        with self._session.begin():
            rows = list(self._session.scalars(
                select(Organization).order_by(Organization.id)).all())
        def matches(row: Organization) -> bool:
            hay = f"{row.name} {row.city}".casefold()
            return all(
                needle.casefold() in hay
                for needle in (name, city) if needle
            )
        return [row for row in rows if matches(row)][:limit]

    def reports_count(self, organization_id: str) -> int:
        with self._session.begin():
            value = self._session.scalar(
                select(func.count()).select_from(Report)
                .where(Report.organization_id == organization_id)
            )
            return int(value or 0)

    def get_advice(self, report_id: str) -> AdviceRecord | None:
        with self._session.begin():
            return self._session.get(AdviceRecord, report_id)

    def save_advice(self, report_id: str, advice: dict) -> AdviceRecord:
        """Атомарно: INSERT с PK report_id. Проигравший в гонке перечитает."""
        from datetime import datetime, timezone as tz
        from sqlalchemy.exc import IntegrityError
        try:
            with self._session.begin():
                rec = AdviceRecord(
                    report_id=report_id, action=advice["action"],
                    reason=advice["reason"], evidence=advice["evidence"],
                    confidence=advice["confidence"], status="pending",
                    created_at=datetime.now(tz.utc))
                self._session.add(rec)
            return rec
        except IntegrityError:
            self._session.rollback()
            with self._session.begin():
                return self._session.get(AdviceRecord, report_id)

    def save_decision(self, report_id: str, choice: str, comment: str) -> AdviceRecord:
        """Первое решение окончательно: транзакция с проверкой статуса."""
        from datetime import datetime, timezone as tz
        with self._session.begin():
            rec = self._session.get(AdviceRecord, report_id)
            if rec is None:
                raise ConcurrentUpdate(f"advice {report_id} исчез")
            if rec.status != "pending":
                raise ConcurrentUpdate(f"решение {report_id} уже зафиксировано")
            rec.status = "accepted" if choice == "accept" else "rejected"
            rec.decision_comment = comment
            rec.decided_at = datetime.now(tz.utc)
            return rec

    def organization_exists(self, organization_id: str) -> bool:
        with self._session.begin():
            return self._session.get(Organization, organization_id) is not None
