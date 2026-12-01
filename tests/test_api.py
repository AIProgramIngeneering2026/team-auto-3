"""Интеграционные тесты API: обычный путь, ошибки, идемпотентность, recovery."""
from __future__ import annotations

import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from verdict.api.app import create_app, build_dispatcher
from verdict.db.models import Base, Organization
from verdict.db.repo import SqlStore, make_engine
from verdict.source import seed_organizations

KEY = "test-key-0001"


@pytest.fixture()
def client(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    engine = make_engine(db_url)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        with session.begin():
            session.add_all(Organization(**row) for row in seed_organizations())
        store = SqlStore(session)
        app = create_app(store)
        with TestClient(app, root_path="") as test_client:
            yield test_client, store


class TestHappyPath:
    def test_create_get_result(self, client):
        api, _ = client
        response = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": KEY},
        )
        assert response.status_code == 201, response.text
        report = response.json()
        assert report["status"] == "done"
        assert report["verdict"]["rating_total"] is not None

        fetched = api.get(f"/reports/{report['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["status"] == "done"
        assert fetched.json()["verdict"] == report["verdict"]

    def test_find_organizations(self, client):
        api, _ = client
        response = api.get("/organizations", params={"city": "Vienna"})
        assert response.status_code == 200
        assert [row["name"] for row in response.json()] == ["Riverside Inn"]


class TestErrors:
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

    def test_missing_idempotency_key(self, client):
        api, _ = client
        response = api.post("/reports", json={"organization_id": "htl_0000"})
        assert response.status_code == 422  # FastAPI: обязательный заголовок
        assert "traceback" not in response.text

    def test_short_idempotency_key(self, client):
        api, _ = client
        response = api.post(
            "/reports", json={"organization_id": "htl_0000"},
            headers={"Idempotency-Key": "short"},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_params"
        assert response.json()["details"]["field"] == "Idempotency-Key"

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

    def test_report_not_found(self, client):
        api, _ = client
        response = api.get("/reports/rep_nosuch")
        assert response.status_code == 404
        assert response.json()["code"] == "report_not_found"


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

        assert store.reports_count("htl_0002") == 1  # второго Job нет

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


class TestPersistenceAndRecovery:
    def test_job_survives_restart(self, tmp_path):
        from sqlalchemy.orm import sessionmaker

        db_url = f"sqlite:///{tmp_path / 'restart.db'}"
        engine = make_engine(db_url)
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False)

        with factory() as session:
            with session.begin():
                session.add_all(Organization(**row) for row in seed_organizations())
            app = create_app(SqlStore(session))
            with TestClient(app, root_path="") as api:
                response = api.post(
                    "/reports", json={"organization_id": "htl_0000"},
                    headers={"Idempotency-Key": "restart-key-1"},
                )
                assert response.status_code == 201, response.text
                report = response.json()

        with factory() as session:  # новый процесс, новая сессия
            app = create_app(SqlStore(session))
            with TestClient(app, root_path="") as api:
                fetched = api.get(f"/reports/{report['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["verdict"] == report["verdict"]

    def test_active_job_failed_after_restart(self, tmp_path):
        """К9: незавершённый отчёт после перезапуска помечается failed."""
        from sqlalchemy.orm import sessionmaker

        from verdict.job import Job, JobStatus

        db_url = f"sqlite:///{tmp_path / 'recover.db'}"
        engine = make_engine(db_url)
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False)

        with factory() as session:
            with session.begin():
                session.add_all(Organization(**row) for row in seed_organizations())
            store = SqlStore(session)
            job = Job(organization_id="htl_0000")
            job.status = JobStatus.COLLECTING
            store.save(job)
            stuck_id = job.id

        with factory() as session:
            create_app(SqlStore(session))  # startup recovery
            fetched = SqlStore(session).get(stuck_id)
        assert fetched.status.value == "failed"
        assert fetched.reason == "restart"
