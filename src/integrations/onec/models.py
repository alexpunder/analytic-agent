"""Подмножество REST-контракта и результаты запусков; не схема объектов УНФ."""

from typing import Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)

from src.analytics.contracts import AnalysisPeriod

CONTRACT_VERSION = "onec-embedded-rest-v1"
MetadataType = Literal["Справочник", "Документ", "РегистрСведений", "РегистрНакопления"]


class OneCRequest(BaseModel):
    """Только адресные метаданные или известный технический шаблон; нет raw query/code."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["metadata_list", "metadata_detail", "query"]
    meta_type: MetadataType | None = None
    name_mask: str | None = Field(default=None, min_length=1, max_length=100)
    filter: str | None = Field(
        default=None,
        max_length=300,
        pattern=r"^(Справочник|Документ|РегистрСведений|РегистрНакопления)\.[\w]+$",
    )
    template_id: Literal["connection_probe_v1", "numeric_probe_v1"] | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.kind == "query":
            if not self.template_id or self.meta_type or self.name_mask or self.filter:
                raise ValueError("Запрос требует template_id без параметров метаданных")
        elif self.kind == "metadata_detail":
            if not self.filter or self.template_id or self.meta_type or self.name_mask:
                raise ValueError("Детали требуют только filter подтверждённого имени")
        elif not self.meta_type or self.filter or self.template_id:
            raise ValueError("Список требует meta_type, без filter/template_id")
        return self


class MetadataEntry(BaseModel):
    ПолноеИмя: str = Field(min_length=1, max_length=500)
    Синоним: str = Field(max_length=1000)


class MetadataPage(BaseModel):
    success: Literal[True]
    data: list[MetadataEntry]
    truncated: StrictBool
    has_more: StrictBool
    limit: StrictInt = Field(ge=1, le=1000)
    returned: StrictInt = Field(ge=0)
    count: StrictInt = Field(ge=0)
    offset: StrictInt = Field(ge=0)
    next_offset: StrictInt = Field(ge=0)


class QueryColumn(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    types: list[str] = Field(min_length=1, max_length=100)


class QuerySchema(BaseModel):
    columns: list[QueryColumn] = Field(max_length=100)

    @model_validator(mode="after")
    def unique_names(self):
        names = [c.name for c in self.columns]
        if len(set(names)) != len(names):
            raise ValueError("Повтор имени колонки")
        return self


class QueryResponse(BaseModel):
    success: Literal[True]
    data: list[dict[str, Any]]
    schema_: QuerySchema = Field(alias="schema")


class OneCResult(BaseModel):
    """Полнота загрузки выбранной операции, не подтверждение профиля/метрик УНФ."""

    run_id: str
    dataset_id: str
    kind: str
    mode: Literal["mock", "live"]
    database_id: str
    contract_version: Literal["onec-embedded-rest-v1"] = CONTRACT_VERSION
    connector_version_verified: bool = False
    profile_verified: bool = False
    query_version: str | None = None
    parameters_hash: str
    retrieved_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    period: AnalysisPeriod | None = None
    status: Literal["complete", "partial", "unavailable"] = "unavailable"
    pages: int = 0
    rows: int = 0
    bytes_received: int = 0
    preview: list[dict[str, Any]] = Field(default_factory=list, max_length=5)
    warnings: list[str] = Field(default_factory=list)
