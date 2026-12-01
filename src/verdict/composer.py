"""Сборка вердикта из результатов анализаторов.

Композер разбирает находки по Finding.kind и не знает имён анализаторов:
новый анализатор, выдающий знакомые kind, подхватывается без правок.
Вердикт первой версии: средняя тональность, рейтинг без подозрительных
отзывов и доля негатива. Затухание по времени и аспекты появятся вместе
с AspectAnalyzer, каркас уже готов их принять.
"""
from __future__ import annotations

from .analyzer import AnalyzerResult, Finding


class VerdictComposer:
    def compose(self, results: list[AnalyzerResult]) -> dict:
        stars: dict[str, list[int]] = {}
        suspicious: set[str] = set()

        for result in results:
            for finding in result.findings:
                self._consume(finding, stars, suspicious)

        all_ids = set(stars)
        clean_ids = all_ids - suspicious
        if not clean_ids:
            clean_ids = all_ids  # всё помечено: рейтинг без накрутки не строим, отдаём общий

        def mean(ids: set[str]) -> float | None:
            values = [s for ext_id in ids for s in stars[ext_id]]
            return round(sum(values) / len(values), 2) if values else None

        def negative_share(ids: set[str]) -> float | None:
            values = [s for ext_id in ids for s in stars[ext_id]]
            if not values:
                return None
            return round(sum(1 for s in values if s <= 2) / len(values), 2)

        return {
            "rating_total": mean(all_ids),
            "rating_excluding_suspicious": mean(clean_ids),
            "negative_share": negative_share(all_ids),
            "suspicious_count": len(suspicious),
        }

    @staticmethod
    def _consume(finding: Finding, stars: dict[str, list[int]], suspicious: set[str]) -> None:
        if finding.kind == "sentiment":
            stars.setdefault(finding.external_id, []).append(finding.value["stars"])
        elif finding.kind == "suspicion":
            suspicious.add(finding.external_id)
