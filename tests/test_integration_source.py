"""Тесты внешней интеграции (практика 6): адаптер источника отзывов.

Fake источника построен на httpx.MockTransport: детерминирован,
в сеть не ходит, сценарии задаются по страницам. Настоящий сервис
(source_service) проверяется через ASGI-транспорт: fake и реальный
сервис взаимозаменяемы по контракту.
"""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from verdict.analyzer import Review
from verdict.api.app import create_app
from verdict.db.models import Base, Organization
from verdict.db.repo import SqlStore, make_engine
from verdict.integrations.client import (
    REQUIRED_HEADER, ReviewSourceClient, SourceUnavailable,
)
from verdict.source import seed_organizations
from verdict.source_service import create_source_app

GOOD_HEADER = {REQUIRED_HEADER: "1"}


def good_review(n: int) -> dict:
    return {
        "external_id": f"r{n}",
        "positive_part": f"Отличный завтрак номер {n}",
        "negative_part": "",
        "author_score": 8,
        "days_since": 30,
    }


class FakeReviewsSource:
    """Управляемый fake (6.6): per-page сценарии и счётчик попыток."""

    def __init__(self, script: dict[int, list[str]] | None = None,
                 pages_total: int = 3, per_page: int = 20) -> None:
        self.script = {page: list(actions) for page, actions in (script or {}).items()}
        self.pages_total = pages_total
        self.per_page = per_page
        self.attempts: dict[int, int] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        self.attempts[page] = self.attempts.get(page, 0) + 1
        actions = self.script.get(page, [])
        action = actions.pop(0) if actions else "ok"

        beyond_end = page > self.pages_total
        body = {
            "page": page,
            "total_pages": self.pages_total,
            "reviews": [] if beyond_end
            else [good_review(page * 100 + i) for i in range(self.per_page)],
        }
        if action == "timeout":
            raise httpx.ReadTimeout("зависший ответ")
        if action == "500":
            return httpx.Response(500)
        if action == "400":
            return httpx.Response(400)
        if action == "garbage":
            return httpx.Response(200, content=b"not-json{", headers=GOOD_HEADER)
        if action == "bad_header":
            return httpx.Response(200, json=body)  # обязательного заголовка нет
        if action == "wrong_page":
            body["page"] = 1
        if action == "bad_content":
            broken = dict(body)
            broken["reviews"] = [dict(good_review(page * 100), author_score="высокая")]
            return httpx.Response(200, json=broken, headers=GOOD_HEADER)
        return httpx.Response(200, json=body, headers=GOOD_HEADER)

    def client(self, **kwargs) -> ReviewSourceClient:
        defaults = dict(
            base_url="http://fake.local",  # адрес зависимости подменён (6.1)
            transport=httpx.MockTransport(self.handler),
            sleep=lambda _s: None,  # без реальных пауз
        )
        defaults.update(kwargs)
        return ReviewSourceClient(**defaults)


class TestAdapterHappyPath:
    """6.1: адаптер, подменяемый адрес, успешный вызов."""

    def test_client_when_all_pages_ok_then_all_reviews_and_no_loss(self):
        fake = FakeReviewsSource()
        client = fake.client()

        reviews, missing = client.get_reviews("htl_0000")

        assert len(reviews) == 60
        assert missing == 0.0
        assert fake.attempts == {1: 1, 2: 1, 3: 1}


class TestResponseContract:
    """6.2: статус и обязательные заголовки по контракту."""

    def test_client_when_header_missing_then_page_lost(self):
        fake = FakeReviewsSource(script={2: ["bad_header"]})

        reviews, missing = fake.client().get_reviews("htl_0000")

        assert len(reviews) == 40
        assert missing == pytest.approx(1 / 3, abs=0.01)

    def test_client_when_body_not_json_then_page_lost(self):
        fake = FakeReviewsSource(script={1: ["garbage"]})

        _, missing = fake.client().get_reviews("htl_0000")

        assert missing == pytest.approx(1 / 3, abs=0.01)


class TestContentContract:
    """6.3: допустимые статус и заголовки, ошибочные данные внутри."""

    def test_client_when_content_broken_then_page_lost_not_success(self):
        fake = FakeReviewsSource(script={3: ["bad_content"]})

        reviews, missing = fake.client().get_reviews("htl_0000")

        assert len(reviews) == 40          # страница отброшена целиком
        assert missing == pytest.approx(1 / 3, abs=0.01)


class TestTimeout:
    """6.4: таймаут попытки и общий предел ожидания."""

    def test_client_when_page_hangs_then_attempts_capped_and_page_lost(self):
        fake = FakeReviewsSource(script={1: ["timeout"] * 10})

        _, missing = fake.client().get_reviews("htl_0000")

        assert fake.attempts[1] == 3       # предел повторов
        assert missing == pytest.approx(1 / 3, abs=0.01)

    def test_client_when_budget_exhausted_then_no_more_attempts(self):
        fake = FakeReviewsSource(script={1: ["timeout"] * 10})
        now = [0.0]

        def handler(request):
            now[0] += 5.0
            return fake.handler(request)

        client = fake.client(
            clock=lambda: now[0], transport=httpx.MockTransport(handler),
            total_budget=5.0,
        )
        with pytest.raises(SourceUnavailable):
            client.get_reviews("htl_0000")
        assert fake.attempts == {1: 1}  # ни повторов, ни следующих страниц

    def test_client_when_all_pages_hang_then_source_unavailable(self):
        fake = FakeReviewsSource(script={p: ["timeout"] * 10 for p in range(1, 6)})

        with pytest.raises(SourceUnavailable) as exc_info:
            fake.client().get_reviews("htl_0000")

        assert exc_info.value.code == "source_unavailable"


class TestRetries:
    """6.5: временный сбой повторяется, клиентская ошибка нет."""

    def test_client_when_temporary_500_then_retry_succeeds(self):
        fake = FakeReviewsSource(script={2: ["500", "ok"]})

        reviews, missing = fake.client().get_reviews("htl_0000")

        assert fake.attempts[2] == 2
        assert missing == 0.0
        assert len(reviews) == 60

    def test_client_when_client_error_then_no_retry(self):
        fake = FakeReviewsSource(script={2: ["400", "ok", "ok"]})

        _, missing = fake.client().get_reviews("htl_0000")

        assert fake.attempts[2] == 1       # повтора не было
        assert missing == pytest.approx(1 / 3, abs=0.01)


def real_service_transport(app) -> httpx.MockTransport:
    """Настоящий сервис за синхронным транспортом: ASGITransport в нашем
    httpx асинхронный, поэтому гоняем сервис через его TestClient."""
    service = TestClient(app)
    keep_headers = (REQUIRED_HEADER.lower(), "content-type")

    def handler(request: httpx.Request) -> httpx.Response:
        response = service.get(request.url.path, params=dict(request.url.params))
        headers = {k: v for k, v in response.headers.items()
                   if k.lower() in keep_headers}
        return httpx.Response(response.status_code, content=response.content,
                              headers=headers)

    return httpx.MockTransport(handler)


class TestRealServiceContract:
    """6.6: настоящий сервис-источник взаимозаменяем с fake."""

    def test_client_against_real_service_via_asgi(self):
        transport = real_service_transport(create_source_app())
        client = ReviewSourceClient("http://source", transport=transport,
                                    sleep=lambda _s: None)

        reviews, missing = client.get_reviews("htl_0000")

        assert missing == 0.0
        assert len(reviews) == len(set(r.external_id for r in reviews)) > 0

    def test_service_failure_modes_break_contract_detectably(self):
        for mode in ("bad_header", "garbage", "bad_content"):
            transport = real_service_transport(create_source_app(mode))
            client = ReviewSourceClient("http://source", transport=transport,
                                        sleep=lambda _s: None)
            with pytest.raises(SourceUnavailable):
                client.get_reviews("htl_0000")  # все страницы в режиме отказа


class FailingSource:
    def get_reviews(self, organization_id: str) -> tuple[list[Review], float]:
        raise SourceUnavailable("источник недоступен")


class PartialSource:
    def get_reviews(self, organization_id: str) -> tuple[list[Review], float]:
        from verdict.source import reviews_for
        return reviews_for(organization_id)[:20], 0.34


class TestApiWithExternalSource:
    """Интеграция с приложением: отказ и деградация источника."""

    @pytest.fixture()
    def env(self, tmp_path):
        engine = make_engine(f"sqlite:///{tmp_path / 'p6.db'}")
        Base.metadata.create_all(engine)
        from sqlalchemy.orm import sessionmaker
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory() as session:
            with session.begin():
                session.add_all(Organization(**row) for row in seed_organizations())

        def store_factory() -> SqlStore:
            return SqlStore(factory())

        return store_factory

    def test_report_when_source_unavailable_then_failed(self, env):
        app = create_app(env, source=FailingSource())
        with TestClient(app) as api:
            report = api.post(
                "/reports", json={"organization_id": "htl_0000"},
                headers={"Idempotency-Key": "p6-source-dead"},
            ).json()
            fetched = api.get(f"/reports/{report['id']}")
        assert fetched.json()["status"] == "failed"
        assert fetched.json()["reason"] == "source_unavailable"

    def test_report_when_pages_lost_then_partial_with_missing_share(self, env):
        app = create_app(env, source=PartialSource())
        with TestClient(app) as api:
            report = api.post(
                "/reports", json={"organization_id": "htl_0000"},
                headers={"Idempotency-Key": "p6-source-partial"},
            ).json()
            fetched = api.get(f"/reports/{report['id']}")
        assert fetched.json()["status"] == "partial"
        assert fetched.json()["verdict"]["missing_share"] == 0.34


class TestP6Regression:
    def test_budget_is_shared_by_all_pages(self):
        fake = FakeReviewsSource()
        now = [0.0]
        timeouts = []

        def handler(request):
            timeout = request.extensions["timeout"]["read"]
            timeouts.append(timeout)
            if timeout < 1.4:
                now[0] += timeout
                # MockTransport сам не применяет таймауты — моделируем их.
                fake.attempts[3] = fake.attempts.get(3, 0) + 1
                raise httpx.ReadTimeout("slow response", request=request)
            now[0] += 1.4
            return fake.handler(request)

        client = fake.client(
            transport=httpx.MockTransport(handler), clock=lambda: now[0],
            total_budget=3.0, timeout=1.5,
        )
        reviews, missing = client.get_reviews("htl_0000")
        assert now[0] == pytest.approx(3.0)
        assert timeouts == pytest.approx([1.5, 1.5, 0.2])
        assert len(reviews) == 40
        assert missing == pytest.approx(1 / 3, abs=0.01)
        assert fake.attempts == {1: 1, 2: 1, 3: 1}

    def test_no_retry_if_pause_does_not_fit(self):
        fake = FakeReviewsSource(script={2: ["500", "ok"]})
        now = [0.0]
        sleeps = []

        def handler(request):
            now[0] += 0.4 if int(request.url.params["page"]) == 1 else 0.5
            return fake.handler(request)

        def sleep(delay):
            sleeps.append(delay)
            now[0] += delay

        client = fake.client(
            transport=httpx.MockTransport(handler), clock=lambda: now[0],
            sleep=sleep, total_budget=1.0,
        )
        reviews, missing = client.get_reviews("htl_0000")
        assert sleeps == []
        # Третья страница может быть запрошена только с остатком бюджета;
        # fake здесь игнорирует таймаут, поэтому поздний ответ должен отброситься.
        assert fake.attempts[2] == 1
        assert len(reviews) == 20
        assert missing == pytest.approx(2 / 3, abs=0.01)

    def test_wrong_page_is_not_accepted(self):
        fake = FakeReviewsSource(script={2: ["wrong_page"]})
        reviews, missing = fake.client().get_reviews("htl_0000")
        assert len(reviews) == 40
        assert missing == pytest.approx(1 / 3, abs=0.01)
        assert fake.attempts[2] == 1

    def test_connection_error_counts_as_lost_pages(self):
        def handler(request):
            raise httpx.ConnectError("source down", request=request)

        client = ReviewSourceClient(
            "http://fake.local", transport=httpx.MockTransport(handler),
            sleep=lambda _: None,
        )
        with pytest.raises(SourceUnavailable):
            client.get_reviews("htl_0000")
        assert client.last_attempts == {1: 3, 2: 3, 3: 3}
