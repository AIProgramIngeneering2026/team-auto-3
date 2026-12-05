"""Тесты Job: таблица переходов и злодейства З1-З6 из практики."""
import pytest

from verdict.errors import InvalidTransition
from verdict.job import ACTIVE_STATES, TRANSITIONS, Job, JobStatus


def make_job() -> Job:
    return Job(organization_id="htl_0204")



class TestTransitionMatrix:
    """5.2: вся таблица переходов одной параметризацией, включая запрещённые."""

    # ожидание скопировано из docs/requirements.md, а не из кода:
    # тест ловит и неверную таблицу в Job, и сломанный guard
    EXPECTED = {
        JobStatus.CREATED: {JobStatus.COLLECTING, JobStatus.FAILED, JobStatus.CANCELLED},
        JobStatus.COLLECTING: {JobStatus.ANALYZING, JobStatus.INSUFFICIENT, JobStatus.FAILED, JobStatus.CANCELLED},
        JobStatus.ANALYZING: {JobStatus.DONE, JobStatus.PARTIAL, JobStatus.FAILED, JobStatus.CANCELLED},
        JobStatus.DONE: set(), JobStatus.PARTIAL: set(), JobStatus.INSUFFICIENT: set(),
        JobStatus.FAILED: set(), JobStatus.CANCELLED: set(),
    }

    @pytest.mark.parametrize("from_status", list(JobStatus))
    @pytest.mark.parametrize("to_status", list(JobStatus))
    def test_table_when_transition_attempted_then_matches_requirements(self, from_status, to_status):
        job = make_job()
        job.status = from_status
        allowed = to_status in self.EXPECTED[from_status]
        if allowed:
            job.transition(to_status)
            assert job.status is to_status
        else:
            with pytest.raises(InvalidTransition):
                job.transition(to_status)
            assert job.status is from_status


class TestHappyPath:
    def test_job_when_happy_path_then_reaches_done(self):
        job = make_job()
        job.transition(JobStatus.COLLECTING)
        job.transition(JobStatus.ANALYZING)
        job.transition(JobStatus.DONE)
        assert job.status is JobStatus.DONE
        assert [t.to_status for t in job.history] == [
            JobStatus.COLLECTING, JobStatus.ANALYZING, JobStatus.DONE,
        ]

    def test_history_when_transition_with_reason_then_reason_kept(self):
        job = make_job()
        job.transition(JobStatus.FAILED, reason="restart")
        assert job.history[0].reason == "restart"
        assert job.reason == "restart"

    def test_terminal_states_when_finished_then_no_exits(self):
        for status in (JobStatus.DONE, JobStatus.PARTIAL, JobStatus.INSUFFICIENT,
                       JobStatus.FAILED, JobStatus.CANCELLED):
            assert TRANSITIONS[status] == frozenset()


class TestSabotage:
    """Каждое злодействе с пары: таблица его не пропускает."""

    def test_job_when_work_already_running_then_second_start_rejected(self):
        """З1 Двойная работа: в одном Job не бывает двух проходов работы."""
        job = make_job()
        job.transition(JobStatus.COLLECTING)
        job.transition(JobStatus.ANALYZING)
        # повторный "запуск" работы: analyzing -> collecting не разрешён
        with pytest.raises(InvalidTransition):
            job.transition(JobStatus.COLLECTING)
        assert job.status is JobStatus.ANALYZING

    def test_job_when_server_restarted_then_active_marked_failed(self):
        """З2 Вечная работа: после перезапуска активный Job помечается failed."""
        job = make_job()
        job.transition(JobStatus.COLLECTING)
        assert job.recover() is True
        assert job.status is JobStatus.FAILED
        assert job.reason == "restart"

    def test_job_when_recover_from_any_active_state_then_failed(self):
        for status in ACTIVE_STATES:
            job = make_job()
            while job.status is not status:
                job.transition(
                    JobStatus.ANALYZING if job.status is JobStatus.COLLECTING
                    else JobStatus.COLLECTING
                )
            assert job.recover() is True

    def test_job_when_cancelled_then_terminal_forbidden(self):
        """З3 Отменённое стало готовым: finish из cancelled отклоняется."""
        job = make_job()
        job.cancel()
        for target in (JobStatus.DONE, JobStatus.PARTIAL, JobStatus.ANALYZING):
            with pytest.raises(InvalidTransition):
                job.transition(target)
        assert job.status is JobStatus.CANCELLED

    def test_job_when_failed_then_done_forbidden(self):
        """З4 Два итога: из failed нельзя попасть в done."""
        job = make_job()
        job.transition(JobStatus.FAILED, reason="error")
        with pytest.raises(InvalidTransition):
            job.transition(JobStatus.DONE)
        assert job.status is JobStatus.FAILED

    def test_job_when_skipping_analyzing_then_done_forbidden(self):
        """З5 Успех без работы: done достижим только из analyzing."""
        job = make_job()
        with pytest.raises(InvalidTransition):
            job.transition(JobStatus.DONE)  # сразу из created
        job.transition(JobStatus.COLLECTING)
        with pytest.raises(InvalidTransition):
            job.transition(JobStatus.DONE)  # из collecting, минуя analyzing
        assert job.status is JobStatus.COLLECTING

    def test_job_when_done_then_rerun_forbidden_and_recover_ignored(self):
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
    def test_cancel_when_from_active_state_then_allowed(self, path):
        job = make_job()
        for status in path:
            job.transition(status)
        assert job.status is JobStatus.CANCELLED

    def test_cancel_when_already_cancelled_then_invalid_transition(self):
        job = make_job()
        job.cancel()
        with pytest.raises(InvalidTransition):
            job.cancel()
