"""Общая регистрация функций без динамического импорта и выполнения файлов."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic_ai import Tool


@dataclass(frozen=True)
class ToolDefinition:
    function: Callable[..., Any]
    read_only: bool = True

    @property
    def name(self) -> str:
        return self.function.__name__


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, function: Callable[..., Any], *, read_only: bool = True) -> None:
        if not read_only:
            raise ValueError("Текущий реестр разрешает только инструменты чтения")
        definition = ToolDefinition(function, read_only=read_only)
        if definition.name in self._tools:
            raise ValueError(f"Инструмент {definition.name} уже зарегистрирован")
        self._tools[definition.name] = definition

    @property
    def definitions(self) -> list[ToolDefinition]:
        return list(self._tools.values())

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def agent_tools(self) -> list[Tool]:
        return [Tool(item.function, takes_ctx=False) for item in self.definitions]
