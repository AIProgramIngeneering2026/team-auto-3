"""Dispatcher: ведёт Job по состояниям и запускает анализаторы.

Конвейер нормализует и проверяет вход сам (контракт tool-contract.md),
поэтому анализатор получает валидные Review с вырезанными служебными
строками. Падение любого шага анализа переводит Job в failed, зависаний
в промежуточных состояниях ядро не допускает. Конкретных анализаторов
Dispatcher не знает: берёт из Registry по имени.
"""
from __future__ import annotations

from .analyzer import AnalyzerResult, Review
from .composer import VerdictComposer
from .errors import AnalyzerCrashed, InvalidParams
from .job import Job, JobStatus
from .registry import AnalyzerRegistry

MIN_REVIEWS = 20


class Dispatcher:
    def __init__(self, registry: AnalyzerRegistry, composer: VerdictComposer | None = None) -> None:
        if not registry.names():
            raise InvalidParams("в Registry нет ни одного анализатора", field="analyzers")
        self._registry = registry
        self._composer = composer or VerdictComposer()

    def run(self, job: Job, reviews: list[Review], *, missing_share: float = 0.0) -> Job:
        """Обычный путь: created -> collecting -> analyzing -> done.

        missing_share > 0 означает, что часть страниц источника не пришла,
        но отзывов хватает: вердикт строится на собранном, Job завершается
        в partial. З1 держится таблицей переходов: повторный run по тому же
        Job получает invalid_transition, второго прохода не бывает.
        """
        self._validate(reviews, missing_share)
        reviews = [self._normalize(review) for review in reviews]

        job.transition(JobStatus.COLLECTING)

        if len(reviews) < MIN_REVIEWS:
            job.verdict = {"reviews_count": len(reviews)}
            job.transition(JobStatus.INSUFFICIENT, reason="too_few_reviews")
            return job

        job.transition(JobStatus.ANALYZING)
        results, crashed = self._run_analyzers(reviews)
        if crashed is not None:
            job.transition(JobStatus.FAILED, reason="error")
            raise crashed

        findings_total = sum(len(result.findings) for result in results)
        if findings_total == 0:
            job.transition(JobStatus.FAILED, reason="no_findings")
            return job

        try:
            verdict = self._composer.compose(results)
        except Exception as exc:
            job.transition(JobStatus.FAILED, reason="error")
            raise AnalyzerCrashed("композер упал", field="composer") from exc
        skipped_total = sum(len(result.skipped) for result in results)
        verdict = {**verdict, "skipped_count": skipped_total}

        if missing_share > 0:
            verdict = {**verdict, "missing_share": round(missing_share, 2)}
            job.verdict = verdict
            job.transition(JobStatus.PARTIAL)
        else:
            job.verdict = verdict
            job.transition(JobStatus.DONE)
        return job

    def _run_analyzers(self, reviews: list[Review]) -> tuple[list[AnalyzerResult], Exception | None]:
        """Все анализаторы подряд; падение любого откатывает работу в failed."""
        results: list[AnalyzerResult] = []
        name = "<нет>"
        try:
            for name in self._registry.names():
                analyzer = self._registry.get(name)
                results.append(analyzer.analyze(reviews))
        except Exception as exc:
            return [], AnalyzerCrashed(f"анализатор {name} упал", field=name)
        return results, None

    @staticmethod
    def _normalize(review: Review) -> Review:
        positive, negative = review.normalized_parts()
        if positive == review.positive_part and negative == review.negative_part:
            return review
        return Review(
            external_id=review.external_id,
            positive_part=positive,
            negative_part=negative,
            author_score=review.author_score,
            days_since=review.days_since,
        )

    @staticmethod
    def _validate(reviews: list[Review], missing_share: float) -> None:
        if not 0.0 <= missing_share < 1.0:
            raise InvalidParams(
                f"missing_share={missing_share}, ожидается 0..1",
                field="missing_share",
            )
        seen_ids: set[str] = set()
        for review in reviews:
            if review.external_id in seen_ids:
                raise InvalidParams(
                    f"повтор external_id={review.external_id}",
                    field="external_id",
                )
            seen_ids.add(review.external_id)
            if not review.external_id.strip():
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
