"""Общая регистрация функций без динамического импорта и выполнения файлов."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from inspect import signature
from typing import Any

from pydantic_ai import Tool


@dataclass(frozen=True)
class ToolDefinition:
    function: Callable[..., Any]
    read_only: bool = True
    sequential: bool = False
    creates_local_snapshot: bool = False
    idempotent: bool = True
    open_world: bool = False

    @property
    def name(self) -> str:
        return self.function.__name__


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolDefinition] = {}

    def register(
        self,
        function: Callable[..., Any],
        *,
        read_only: bool = True,
        sequential: bool = False,
        creates_local_snapshot: bool = False,
        idempotent: bool = True,
        open_world: bool = False,
    ) -> None:
        if not read_only:
            raise ValueError("Текущий реестр разрешает только инструменты чтения")
        definition = ToolDefinition(
            function,
            read_only=not creates_local_snapshot,
            sequential=sequential,
            creates_local_snapshot=creates_local_snapshot,
            idempotent=idempotent,
            open_world=open_world,
        )
        if definition.name in self._tools:
            raise ValueError(f"Инструмент {definition.name} уже зарегистрирован")
        self._tools[definition.name] = definition

    @property
    def definitions(self) -> list[ToolDefinition]:
        return list(self._tools.values())

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def agent_tools(self, *, reuse_results: bool = False) -> list[Tool]:
        stopped = []
        return [
            Tool(
                _once(item.function, stopped)
                if reuse_results and item.creates_local_snapshot
                else item.function,
                takes_ctx=False,
                sequential=item.sequential,
            )
            for item in self.definitions
        ]


def _once(function, stopped):
    """Исключить повтор одной и той же последовательной операции в одном ходе агента."""
    bound = signature(function)
    results = {}

    @wraps(function)
    async def invoke(*args, **kwargs):
        if stopped:
            return stopped[0]
        params = bound.bind(*args, **kwargs)
        params.apply_defaults()
        key = repr(params.arguments)
        if key not in results:
            from src.core.timing import duration

            with duration("tools"):
                results[key] = await function(*args, **kwargs)
            if getattr(results[key], "clarification_required", False) is True:
                stopped.append(results[key])
        return results[key]

    return invoke
