"""Job отчёта по организации: состояния и проверка переходов.

Таблица переходов из docs/requirements.md:
    created     -> collecting | failed | cancelled
    collecting  -> analyzing | insufficient | failed | cancelled
    analyzing   -> done | partial | failed | cancelled

Остальные состояния конечные. Правило перехода живёт здесь, в Job,
а не в вызывающем коде: любая попытка выйти за таблицу получает InvalidTransition.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from .errors import InvalidTransition


class JobStatus(str, Enum):
    CREATED = "created"
    COLLECTING = "collecting"
    ANALYZING = "analyzing"
    DONE = "done"
    PARTIAL = "partial"
    INSUFFICIENT = "insufficient"
    FAILED = "failed"
    CANCELLED = "cancelled"


TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.CREATED: frozenset({JobStatus.COLLECTING, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.COLLECTING: frozenset({JobStatus.ANALYZING, JobStatus.INSUFFICIENT, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.ANALYZING: frozenset({JobStatus.DONE, JobStatus.PARTIAL, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.DONE: frozenset(),
    JobStatus.PARTIAL: frozenset(),
    JobStatus.INSUFFICIENT: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}

ACTIVE_STATES = frozenset({JobStatus.CREATED, JobStatus.COLLECTING, JobStatus.ANALYZING})


@dataclass(frozen=True)
class Transition:
    at: datetime
    from_status: JobStatus
    to_status: JobStatus
    reason: str | None = None


@dataclass
class Job:
    organization_id: str
    id: str = field(default_factory=lambda: f"rep_{uuid.uuid4().hex[:10]}")
    status: JobStatus = JobStatus.CREATED
    reason: str | None = None
    verdict: dict | None = None
    history: list[Transition] = field(default_factory=list)

    def transition(self, to: JobStatus, *, reason: str | None = None) -> None:
        if to not in TRANSITIONS[self.status]:
            raise InvalidTransition(
                f"переход {self.status.value} -> {to.value} не разрешён",
                from_state=self.status.value, to_state=to.value,
            )
        self.history.append(Transition(
            at=datetime.now(timezone.utc),
            from_status=self.status,
            to_status=to,
            reason=reason,
        ))
        self.status = to
        if reason is not None:
            self.reason = reason

    def cancel(self) -> None:
        self.transition(JobStatus.CANCELLED, reason="cancelled_by_client")

    def recover(self) -> bool:
        """После перезапуска сервера незавершённый Job помечается failed (К9).

        Возвращает True, если Job был активен и помечен.
        """
        if self.status not in ACTIVE_STATES:
            return False
        self.transition(JobStatus.FAILED, reason="restart")
        return True

    @property
    def finished(self) -> bool:
        return self.status not in ACTIVE_STATES
