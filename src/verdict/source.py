"""Встроенный источник отзывов для прототипа.

HTTP-сервис поверх датасета 515K Hotel Reviews придёт практикой 6 (issue #7);
пока конвейер питается детерминированной синтетикой по организации,
чтобы обычный путь работал без сети и ключей.

Синтетика содержит заранее накрученные отзывы, чтобы путь детектора
с suspicious_count > 0 был виден интеграционным тестам сразу
(см. src/verdict/analyzers/suspicion.py). Отключить накрутку можно
флагом include_inflated=False.
"""
from __future__ import annotations

from .analyzer import Review

NAMES = ("Hotel Arena", "Riverside Inn", "Grand Central", "Lakeview Stay", "Old Town Guest House")
CITIES = ("Amsterdam", "Vienna", "Milan", "Prague", "Barcelona")

# Количество «накрученных» отзывов, добавляемых к каждой организации.
_INFLATED_BURST_COUNT = 12      # >= BURST_THRESHOLD (10) в окне WINDOW_DAYS (7)
_INFLATED_CLONE_COUNT = 2       # пара одинаковых коротких текстов
_INFLATED_DUPLICATE_COUNT = 2   # пара одинаковых полных текстов


def seed_organizations() -> list[dict]:
    return [
        {"id": f"htl_{i:04d}", "name": name, "city": city}
        for i, (name, city) in enumerate(zip(NAMES, CITIES, strict=True))
    ]


def reviews_for(
    organization_id: str,
    count: int = 25,
    *,
    include_inflated: bool = True,
) -> list[Review]:
    """Детерминированные отзывы: у каждой организации свои тексты.

    По умолчанию к базовым отзывам добавляются заранее накрученные,
    чтобы suspicious_count был > 0 и путь детектора накрутки был покрыт.
    Для проверки «чистого» сценария передайте include_inflated=False.
    """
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
    if include_inflated:
        reviews.extend(_inflated_reviews(organization_id, start_index=count))
    return reviews


def _inflated_reviews(organization_id: str, start_index: int) -> list[Review]:
    """Заранее накрученные отзывы для покрытия всех правил SuspicionAnalyzer.

    - burst: _INFLATED_BURST_COUNT максимальных оценок в окне WINDOW_DAYS;
    - short_clone: _INFLATED_CLONE_COUNT одинаковых сверхкоротких текстов;
    - duplicate: _INFLATED_DUPLICATE_COUNT одинаковых полных текстов.
    """
    reviews: list[Review] = []

    # burst: author_score=10 и days_since 0..6 попадают в окно 7 дней
    for i in range(_INFLATED_BURST_COUNT):
        reviews.append(Review(
            external_id=f"{organization_id}_burst_{i}",
            positive_part=(
                f"Идеальный отдых, всё понравилось, номер {i} в {organization_id}, "
                f"персонал внимательный, завтрак разнообразный"
            ),
            negative_part="",
            author_score=10,
            days_since=i % 7,
        ))

    # short_clone: одинаковый короткий текст (<= 40 символов).
    # author_score=8 намеренно ниже порога burst (>= 9): клоны — тоже
    # накрутка, но помечаются правилом short_clone, а не burst, чтобы
    # каждая группа накрученных отзывов изолированно проверяла своё
    # правило. Если поднять до 10 — клоны попадут ещё и в burst, и тест
    # на short_clone станет неоднозначным.
    for i in range(_INFLATED_CLONE_COUNT):
        reviews.append(Review(
            external_id=f"{organization_id}_clone_{i}",
            positive_part="ok",
            negative_part="",
            author_score=8,
            days_since=10,
        ))

    # duplicate: одинаковый полный текст (> 40 символов, чтобы не попасть в short_clone)
    full_text = "Абсолютно идентичный полный отзыв для проверки правила duplicate, " * 2
    for i in range(_INFLATED_DUPLICATE_COUNT):
        reviews.append(Review(
            external_id=f"{organization_id}_dup_{i}",
            positive_part=full_text,
            negative_part="",
            author_score=7,
            days_since=15,
        ))

    return reviews
