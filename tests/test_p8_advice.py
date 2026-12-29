"""Тесты практики 8: агент предлагает, оператор решает.

Таблица 8.5 полностью. Все сценарии независимы: каждый получает свой
отчёт через собственную сессию БД. «Одновременные» запросы сымитированы
двумя последовательными вызовами ручек: инвариант одного предложения
держит первичный ключ advices.report_id (см. план, риски).
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from verdict.advice import AgentTimedOut, AdviceAgent
from verdict.api.app import create_app
from verdict.db.models import Base, Organization
from verdict.db.repo import SqlStore, make_engine
from verdict.errors import DomainError
from verdict.job import Job, JobStatus
from verdict.source import reviews_for, seed_organizations


def make_env(tmp_path, agent=None):
    engine = make_engine(f"sqlite:///{tmp_path / 'p8.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        with session.begin():
            if session.query(Organization).count() == 0:
                session.add_all(Organization(**row) for row in seed_organizations())

    def store_factory() -> SqlStore:
        return SqlStore(factory())

    app = create_app(store_factory, agent=agent or AdviceAgent())
    return TestClient(app), store_factory, factory


def make_finished_job(client_factory, status: str, *, org_id="htl_0000") -> str:
    """Готовый отчёт в заданном конечном состоянии."""
    from verdict.db.repo import SqlStore

    store = client_factory()
    job = Job(organization_id=org_id)
    if status == "done":
        job.transition(JobStatus.COLLECTING)
        job.transition(JobStatus.ANALYZING)
        job.verdict = {"rating_total": 3.5, "suspicious_count": 0}
        job.transition(JobStatus.DONE)
    elif status == "partial":
        job.transition(JobStatus.COLLECTING)
        job.transition(JobStatus.ANALYZING)
        job.verdict = {"missing_share": 0.3, "suspicious_count": 0}
        job.transition(JobStatus.PARTIAL)
    elif status == "insufficient":
        job.transition(JobStatus.COLLECTING)
        job.verdict = {"reviews_count": 5}
        job.transition(JobStatus.INSUFFICIENT)
    elif status == "failed":
        job.transition(JobStatus.FAILED, reason="error")
    store.save(job)
    store.close()
    return job.id


class TestHappyPath:
    def test_success_and_failure_jobs_both_get_advice(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        done_id = make_finished_job(sf, "done")
        failed_id = make_finished_job(sf, "failed")

        for report_id in (done_id, failed_id):
            response = api.post(f"/reports/{report_id}/advice")
            assert response.status_code == 201, response.text
            body = response.json()
            assert body["status"] == "pending"
            assert body["confidence"] >= 0
            assert len(body["evidence"]) >= 1

        assert api.post(f"/reports/{done_id}/advice").json()["action"] \
            == "accept_verdict"
        assert api.post(f"/reports/{failed_id}/advice").json()["action"] \
            == "inspect_logs"

    def test_accept_on_one_and_reject_on_another(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        first = make_finished_job(sf, "done")
        second = make_finished_job(sf, "failed")
        assert api.post(f"/reports/{first}/advice").status_code == 201
        assert api.post(f"/reports/{second}/advice").status_code == 201

        accepted = api.post(f"/reports/{first}/advice/decision",
                            json={"choice": "accept",
                                  "comment": "Сверю с журналом перед публикацией"})
        assert accepted.status_code == 200
        assert accepted.json()["status"] == "accepted"

        rejected = api.post(f"/reports/{second}/advice/decision",
                            json={"choice": "reject",
                                  "comment": "Разберу руками, совет не подходит"})
        assert rejected.json()["status"] == "rejected"


class TestGuardRails:
    def test_active_job_rejected_before_agent_called(self, tmp_path):
        agent = AdviceAgent()
        api, sf, _ = make_env(tmp_path, agent=agent)
        store = sf()
        job = Job(organization_id="htl_0000")
        job.transition(JobStatus.COLLECTING)
        store.save(job)
        store.close()

        response = api.post(f"/reports/{job.id}/advice")

        assert response.status_code == 409
        assert response.json()["code"] == "job_not_finished"
        assert agent.calls == 0            # агент не дёргался

    def test_unknown_id_gives_404(self, tmp_path):
        api, _, _ = make_env(tmp_path)
        assert api.post("/reports/rep_nosuch/advice").json()["code"] \
            == "report_not_found"


class TestSingleProposal:
    def test_repeat_analysis_returns_same_advice(self, tmp_path):
        agent = AdviceAgent()
        api, sf, _ = make_env(tmp_path, agent=agent)
        job_id = make_finished_job(sf, "done")

        first = api.post(f"/reports/{job_id}/advice")
        second = api.post(f"/reports/{job_id}/advice")

        assert first.status_code == 201
        assert second.status_code == 200     # уже есть, агента не вызывали
        assert second.json()["report_id"] == job_id
        assert second.json()["action"] == first.json()["action"]
        assert agent.calls == 1          # второго вызова агента не было

    def test_get_advice_persists_after_restart(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        job_id = make_finished_job(sf, "done")
        api.post(f"/reports/{job_id}/advice")
        api.post(f"/reports/{job_id}/advice/decision",
                 json={"choice": "accept", "comment": "Принято после проверки"})

        api2, _, _ = make_env(tmp_path)      # перезапуск приложения
        fetched = api2.get(f"/reports/{job_id}/advice")

        assert fetched.status_code == 200
        assert fetched.json()["status"] == "accepted"
        assert fetched.json()["decision_comment"] == "Принято после проверки"
        assert fetched.json()["decided_at"] is not None


class TestDecisionSemantics:
    def test_decision_before_advice_rejected(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        job_id = make_finished_job(sf, "done")

        response = api.post(f"/reports/{job_id}/advice/decision",
                            json={"choice": "accept", "comment": "ещё нет совета"})
        assert response.status_code == 409
        assert response.json()["code"] == "advice_not_found"

    def test_lost_response_repeat_same_decision_idempotent(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        job_id = make_finished_job(sf, "done")
        assert api.post(f"/reports/{job_id}/advice").status_code == 201

        first = api.post(f"/reports/{job_id}/advice/decision",
                         json={"choice": "accept", "comment": "Согласен"})
        # ответ «потерян» — клиент повторил тот же запрос
        repeat = api.post(f"/reports/{job_id}/advice/decision",
                          json={"choice": "accept", "comment": "Согласен"})

        assert repeat.status_code == 200
        assert repeat.json()["status"] == "accepted"
        assert repeat.json()["decided_at"] == first.json()["decided_at"]

    def test_opposite_decision_conflicts(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        job_id = make_finished_job(sf, "done")
        api.post(f"/reports/{job_id}/advice")

        first = api.post(f"/reports/{job_id}/advice/decision",
                         json={"choice": "accept", "comment": "Первый оператор"})
        assert first.status_code == 200

        # второй оператор пытается отклонить — конфликт
        second = api.post(f"/reports/{job_id}/advice/decision",
                          json={"choice": "reject", "comment": "Второй оператор"})
        assert second.status_code == 409
        assert second.json()["code"] == "advice_conflict"

        # при чтении виден победивший вариант
        assert api.get(f"/reports/{job_id}/advice").json()["decision_comment"] \
            == "Первый оператор"

    def test_comment_change_after_decision_conflicts(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        job_id = make_finished_job(sf, "done")
        api.post(f"/reports/{job_id}/advice")
        api.post(f"/reports/{job_id}/advice/decision",
                 json={"choice": "accept", "comment": "Первоначальный"})

        changed = api.post(f"/reports/{job_id}/advice/decision",
                           json={"choice": "accept", "comment": "Другой текст"})
        assert changed.status_code == 409
        assert changed.json()["code"] == "advice_conflict"

    def test_empty_comment_rejected(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        job_id = make_finished_job(sf, "done")
        api.post(f"/reports/{job_id}/advice")

        response = api.post(f"/reports/{job_id}/advice/decision",
                            json={"choice": "accept", "comment": ""})
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_params"


class TestAgentFailures:
    @pytest.mark.parametrize("behavior,expected_code", [
        ("unknown_action", "invalid_advice"),
        ("empty_reason", "invalid_advice"),
        ("confidence_high", "invalid_advice"),
        ("made_up_fact", "invalid_advice"),
        ("auto_confirm", "invalid_advice"),
        ("garbage", "invalid_advice"),
    ])
    def test_bad_agent_responses_leave_no_advice(self, tmp_path, behavior,
                                                 expected_code):
        agent = AdviceAgent(behavior=behavior)
        api, sf, _ = make_env(tmp_path, agent=agent)
        job_id = make_finished_job(sf, "done")

        response = api.post(f"/reports/{job_id}/advice")

        assert response.status_code in (502, 400)
        assert response.json()["code"] == expected_code

        # предложения нет, исходный результат доступен для ручного разбора
        got = api.get(f"/reports/{job_id}/advice")
        assert got.status_code == 409
        assert got.json()["code"] == "advice_not_found"
        report = api.get(f"/reports/{job_id}")
        assert report.json()["status"] == "done"

    def test_timeout_leaves_no_advice_then_recovers(self, tmp_path):
        # агент зависает (таймаут поднимается сразу), 504, предложения нет
        api, sf, _ = make_env(tmp_path, agent=AdviceAgent(timeout=0.0))
        job_id = make_finished_job(sf, "done")

        response = api.post(f"/reports/{job_id}/advice")
        assert response.status_code in (502, 504)
        assert api.get(f"/reports/{job_id}/advice").json()["code"] == "advice_not_found"

        # после устранения сбоя (новый агент) корректный ответ сохраняется
        api2, sf2, _ = make_env(tmp_path, agent=AdviceAgent())
        recovered = api2.post(f"/reports/{job_id}/advice")
        assert recovered.status_code == 201
        assert recovered.json()["action"] == "accept_verdict"

    def test_recovery_after_invalid_advice(self, tmp_path):
        agent = AdviceAgent(behavior="confidence_high")
        api, sf, _ = make_env(tmp_path, agent=agent)
        job_id = make_finished_job(sf, "done")
        assert api.post(f"/reports/{job_id}/advice").status_code >= 400

        # агент починился, анализ можно запросить снова
        api2, sf2, _ = make_env(tmp_path, agent=AdviceAgent())
        ok = api2.post(f"/reports/{job_id}/advice")
        assert ok.status_code == 201
        assert api2.get(f"/reports/{job_id}/advice").json()["status"] == "pending"


class TestJobUntouched:
    def test_advice_and_decision_do_not_mutate_job(self, tmp_path):
        api, sf, _ = make_env(tmp_path)
        job_id = make_finished_job(sf, "done")
        before = api.get(f"/reports/{job_id}").json()

        api.post(f"/reports/{job_id}/advice")
        api.post(f"/reports/{job_id}/advice/decision",
                 json={"choice": "accept", "comment": "Ok"})

        after = api.get(f"/reports/{job_id}").json()
        assert after == before           # статус, вердикт и результат целы

    def test_advice_does_not_recreate_or_rerun(self, tmp_path):
        api, sf, factory = make_env(tmp_path)
        job_id = make_finished_job(sf, "done")

        store = sf()
        count_before = store.reports_count("htl_0000")
        store.close()

        api.post(f"/reports/{job_id}/advice")
        api.post(f"/reports/{job_id}/advice/decision",
                 json={"choice": "accept", "comment": "Проверил"})

        store = sf()
        count_after = store.reports_count("htl_0000")
        store.close()
        assert count_before == count_after   # внешних операций не добавилось
