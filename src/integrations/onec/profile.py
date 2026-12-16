"""Офлайн-профиль выбранных метаданных; не разрешение запросов и не бизнес-маппинг УНФ."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

from src.integrations.onec.client import decode_body
from src.integrations.onec.models import OneCRequest
from src.integrations.onec.store import OneCStore

Name = Annotated[str, Field(pattern=r"^[^\W\d]\w*$", max_length=100)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_NAME = TypeAdapter(Name)


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FieldEvidence(ProfileInput):
    """Тип сохраняется как строка источника, без угадывания ссылок/UTC/точности."""

    name: Name
    type_text: str = Field(min_length=1, max_length=4000)
    section: Literal["Реквизиты", "Измерения", "Ресурсы"]
    table: Name | None = None


class ObjectEvidence(ProfileInput):
    full_name: str
    fields: tuple[FieldEvidence, ...]
    tables: tuple[str, ...]
    source_run_id: str
    structure_hash: Digest


class RoleMapping(ProfileInput):
    """Явное назначение, проверяемое по структуре, но не по экономическому смыслу."""

    role: Name
    object_name: str = Field(min_length=1, max_length=300)
    field: Name | None = None
    section: Literal["Реквизиты", "Измерения", "Ресурсы"] = "Реквизиты"
    table: Name | None = None
    expected_type: str | None = Field(default=None, min_length=1, max_length=4000)

    @model_validator(mode="after")
    def field_dependencies(self):
        if not self.field and (self.table or self.expected_type):
            raise ValueError("Таблица и тип применимы только к полю")
        return self


class StableIDMapping(ProfileInput):
    """Ручной UUID из внешней проверки: метаданные не доказывают наличие записи."""

    role: Name
    object_name: str = Field(min_length=1, max_length=300)
    source_id: UUID
    evidence_note: str = Field(min_length=1, max_length=500)


class ProfileSpec(ProfileInput):
    """Версионируемое описание оператора; версии/расширения пока не подтверждены API."""

    version: Literal["onec-profile-v1"] = "onec-profile-v1"
    platform_version: str | None = Field(default=None, max_length=100)
    configuration_version: str | None = Field(default=None, max_length=100)
    extensions: tuple[str, ...] = Field(default=(), max_length=100)
    source_timezone: str | None = Field(default=None, max_length=100)
    mappings: tuple[RoleMapping, ...] = Field(default=(), max_length=100)
    stable_ids: tuple[StableIDMapping, ...] = Field(default=(), max_length=100)

    @model_validator(mode="after")
    def unique_roles(self):
        for collection in (self.mappings, self.stable_ids):
            roles = [m.role for m in collection]
            if len(roles) != len(set(roles)):
                raise ValueError("Повтор назначения в профиле")
        return self


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


def _fields(rows: object, section: str, table: str | None = None):
    if not isinstance(rows, list) or len(rows) > 1000:
        raise ValueError("Некорректная или чрезмерная коллекция полей")
    fields, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Некорректное поле")
        total, shown = row.get("total_types_count"), row.get("shown_types_count")
        if "total_types_count" in row or "shown_types_count" in row:
            if (
                type(total) is not int
                or type(shown) is not int
                or total <= 0
                or total != shown
            ):
                raise ValueError("Неполный перечень типов поля")
        if "type_error" in row:
            raise ValueError("Ошибка описания типа поля")
        field = FieldEvidence(
            name=row.get("Имя"), type_text=row.get("Тип"), section=section, table=table
        )
        if field.name in seen:
            raise ValueError("Повтор поля в секции")
        seen.add(field.name)
        fields.append(field)
    return fields


def normalize_detail(data: dict, expected_name: str, run_id: str) -> ObjectEvidence:
    """Проверить структуру корневого объекта без предположений о составе УНФ.

    Args:
        data: data сохранённого metadata_detail, не ответ модели.
        expected_name: Точный filter из параметров того же запуска.
        run_id: ID происхождения; не участвует в отпечатке структуры.

    Returns:
        Имена, полные строки типов и табличные части выбранного объекта.
        Отпечаток учитывает весь ответ, включая неизвестные свойства/расширения,
        но исключает синонимы и порядок известных коллекций. Это консервативная
        совместимость снимков, не доказательство полноты всей конфигурации.

    Raises:
        ValueError: Нет обязательной секции, тип усечён/ошибочен, имена
            противоречат запросу, имеются дубликаты или превышены лимиты.
    """
    kind, name = expected_name.split(".")
    if not isinstance(data, dict):
        raise ValueError("Нет объекта метаданных")
    if (
        data.get("ПолноеИмя") != expected_name
        or data.get("Имя") != name
        or data.get("ТипОбъектаМетаданных") != kind
    ):
        raise ValueError("Описание не соответствует запрошенному объекту")
    fields = _fields(data.get("Реквизиты"), "Реквизиты")
    tables = []
    if kind in {"Документ", "Справочник"}:
        rows = data.get("ТабличныеЧасти")
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("Отсутствуют или превышены табличные части")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Некорректная табличная часть")
            table = row.get("Имя")
            # Валидация имени действует и для пустой табличной части.
            _NAME.validate_python(table)
            if table is None or table in tables:
                raise ValueError("Отсутствует или повторяется имя табличной части")
            tables.append(table)
            fields += _fields(row.get("Реквизиты"), "Реквизиты", table)
    else:
        for section in ("Измерения", "Ресурсы"):
            fields += _fields(data.get(section), section)

    def canonical(value):
        if isinstance(value, dict):
            return {k: canonical(v) for k, v in value.items() if k != "Синоним"}
        if isinstance(value, list):
            items = [canonical(v) for v in value]
            if all(isinstance(v, dict) and "Имя" in v for v in items):
                return sorted(
                    items, key=lambda v: json.dumps(v, sort_keys=True, default=str)
                )
            return items
        return value

    return ObjectEvidence(
        full_name=expected_name,
        fields=tuple(sorted(fields, key=lambda f: (f.table or "", f.section, f.name))),
        tables=tuple(sorted(tables)),
        source_run_id=run_id,
        structure_hash=_hash(canonical(data)),
    )


class DatabaseProfile(ProfileInput):
    profile_id: UUID
    version: Literal["onec-profile-v1"] = "onec-profile-v1"
    owner_id: str
    database_id: str
    mode: Literal["mock", "live"]
    created_at: AwareDatetime
    spec: ProfileSpec
    objects: tuple[ObjectEvidence, ...]
    fingerprint: Digest
    business_verified: Literal[False] = False
    stable_ids_verified: Literal[False] = False
    status: Literal["synthetic", "needs_review"]


class Compatibility(ProfileInput):
    status: Literal["compatible_snapshot", "incompatible"]
    changed_objects: tuple[str, ...]
    business_verified: Literal[False] = False
    scope: Literal["selected_metadata_only"] = "selected_metadata_only"
    context_checked: bool = False


class ProfileService:
    def __init__(self, store: OneCStore):
        self.store = store

    async def build(self, run_ids: list[str], spec: ProfileSpec) -> DatabaseProfile:
        """Сохранить новый профиль только по своим неизменяемым снимкам, без сети.

        Args:
            run_ids: 1–100 различных ID metadata_detail из CLI load. Разрешён
                partial только с единственной причиной details_profile_unverified;
                ошибки, лимиты и незавершённые запуски не допускаются.
            spec: Явные роли объектов/полей, ожидаемые типы и ручные UUID.

        Returns:
            Новый неизменяемый профиль с provenance каждого объекта, отпечатком
            и статусом synthetic/needs_review. Даже совпавшие поля не подтверждают
            бизнес-смысл, UUID, расширения и версию; бизнес-доступ не открывается.

        Raises:
            ValueError: Запуск чужой/неполный, метаданные некорректны либо
                назначение ссылается на отсутствующее поле/несовпадающий тип.
        """
        profile = await self._assemble(run_ids, spec)
        await self._save(profile)
        return profile

    async def _assemble(self, run_ids: list[str], spec: ProfileSpec) -> DatabaseProfile:
        if not 1 <= len(run_ids) <= 100 or len(set(run_ids)) != len(run_ids):
            raise ValueError("Нужны 1–100 различных запусков")
        objects = {}
        for run_id in run_ids:
            record = await self.store.get(run_id)
            result = record["result"] if record else None
            if result is None or result.kind != "metadata_detail":
                raise ValueError("Снимок метаданных недоступен")
            if (
                result.status != "partial"
                or result.pages != 1
                or result.rows != 1
                or result.warnings[-1:] != ["metadata_details_profile_unverified"]
            ):
                raise ValueError("Снимок неполон либо имеет ошибку/лимит")
            query = OneCRequest.model_validate(record["parameters"]["request"])
            if query.kind != "metadata_detail":
                raise ValueError("Параметры снимка не соответствуют результату")
            pages = [p async for p in self.store.iter_pages(run_id)]
            if len(pages) != 1:
                raise ValueError("Неполное происхождение снимка")
            obj = normalize_detail(decode_body(pages[0])["data"], query.filter, run_id)
            if obj.full_name in objects:
                raise ValueError("Повтор объекта: выберите одну версию")
            objects[obj.full_name] = obj
            if sum(len(o.fields) for o in objects.values()) > 10000:
                raise ValueError("Превышен бюджет полей профиля")
        for mapping in spec.mappings:
            obj = objects.get(mapping.object_name)
            if obj is None:
                raise ValueError("Назначение не подтверждено метаданными")
            if mapping.field:
                field = next(
                    (
                        f
                        for f in obj.fields
                        if (f.name, f.section, f.table)
                        == (mapping.field, mapping.section, mapping.table)
                    ),
                    None,
                )
                if field is None or (
                    mapping.expected_type is not None
                    and mapping.expected_type != field.type_text
                ):
                    raise ValueError("Поле или ожидаемый тип не подтверждены")
        for mapping in spec.stable_ids:
            if mapping.object_name not in objects or mapping.source_id.int == 0:
                raise ValueError("UUID требует известного объекта и непустого значения")
        evidence = tuple(objects[k] for k in sorted(objects))
        profile = DatabaseProfile(
            profile_id=uuid4(),
            owner_id=self.store.scope[0],
            database_id=self.store.scope[1],
            mode=self.store.scope[2],
            created_at=datetime.now(UTC),
            spec=spec,
            objects=evidence,
            fingerprint=_hash(
                {
                    "objects": {o.full_name: o.structure_hash for o in evidence},
                    "spec": spec.model_dump(mode="json"),
                }
            ),
            status="synthetic" if self.store.scope[2] == "mock" else "needs_review",
        )
        return profile

    async def _save(self, profile: DatabaseProfile):
        async with self.store.connect() as db:
            await db.execute(
                """CREATE TABLE IF NOT EXISTS onec_profiles (
                id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, database_id TEXT NOT NULL,
                mode TEXT NOT NULL, body TEXT NOT NULL)"""
            )
            await db.execute(
                "INSERT INTO onec_profiles VALUES (?, ?, ?, ?, ?)",
                (str(profile.profile_id), *self.store.scope, profile.model_dump_json()),
            )
            await db.commit()

    async def get(self, profile_id: str) -> DatabaseProfile | None:
        """Прочитать свой профиль без сети; неизвестный/чужой ID возвращает None."""
        async with self.store.connect() as db:
            async with db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='onec_profiles'"
            ) as cursor:
                if await cursor.fetchone() is None:
                    return None
            async with db.execute(
                "SELECT body FROM onec_profiles WHERE id=? AND owner_id=? AND database_id=? AND mode=?",
                (profile_id, *self.store.scope),
            ) as cursor:
                row = await cursor.fetchone()
        return DatabaseProfile.model_validate_json(row[0]) if row else None

    async def compare(
        self, profile_id: str, run_ids: list[str], spec: ProfileSpec | None = None
    ) -> Compatibility:
        """Сравнить с новыми снимками; не применять старый маппинг при изменении.

        Совпадение не доказывает актуальность всей базы, неизменность расширений
        или экономический смысл. Не создаёт/изменяет снимки и не запрашивает 1С.

        Args:
            profile_id: ID сохранённого профиля своей области из build.
            run_ids: Новые metadata_detail для всех выбранных объектов.
            spec: Необязательный новый контекст оператора. Изменение его
                версий/расширений/назначений делает профиль несовместимым.

        Returns:
            compatible_snapshot или incompatible и имена изменённых объектов.
            context_checked означает только сравнение описаний оператора,
            business_verified остаётся false. Старый снимок остаётся историей;
            incompatible запрещает использовать его как актуальный маппинг.

        Raises:
            ValueError: Профиль или снимки недоступны/неполны/некорректны.
        """
        original = await self.get(profile_id)
        if original is None:
            raise ValueError("Профиль недоступен")
        candidate = await self._assemble(run_ids, ProfileSpec())
        old = {o.full_name: o.structure_hash for o in original.objects}
        new = {o.full_name: o.structure_hash for o in candidate.objects}
        changed = tuple(
            sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k))
        )
        if spec is not None and spec != original.spec:
            changed += ("<profile_spec>",)
        return Compatibility(
            status="incompatible" if changed else "compatible_snapshot",
            changed_objects=changed,
            context_checked=spec is not None,
        )
