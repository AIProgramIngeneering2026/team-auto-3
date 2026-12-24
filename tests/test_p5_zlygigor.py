from __future__ import annotations

import sys
from pathlib import Path

import pytest

# чтобы pytest видел пакет src/verdict без установки проекта
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from verdict.analyzer import Review
from verdict.analyzers.sentiment import SentimentAnalyzer
from verdict.analyzers.suspicion import (
    BURST_THRESHOLD,
    WINDOW_DAYS,
    SuspicionAnalyzer,
)


def make_review(
    i: int,
    *,
    author_score: int = 10,
    days_since: int = 0,
    positive_part: str | None = None,
    negative_part: str = "",
) -> Review:
    if positive_part is None:
        positive_part = f"unique long positive text number {i} " + "x" * 40
    return Review(
        external_id=f"r{i}",
        positive_part=positive_part,
        negative_part=negative_part,
        author_score=author_score,
        days_since=days_since,
    )


# --- Артём, вариант 1: sentiment даёт два Finding на отзыв с двумя частями ---

def test_sentiment_review_with_both_parts_returns_two_findings():
    # Arrange
    analyzer = SentimentAnalyzer(lambda _text: 5)
    review = Review("r1", "positive part", "negative part", 10, 0)

    # Act
    result = analyzer.analyze([review])

    # Assert
    assert len(result.findings) == 2
    assert all(f.external_id == "r1" for f in result.findings)
    assert all(f.kind == "sentiment" for f in result.findings)


def test_sentiment_review_without_text_is_skipped():
    # Arrange
    analyzer = SentimentAnalyzer(lambda _text: 5)
    review = Review("r1", "   ", "", 10, 0)

    # Act
    result = analyzer.analyze([review])

    # Assert
    assert result.findings == ()
    assert result.skipped == ("r1",)


# --- Артём, вариант 2: suspicion, границы WINDOW_DAYS / BURST_THRESHOLD ---

@pytest.mark.parametrize(
    ("count", "expected_burst"),
    [
        (BURST_THRESHOLD - 1, False),
        (BURST_THRESHOLD, True),
    ],
)
def test_suspicion_burst_threshold_boundary(count: int, expected_burst: bool):
    # Arrange
    analyzer = SuspicionAnalyzer()
    reviews = [make_review(i, author_score=10, days_since=0) for i in range(count)]

    # Act
    result = analyzer.analyze(reviews)

    # Assert
    burst_ids = {
        finding.external_id
        for finding in result.findings
        if finding.value["rule"] == "burst"
    }
    assert bool(burst_ids) is expected_burst


def test_suspicion_burst_window_does_not_include_day_at_window_end():
    # Arrange
    analyzer = SuspicionAnalyzer()
    reviews = [
        make_review(i, author_score=10, days_since=0)
        for i in range(BURST_THRESHOLD - 1)
    ]
    reviews.append(make_review(99, author_score=10, days_since=WINDOW_DAYS))

    # Act
    result = analyzer.analyze(reviews)

    # Assert
    burst_ids = {
        finding.external_id
        for finding in result.findings
        if finding.value["rule"] == "burst"
    }
    assert burst_ids == set()


# --- Артём, вариант 3: SERVICE_STRINGS + пустые строки после трима ---

@pytest.mark.parametrize(
    "raw_text",
    [
        "no negative",
        "no positive",
        "nothing",
        "n/a",
        "   ",
        "\t\n",
    ],
)
def test_review_normalized_parts_removes_service_and_blank_text(raw_text: str):
    # Arrange
    review = Review("r1", raw_text, raw_text, 10, 0)

    # Act
    positive, negative = review.normalized_parts()

    # Assert
    assert positive == ""
    assert negative == ""


def test_review_normalized_parts_keeps_regular_text():
    # Arrange
    review = Review("r1", " good ", " bad ", 10, 0)

    # Act
    positive, negative = review.normalized_parts()

    # Assert
    assert positive == "good"
    assert negative == "bad"
