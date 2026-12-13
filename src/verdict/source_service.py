"""Сервис-источник отзывов: HTTP-обёртка над встроенными данными.

Это «внешняя зависимость» проекта из ADR-0001: основной сервис ходит
в неё за отзывами через ReviewSourceClient. Контракт описан в докстринге
адаптера (integrations/client.py).

Режимы отказа для демонстрации деградации задаются переменной окружения
VERDICT_SOURCE_MODE: ok | timeout | server_error | garbage | bad_header |
bad_content. Управляемый fake для автотестов живёт в
tests/test_integration_source.py на httpx.MockTransport и в сеть не ходит.
"""
from __future__ import annotations

import math
import os
import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from .integrations.client import REQUIRED_HEADER, REQUIRED_HEADER_VALUE
from .source import reviews_for, seed_organizations

PAGE_SIZE = 20
MODE_TIMEOUT_SECONDS = 30.0


def create_source_app(mode: str | None = None) -> FastAPI:
    app = FastAPI(title="Вердикт, источник отзывов")
    failure_mode = mode or os.environ.get("VERDICT_SOURCE_MODE", "ok")

    @app.get("/organizations")
    def organizations():
        return seed_organizations()

    @app.get("/organizations/{organization_id}/reviews")
    def reviews(organization_id: str, page: int = 1):
        all_reviews = reviews_for(organization_id)
        total_pages = max(1, math.ceil(len(all_reviews) / PAGE_SIZE))
        chunk = all_reviews[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]

        if failure_mode == "timeout":
            time.sleep(MODE_TIMEOUT_SECONDS)  # имитация зависшего ответа
        if failure_mode == "server_error":
            return JSONResponse({}, status_code=500)
        if failure_mode == "garbage":
            return Response("not-json{{", status_code=200,
                            headers={REQUIRED_HEADER: REQUIRED_HEADER_VALUE})
        if failure_mode == "bad_header":
            # тело валидное, обязательного заголовка нет: нарушение контракта
            return JSONResponse(_body(page, total_pages, chunk))
        if failure_mode == "bad_content":
            # контракт ломается на любой странице, включая пустую:
            # тип total_pages нарушен, у отзывов неверный author_score
            return JSONResponse(
                {"page": page, "total_pages": "много",
                 "reviews": [{"author_score": "очень хорошо"} if r else r
                             for r in [dict(x.__dict__) for x in chunk][:1]]},
                headers={REQUIRED_HEADER: REQUIRED_HEADER_VALUE})

        return JSONResponse(_body(page, total_pages, chunk),
                            headers={REQUIRED_HEADER: REQUIRED_HEADER_VALUE})

    def _body(page: int, total_pages: int, chunk) -> dict:
        return {
            "page": page,
            "total_pages": total_pages,
            "reviews": [r if isinstance(r, dict) else dict(r.__dict__) for r in chunk],
        }

    return app
