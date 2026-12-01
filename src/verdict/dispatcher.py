"""Dispatcher: ведёт Job по состояниям и запускает анализаторы.

Конвейер проверяет и нормализует вход сам (контракт tool-contract.md),
поэтому анализатор получает валидные Review. Падение анализатора
означает баг и переводит Job в failed. Конкретных анализаторов
Dispatcher не знает: берёт из Registry по имени.
"""
from __future__ import annotations

from .analyzer import AnalyzerResult, Review
from .composer import VerdictComposer
from .errors import InvalidParams
from .job import Job, JobStatus
from .registry import AnalyzerRegistry

MIN_REVIEWS = 20


class Dispatcher:
    def __init__(self, registry: AnalyzerRegistry, composer: VerdictComposer | None = None) -> None:
        self._registry = registry
        self._composer = composer or VerdictComposer()

    def run(self, job: Job, reviews: list[Review], *, missing_share: float = 0.0) -> Job:
        """Обычный путь: created -> collecting -> analyzing -> done.

        missing_share > 0 означает, что часть страниц источника не пришла,
        но отзывов хватает: вердикт строится на собранном, Job завершается
        в partial. З1 держится таблицей переходов: повторный run по тому же
        Job получает invalid_transition, второго прохода не бывает.
        """
        self._validate(reviews)

        job.transition(JobStatus.COLLECTING)

        if len(reviews) < MIN_REVIEWS:
            job.transition(JobStatus.INSUFFICIENT, reason="too_few_reviews")
            return job

        job.transition(JobStatus.ANALYZING)

        results: list[AnalyzerResult] = []
        name = "<нет>"
        try:
            for name in self._registry.names():
                analyzer = self._registry.get(name)
                results.append(analyzer.analyze(reviews))
        except Exception as exc:
            job.transition(JobStatus.FAILED, reason="error")
            raise RuntimeError(f"анализатор {name} упал, это баг") from exc

        verdict = self._composer.compose(results)
        if missing_share > 0:
            verdict = {**verdict, "missing_share": round(missing_share, 2)}
            job.verdict = verdict
            job.transition(JobStatus.PARTIAL)
        else:
            job.verdict = verdict
            job.transition(JobStatus.DONE)
        return job

    def _validate(self, reviews: list[Review]) -> None:
        for review in reviews:
            if not review.external_id:
                raise InvalidParams("пустой идентификатор отзыва", field="external_id")
            if not 1 <= review.author_score <= 10:
                raise InvalidParams(
                    f"author_score={review.author_score}, ожидается 1..10",
                    field="author_score",
                )
            if review.days_since < 0:
                raise InvalidParams(
                    f"days_since={review.days_since}, ожидается >= 0",
                    field="days_since",
                )
