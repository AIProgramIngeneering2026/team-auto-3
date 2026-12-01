"""Контракт исполнителя: анализатор отзывов (docs/tool-contract.md).

Анализатор получает гарантированно валидный список Review: проверку полей
и вырезание служебных строк делает конвейер (Dispatcher), а не анализатор. Свои настройки
анализатор держит у себя. Ожидаемые отказы возвращает как skipped,
исключение из анализатора означает баг.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

SERVICE_STRINGS = {"no negative", "no positive", "nothing", "n/a"}


@dataclass(frozen=True)
class Review:
    external_id: str
    positive_part: str
    negative_part: str
    author_score: int   # оценка автора 1..10 из источника
    days_since: int     # days_since_review из источника

    def normalized_parts(self) -> tuple[str, str]:
        """Служебные строки датасета вырезаются до анализа."""
        def clean(text: str) -> str:
            return "" if text.strip().lower() in SERVICE_STRINGS else text.strip()

        return clean(self.positive_part), clean(self.negative_part)


@dataclass(frozen=True)
class Finding:
    external_id: str
    kind: str           # sentiment | suspicion
    value: dict


@dataclass(frozen=True)
class AnalyzerResult:
    analyzer: str
    findings: tuple[Finding, ...]
    skipped: tuple[str, ...] = ()


class Analyzer(Protocol):
    name: str

    def analyze(self, reviews: list[Review]) -> AnalyzerResult:
        ...
