"""Тесты Dispatcher, Registry и контракта анализаторов."""
import pytest

from verdict.analyzers.sentiment import SentimentAnalyzer
from verdict.analyzers.suspicion import SuspicionAnalyzer
from verdict.analyzer import AnalyzerResult, Finding, Review
from verdict.dispatcher import Dispatcher, MIN_REVIEWS
from verdict.errors import (
    AnalyzerAlreadyRegistered, AnalyzerCrashed, InvalidParams, InvalidTransition, UnknownAnalyzer,
)
from verdict.job import Job, JobStatus
from verdict.registry import AnalyzerRegistry


def stub_scorer(text: str) -> int:
    bad_words = ("ужас", "гряз", "дорого", "плохо", "bad", "dirty")
    good_words = ("супер", "отличн", "чисто", "вкусн", "great", "super")
    lowered = text.lower()
    if any(w in lowered for w in bad_words):
        return 1
    if any(w in lowered for w in good_words):
        return 5
    return 3


def make_reviews(count: int = MIN_REVIEWS, **overrides) -> list[Review]:
    reviews = []
    for i in range(count):
        params = dict(
            external_id=f"r{i}",
            positive_part=f"Отличный завтрак номер {i}, всё чисто",
            negative_part=f"Плохой wifi в комнате {i}",
            author_score=7,
            days_since=30,
        )
        params.update(overrides)
        reviews.append(Review(**params))
    return reviews


def make_dispatcher() -> Dispatcher:
    registry = AnalyzerRegistry()
    registry.register(SuspicionAnalyzer())
    registry.register(SentimentAnalyzer(scorer=stub_scorer))
    return Dispatcher(registry)


class TestDispatcherHappyPath:
    def test_dispatcher_when_enough_reviews_then_done_with_verdict(self):
        job = Job(organization_id="htl_0204")
        dispatcher = make_dispatcher()
        result = dispatcher.run(job, make_reviews())

        assert result.status is JobStatus.DONE
        assert result.verdict["rating_total"] == 3.0
        assert result.verdict["suspicious_count"] == 0
        assert [t.to_status for t in job.history] == [
            JobStatus.COLLECTING, JobStatus.ANALYZING, JobStatus.DONE,
        ]

    def test_dispatcher_when_missing_share_then_partial(self):
        job = Job(organization_id="htl_0204")
        result = make_dispatcher().run(job, make_reviews(), missing_share=0.2)

        assert result.status is JobStatus.PARTIAL
        assert result.verdict["missing_share"] == 0.2

    def test_dispatcher_when_few_reviews_then_insufficient_with_count(self):
        job = Job(organization_id="htl_0204")
        result = make_dispatcher().run(job, make_reviews(MIN_REVIEWS - 1))

        assert result.status is JobStatus.INSUFFICIENT
        assert result.reason == "too_few_reviews"
        assert result.verdict == {"reviews_count": MIN_REVIEWS - 1}


class TestDispatcherErrors:
    def test_dispatcher_when_second_run_then_invalid_transition(self):
        """З1: повторный запуск того же Job отклоняется ядром."""
        job = Job(organization_id="htl_0204")
        dispatcher = make_dispatcher()
        dispatcher.run(job, make_reviews())
        with pytest.raises(InvalidTransition):
            dispatcher.run(job, make_reviews())

    def test_unknown_analyzer(self):
        registry = AnalyzerRegistry()
        with pytest.raises(UnknownAnalyzer) as exc_info:
            registry.get("no_such_analyzer")
        assert exc_info.value.code == "unknown_analyzer"
        assert exc_info.value.field == "analyzers"

    @pytest.mark.parametrize("field, overrides", [
        ("author_score", {"author_score": 11}),
        ("author_score", {"author_score": 0}),
        ("days_since", {"days_since": -1}),
        ("external_id", {"external_id": ""}),
    ])
    def test_dispatcher_when_bad_field_then_invalid_params_with_field_name(self, field, overrides):
        job = Job(organization_id="htl_0204")
        reviews = make_reviews()
        # Review неизменяемый: пересобираем первый отзыв с неверным полем
        broken = Review(**{**vars(reviews[0]), **overrides})
        with pytest.raises(InvalidParams) as exc_info:
            make_dispatcher().run(job, [broken] + reviews[1:])
        assert exc_info.value.field == field
        assert job.status is JobStatus.CREATED  # упало до перехода, Job не тронут

    def test_dispatcher_when_analyzer_crashes_then_job_failed_and_domain_error(self):
        class Crashed:
            name = "crashed"

            def analyze(self, reviews):
                raise RuntimeError("bug")

        registry = AnalyzerRegistry()
        registry.register(Crashed())
        job = Job(organization_id="htl_0204")
        with pytest.raises(AnalyzerCrashed) as exc_info:
            Dispatcher(registry).run(job, make_reviews())
        assert exc_info.value.code == "analyzer_crashed"
        assert exc_info.value.field == "crashed"
        assert job.status is JobStatus.FAILED
        assert job.reason == "error"


class TestAnalyzers:
    def test_sentiment_when_service_strings_then_skipped_and_never_scored(self):
        """Служебные строки датасета вырезаются конвейером, до скорера не доходят."""
        scored: list[str] = []

        def spy_scorer(text: str) -> int:
            scored.append(text)
            return 3

        registry = AnalyzerRegistry()
        registry.register(SuspicionAnalyzer())
        registry.register(SentimentAnalyzer(spy_scorer))
        reviews = make_reviews(positive_part="No Negative", negative_part="No Positive")

        job = Job(organization_id="htl_0204")
        result = Dispatcher(registry).run(job, reviews)

        assert scored == []                       # скорер не вызван ни разу
        assert result.status is JobStatus.FAILED  # находок нет: успеха без работы не бывает
        assert result.reason == "no_findings"

    def test_sentiment_when_both_parts_filled_then_finding_per_part(self):
        reviews = [Review("r1", "Super breakfast", "Dirty room", 8, 5)]
        result = SentimentAnalyzer(stub_scorer).analyze(reviews)

        assert [f.value["stars"] for f in result.findings] == [5, 1]

    def test_suspicion_when_top_scores_burst_in_window_then_all_marked(self):
        """Сценарий 3: плотность пятёрок в окне времени помечается."""
        reviews = [
            Review(f"r{i}", "Super everything great", "", 10, 1)
            for i in range(12)
        ]
        result = SuspicionAnalyzer().analyze(reviews)
        assert len(result.findings) == 12
        assert all(f.value["rule"] == "burst" for f in result.findings)

    def test_suspicion_when_short_clone_texts_then_marked(self):
        reviews = [
            Review("r1", "ok", "", 10, 10),
            Review("r2", "OK", "", 10, 12),
            Review("r3", "нормальный развёрнутый отзыв о номере и завтраке", "", 8, 9),
        ]
        result = SuspicionAnalyzer().analyze(reviews)
        marked = {f.external_id for f in result.findings}
        assert marked == {"r1", "r2"}

    def test_suspicion_when_normal_distribution_then_nothing_marked(self):
        reviews = [
            Review(f"r{i}", f"Хороший отзыв номер {i} с деталями", "шумно", 6, i * 20)
            for i in range(25)
        ]
        result = SuspicionAnalyzer().analyze(reviews)
        assert result.findings == ()

    def test_suspicion_when_custom_thresholds_then_marked(self):
        reviews = [
            Review(f"r{i}", f"Отличный отдых номер {i} с деталями", "", 10, 1)
            for i in range(3)
        ]
        default = SuspicionAnalyzer()
        custom = SuspicionAnalyzer(burst_threshold=3)
        assert default.analyze(reviews).findings == ()
        assert len(custom.analyze(reviews).findings) == 3
    
    def test_composer_when_suspicious_exist_then_two_ratings_differ(self):
        from verdict.composer import VerdictComposer
        from verdict.analyzer import AnalyzerResult, Finding

        sentiment = AnalyzerResult("sentiment", (
            Finding("r1", "sentiment", {"stars": 5}),
            Finding("r2", "sentiment", {"stars": 5}),
            Finding("r3", "sentiment", {"stars": 1}),
        ))
        suspicion = AnalyzerResult("suspicion", (
            Finding("r1", "suspicion", {"rule": "burst"}),
            Finding("r2", "suspicion", {"rule": "burst"}),
        ))
        verdict = VerdictComposer().compose([sentiment, suspicion])

        assert verdict["rating_total"] == 3.67
        assert verdict["rating_excluding_suspicious"] == 1.0
        assert verdict["suspicious_count"] == 2


class TestReviewFixes:
    """Дыры, найденные ревью перед сдачей."""

    @pytest.mark.parametrize("bad_share", [1.5, -0.1, 1.0])
    def test_missing_share_validated(self, bad_share):
        job = Job(organization_id="htl_0204")
        with pytest.raises(InvalidParams) as exc_info:
            make_dispatcher().run(job, make_reviews(), missing_share=bad_share)
        assert exc_info.value.field == "missing_share"
        assert job.status is JobStatus.CREATED

    def test_empty_registry_rejected(self):
        with pytest.raises(InvalidParams) as exc_info:
            Dispatcher(AnalyzerRegistry())
        assert exc_info.value.field == "analyzers"

    def test_registry_duplicate_name(self):
        registry = AnalyzerRegistry()
        registry.register(SuspicionAnalyzer())
        with pytest.raises(AnalyzerAlreadyRegistered):
            registry.register(SuspicionAnalyzer())

    def test_composer_crash_fails_job(self):
        """Падение композера переводит Job в failed, а не в вечный analyzing."""
        class BrokenComposer:
            def compose(self, results):
                raise KeyError("bug")

        registry = AnalyzerRegistry()
        registry.register(SuspicionAnalyzer())
        registry.register(SentimentAnalyzer(stub_scorer))
        job = Job(organization_id="htl_0204")
        with pytest.raises(AnalyzerCrashed) as exc_info:
            Dispatcher(registry, composer=BrokenComposer()).run(job, make_reviews())
        assert exc_info.value.field == "composer"
        assert job.status is JobStatus.FAILED
        assert job.reason == "error"

    def test_z3_dispatcher_level(self):
        """З3 на уровне конвейера: отменённый Job в работу не идёт."""
        job = Job(organization_id="htl_0204")
        job.cancel()
        with pytest.raises(InvalidTransition):
            make_dispatcher().run(job, make_reviews())

    def test_partial_results_discarded_on_crash(self):
        """Первый анализатор отработал, второй упал: Job в failed, вердикта нет."""
        order = []

        class Ok:
            name = "ok"

            def analyze(self, reviews):
                order.append("ok")
                return AnalyzerResult("ok", (Finding("r0", "sentiment", {"stars": 5}),))

        class Bad:
            name = "bad"

            def analyze(self, reviews):
                order.append("bad")
                raise RuntimeError("bug")

        registry = AnalyzerRegistry()
        registry.register(Ok())
        registry.register(Bad())
        job = Job(organization_id="htl_0204")
        with pytest.raises(AnalyzerCrashed):
            Dispatcher(registry).run(job, make_reviews())
        assert order == ["ok", "bad"]
        assert job.status is JobStatus.FAILED
        assert job.verdict is None


class TestAttackFindings:
    """Находки атакующего прогона ИИ (пункт 5.6): повторы, гонки, границы."""

    def test_dispatcher_when_duplicate_external_id_then_invalid_params(self):
        from verdict.analyzer import Review as R

        reviews = make_reviews()
        clone = R(**{**vars(reviews[1]), "external_id": reviews[0].external_id})
        job = Job(organization_id="htl_0204")
        with pytest.raises(InvalidParams) as exc_info:
            make_dispatcher().run(job, [reviews[0], clone] + reviews[2:])
        assert exc_info.value.field == "external_id"
        assert job.status is JobStatus.CREATED

    def test_dispatcher_when_partial_then_verdict_has_skipped_count(self):
        job = Job(organization_id="htl_0204")
        result = make_dispatcher().run(job, make_reviews(), missing_share=0.2)
        assert result.status is JobStatus.PARTIAL
        assert result.verdict["skipped_count"] == 0

class TestServiceStringVariants:
    """Служебные строки датасета не должны доходить до скорера ни в каком написании."""

    @pytest.mark.parametrize("service_string", [
        "No Negative", "NO POSITIVE", " n/a ", "Nothing", "no negative",
    ])
    def test_dispatcher_when_one_service_string_review_then_skipped(self, service_string):
        reviews = make_reviews()
        broken = Review(
            **{**vars(reviews[0]),
               "positive_part": service_string,
               "negative_part": service_string},
        )
        job = Job(organization_id="htl_0204")
        result = make_dispatcher().run(job, [broken] + reviews[1:])

        assert result.status is JobStatus.DONE
        assert result.verdict["skipped_count"] == 1
