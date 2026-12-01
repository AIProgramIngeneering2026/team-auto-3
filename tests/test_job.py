"""Тесты Job: таблица переходов и злодейства З1-З6 из практики."""
import pytest

from verdict.errors import InvalidTransition
from verdict.job import ACTIVE_STATES, TRANSITIONS, Job, JobStatus


def make_job() -> Job:
    return Job(organization_id="htl_0204")


class TestHappyPath:
    def test_created_to_done(self):
        job = make_job()
        job.transition(JobStatus.COLLECTING)
        job.transition(JobStatus.ANALYZING)
        job.transition(JobStatus.DONE)
        assert job.status is JobStatus.DONE
        assert [t.to_status for t in job.history] == [
            JobStatus.COLLECTING, JobStatus.ANALYZING, JobStatus.DONE,
        ]

    def test_history_keeps_reason(self):
        job = make_job()
        job.transition(JobStatus.FAILED, reason="restart")
        assert job.history[0].reason == "restart"
        assert job.reason == "restart"

    def test_terminal_states_have_no_exits(self):
        for status in (JobStatus.DONE, JobStatus.PARTIAL, JobStatus.INSUFFICIENT,
                       JobStatus.FAILED, JobStatus.CANCELLED):
            assert TRANSITIONS[status] == frozenset()


class TestSabotage:
    """Каждое злодействе с пары: таблица его не пропускает."""

    def test_z1_no_second_run(self):
        """З1 Двойная работа: в одном Job не бывает двух проходов работы."""
        job = make_job()
        job.transition(JobStatus.COLLECTING)
        job.transition(JobStatus.ANALYZING)
        # повторный "запуск" работы: analyzing -> collecting не разрешён
        with pytest.raises(InvalidTransition):
            job.transition(JobStatus.COLLECTING)
        assert job.status is JobStatus.ANALYZING

    def test_z2_no_eternal_work(self):
        """З2 Вечная работа: после перезапуска активный Job помечается failed."""
        job = make_job()
        job.transition(JobStatus.COLLECTING)
        assert job.recover() is True
        assert job.status is JobStatus.FAILED
        assert job.reason == "restart"

    def test_z2_recover_each_active_state(self):
        for status in ACTIVE_STATES:
            job = make_job()
            while job.status is not status:
                job.transition(
                    JobStatus.ANALYZING if job.status is JobStatus.COLLECTING
                    else JobStatus.COLLECTING
                )
            assert job.recover() is True

    def test_z3_cancelled_never_done(self):
        """З3 Отменённое стало готовым: finish из cancelled отклоняется."""
        job = make_job()
        job.cancel()
        for target in (JobStatus.DONE, JobStatus.PARTIAL, JobStatus.ANALYZING):
            with pytest.raises(InvalidTransition):
                job.transition(target)
        assert job.status is JobStatus.CANCELLED

    def test_z4_failed_never_done(self):
        """З4 Два итога: из failed нельзя попасть в done."""
        job = make_job()
        job.transition(JobStatus.FAILED, reason="error")
        with pytest.raises(InvalidTransition):
            job.transition(JobStatus.DONE)
        assert job.status is JobStatus.FAILED

    def test_z5_no_done_without_work(self):
        """З5 Успех без работы: done достижим только из analyzing."""
        job = make_job()
        with pytest.raises(InvalidTransition):
            job.transition(JobStatus.DONE)  # сразу из created
        job.transition(JobStatus.COLLECTING)
        with pytest.raises(InvalidTransition):
            job.transition(JobStatus.DONE)  # из collecting, минуя analyzing
        assert job.status is JobStatus.COLLECTING

    def test_z6_no_rerun_of_done(self):
        """З6 Повтор успешного: готовый Job снова в работу не идёт."""
        job = make_job()
        job.transition(JobStatus.COLLECTING)
        job.transition(JobStatus.ANALYZING)
        job.transition(JobStatus.DONE)
        for target in (JobStatus.COLLECTING, JobStatus.ANALYZING, JobStatus.PARTIAL):
            with pytest.raises(InvalidTransition):
                job.transition(target)
        assert job.status is JobStatus.DONE
        assert job.recover() is False  # К9: готовый Job рестарт не трогает


class TestCancelFromActiveStates:
    @pytest.mark.parametrize("path", [
        [JobStatus.CANCELLED],
        [JobStatus.COLLECTING, JobStatus.CANCELLED],
        [JobStatus.COLLECTING, JobStatus.ANALYZING, JobStatus.CANCELLED],
    ])
    def test_cancel_allowed_from_active(self, path):
        job = make_job()
        for status in path:
            job.transition(status)
        assert job.status is JobStatus.CANCELLED

    def test_double_cancel_rejected(self):
        job = make_job()
        job.cancel()
        with pytest.raises(InvalidTransition):
            job.cancel()
