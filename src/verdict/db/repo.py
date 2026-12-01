"""SQL-реализация хранилища отчётов (SQLite на прототипе, PostgreSQL к p7).

Смена состояния, вердикт, история и связка идемпотентного ключа пишутся
в одной транзакции сессии: применяется всё или ничего.
"""
from __future__ import annotations

import hashlib

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ..job import Job, JobStatus, Transition
from .models import Base, IdempotencyKey, Organization, Report, ReportTransition

ACTIVE_STATUSES = ("created", "collecting", "analyzing")


def make_engine(url: str):
    return create_engine(url, future=True)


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


class SqlStore:
    def __init__(self, session: Session) -> None:
        self._session = session

    def save(self, job: Job) -> None:
        with self._session.begin():
            row = self._session.get(Report, job.id)
            if row is None:
                row = Report(id=job.id, organization_id=job.organization_id)
                self._session.add(row)
            job_to_row(job, row)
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

    def create_with_key(self, job: Job, key: str) -> str | None:
        """Отчёт и ключ идемпотентности одной транзакцией (ADR-0002).

        Возвращает report_id уже связанного отчёта, если ключ занят,
        иначе None и новый отчёт создан.
        """
        with self._session.begin():
            existing = self._session.get(IdempotencyKey, key)
            if existing is not None:
                return existing.report_id
            row = Report(id=job.id, organization_id=job.organization_id)
            job_to_row(job, row)
            self._session.add(row)
            for transition in job.history:
                self._session.add(ReportTransition(
                    report_id=job.id, at=transition.at,
                    from_status=transition.from_status.value,
                    to_status=transition.to_status.value, reason=transition.reason,
                ))
            self._session.add(IdempotencyKey(
                key=key, report_id=job.id, body_hash=body_hash(job.organization_id),
            ))
        return None

    def key_info(self, key: str) -> tuple[str, str] | None:
        with self._session.begin():
            row = self._session.get(IdempotencyKey, key)
            if row is None:
                return None
            return row.report_id, row.body_hash

    def find_organizations(self, name: str | None, city: str | None, limit: int) -> list[Organization]:
        stmt = select(Organization).limit(limit)
        if name:
            stmt = stmt.where(Organization.name.ilike(f"%{name}%"))
        if city:
            stmt = stmt.where(Organization.city.ilike(f"%{city}%"))
        with self._session.begin():
            return list(self._session.scalars(stmt).all())

    def reports_count(self, organization_id: str) -> int:
        with self._session.begin():
            from sqlalchemy import func
            value = self._session.scalar(
                select(func.count()).select_from(Report)
                .where(Report.organization_id == organization_id)
            )
            return int(value or 0)

    def organization_exists(self, organization_id: str) -> bool:
        with self._session.begin():
            return self._session.get(Organization, organization_id) is not None
