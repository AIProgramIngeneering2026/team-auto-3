"""P7: создать Job через API на SQLite, перенести в PostgreSQL, прочитать через API.

Запуск внутри app-контейнера, только на пустой демонстрационной БД.
"""
import json
import os
import tempfile
from pathlib import Path

import httpx
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from verdict.api.app import create_app
from verdict.db.models import IdempotencyKey, ReportTransition
from verdict.db.repo import SqlStore, make_engine
from verdict.db.transfer import transfer_sqlite


def main():
    target_url = os.environ["VERDICT_DB"]
    key = "p7-demo-migration-001"
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "old.db"
        old_url = f"sqlite:///{path}"
        os.environ["VERDICT_DB"] = old_url
        try:
            command.upgrade(Config("alembic.ini"), "head")
        finally:
            os.environ["VERDICT_DB"] = target_url
        engine = make_engine(old_url)
        sessions = sessionmaker(engine, expire_on_commit=False)
        try:
            with TestClient(create_app(lambda: SqlStore(sessions()))) as api:
                created = api.post("/reports", json={"organization_id": "htl_0000"},
                                   headers={"Idempotency-Key": key})
                assert created.status_code == 201
                job_id = created.json()["id"]
                before = api.get(f"/reports/{job_id}").json()
                assert before["status"] == "done", before
            with sessions() as session:
                old_history = session.scalars(
                    select(ReportTransition.to_status)
                    .where(ReportTransition.report_id == job_id)
                    .order_by(ReportTransition.id)
                ).all()
        finally:
            engine.dispose()
        counts = transfer_sqlite(path, target_url)

    # Читаем через уже запущенное приложение, соединённое с PostgreSQL.
    with httpx.Client(base_url="http://127.0.0.1:8080", timeout=10) as api:
        response = api.get(f"/reports/{job_id}")
        response.raise_for_status()
        assert response.json() == before
        replay = api.post("/reports", json={"organization_id": "htl_0000"},
                          headers={"Idempotency-Key": key})
        assert replay.status_code == 200 and replay.json()["id"] == job_id
        # Ещё одна Job проверяет автоинкремент после переноса явных ID.
        new_report = api.post("/reports", json={"organization_id": "htl_0000"},
                              headers={"Idempotency-Key": "p7-demo-new-after-migration"})
        assert new_report.status_code == 201
        import time
        for _ in range(40):
            status = api.get(f"/reports/{new_report.json()['id']}").json()["status"]
            if status not in {"created", "collecting", "analyzing"}:
                break
            time.sleep(0.25)
        assert status == "done", status

    target = make_engine(target_url)
    try:
        with sessionmaker(target)() as session:
            new_history = session.scalars(
                select(ReportTransition.to_status)
                .where(ReportTransition.report_id == job_id)
                .order_by(ReportTransition.id)
            ).all()
            assert new_history == old_history
            assert session.get(IdempotencyKey, key).report_id == job_id
    finally:
        target.dispose()
    print(json.dumps({"job_id": job_id, "before": before["status"],
                      "after": response.json()["status"], "history": list(new_history),
                      "same_verdict": True, "same_id_on_retry": True,
                      "new_job_after_migration": status, "copied": counts}))


if __name__ == "__main__":
    main()
