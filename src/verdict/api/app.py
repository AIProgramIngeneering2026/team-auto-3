"""Тонкий API-слой поверх ядра (контракт docs/api/openapi.yaml).

Правила переходов остаются в Job. Разбор отзывов выполняется в фоне
после фиксации отчёта и ключа идемпотентности (ADR-0001), клиент
опросает GET /reports/{id}. При старте незавершённые отчёты помечаются
failed (К9). Сессия БД выдаётся на запрос: один SqlStore на запрос,
фоновая задача открывает свой.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Query, Response
from pydantic import BaseModel

from ..analyzers.sentiment import SentimentAnalyzer
from ..analyzers.suspicion import SuspicionAnalyzer
from ..db.repo import SqlStore, body_hash
from ..dispatcher import Dispatcher
from ..db.repo import ConcurrentUpdate
from ..errors import DomainError, InvalidParams
from ..integrations.client import SourceUnavailable
from ..job import Job, JobStatus
from ..registry import AnalyzerRegistry
from ..source import reviews_for
from .errors import install_error_handlers

logger = logging.getLogger(__name__)

StoreFactory = Callable[[], SqlStore]


class ReviewsSource:
    """Протокол источника отзывов: встроенный или HTTP-адаптер."""

    def get_reviews(self, organization_id: str) -> tuple[list, float]:
        """Отзывы и доля потерянных страниц, от 0 до 1."""
        ...


class BuiltInSource:
    """Встроенный источник: без сети, доля потерь всегда ноль."""

    def get_reviews(self, organization_id: str) -> tuple[list, float]:
        return reviews_for(organization_id), 0.0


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


def create_app(store_factory: StoreFactory, dispatcher: Dispatcher | None = None,
               source: ReviewsSource | None = None) -> FastAPI:
    # префикс /api/v1 добавляется на прокси или через root_path при деплое
    app = FastAPI(title="Вердикт, сервис разбора отзывов")
    install_error_handlers(app)
    dispatcher = dispatcher or build_dispatcher()
    source = source or BuiltInSource()

    _recover_on_startup(store_factory())

    def get_store() -> SqlStore:
        store = store_factory()
        try:
            yield store
        finally:
            store.close()

    @app.post("/reports", status_code=201, response_model=ReportOut)
    def create_report(
        body: CreateReport,
        background: BackgroundTasks,
        response: Response,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=64),
        store: SqlStore = Depends(get_store),
    ):
        if not store.organization_exists(body.organization_id):
            raise DomainError(
                "организация не найдена", code="organization_not_found",
                field=body.organization_id,
            )

        digest = body_hash(body.organization_id)
        job = Job(organization_id=body.organization_id)
        bound = store.create_with_key(job, idempotency_key, digest)
        if bound is not None:
            report_id, saved_hash = bound
            if saved_hash != digest:
                raise DomainError(
                    "ключ уже использован для другой организации",
                    code="idempotency_conflict", field=idempotency_key,
                )
            response.status_code = 200  # повтор ключа: прежний отчёт без нового Job
            return serialize(store.get(report_id))

        background.add_task(_run_report, store_factory, dispatcher, job.id, source)
        return serialize(job)  # 201, статус created; дальше клиент опрашивает GET

    @app.get("/reports/{report_id}", response_model=ReportOut)
    def get_report(report_id: str, store: SqlStore = Depends(get_store)):
        job = store.get(report_id)
        if job is None:
            raise DomainError("отчёт не найден", code="report_not_found", field=report_id)
        return serialize(job)

    @app.post("/reports/{report_id}/cancel", response_model=ReportOut)
    def cancel_report(report_id: str, store: SqlStore = Depends(get_store)):
        job = store.get(report_id)
        if job is None:
            raise DomainError("отчёт не найден", code="report_not_found", field=report_id)
        prior_status = job.status
        try:
            job.cancel()
        except DomainError:
            raise DomainError(
                "переход не разрешён", code="invalid_transition",
                from_state=job.status.value, to_state="cancelled",
            ) from None
        store.save(job, expected_status=prior_status)
        return serialize(job)

    @app.get("/organizations")
    def find_organizations(
        name: str | None = Query(default=None, min_length=2),
        city: str | None = Query(default=None, min_length=2),
        limit: int = Query(default=20, ge=1, le=50),
        store: SqlStore = Depends(get_store),
    ):
        if name is None and city is None:
            raise InvalidParams("нужен хотя бы один из параметров name или city", field="query")
        return [
            {"id": row.id, "name": row.name, "city": row.city}
            for row in store.find_organizations(name, city, limit)
        ]

    return app


def _run_report(store_factory: StoreFactory, dispatcher: Dispatcher, report_id: str,
                source: ReviewsSource | None = None) -> None:
    """Фоновое выполнение отчёта. Любое падение сохраняет Job в failed;
    полный отказ источника завершает отчёт с reason=source_unavailable."""
    source = source or BuiltInSource()
    store = store_factory()
    try:
        job = store.get(report_id)
        if job is None or job.finished:
            return
        prior_status = job.status
        try:
            reviews, missing_share = source.get_reviews(job.organization_id)
            dispatcher.run(job, reviews, missing_share=missing_share)
        except SourceUnavailable:
            logger.warning("отчёт %s: источник недоступен", report_id)
            if not job.finished:
                job.transition(JobStatus.FAILED, reason="source_unavailable")
        except DomainError:
            logger.exception("отчёт %s упал при анализе", report_id)
        except Exception:
            logger.exception("отчёт %s упал вне домена, помечаем failed", report_id)
            if not job.finished:
                job.transition(JobStatus.FAILED, reason="error")
        try:
            store.save(job, expected_status=prior_status)
        except ConcurrentUpdate:
            # отчёт изменили параллельно (например, отменили): не затираем
            logger.info("отчёт %s изменился во время выполнения, результат не сохранён", report_id)
    finally:
        store.close()


def create_default_app() -> FastAPI:
    """Фабрика для запуска: база из VERDICT_DB, по умолчанию sqlite:///verdict.db."""
    import os

    from sqlalchemy.orm import sessionmaker

    from ..db.repo import make_engine

    url = os.environ.get("VERDICT_DB", "sqlite:///verdict.db")
    engine = make_engine(url)
    factory = sessionmaker(engine, expire_on_commit=False)

    source: ReviewsSource
    source_url = os.environ.get("VERDICT_SOURCE_URL")
    if source_url:
        from ..integrations.client import ReviewSourceClient
        source = ReviewSourceClient(source_url)
    else:
        source = BuiltInSource()

    return create_app(lambda: SqlStore(factory()), source=source)


def _recover_on_startup(store: SqlStore) -> None:
    """К9: незавершённые отчёты помечаются failed, не воскрешаются."""
    try:
        for report_id in store.active_ids():
            job = store.get(report_id)
            if job is None:
                continue
            prior_status = job.status
            if job.recover():
                store.save(job, expected_status=prior_status)
    finally:
        store.close()
