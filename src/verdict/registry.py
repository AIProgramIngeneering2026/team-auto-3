"""Registry анализаторов: по имени выдаёт исполнителя."""
from __future__ import annotations

from .analyzer import Analyzer
from .errors import AnalyzerAlreadyRegistered, UnknownAnalyzer


class AnalyzerRegistry:
    def __init__(self) -> None:
        self._analyzers: dict[str, Analyzer] = {}

    def register(self, analyzer: Analyzer) -> None:
        if analyzer.name in self._analyzers:
            raise AnalyzerAlreadyRegistered(
                f"анализатор с именем {analyzer.name} уже зарегистрирован",
                field=analyzer.name,
            )
        self._analyzers[analyzer.name] = analyzer

    def get(self, name: str) -> Analyzer:
        try:
            return self._analyzers[name]
        except KeyError:
            raise UnknownAnalyzer(f"неизвестный анализатор: {name}", field="analyzers") from None

    def names(self) -> list[str]:
        return list(self._analyzers)
