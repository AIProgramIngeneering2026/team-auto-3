"""Встроенный источник отзывов для прототипа.

HTTP-сервис поверх датасета 515K Hotel Reviews придёт практикой 6 (issue #7);
пока конвейер питается детерминированной синтетикой по организации,
чтобы обычный путь работал без сети и ключей.
"""
from __future__ import annotations

from .analyzer import Review

NAMES = ("Hotel Arena", "Riverside Inn", "Grand Central", "Lakeview Stay", "Old Town Guest House")
CITIES = ("Amsterdam", "Vienna", "Milan", "Prague", "Barcelona")


def seed_organizations() -> list[dict]:
    return [
        {"id": f"htl_{i:04d}", "name": name, "city": city}
        for i, (name, city) in enumerate(zip(NAMES, CITIES, strict=True))
    ]


def reviews_for(organization_id: str, count: int = 25) -> list[Review]:
    """Детерминированные отзывы: у каждой организации свои тексты."""
    seed = sum(ord(ch) for ch in organization_id)
    reviews: list[Review] = []
    for i in range(count):
        good = i % 3 != 0          # каждый третий отзыв с негативной частью
        reviews.append(Review(
            external_id=f"{organization_id}_r{i}",
            positive_part=f"Отличный завтрак и чистый номер {i} в {organization_id}",
            negative_part="" if good else f"Плохой wifi и шумно, комната {i}",
            author_score=8 if good else 4,
            days_since=(seed + i * 17) % 400,
        ))
    return reviews
