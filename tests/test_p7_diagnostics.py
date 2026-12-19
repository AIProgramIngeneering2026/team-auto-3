"""P7: реальные события API, отказ fake-источника, готовность и перенос данных."""
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from verdict.api.app import create_app
from verdict.db.models import Base, IdempotencyKey, Organization, ReportTransition
from verdict.db.repo import SqlStore, make_engine
from verdict.db.transfer import copy_rows
from verdict.integrations.client import ReviewSourceClient
from verdict.source import seed_organizations
from verdict.observability import LOGGER_NAME


def create_store(engine):
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as session:
        session.add_all(Organization(**row) for row in seed_organizations())
    return sessions


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'p7.db'}")
    sessions = create_store(engine)
    try:
        yield sessions
    finally:
        engine.dispose()


def records(caplog):
    return [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == LOGGER_NAME]


def test_job_events_correlate_create_background_and_read(env, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    secret = "ARTIFICIAL_SECRET_92c2b9f1"
    app = create_app(lambda: SqlStore(env()))
    with TestClient(app) as api:
        created = api.post("/reports", json={"organization_id": "htl_0000"},
                           headers={"Idempotency-Key": secret, "Authorization": secret,
                                    "X-Correlation-ID": secret})
        assert created.status_code == 201
        job_id = created.json()["id"]
        first = created.headers["X-Correlation-ID"]
        fetched = api.get(f"/reports/{job_id}", headers={"Authorization": secret})
        second = fetched.headers["X-Correlation-ID"]
        assert fetched.json()["status"] == "done"
        assert len(first) == len(second) == 32
        assert first != second and first != secret and second != secret

    events = records(caplog)
    for name in ("job_created", "job_started", "job_finished"):
        matches = [e for e in events if e["event"] == name]
        assert len(matches) == 1
        e = matches[0]
        assert e["correlation_id"] == first and e["job_id"] == job_id
        assert e["timestamp"] and e["level"] and e["operation"]
    outcomes = [e["outcome"] for e in events if e["event"] == "job_finished"]
    assert outcomes == ["done"]
    requests = [e for e in events if e["event"] == "request_completed"]
    assert {e["correlation_id"] for e in requests} == {first, second}
    assert all(e["job_id"] == job_id for e in requests)
    assert secret not in caplog.text


def test_source_failure_logged_without_secrets(env, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    secret = "SOURCE_SECRET_DO_NOT_LOG"
    attempts = []

    def fake(request):
        attempts.append(int(request.url.params["page"]))
        return httpx.Response(500, text=secret)

    source = ReviewSourceClient("http://fake.local", transport=httpx.MockTransport(fake),
                                sleep=lambda _: None)
    try:
        with TestClient(create_app(lambda: SqlStore(env()), source=source)) as api:
            created = api.post("/reports", json={"organization_id": "htl_0000"},
                               headers={"Idempotency-Key": secret})
            assert created.status_code == 201
            job_id = created.json()["id"]
            correlation_id = created.headers["X-Correlation-ID"]
            fetched = api.get(f"/reports/{job_id}")
            assert fetched.json()["status"] == "failed"
            assert fetched.json()["reason"] == "source_unavailable"
        events = records(caplog)
        end = next(e for e in events if e["event"] == "job_finished")
        assert end["job_id"] == job_id and end["correlation_id"] == correlation_id
        assert end["outcome"] == "failed" and end["error_code"] == "source_unavailable"
        assert end["level"] == "WARNING"
        assert attempts == [1, 1, 1, 2, 2, 2, 3, 3, 3]
        assert secret not in caplog.text
        print("P7_SOURCE_FAILURE", json.dumps({
            "events": [e for e in events if e["correlation_id"] == correlation_id],
            "fake_http_status": 500, "calls": len(attempts),
            "job_status": fetched.json()["status"],
            "job_reason": fetched.json()["reason"],
        }))
    finally:
        source.close()


def test_unexpected_error_does_not_log_exception_text(env, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    secret = "ARTIFICIAL_EXCEPTION_SECRET"

    class BrokenSource:
        def get_reviews(self, _organization_id):
            raise RuntimeError(secret)

    with TestClient(create_app(lambda: SqlStore(env()), source=BrokenSource())) as api:
        created = api.post("/reports", json={"organization_id": "htl_0000"},
                           headers={"Idempotency-Key": "safe-demo-key"})
        fetched = api.get(f"/reports/{created.json()['id']}")
    assert fetched.json()["status"] == "failed"
    assert fetched.json()["reason"] == "error"
    assert secret not in caplog.text


def test_liveness_independent_and_readiness_recovers(env):
    # Unit/integration check of behavior: the Compose demo separately stops
    # a real PostgreSQL server and checks the same app process.
    available = True

    def factory():
        if not available:
            raise OSError("database unavailable")
        return SqlStore(env())

    with TestClient(create_app(factory)) as api:
        assert api.get("/health/ready").json() == {"status": "ready"}
        available = False
        assert api.get("/health/ready").status_code == 503
        assert api.get("/health/live").json() == {"status": "alive"}
        available = True
        assert api.get("/health/ready").status_code == 200


def test_copy_preserves_job_history_and_idempotency(env, tmp_path):
    # Test the copying logic independently of an external server.
    # This is not a substitute for scripts/p7_demo.py on PostgreSQL.
    original_engine = env.kw["bind"]
    target_engine = make_engine(f"sqlite:///{tmp_path / 'copy.db'}")
    target = create_store(target_engine)
    key = "p7-transfer-test"
    try:
        with TestClient(create_app(lambda: SqlStore(env()))) as api:
            post = api.post("/reports", json={"organization_id": "htl_0000"},
                            headers={"Idempotency-Key": key})
            job_id = post.json()["id"]
            original = api.get(f"/reports/{job_id}").json()
        copied = copy_rows(original_engine, target_engine)
        assert copied["reports"] == copied["idempotency_keys"] == 1
        assert copied["report_transitions"] == 3
        with TestClient(create_app(lambda: SqlStore(target()))) as api:
            assert api.get(f"/reports/{job_id}").json() == original
            replay = api.post("/reports", json={"organization_id": "htl_0000"},
                              headers={"Idempotency-Key": key})
            assert replay.status_code == 200 and replay.json()["id"] == job_id
        with target() as session:
            assert session.get(IdempotencyKey, key).report_id == job_id
            statuses = session.scalars(select(ReportTransition.to_status)
                                       .order_by(ReportTransition.id)).all()
            assert statuses == ["collecting", "analyzing", "done"]
        with pytest.raises(ValueError, match="не пуста"):
            copy_rows(original_engine, target_engine)
    finally:
        target_engine.dispose()
