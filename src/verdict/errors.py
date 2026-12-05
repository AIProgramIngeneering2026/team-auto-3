"""Ошибки домена. Код ошибки уходит в API без изменений, текст для логов."""


class DomainError(Exception):
    code = "domain_error"

    def __init__(self, message: str, *, field: str | None = None,
                 from_state: str | None = None, to_state: str | None = None,
                 code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.field = field
        self.from_state = from_state
        self.to_state = to_state


class InvalidTransition(DomainError):
    """Переход не разрешён таблицей состояний. Состояние Job не меняется."""
    code = "invalid_transition"


class UnknownAnalyzer(DomainError):
    """В Registry нет анализатора с таким именем."""
    code = "unknown_analyzer"


class AnalyzerAlreadyRegistered(DomainError):
    """Имя в Registry уже занято: тихая перезапись прячет ошибку конфигурации."""
    code = "analyzer_already_registered"


class AnalyzerCrashed(DomainError):
    """Анализатор упал исключением: это баг, Job переводится в failed."""
    code = "analyzer_crashed"


class InvalidParams(DomainError):
    """Неверные параметры: поле указано в field."""
    code = "invalid_params"
