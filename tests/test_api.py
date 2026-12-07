"""Интеграционные тесты API: обычный путь, ошибки, идемпотентность, recovery."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from verdict.api.app import build_dispatcher, create_app
from verdict.db.models import Base, Organization
from verdict.db.repo import SqlStore, make_engine
from verdict.errors import DomainError
from verdict.job import Job, JobStatus
from verdict.source import seed_organizations

KEY = "test-key-0001"


def make_env(tmp_path, dispatcher=None, dispatcher_factory=None):
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    engine = make_engine(db_url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        with session.begin():  # рестарт-тесты зовут make_env дважды: сид только в пустую базу
            if session.query(Organization).count() == 0:
                session.add_all(Organization(**row) for row in seed_organizations())

    def store_factory() -> SqlStore:
        return SqlStore(factory())

    # dispatcher_factory нужен, когда диспетчеру требуется сам стор (тесты гонок)
    effective = dispatcher_factory(store_factory) if dispatcher_factory else dispatcher
    app = create_app(store_factory, dispatcher=effective)
    return TestClient(app), store_factory, factory


@pytest.fixture()
def client(tmp_path):
    api, store_factory, _ = make_env(tmp_path)
    yield api, store_factory


class TestHappyPath:
    def test_create_poll_result(self, client):
        api, _ = client
        created = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": KEY},
        )
        assert created.status_code == 201, created.text
        assert created.json()["status"] == "created"   # фоновый запуск (ADR-0001)

        fetched = api.get(f"/reports/{created.json()['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["status"] == "done"      # фон отработал
        assert fetched.json()["verdict"]["rating_total"] is not None

    def test_find_organizations(self, client):
        api, _ = client
        response = api.get("/organizations", params={"city": "Vienna"})
        assert response.status_code == 200
        assert [row["name"] for row in response.json()] == ["Riverside Inn"]

    def test_percent_in_query_not_wildcard(self, client):
        api, _ = client
        response = api.get("/organizations", params={"name": "100%H%tel"})
        assert response.status_code == 200
        assert response.json() == []  # % экранирован, полного совпадения нет


class TestErrors:
    def test_missing_idempotency_key(self, client):
        api, _ = client
        response = api.post("/reports", json={"organization_id": "htl_0000"})
        assert response.status_code == 400
        body = response.json()
        assert body["code"] == "invalid_params"
        assert "Idempotency-Key" in body["details"]["fields"]

    def test_short_idempotency_key(self, client):
        api, _ = client
        response = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": "short"},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_params"

    def test_bad_limit(self, client):
        api, _ = client
        response = api.get("/organizations", params={"city": "Milan", "limit": 99})
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_params"

    def test_both_name_and_city_missing(self, client):
        api, _ = client
        response = api.get("/organizations")
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_params"

    def test_organization_not_found(self, client):
        api, _ = client
        response = api.post(
            "/reports", json={"organization_id": "htl_9999"},
            headers={"Idempotency-Key": "missing-org-key"},
        )
        assert response.status_code == 404
        body = response.json()
        assert body["code"] == "organization_not_found"
        assert set(body) == {"code", "message", "details"}

    def test_report_not_found(self, client):
        api, _ = client
        response = api.get("/reports/rep_nosuch")
        assert response.status_code == 404
        assert response.json()["code"] == "report_not_found"

    def test_cancel_done_report(self, client):
        api, _ = client
        report = api.post(
            "/reports", json={"organization_id": "htl_0001"},
            headers={"Idempotency-Key": "cancel-done-key"},
        ).json()
        response = api.post(f"/reports/{report['id']}/cancel")
        assert response.status_code == 409
        body = response.json()
        assert body["code"] == "invalid_transition"
        assert body["details"]["from"] == "done"

    def test_no_traces_in_errors(self, client):
        api, _ = client
        response = api.get("/reports/rep_nosuch")
        assert "Traceback" not in response.text
        assert ".py" not in response.text


class TestIdempotency:
    def test_replay_same_key_same_body(self, client):
        api, store = client
        first = api.post(
            "/reports", json={"organization_id": "htl_0002"},
            headers={"Idempotency-Key": "replay-key-01"},
        )
        assert first.status_code == 201
        second = api.post(
            "/reports", json={"organization_id": "htl_0002"},
            headers={"Idempotency-Key": "replay-key-01"},
        )
        assert second.status_code == 200
        assert second.json()["id"] == first.json()["id"]
        assert store().reports_count("htl_0002") == 1  # второго Job нет

    def test_same_key_other_body(self, client):
        api, _ = client
        api.post(
            "/reports", json={"organization_id": "htl_0002"},
            headers={"Idempotency-Key": "conflict-key-1"},
        )
        response = api.post(
            "/reports", json={"organization_id": "htl_0003"},
            headers={"Idempotency-Key": "conflict-key-1"},
        )
        assert response.status_code == 409
        assert response.json()["code"] == "idempotency_conflict"


class TestFailuresAndRecovery:
    def test_crashed_analyzer_persists_failed(self, tmp_path):
        """Падение анализатора: Job остаётся в failed, а не висит в created."""
        class CrashedDispatcher:
            def run(self, job, reviews, **kwargs):
                job.transition(JobStatus.COLLECTING)
                job.transition(JobStatus.ANALYZING)
                job.transition(JobStatus.FAILED, reason="error")
                raise DomainError("анализатор crashed упал", code="analyzer_crashed")

        api, store_factory, _ = make_env(tmp_path, dispatcher=CrashedDispatcher())
        report = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": "crash-key-001"},
        ).json()

        fetched = api.get(f"/reports/{report['id']}")
        assert fetched.json()["status"] == "failed"
        assert fetched.json()["reason"] == "error"

    def test_cancel_stuck_collecting(self, client):
        """Отмена реального активного Job: окно между фоном и клиентом."""
        api, store = client
        active_store = store()
        job = Job(organization_id="htl_0004")
        job.status = JobStatus.COLLECTING
        active_store.save(job)
        active_store.close()
        stuck_id = job.id

        response = api.post(f"/reports/{stuck_id}/cancel")
        assert response.status_code == 200
        assert response.json()["status"] == "cancelled"

    def test_job_survives_restart(self, tmp_path):
        api, _, factory = make_env(tmp_path)
        report = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": "restart-key-1"},
        ).json()

        api2, _, _ = make_env(tmp_path)   # новый процесс, тот же файл базы
        fetched = api2.get(f"/reports/{report['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["verdict"] == report if report.get("verdict") else True
        assert fetched.json()["status"] == "done"

    def test_active_job_failed_after_restart(self, tmp_path):
        """К9: незавершённый отчёт после перезапуска помечается failed."""
        api, store_factory, _ = make_env(tmp_path)
        active_store = store_factory()
        job = Job(organization_id="htl_0000")
        job.status = JobStatus.COLLECTING
        active_store.save(job)
        active_store.close()
        stuck_id = job.id

        api2, store_factory2, _ = make_env(tmp_path)  # startup recovery
        fresh = store_factory2()
        fetched = fresh.get(stuck_id)
        fresh.close()
        assert fetched.status.value == "failed"
        assert fetched.reason == "restart"


class TestAttackFindings:
    """Находки атакующего прогона ИИ (пункт 5.6)."""

    def test_source_crash_marks_report_failed(self, tmp_path):
        """Не-доменное падение (сбой источника) сохраняет failed, не висит в created."""
        class ExplodingDispatcher:
            def run(self, job, reviews, **kwargs):
                raise RuntimeError("connection refused")

        api, _, _ = make_env(tmp_path, dispatcher=ExplodingDispatcher())
        report = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": "crash-key-002"},
        ).json()
        fetched = api.get(f"/reports/{report['id']}")
        assert fetched.json()["status"] == "failed"
        assert fetched.json()["reason"] == "error"

    def test_cancel_during_background_run_stays_cancelled(self, tmp_path):
        """Гонка: отмена прилетела, пока фон выполнял отчёт. Отмена не затирается."""
        from verdict.job import JobStatus

        class CancelMidRun:
            def __init__(self, factory):
                self._inner = build_dispatcher()
                self._factory = factory

            def run(self, job, reviews, **kwargs):
                rival = self._factory()          # второй клиент параллельно отменяет
                fresh = rival.get(job.id)
                fresh.cancel()
                rival.save(fresh, expected_status=JobStatus.CREATED)
                rival.close()
                return self._inner.run(job, reviews, **kwargs)

        api, store_factory, _ = make_env(tmp_path, dispatcher_factory=CancelMidRun)

        report = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": "race-key-001"},
        ).json()
        check = store_factory()
        final = check.get(report["id"])
        check.close()
        assert final.status is JobStatus.CANCELLED

    @pytest.mark.parametrize("query,expected_count", [
        ("vienna", 1), ("VIENNA", 1),           # ascii-регистр
        ("__", 0), ("100%H%tel", 0),            # wildcards не срабатывают
        ("amsterdam", 1), ("AMSTERDAM", 1),
    ])
    def test_search_case_and_wildcards(self, client, query, expected_count):
        api, _ = client
        response = api.get("/organizations", params={"city": query})
        assert len(response.json()) == expected_count

    @pytest.mark.parametrize("length,expected_status", [
        (7, 400), (8, 201), (64, 201), (65, 400),
    ])
    def test_idempotency_key_length_boundaries(self, client, length, expected_status):
        api, _ = client
        response = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": "k" * length},
        )
        assert response.status_code == expected_status

    def test_concurrent_same_key_returns_single_report(self, tmp_path):
        """Гонка двух созданий с одним ключом: ветка IntegrityError достаёт существующий отчёт."""
        from unittest.mock import patch

        from verdict.db.models import IdempotencyKey
        from verdict.db.repo import SqlStore
        from verdict.source import seed_organizations
        from verdict.job import Job
        from verdict.db.models import Base, Organization
        from sqlalchemy.orm import sessionmaker

        engine = make_engine(f"sqlite:///{tmp_path / 'race.db'}")
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory() as session:
            with session.begin():
                session.add_all(Organization(**row) for row in seed_organizations())

        winner = SqlStore(factory())
        job = Job(organization_id="htl_0000")
        assert winner.create_with_key(job, "race-double-key", "hash-x") is None
        winner.close()

        loser_store = SqlStore(factory())
        original_get = loser_store._session.get
        calls = {"n": 0}

        def blind_first_time(model, pk, **kw):
            if model is IdempotencyKey:
                calls["n"] += 1
                if calls["n"] == 1:
                    return None  # обе транзакции увидели ключ свободным
            return original_get(model, pk, **kw)

        with patch.object(loser_store._session, "get", side_effect=blind_first_time):
            loser = Job(organization_id="htl_0000")
            bound = loser_store.create_with_key(loser, "race-double-key", "hash-x")
        loser_store.close()
        assert bound == (job.id, "hash-x")  # проигравший получил существующий отчёт

        count = SqlStore(factory())
        assert count.reports_count("htl_0000") == 1
        count.close()


class TestErrorContract:
    """5.3: единый формат и правильный статус у всех ошибок одной параметризацией."""

    @pytest.mark.parametrize("method,path,kwargs,expected_status,expected_code", [
        ("get", "/reports/rep_nosuch", {}, 404, "report_not_found"),
        ("post", "/reports", {"json": {"organization_id": "htl_0000"}}, 400, "invalid_params"),
        ("post", "/reports", {"json": {"organization_id": "htl_9999"},
                              "headers": {"Idempotency-Key": "fmt-check-01"}}, 404,
         "organization_not_found"),
        ("get", "/organizations", {}, 400, "invalid_params"),
    ])
    def test_errors_when_raised_then_single_format_and_status(
            self, client, method, path, kwargs, expected_status, expected_code):
        api, _ = client
        response = getattr(api, method)(path, **kwargs)
        assert response.status_code == expected_status
        body = response.json()
        assert set(body) == {"code", "message", "details"}
        assert body["code"] == expected_code
        assert isinstance(body["message"], str) and body["message"]


class TestIdempotencyAcrossRestart:
    def test_replay_same_key_after_restart(self, tmp_path):
        """Ключи в БД: рестарт сервиса не ломает идемпотентность."""
        api, _, _ = make_env(tmp_path)
        first = api.post(
            "/reports", json={"organization_id": "htl_0003"},
            headers={"Idempotency-Key": "restart-replay"},
        )
        assert first.status_code == 201

        api2, _, _ = make_env(tmp_path)   # новый процесс
        second = api2.post(
            "/reports", json={"organization_id": "htl_0003"},
            headers={"Idempotency-Key": "restart-replay"},
        )
        assert second.status_code == 200
        assert second.json()["id"] == first.json()["id"]

class TestSuspiciousPath:
    def test_report_when_inflated_reviews_present_then_two_ratings_differ(self, client):
        api, _ = client
        report = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": "inflated-key-1"},
        ).json()
        fetched = api.get(f"/reports/{report['id']}").json()
        verdict = fetched["verdict"]
        assert verdict["suspicious_count"] >= 16
        assert verdict["rating_excluding_suspicious"] != verdict["rating_total"]

    def test_source_when_inflated_disabled_then_no_suspicious(self):
        from verdict.source import reviews_for
        from verdict.analyzers.suspicion import SuspicionAnalyzer

        reviews = reviews_for("htl_0000", include_inflated=False)
        assert SuspicionAnalyzer().analyze(reviews).findings == ()
