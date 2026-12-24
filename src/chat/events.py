"""Состояние только текущей задачи. Без доступа к интерфейсу или глобальной сессии."""

from collections.abc import Callable
from contextvars import ContextVar

progress: ContextVar[Callable[[str], None]] = ContextVar(
    "progress", default=lambda _: None
)
