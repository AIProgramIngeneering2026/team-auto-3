"""Тональность отзыва, шкала 1..5.

Модель подключается снаружи как scorer: ядро не импортирует transformers,
в тестах работает детерминированная заглушка. В проде scorer строится
из transformers pipeline (ревизия модели запинена в конфиге приложения).
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from ..analyzer import AnalyzerResult, Finding, Review

ScoreFn = Callable[[str], int]


class Scorer(Protocol):
    def score(self, text: str) -> int: ...


class SentimentAnalyzer:
    name = "sentiment"

    def __init__(self, scorer: ScoreFn) -> None:
        self._score = scorer

    def analyze(self, reviews: list[Review]) -> AnalyzerResult:
        findings: list[Finding] = []
        skipped: list[str] = []
        for review in reviews:
            positive, negative = review.normalized_parts()
            if not positive and not negative:
                skipped.append(review.external_id)
                continue
            for part in (positive, negative):
                if not part:
                    continue
                stars = self._score(part)
                findings.append(Finding(review.external_id, "sentiment", {"stars": stars}))
        return AnalyzerResult(self.name, tuple(findings), tuple(skipped))
