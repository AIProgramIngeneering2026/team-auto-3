"""Тонкий API-слой поверх ядра (контракт docs/api/openapi.yaml).

Правила переходов остаются в Job: API только принимает запросы,
дёргает ядро и отдаёт состояние. При старте незавершённые отчёты
помечаются failed (К9, ADR-0001).
"""
from __future__ import annotations

from fastapi import FastAPI, Header, Query, Response
from pydantic import BaseModel

from ..db.repo import SqlStore, body_hash
from ..dispatcher import Dispatcher
from ..errors import DomainError, InvalidParams, InvalidTransition
from ..job import Job
from ..registry import AnalyzerRegistry
from ..analyzers.sentiment import SentimentAnalyzer
from ..analyzers.suspicion import SuspicionAnalyzer
from ..source import reviews_for, seed_organizations
from .errors import install_error_handlers

API_PREFIX = "/api/v1"


def stub_scorer(text: str) -> int:
    bad = ("плохой", "шумно", "гряз")
    good = ("отличный", "чистый", "вкусн")
    lowered = text.lower()
    if any(w in lowered for w in bad):
        return 1
    if any(w in lowered for w in good):
        return 5
    return 3


def build_dispatcher() -> Dispatcher:
    registry = AnalyzerRegistry()
    registry.register(SuspicionAnalyzer())
    registry.register(SentimentAnalyzer(stub_scorer))
    return Dispatcher(registry)


class CreateReport(BaseModel):
    organization_id: str


class ReportOut(BaseModel):
    id: str
    organization_id: str
    status: str
    reason: str | None = None
    verdict: dict | None = None


def serialize(job: Job) -> ReportOut:
    return ReportOut(
        id=job.id,
        organization_id=job.organization_id,
        status=job.status.value,
        reason=job.reason,
        verdict=job.verdict,
    )


def create_app(store: SqlStore, dispatcher: Dispatcher | None = None) -> FastAPI:
    # префикс /api/v1 добавляется прокси или --root-path при запуске
    app = FastAPI(title="Вердикт, сервис разбора отзывов")
    install_error_handlers(app)
    dispatcher = dispatcher or build_dispatcher()

    _recover_on_startup(store, dispatcher)

    @app.post("/reports", status_code=201, response_model=ReportOut)
    def create_report(
        body: CreateReport,
        response: Response,
        idempotency_key: str = Header(alias="Idempotency-Key"),
    ):
        if not 8 <= len(idempotency_key) <= 64:
            raise InvalidParams(
                f"Idempotency-Key длиной {len(idempotency_key)}, ожидается 8..64",
                field="Idempotency-Key",
            )
        if not store.organization_exists(body.organization_id):
            raise DomainError(
                "организация не найдена", code="organization_not_found",
                field=body.organization_id,
            )

        existing_hash = store.key_info(idempotency_key)
        if existing_hash is not None:
            report_id, saved_hash = existing_hash
            if saved_hash != body_hash(body.organization_id):
                raise DomainError(
                    "ключ уже использован для другой организации",
                    code="idempotency_conflict", field=idempotency_key,
                )
            response.status_code = 200  # повтор ключа: прежний отчёт без нового Job
            return serialize(store.get(report_id))

        job = Job(organization_id=body.organization_id)
        bound = store.create_with_key(job, idempotency_key)
        if bound is not None:
            # параллельный запрос успел раньше: достаём существующий отчёт
            job = store.get(bound)
            return serialize(job)

        dispatcher.run(job, reviews_for(body.organization_id))
        store.save(job)
        return serialize(job)

    @app.get("/reports/{report_id}", response_model=ReportOut)
    def get_report(report_id: str):
        job = store.get(report_id)
        if job is None:
            raise DomainError("отчёт не найден", code="report_not_found", field=report_id)
        return serialize(job)

    @app.post("/reports/{report_id}/cancel", response_model=ReportOut)
    def cancel_report(report_id: str):
        job = store.get(report_id)
        if job is None:
            raise DomainError("отчёт не найден", code="report_not_found", field=report_id)
        try:
            job.cancel()
        except InvalidTransition:
            raise DomainError(
                "переход не разрешён", code="invalid_transition",
                from_state=job.status.value, to_state="cancelled",
            ) from None
        store.save(job)
        return serialize(job)

    @app.get("/organizations")
    def find_organizations(
        name: str | None = Query(default=None, min_length=2),
        city: str | None = Query(default=None, min_length=2),
        limit: int = Query(default=20, ge=1, le=50),
    ):
        return [
            {"id": row.id, "name": row.name, "city": row.city}
            for row in store.find_organizations(name, city, limit)
        ]

    return app


def create_default_app() -> FastAPI:
    """Фабрика для запуска: база из VERDICT_DB, по умолчанию sqlite:///verdict.db."""
    import os

    from sqlalchemy.orm import sessionmaker

    from .db.repo import make_engine

    url = os.environ.get("VERDICT_DB", "sqlite:///verdict.db")
    engine = make_engine(url)
    factory = sessionmaker(engine, expire_on_commit=False)
    return create_app(SqlStore(factory()))


def _recover_on_startup(store: SqlStore, dispatcher: Dispatcher) -> None:
    """К9: незавершённые отчёты помечаются failed, не воскрешаются."""
    for report_id in store.active_ids():
        job = store.get(report_id)
        if job is not None and job.recover():
            store.save(job)
