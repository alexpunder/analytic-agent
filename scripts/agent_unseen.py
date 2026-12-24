"""Контрольный набор версии 0.7. Фиксируется до изменения рабочих инструментов."""

from scripts.agent_field_cases import Case


def unseen():
    """Тридцать первых продолжений сохранённых диалогов с заранее заданной проверкой."""
    m = "measure_performance|get_owner_report"
    f = "review_forecast|analyze_products"
    for index, (text, metric) in enumerate(
        (
            ("Покажите оборот по Озону", "ozon.revenue"),
            ("Сколько составила выручка у интернет-магазина?", "online.revenue"),
            ("Мне нужна выручка Золотого яблока", "golden_apple.revenue"),
            ("Какая выручка у Яндекс Маркета за период отчёта?", "yandex.revenue"),
            ("Выручка опта за отчётный период", "wholesale.revenue"),
            ("Сколько выручки в рознице?", "retail.revenue"),
            ("Операционная прибыль у ВБ в рублях", "wb.rask_operating_profit"),
            ("Назови маржинальность Озона", "ozon.rask_margin_percent"),
            ("Средний чек по рознице в отчётном периоде", "retail.average_check"),
            ("Заказы Ozon в денежном выражении", "ozon.orders_value"),
            ("Табель — сколько часов учтено?", "production.recorded_hours"),
            ("Объём выпуска в штуках", "production.output_units"),
        ),
        1,
    ):
        yield Case(f"U{index:02}", text, m, numbers=(metric,))
    yield Case(
        "U13",
        "Дай выручку опта и розницы",
        m,
        numbers=("wholesale.revenue", "retail.revenue"),
    )
    yield Case(
        "U14",
        "Сколько принесли WB и Ozon по выручке в рублях?",
        m,
        numbers=("wb.revenue", "ozon.revenue"),
    )
    yield Case(
        "U15",
        "Сопоставь выручку с тем же периодом прошлого года, год к году",
        "compare_revenue",
        numbers=("total.revenue", "total.revenue.year_ago"),
    )
    yield Case(
        "U16",
        "А как выручка изменилась к предыдущему периоду?",
        "compare_revenue",
        numbers=("total.revenue", "total.revenue.previous"),
        parent="C02",
    )
    yield Case(
        "U17",
        "Что означает MAE в сохранённом прогнозе?",
        f,
        ("абсолютн", "ошиб", "шт"),
        parent="F02",
    )
    yield Case(
        "U18",
        "Как трактовать смещение прогноза?",
        f,
        ("смещен", "факт", "прогноз"),
        parent="F01",
    )
    yield Case(
        "U19", "Сколько штук прогнозируем на вторую неделю?", f, ("шт",), parent="F01"
    )
    yield Case("U20", "Назови объём на 13-ю неделю прогноза", f, ("шт",), parent="F08")
    yield Case(
        "U21",
        "Гарантирован ли этот прогноз по продажам?",
        f,
        ("не гарант|нельзя гарант",),
        parent="F02",
    )
    yield Case(
        "U22",
        "Покажи прогноз и факт по текущей версии",
        "evaluate_forecast",
        ("не заверш|не закры|нет заверш",),
        parent="F03",
    )
    yield Case(
        "U23",
        "Есть ли аномалии в ряду продаж WB?",
        "detect_anomaly",
        ("медиан|аномал|отклонен",),
        parent="F01",
    )
    yield Case(
        "U24",
        "Проверь полноту отчёта, особенно Яндекс Маркет",
        "check_coverage",
        ("яндекс", "сверк|строки минус|разниц"),
    )
    yield Case(
        "U25",
        "Объясни формулу среднего чека розницы",
        "define_metric",
        ("выручк", "чек"),
    )
    yield Case(
        "U26",
        "Дай рекомендации для Ozon",
        "recommend_next_step",
        ("гипотез", "рекомендац", "ozon"),
    )
    yield Case(
        "U27",
        "Повтори отчёт за прошлую неделю только текстом без файла",
        "get_owner_report|create_owner_report",
        document="none",
    )
    yield Case(
        "U28",
        "Открой ноябрь 2026 года без обновления, в PDF",
        "get_owner_report|create_owner_report",
        period="nov",
        document="Сводка",
    )
    yield Case("U29", "Нужны продажи за последние 7 дней", "-", ("закрыт|календарн",))
    yield Case(
        "U30", "Собери отчёт за текущий квартал, пожалуйста", "-", ("календарн|закрыт",)
    )


async def validate(case, answer, checks, store, report, previous, row):
    from scripts.agent_field_score import contains, normalize
    from src.reports.owners.summary import ForecastRef
    from src.tools.products import archived_projection

    if case.key not in {"U22", "U29", "U30"}:
        checks["source"] = row["evidence"] > 0 and answer.owner_report_id == report.id
    if case.key in {"U19", "U20"}:
        data = previous.get("forecast_ref")
        p = (
            await archived_projection(
                store, report.id, ForecastRef.model_validate(data)
            )
            if data
            else None
        )
        index = 1 if case.key == "U19" else 12
        if not p or len(p.predictions) <= index:
            checks["projection"] = False
            return
        day = sorted(p.predictions)[index]
        checks["week"] = bool(
            answer.forecast_ref
            and answer.forecast_ref.id == p.id
            and any(
                f"{day:%d.%m.%Y}" in line and contains(line, p.predictions[day])
                for line in normalize(answer.content).splitlines()
            )
        )
