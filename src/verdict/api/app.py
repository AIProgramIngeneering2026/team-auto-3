"""Тонкий API-слой поверх ядра (контракт docs/api/openapi.yaml).

Правила переходов остаются в Job. Разбор отзывов выполняется в фоне
после фиксации отчёта и ключа идемпотентности (ADR-0001), клиент
опросает GET /reports/{id}. При старте незавершённые отчёты помечаются
failed (К9). Сессия БД выдаётся на запрос: один SqlStore на запрос,
фоновая задача открывает свой.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Callable

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Query, Request, Response
from pydantic import BaseModel, Field
from fastapi.responses import JSONResponse

from ..analyzers.sentiment import SentimentAnalyzer
from ..analyzers.suspicion import SuspicionAnalyzer
from ..db.repo import SqlStore, body_hash
from ..dispatcher import Dispatcher
from ..db.repo import ConcurrentUpdate
from ..advice import AgentTimedOut, AdviceAgent, InvalidAdvice, build_context, validate_advice
from ..db.models import Advice as AdviceRecord
from ..errors import DomainError, InvalidParams
from ..integrations.client import SourceUnavailable
from ..job import Job, JobStatus
from ..registry import AnalyzerRegistry
from ..source import reviews_for
from ..observability import configure_runtime_logging, event
from .errors import error_response, install_error_handlers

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


class Evidence(BaseModel):
    field: str
    value: object


class AdviceOut(BaseModel):
    report_id: str
    action: str
    reason: str
    evidence: list[Evidence]
    confidence: float
    status: str                      # pending | accepted | rejected
    decision_comment: str | None = None
    decided_at: str | None = None


class Decision(BaseModel):
    choice: str = Field(pattern="^(accept|reject)$")
    comment: str = Field(min_length=1)


def serialize_advice(rec: AdviceRecord) -> AdviceOut:
    return AdviceOut(
        report_id=rec.report_id,
        action=rec.action,
        reason=rec.reason,
        evidence=rec.evidence,
        confidence=rec.confidence,
        status=rec.status,
        decision_comment=rec.decision_comment,
        decided_at=rec.decided_at.replace(tzinfo=None).isoformat() if rec.decided_at else None,
    )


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
               source: ReviewsSource | None = None,
               agent: AdviceAgent | None = None) -> FastAPI:
    # префикс /api/v1 добавляется на прокси или через root_path при деплое
    app = FastAPI(title="Вердикт, сервис разбора отзывов")
    install_error_handlers(app)
    dispatcher = dispatcher or build_dispatcher()
    source = source or BuiltInSource()
    agent = agent or AdviceAgent()

    _recover_on_startup(store_factory())

    @app.middleware("http")
    async def correlate(request: Request, call_next):
        # Не доверяем присланному ID: каждый запрос получает свой.
        correlation_id = uuid.uuid4().hex
        request.state.correlation_id = correlation_id
        request.state.job_id = None
        try:
            response = await call_next(request)
        except Exception:
            # Ответ и журнал не раскрывают содержимое исключения/документа.
            response = error_response("internal_error", "внутренняя ошибка сервиса")
        response.headers["X-Correlation-ID"] = correlation_id
        # Используем имя зарегистрированного маршрута, а не произвольный URL.
        route = request.scope.get("route")
        operation = getattr(route, "name", "unknown_route")
        event("request_completed", operation, correlation_id,
              job_id=request.state.job_id, http_status=response.status_code,
              outcome="ok" if response.status_code < 400 else "error",
              level=logging.INFO if response.status_code < 500 else logging.ERROR)
        return response

    @app.get("/health/live")
    def health_live():
        return {"status": "alive"}

    @app.get("/health/ready", responses={503: {"description": "БД недоступна"}})
    def health_ready():
        store = None
        try:
            store = store_factory()
            store.check_ready()
        except Exception:
            return JSONResponse(status_code=503, content={"status": "not_ready"})
        finally:
            if store is not None:
                store.close()
        return {"status": "ready"}

    def get_store() -> SqlStore:
        store = store_factory()
        try:
            yield store
        finally:
            store.close()

    @app.post("/reports", status_code=201, response_model=ReportOut)
    def create_report(
        body: CreateReport,
        request: Request,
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
            request.state.job_id = report_id
            response.status_code = 200  # повтор ключа: прежний отчёт без нового Job
            return serialize(store.get(report_id))

        request.state.job_id = job.id
        event("job_created", "create_report", request.state.correlation_id,
              job_id=job.id, outcome="created")
        background.add_task(_run_report, store_factory, dispatcher, job.id, source,
                            request.state.correlation_id)
        return serialize(job)  # 201, статус created; дальше клиент опрашивает GET

    @app.get("/reports/{report_id}", response_model=ReportOut)
    def get_report(report_id: str, request: Request, store: SqlStore = Depends(get_store)):
        job = store.get(report_id)
        if job is None:
            raise DomainError("отчёт не найден", code="report_not_found", field=report_id)
        request.state.job_id = job.id
        return serialize(job)

    @app.post("/reports/{report_id}/advice", status_code=201, response_model=AdviceOut)
    def create_advice(
        report_id: str,
        request: Request,
        response: Response,
        store: SqlStore = Depends(get_store),
    ):
        job = store.get(report_id)
        if job is None:
            event("advice_rejected", "create_advice", request.state.correlation_id,
                  job_id=report_id, error_code="report_not_found")
            raise DomainError("отчёт не найден", code="report_not_found",
                              field=report_id)
        if not job.finished:
            event("advice_rejected", "create_advice", request.state.correlation_id,
                  job_id=report_id, error_code="job_not_finished")
            raise DomainError(
                "отчёт ещё выполняется, анализ недоступен",
                code="job_not_finished", field=report_id)

        existing = store.get_advice(report_id)
        if existing is not None:
            response.status_code = 200   # уже есть: повтор идемпотентен
            event("advice_returned", "create_advice", request.state.correlation_id,
                  job_id=report_id)
            return serialize_advice(existing)

        context = build_context(job)
        try:
            raw = agent.advise(context)
            advice = validate_advice(raw, context)
        except (InvalidAdvice, AgentTimedOut) as exc:
            event("advice_rejected", "create_advice", request.state.correlation_id,
                  job_id=report_id, error_code=exc.code)
            raise
        rec = store.save_advice(report_id, advice)
        event("advice_created", "create_advice", request.state.correlation_id,
              job_id=report_id, outcome="ok")
        return serialize_advice(rec)

    @app.get("/reports/{report_id}/advice", response_model=AdviceOut)
    def get_advice(report_id: str, request: Request,
                   store: SqlStore = Depends(get_store)):
        rec = store.get_advice(report_id)
        if rec is None:
            event("advice_rejected", "get_advice", request.state.correlation_id,
                  job_id=report_id, error_code="advice_not_found")
            raise DomainError("предложение ещё не запрошено",
                              code="advice_not_found", field=report_id)
        event("advice_returned", "get_advice", request.state.correlation_id,
              job_id=report_id)
        return serialize_advice(rec)

    @app.post("/reports/{report_id}/advice/decision", response_model=AdviceOut)
    def decide(
        report_id: str,
        body: Decision,
        request: Request,
        store: SqlStore = Depends(get_store),
    ):
        rec = store.get_advice(report_id)
        if rec is None:
            event("advice_rejected", "decide", request.state.correlation_id,
                  job_id=report_id, error_code="advice_not_found")
            raise DomainError("предложения нет, решать нечего",
                              code="advice_not_found", field=report_id)
        if rec.status != "pending":
            if rec.decision_comment == body.comment and \
                    rec.status == ("accepted" if body.choice == "accept" else "rejected"):
                event("advice_returned", "decide", request.state.correlation_id,
                      job_id=report_id)   # повтор того же решения: идемпотентно
                return serialize_advice(rec)
            event("advice_rejected", "decide", request.state.correlation_id,
                  job_id=report_id, error_code="advice_conflict")
            raise DomainError(
                "решение уже зафиксировано, смена выбора или комментария запрещена",
                code="advice_conflict", field=report_id)
        rec = store.save_decision(report_id, body.choice, body.comment)
        event("advice_decided", "decide", request.state.correlation_id,
              job_id=report_id, outcome=body.choice)
        return serialize_advice(rec)

    @app.post("/reports/{report_id}/cancel", response_model=ReportOut)
    def cancel_report(report_id: str, request: Request, store: SqlStore = Depends(get_store)):
        job = store.get(report_id)
        if job is None:
            raise DomainError("отчёт не найден", code="report_not_found", field=report_id)
        request.state.job_id = job.id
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
                source: ReviewsSource | None = None,
                correlation_id: str | None = None) -> None:
    """События фоновой Job связаны с исходным POST, даже в другом потоке."""
    source = source or BuiltInSource()
    correlation_id = correlation_id or uuid.uuid4().hex
    operation = "run_report"
    store = None
    event("job_started", operation, correlation_id, job_id=report_id, outcome="started")
    try:
        store = store_factory()
        job = store.get(report_id)
        if job is None or job.finished:
            event("job_finished", operation, correlation_id, job_id=report_id,
                  outcome="skipped")
            return
        prior_status = job.status
        try:
            reviews, missing_share = source.get_reviews(job.organization_id)
            dispatcher.run(job, reviews, missing_share=missing_share)
        except SourceUnavailable:
            if not job.finished:
                job.transition(JobStatus.FAILED, reason="source_unavailable")
        except Exception:
            # Включает ошибки анализатора и валидации. Не пишем str(exc).
            if not job.finished:
                job.transition(JobStatus.FAILED, reason="error")
        try:
            store.save(job, expected_status=prior_status)
        except ConcurrentUpdate:
            event("job_finished", operation, correlation_id, job_id=report_id,
                  outcome="not_saved", error_code="concurrent_update", level=logging.WARNING)
            return
        # Состояние фиксируем после успешного сохранения, а не до него.
        known_codes = {"source_unavailable", "error", "no_findings", "too_few_reviews",
                       "cancelled_by_client", "restart"}
        code = job.reason if job.reason in known_codes else None
        event("job_finished", operation, correlation_id, job_id=report_id,
              outcome=job.status.value, error_code=code,
              level=logging.WARNING if job.status == JobStatus.FAILED else logging.INFO)
    except Exception:
        # Не утверждаем, что Job сохранена/провалена, если БД недоступна.
        event("job_finished", operation, correlation_id, job_id=report_id,
              outcome="not_confirmed", error_code="storage_error", level=logging.ERROR)
    finally:
        if store is not None:
            store.close()


def create_default_app() -> FastAPI:
    """Фабрика для запуска: база из VERDICT_DB, по умолчанию sqlite:///verdict.db."""
    import os

    configure_runtime_logging()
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
