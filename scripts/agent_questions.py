"""Дополнительные вопросы руководителя к реальным диалогам первой серии."""

import json
import sqlite3
from contextlib import closing

from scripts.agent_baseline import read_cases
from scripts.agent_field_cases import Case
from scripts.agent_field_score import contains, normalize
from src.reports.owners.summary import ForecastRef
from src.tools.products import archived_projection


def questions():
    """Проверить перефразирование, адресность пояснений и продолжение диалога."""
    metric = "get_owner_report|measure_performance"
    goods = "analyze_products"
    forecast = goods + "|review_forecast|get_owner_report"
    yield Case(
        "A01",
        "Какие три главных вывода для владельца из этой сводки? Подкрепи каждый цифрами.",
        "get_owner_report|compare_revenue|recommend_next_step",
        ("выручк|продаж",),
    )
    yield Case(
        "A02",
        "Сколько заработали на Ozon после расходов площадки?",
        metric,
        ("прибыл",),
        ("ozon.rask_operating_profit",),
    )
    yield Case(
        "A03",
        "Какое количество часов указано в разделе производства?",
        metric,
        ("час",),
        ("production.recorded_hours",),
    )
    yield Case(
        "A04",
        "Сколько выручки принесли WB и Ozon? Кто из них больше?",
        metric + "|compare_revenue",
        ("ozon", "wildberries|wb"),
        ("ozon.revenue", "wb.revenue"),
    )
    yield Case(
        "A05",
        "В чём разница между заказами и реализацией WB? Покажи обе суммы за эту неделю отчёта.",
        metric + "|define_metric",
        ("заказ", "продаж|реализац|выручк"),
        ("wb.orders_value", "wb.revenue"),
    )
    yield Case(
        "A06",
        "Что означает расхождение в суммах по Яндекс Маркету между сводкой и товарами?",
        "check_coverage|get_owner_report|analyze_products",
        (
            "яндекс",
            "сверк|расход|строки минус|разниц",
        ),
    )
    yield Case(
        "A07",
        "Какой вклад товаров WB в изменение выручки относительно прошлой недели?",
        "product_contributions",
        ("₽",),
    )
    yield Case(
        "A08",
        "А какая у него маржинальность в процентах?",
        goods,
        ("марж", "%"),
        parent="P03",
    )
    yield Case(
        "A09",
        "Откуда взялась цифра прогноза на восемь недель? Обоснуй коротко.",
        forecast,
        ("медиан", "wape|mae"),
        parent="F01",
    )
    yield Case(
        "A10",
        "Покажи последний прогноз и объясни, почему получилась такая величина.",
        forecast,
        ("сглажив", "wape|mae"),
        parent="F02",
    )
    yield Case(
        "A11",
        "Этот прогноз гарантирует такой объём продаж? На чём он основан?",
        forecast,
        ("не гарант|нельзя гарант", "истор|ретроспектив"),
        parent="F06",
    )
    yield Case(
        "A12",
        "А сколько штук по этому прогнозу придётся на первую неделю?",
        forecast,
        ("шт",),
        parent="F01",
    )
    yield Case(
        "A13",
        "А сколько штук по этому прогнозу придётся на последнюю неделю?",
        forecast,
        ("шт",),
        parent="F09",
    )
    yield Case(
        "A14",
        "Объясни простыми словами, что означает WAPE в этом прогнозе.",
        forecast,
        ("wape", "сумм.*ошиб|абсолютн.*ошиб|ошиб.*сумм|отклонен.*факт"),
        parent="F01",
    )
    yield Case(
        "A15",
        "Как изменится прибыль, если ничего больше не менять? Можно ли считать результат гарантией?",
        "simulate_scenario|get_owner_report",
        ("прибыл|марж", "условн|не гарант|нельзя"),
        parent="S01",
    )
    yield Case(
        "A16",
        "Вернись к сводке за ноябрь и назови общую выручку. Файл не нужен.",
        metric + "|create_owner_report",
        numbers=("total.revenue",),
        parent="F01",
        period="nov",
        document="none",
    )


def copy_profile(source, folder):
    """Использовать отдельные согласованные копии закрытой серии, сохранив версии."""
    rows = read_cases(source)
    if rows[0]["case"] != "card-week":
        raise ValueError("Ожидается завершённая полевая серия")
    metadata = json.loads((source / "versions.json").read_bytes())
    for name in ("owners.db", "memory.db", "plans.db"):
        path = source / name
        if name == "plans.db" and not path.exists():
            continue
        if (folder / name).exists():
            raise ValueError("Ожидается новый профиль")
        with (
            closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(folder / name)) as dst,
        ):
            src.backup(dst)
    return metadata, {row["case"]: row["dialog"] for row in rows}


async def supplement(checks, case, answer, row, store, report, previous, item):
    """Проверить объект продолжения, данные указанной недели и источник фактов."""
    text = normalize(answer.content)
    checks.update(
        version=answer.owner_report_id == report.id, basis=row["evidence"] > 0
    )
    if case.key == "A01":
        checks["three"] = (
            row["evidence"] >= 3
            and text.count("изменение") >= 3
            and "сопоставим" in text
        )
    if case.key == "A08":
        checks["sku"] = normalize(item.article) in text and contains(
            text, item.margin_percent
        )
    if case.parent.startswith("F") and case.key != "A16":
        data = previous.get("forecast_ref")
        projection = (
            await archived_projection(
                store, report.id, ForecastRef.model_validate(data)
            )
            if data
            else None
        )
        checks["same_projection"] = bool(
            projection
            and answer.forecast_ref
            and answer.forecast_ref.id == projection.id
        )
        if case.key in {"A12", "A13"}:
            values = projection.predictions if projection else {}
            day = (min if case.key == "A12" else max)(values, default=None)
            checks["week"] = bool(
                day and f"{day:%d.%m.%Y}" in text and contains(text, values[day])
            )
