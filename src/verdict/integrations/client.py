"""Адаптер внешнего источника отзывов (практика 6, ADR-0001).

Контракт операции GET /organizations/{id}/reviews?page=N:
- 200 с заголовком X-Source-Version: 1 и телом
  {"page": N, "total_pages": T, "reviews": [Review, ...]}; Review несёт
  external_id, positive_part, negative_part, author_score (int 1..10),
  days_since (int >= 0)
- таймаут, 5xx и 429: страница потерянная после ограниченных повторов
- остальные 4xx: клиентская ошибка, повтора нет
- нарушение заголовка или структуры тела: страница потерянная сразу,
  повтор не поможет

Потеря части страниц не роняет отчёт: клиент возвращает долю потерь,
конвейер завершает Job в partial. Полный отказ поднимает
SourceUnavailable.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from ..analyzer import Review
from ..errors import DomainError

REQUIRED_HEADER = "X-Source-Version"
REQUIRED_HEADER_VALUE = "1"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class SourceUnavailable(DomainError):
    """Источник недоступен целиком: Job завершается failed."""
    code = "source_unavailable"


@dataclass(frozen=True)
class SourcePage:
    number: int
    total_pages: int
    reviews: list[Review]


def parse_page(payload: bytes) -> SourcePage:
    """Разбор тела страницы с проверкой контракта содержимого.

    Бросает ValueError при любом нарушении: не-JSON, не словарь,
    отсутствующие поля, неверные типы, пустой external_id.
    """
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"тело не JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("тело не объект")
    page, total, reviews = data.get("page"), data.get("total_pages"), data.get("reviews")
    if not isinstance(page, int) or page < 1:
        raise ValueError("page неверен")
    if not isinstance(total, int) or total < 1:
        raise ValueError("total_pages неверен")
    if not isinstance(reviews, list):
        raise ValueError("reviews не список")

    parsed: list[Review] = []
    for item in reviews:
        if not isinstance(item, dict):
            raise ValueError("отзыв не объект")
        missing_fields = {"external_id", "positive_part", "negative_part",
                          "author_score", "days_since"} - item.keys()
        if missing_fields:
            raise ValueError(f"в отзыве нет полей: {sorted(missing_fields)}")
        if not isinstance(item["external_id"], str) or not item["external_id"].strip():
            raise ValueError("external_id пуст")
        if not isinstance(item["positive_part"], str) or not isinstance(item["negative_part"], str):
            raise ValueError("части отзыва не строки")
        if not isinstance(item["author_score"], int) or isinstance(item["author_score"], bool) \
                or not 1 <= item["author_score"] <= 10:
            raise ValueError("author_score вне 1..10")
        if not isinstance(item["days_since"], int) or isinstance(item["days_since"], bool) \
                or item["days_since"] < 0:
            raise ValueError("days_since отрицателен")
        parsed.append(Review(
            external_id=item["external_id"],
            positive_part=item["positive_part"],
            negative_part=item["negative_part"],
            author_score=item["author_score"],
            days_since=item["days_since"],
        ))
    return SourcePage(number=page, total_pages=total, reviews=parsed)


class ReviewSourceClient:
    """HTTP-клиент источника с таймаутом, бюджетом и повторами.

    transport и sleep/clock внедряются для тестов: fake источника
    живёт на httpx.MockTransport, детерминирован и не ходит в сеть.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 1.5,
        max_retries: int = 3,
        total_budget: float = 5.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = httpx.Client(base_url=base_url, timeout=timeout, transport=transport)
        self._max_retries = max(1, max_retries)
        self._total_budget = total_budget
        self._sleep = sleep
        self._clock = clock
        self.last_attempts: dict[int, int] = {}  # для тестов и диагностики

    MAX_PROBE_PAGES = 100  # потолок опроса при враждебном источнике

    def get_reviews(self, organization_id: str) -> tuple[list[Review], float]:
        """Все страницы организации и доля потерянных, от 0 до 1.

        Потерянная страница не сообщает total_pages, поэтому опрашиваем
        дальше: любая успешная страница раскрывает границу. Потолок
        MAX_PROBE_PAGES страхует от источника, который теряет всё.
        """
        collected: list[list[Review]] = []
        lost = 0
        total_pages: int | None = None
        page_no = 1
        while page_no <= (total_pages or self.MAX_PROBE_PAGES):
            page = self._fetch_page(organization_id, page_no)
            if page is None:
                lost += 1
                if not collected and lost >= 3:
                    # три запроса подряд без единой успешной страницы:
                    # источник лежит целиком, опрос дальше бессмыслен
                    raise SourceUnavailable(
                        f"источник недоступен: {lost} страниц {organization_id} "
                        "подряд не получены")
            else:
                total_pages = page.total_pages if total_pages is None \
                    else max(total_pages, page.total_pages)
                collected.append(page.reviews)
            page_no += 1

        if not collected or total_pages is None:
            raise SourceUnavailable(
                f"источник недоступен: ни одна страница {organization_id} не получена")
        missing = lost / (len(collected) + lost)
        reviews = [review for chunk in collected for review in chunk]
        return reviews, round(missing, 2)

    def close(self) -> None:
        self._client.close()

    def _fetch_page(self, organization_id: str, page: int) -> SourcePage | None:
        started = self._clock()
        attempts = 0
        while True:
            attempts += 1
            self.last_attempts[page] = attempts
            try:
                response = self._client.get(
                    f"/organizations/{organization_id}/reviews", params={"page": page})
            except httpx.TimeoutException:
                retryable = True
            else:
                if response.status_code == 200 \
                        and response.headers.get(REQUIRED_HEADER) == REQUIRED_HEADER_VALUE:
                    try:
                        return parse_page(response.content)
                    except ValueError:
                        return None  # контракт содержимого нарушен: повтор не поможет
                retryable = response.status_code in RETRYABLE_STATUS

            within_budget = self._clock() - started < self._total_budget
            if retryable and attempts < self._max_retries and within_budget:
                self._sleep(0.2 * attempts)
                continue
            return None
