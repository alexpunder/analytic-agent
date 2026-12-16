"""Профиль строится по снимкам, не угадывает структуру и отклоняет несовместимость."""

import copy
import json
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from src.integrations.onec.models import OneCRequest
from src.integrations.onec.profile import (
    ProfileService,
    ProfileSpec,
    RoleMapping,
    StableIDMapping,
    normalize_detail,
)
from src.integrations.onec.store import OneCStore

pytestmark = pytest.mark.anyio
CHECK = "Документ.АА_ТестовыеЧеки"
STORE = "Справочник.АА_ТестовыеМагазины"


@pytest.fixture
def spec():
    return ProfileSpec(
        mappings=(
            RoleMapping(role="sale", object_name=CHECK),
            RoleMapping(
                role="store",
                object_name=CHECK,
                field="Магазин",
                expected_type="СправочникСсылка.АА_ТестовыеМагазины",
            ),
            RoleMapping(
                role="quantity",
                object_name=CHECK,
                field="Количество",
                table="Позиции",
                expected_type="Число",
            ),
        ),
        stable_ids=(
            StableIDMapping(
                role="example_store",
                object_name=STORE,
                source_id="00000000-0000-0000-0000-000000000001",
                evidence_note="Синтетический ID, запись не проверена",
            ),
        ),
    )


@pytest.fixture
async def snapshots(service):
    results = [
        await service.load(OneCRequest(kind="metadata_detail", filter=name))
        for name in (CHECK, STORE)
    ]
    return [r.run_id for r in results]


async def test_profile_save_reopen_provenance_no_network(
    service, snapshots, spec, monkeypatch
):
    profiles = ProfileService(service.store)

    async def forbidden(*args, **kwargs):
        raise AssertionError("Офлайн-профиль вызвал источник")

    monkeypatch.setattr(service, "load", forbidden)
    profile = await profiles.build(snapshots, spec)
    assert profile.status == "synthetic"
    assert not profile.business_verified and not profile.stable_ids_verified
    assert {o.source_run_id for o in profile.objects} == set(snapshots)
    assert await ProfileService(service.store).get(str(profile.profile_id)) == profile
    second = await profiles.build(list(reversed(snapshots)), spec)
    assert profile.profile_id != second.profile_id
    assert profile.fingerprint == second.fingerprint
    assert (
        await profiles.compare(str(profile.profile_id), snapshots)
    ).status == "compatible_snapshot"


@pytest.mark.parametrize(
    "scope",
    [
        ("other", "test-database", "mock"),
        ("test-owner", "other", "mock"),
        ("test-owner", "test-database", "live"),
    ],
)
async def test_profile_scope(service, snapshots, spec, scope):
    profiles = ProfileService(service.store)
    profile = await profiles.build(snapshots, spec)
    other = ProfileService(OneCStore(service.store.path, *scope))
    assert await other.get(str(profile.profile_id)) is None
    with pytest.raises(ValueError):
        await other.build(snapshots, spec)


@pytest.mark.parametrize(
    "patch",
    [
        {"field": "НетТакогоПоля"},
        {"expected_type": "Строка"},
        {"table": "НетТакойТаблицы"},
        {"object_name": "Документ.ПридуманноеИмя"},
        {"section": "Ресурсы"},
    ],
)
async def test_mapping_requires_matching_field_and_type(
    service, snapshots, spec, patch
):
    mapping = spec.mappings[1].model_copy(update=patch)
    with pytest.raises(ValueError):
        await ProfileService(service.store).build(
            snapshots, ProfileSpec(mappings=(mapping,))
        )


async def test_unknown_duplicate_and_non_detail_runs(service, snapshots):
    profiles = ProfileService(service.store)
    probe = await service.load(
        OneCRequest(kind="query", template_id="connection_probe_v1")
    )
    for ids in ([], ["unknown"], [snapshots[0]] * 2, [probe.run_id], snapshots * 51):
        with pytest.raises(ValueError):
            await profiles.build(ids, ProfileSpec())
    same_object = await service.load(OneCRequest(kind="metadata_detail", filter=CHECK))
    with pytest.raises(ValueError):
        await profiles.build([snapshots[0], same_object.run_id], ProfileSpec())


@pytest.mark.parametrize(
    "scenario", ["forbidden", "malformed", "timeout", "source_error"]
)
async def test_failed_snapshots_rejected(settings, scenario):
    from src.integrations.onec.service import OneCService

    settings.mock_scenario = scenario
    service = OneCService(settings)
    result = await service.load(OneCRequest(kind="metadata_detail", filter=CHECK))
    with pytest.raises(ValueError):
        await ProfileService(service.store).build([result.run_id], ProfileSpec())


async def test_schema_drift_invalidates_and_original_stays_immutable(
    service, snapshots, spec, install_transport
):
    profiles = ProfileService(service.store)
    original = await profiles.build(snapshots, spec)

    def changed(request, fallback):
        response = fallback(request)
        body = response.json()
        if body["data"]["ПолноеИмя"] == CHECK:
            body["data"]["Реквизиты"][2]["Тип"] = "Строка"
        return httpx.Response(200, json=body)

    install_transport(changed)
    current = [
        (await service.load(OneCRequest(kind="metadata_detail", filter=name))).run_id
        for name in (CHECK, STORE)
    ]
    comparison = await profiles.compare(str(original.profile_id), current)
    assert comparison.status == "incompatible"
    assert comparison.changed_objects == (CHECK,)
    assert await profiles.get(str(original.profile_id)) == original
    missing = await profiles.compare(str(original.profile_id), [current[1]])
    assert missing.status == "incompatible" and CHECK in missing.changed_objects


@pytest.fixture
async def detail(service, snapshots):
    pages = [json.loads(p) async for p in service.store.iter_pages(snapshots[0])]
    return pages[0]["data"]


@pytest.mark.parametrize(
    "mutation",
    [
        "wrong_name",
        "missing_fields",
        "missing_tables",
        "duplicate_field",
        "duplicate_table",
        "empty_type",
        "type_error",
        "truncated_types",
        "null_counts",
        "missing_table_fields",
        "empty_table_name",
    ],
)
async def test_invalid_metadata(detail, mutation):
    field = detail["Реквизиты"][0]
    match mutation:
        case "wrong_name":
            detail["ПолноеИмя"] = "Документ.Чужой"
        case "missing_fields":
            del detail["Реквизиты"]
        case "missing_tables":
            del detail["ТабличныеЧасти"]
        case "duplicate_field":
            detail["Реквизиты"].append(copy.deepcopy(field))
        case "duplicate_table":
            detail["ТабличныеЧасти"] *= 2
        case "empty_type":
            field["Тип"] = ""
        case "type_error":
            field["type_error"] = "private error"
        case "truncated_types":
            field.update(total_types_count=21, shown_types_count=20)
        case "null_counts":
            field.update(total_types_count=None, shown_types_count=None)
        case "missing_table_fields":
            del detail["ТабличныеЧасти"][0]["Реквизиты"]
        case "empty_table_name":
            detail["ТабличныеЧасти"][0]["Имя"] = ""
    with pytest.raises(ValueError):
        normalize_detail(detail, CHECK, "run")


async def test_fingerprint_stability_and_unknown_extension_changes(detail):
    original = normalize_detail(detail, CHECK, "old")
    detail["Синоним"] = "Другая подпись"
    detail["Реквизиты"].reverse()
    reordered = normalize_detail(detail, CHECK, "new")
    assert original.structure_hash == reordered.structure_hash
    detail["extension_marks"] = {"Собственный": True}
    assert (
        original.structure_hash != normalize_detail(detail, CHECK, "new").structure_hash
    )


async def test_register_dimensions_resources_and_fields(detail):
    name = "РегистрНакопления.АА_Тестовый"
    detail.update(
        ПолноеИмя=name,
        Имя="АА_Тестовый",
        ТипОбъектаМетаданных="РегистрНакопления",
        Измерения=[{"Имя": "Товар", "Тип": "СправочникСсылка.АА_ТестовыеТовары"}],
        Ресурсы=[{"Имя": "Количество", "Тип": "Число"}],
    )
    evidence = normalize_detail(detail, name, "run")
    assert {f.section for f in evidence.fields} == {"Измерения", "Реквизиты", "Ресурсы"}


async def test_specs_reject_duplicate_roles_and_unproven_id(service, snapshots, spec):
    with pytest.raises(ValidationError):
        ProfileSpec(mappings=(spec.mappings[0], spec.mappings[0]))
    with pytest.raises(ValidationError):
        RoleMapping(role="bad role", object_name=CHECK)
    zero = spec.stable_ids[0].model_copy(update={"source_id": UUID(int=0)})
    with pytest.raises(ValueError):
        await ProfileService(service.store).build(
            snapshots, ProfileSpec(stable_ids=(zero,))
        )


async def test_profile_get_before_any_creation(service):
    assert await ProfileService(service.store).get("unknown") is None


@pytest.mark.parametrize(
    "patch",
    [
        {"platform_version": "changed"},
        {"configuration_version": "changed"},
        {"extensions": ("new extension",)},
        {"source_timezone": "Europe/Moscow"},
    ],
)
async def test_manual_context_change_invalidates(service, snapshots, spec, patch):
    profiles = ProfileService(service.store)
    profile = await profiles.build(snapshots, spec)
    result = await profiles.compare(
        str(profile.profile_id), snapshots, spec.model_copy(update=patch)
    )
    assert result.status == "incompatible" and result.context_checked
    assert result.changed_objects == ("<profile_spec>",)
    matched = await profiles.compare(str(profile.profile_id), snapshots, spec)
    assert matched.context_checked and not matched.business_verified
    assert matched.status == "compatible_snapshot"
