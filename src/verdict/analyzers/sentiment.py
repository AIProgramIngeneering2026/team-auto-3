"""Тональность отзыва, шкала 1..5.

Модель подключается снаружи как scorer: ядро не импортирует transformers,
в тестах работает детерминированная заглушка. В проде scorer строится
из transformers pipeline (ревизия модели запинена в конфиге приложения).
Части отзывов приходят уже нормализованными: служебные строки вырезаны.
"""
from __future__ import annotations

from collections.abc import Callable

from ..analyzer import AnalyzerResult, Finding, Review

ScoreFn = Callable[[str], int]


class SentimentAnalyzer:
    name = "sentiment"

    def __init__(self, scorer: ScoreFn) -> None:
        self._score = scorer

    def analyze(self, reviews: list[Review]) -> AnalyzerResult:
        findings: list[Finding] = []
        skipped: list[str] = []
        for review in reviews:
            parts = (review.positive_part.strip(), review.negative_part.strip())
            if not any(parts):
                skipped.append(review.external_id)
                continue
            for part in parts:
                if part:
                    findings.append(Finding(review.external_id, "sentiment", {"stars": self._score(part)}))
        return AnalyzerResult(self.name, tuple(findings), tuple(skipped))
