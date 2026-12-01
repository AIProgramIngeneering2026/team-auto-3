"""Единый формат ошибок API: {code, message, details}.

Статусы по смыслу: ошибка клиента 4xx, сбой сервиса 5xx. Никаких трасс,
путей и SQL наружу: неизвестное исключение становится internal_error
без деталей.
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ..errors import DomainError

STATUS_BY_CODE = {
    "invalid_params": 400,
    "unknown_analyzer": 400,
    "organization_not_found": 404,
    "report_not_found": 404,
    "invalid_transition": 409,
    "idempotency_conflict": 409,
    "too_few_reviews": 409,
    "internal_error": 500,
}


def error_response(code: str, message: str, details: dict | None = None,
                   status: int | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status or STATUS_BY_CODE.get(code, 500),
        content={"code": code, "message": message, "details": details or {}},
    )


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def domain_error(_request: Request, exc: DomainError):
        details: dict = {}
        if exc.field:
            details["field"] = exc.field
        if exc.from_state:
            details["from"] = exc.from_state
        if exc.to_state:
            details["to"] = exc.to_state
        return error_response(exc.code, str(exc), details)

    @app.exception_handler(Exception)
    async def unknown_error(_request: Request, _exc: Exception):
        return error_response("internal_error", "внутренняя ошибка сервиса")
