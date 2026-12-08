"""Каталог локальных навыков с ленивым чтением инструкций."""

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class SkillInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    description: str = Field(min_length=1, max_length=500)
    version: str = Field(default="1", max_length=50)
    required_tools: list[str] = Field(default_factory=list, max_length=20)


class SkillContent(BaseModel):
    info: SkillInfo
    instructions: str
    unavailable_tools: list[str] = Field(default_factory=list)


class SkillCatalog:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()

    def _read_file(self, path: Path, limit: int) -> str:
        resolved = path.resolve()
        if not resolved.is_relative_to(self.directory):
            raise ValueError("Файл навыка должен находиться внутри каталога skills")
        with resolved.open(encoding="utf-8") as file:
            content = file.read(limit + 1)
        if len(content) > limit:
            raise ValueError("Файл навыка превышает допустимый размер")
        return content

    def list(self) -> list[SkillInfo]:
        result = []
        for manifest in sorted(self.directory.glob("*/skill.toml")):
            info = SkillInfo.model_validate(
                tomllib.loads(self._read_file(manifest, 4000))
            )
            if manifest.parent.name != info.name:
                raise ValueError("Имя навыка должно совпадать с именем каталога")
            result.append(info)
        return result

    def read(self, name: str) -> SkillContent:
        info = next((skill for skill in self.list() if skill.name == name), None)
        if info is None:
            raise ValueError("Навык не найден в каталоге")
        instructions = self._read_file(
            self.directory / info.name / "instructions.md", 16000
        )
        return SkillContent(info=info, instructions=instructions)
