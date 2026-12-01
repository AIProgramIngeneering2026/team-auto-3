"""Детектор накрутки на правилах, без моделей.

Получает уже нормализованные отзывы: служебные строки вырезаны конвейером.

Правила из docs/requirements.md, сценарий 3:
- burst: аномальная плотность максимальных оценок в коротком окне времени;
- одинаковые сверхкороткие тексты;
- точные дубли полных текстов.
"""
from __future__ import annotations

from ..analyzer import AnalyzerResult, Finding, Review

WINDOW_DAYS = 7
BURST_THRESHOLD = 10
SHORT_TEXT_LIMIT = 40


class SuspicionAnalyzer:
    name = "suspicion"

    def analyze(self, reviews: list[Review]) -> AnalyzerResult:
        if len(reviews) < 3:
            return AnalyzerResult(self.name, (), tuple(r.external_id for r in reviews))

        suspicious: dict[str, str] = {}
        self._burst(reviews, suspicious)
        self._short_clones(reviews, suspicious)
        self._full_duplicates(reviews, suspicious)

        findings = tuple(
            Finding(external_id, "suspicion", {"rule": rule})
            for external_id, rule in sorted(suspicious.items())
        )
        return AnalyzerResult(self.name, findings)

    def _burst(self, reviews: list[Review], out: dict[str, str]) -> None:
        top_by_day: dict[int, list[str]] = {}
        for r in reviews:
            if r.author_score >= 9:
                top_by_day.setdefault(r.days_since, []).append(r.external_id)

        # скользящее окно по дням давности
        for day in sorted(top_by_day):
            window_ids = [
                ext_id for d in range(day, day + WINDOW_DAYS)
                for ext_id in top_by_day.get(d, [])
            ]
            if len(window_ids) >= BURST_THRESHOLD:
                for ext_id in window_ids:
                    out.setdefault(ext_id, "burst")

    def _short_clones(self, reviews: list[Review], out: dict[str, str]) -> None:
        seen: dict[str, str] = {}
        for r in reviews:
            text = f"{r.positive_part} {r.negative_part}".strip().lower()
            if len(text) > SHORT_TEXT_LIMIT or not text:
                continue
            if text in seen:
                out.setdefault(r.external_id, "short_clone")
                out.setdefault(seen[text], "short_clone")
            else:
                seen[text] = r.external_id

    def _full_duplicates(self, reviews: list[Review], out: dict[str, str]) -> None:
        seen: dict[tuple[str, str], str] = {}
        for r in reviews:
            key = (r.positive_part.lower(), r.negative_part.lower())
            if not any(key):
                continue
            if key in seen:
                out.setdefault(r.external_id, "duplicate")
                out.setdefault(seen[key], "duplicate")
            else:
                seen[key] = r.external_id
