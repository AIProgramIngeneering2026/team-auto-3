"""Домен совета агента: контракт, проверки ответа, mock-агент.

Контракт Tool-агента (8.2): advise(context) -> dict с полями action
(закрытый перечень), reason (непустой), evidence (непустой список
фактов {field, value} из переданного контекста), confidence (число
0..1). Посторонние поля, включая попытки записать решение оператора,
отклоняются до сохранения.
"""
from __future__ import annotations

import time

from .errors import DomainError

ALLOWED_ACTIONS = frozenset({
    "review_suspicious", "rerun_after_source_ok", "collect_more_reviews",
    "inspect_logs", "accept_verdict",
})
ALLOWED_CONTEXT_FIELDS = frozenset({
    "status", "reason", "suspicious_count",
    "rating_excluding_suspicious", "missing_share",
})
ALLOWED_RESPONSE_FIELDS = frozenset({"action", "reason", "evidence", "confidence"})
FORBIDDEN_AGENT_FIELDS = frozenset({"decision", "choice", "comment", "auto_confirm", "status"})


class InvalidAdvice(DomainError):
    """Ответ агента не прошёл проверку: сохранения нет, повтор возможен."""
    code = "invalid_advice"


class AgentTimedOut(DomainError):
    """Агент завис: сохранения нет, повтор возможен."""
    code = "agent_timeout"


def build_context(job) -> dict:
    """Разрешённые поля Job для агента: white-list, без текстов и внутренностей."""
    verdict = job.verdict or {}
    return {
        "status": job.status.value,
        "reason": job.reason,
        "suspicious_count": verdict.get("suspicious_count", 0),
        "rating_excluding_suspicious": verdict.get("rating_excluding_suspicious"),
        "missing_share": verdict.get("missing_share"),
    }


def validate_advice(response: dict, context: dict) -> dict:
    """Полная проверка ответа агента до сохранения.

    Возвращает нормализованный совет или бросает InvalidAdvice.
    """
    if not isinstance(response, dict):
        raise InvalidAdvice("ответ агента не объект", field="advice")

    extra = set(response) - ALLOWED_RESPONSE_FIELDS
    if extra:
        # агент не решает за оператора и не меняет состояние Job
        raise InvalidAdvice(f"посторонние поля ответа: {sorted(extra)}", field="advice")

    action = response.get("action")
    if action not in ALLOWED_ACTIONS:
        raise InvalidAdvice(f"действие вне перечня: {action}", field="action")

    reason = response.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidAdvice("обоснование пустое", field="reason")

    confidence = response.get("confidence")
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) \
            or not 0.0 <= confidence <= 1.0:
        raise InvalidAdvice(f"уверенность вне 0..1: {confidence}", field="confidence")

    evidence = response.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise InvalidAdvice("evidence пуст", field="evidence")
    for fact in evidence:
        if not isinstance(fact, dict) or set(fact) != {"field", "value"}:
            raise InvalidAdvice("факт без пары field/value", field="evidence")
        if fact["field"] not in ALLOWED_CONTEXT_FIELDS:
            raise InvalidAdvice(f"поле вне контекста: {fact['field']}", field="evidence")
        if fact["value"] != context.get(fact["field"]):
            raise InvalidAdvice(
                f"факт не совпадает с контекстом: {fact['field']}", field="evidence")

    return {
        "action": action,
        "reason": reason,
        "evidence": [{"field": f["field"], "value": f["value"]} for f in evidence],
        "confidence": float(confidence),
    }


class AdviceAgent:
    """Mock-агент: заранее подготовленные ответы по правилам домена.

    Никакой сети и LLM: решает по разрешённым полям контекста.
    Для тестов отказов внедряются behavior и timeout.
    """

    name = "advice"

    def __init__(self, *, behavior: str | None = None, timeout: float | None = None):
        self._behavior = behavior
        self._timeout = timeout
        self.calls = 0

    def advise(self, context: dict) -> dict:
        self.calls += 1
        if self._timeout is not None:
            time.sleep(self._timeout)
            raise AgentTimedOut("агент не ответил вовремя")
        if self._behavior:
            return self._scripted(self._behavior, context)
        return self._by_rules(context)

    def _by_rules(self, context: dict) -> dict:
        if context["status"] == "done":
            if (context["suspicious_count"] or 0) > 0:
                return {
                    "action": "review_suspicious",
                    "reason": "Вердинкт построен, но есть отзывы, "
                              "похожие на накрутку: проверьте их вручную",
                    "evidence": [{"field": "suspicious_count",
                                   "value": context["suspicious_count"]}],
                    "confidence": 0.8,
                }
            return {
                "action": "accept_verdict",
                "reason": "Отчёт чистый: подозрительных отзывов нет",
                "evidence": [{"field": "suspicious_count",
                               "value": context["suspicious_count"]}],
                "confidence": 0.9,
            }
        if context["status"] == "partial":
            return {
                "action": "rerun_after_source_ok",
                "reason": "Часть отзывов не собрана: пересоздайте отчёт, "
                          "когда источник восстановится",
                "evidence": [{"field": "missing_share",
                               "value": context["missing_share"]}],
                "confidence": 0.7,
            }
        if context["status"] == "insufficient":
            return {
                "action": "collect_more_reviews",
                "reason": "Отзывов меньше минимума: отложите разбор",
                "evidence": [{"field": "status", "value": "insufficient"}],
                "confidence": 0.6,
            }
        return {
            "action": "inspect_logs",
            "reason": f"Отчёт упал ({context['reason']}): "
                      "сверьтесь с журналом и пересоздайте",
            "evidence": [{"field": "reason", "value": context["reason"]}],
            "confidence": 0.75,
        }

    def _scripted(self, behavior: str, context: dict) -> dict:
        good = self._by_rules(context)
        if behavior == "unknown_action":
            return {**good, "action": "delete_everything"}
        if behavior == "empty_reason":
            return {**good, "reason": "   "}
        if behavior == "confidence_high":
            return {**good, "confidence": 1.5}
        if behavior == "made_up_fact":
            return {**good, "evidence": [{"field": "suspicious_count", "value": 999999}]}
        if behavior == "auto_confirm":
            # формально корректный совет с попыткой решить за оператора
            return {**good, "auto_confirm": True}
        if behavior == "garbage":
            return "не объект, а строка"          # type: ignore[return-value]
        raise AssertionError(f"неизвестное поведение: {behavior}")
