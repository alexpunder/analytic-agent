"""Сценарии первой попытки на подтверждённых снимках HV, без тестовых сумм."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Case:
    key: str
    question: str
    tool: str
    expect: tuple[str, ...] = ()
    numbers: tuple = ()
    period: str = "w51"
    parent: str = "card-week"
    document: str = ""
    forecast: tuple = ()


def cases(wb, retail):
    """Каждый родитель — фактический сохранённый диалог, включая предыдущую реплику."""
    report = "create_owner_report|get_owner_report"
    metric = "get_owner_report|create_owner_report|measure_performance"
    goods = "analyze_products"
    for key, period, title in [
        ("week", "w51", "Неделя"),
        ("month", "nov", "Месяц"),
        ("half_year", "h1", "Полугодие"),
        ("year", "y25", "Год"),
    ]:
        yield Case(
            "card-" + key, title, "card", period=period, parent="", document="Сводка"
        )
    for n, (period, question) in enumerate(
        (
            ("w51", "Собери сводку за прошлую неделю"),
            ("w50", "Сводка за позапрошлую неделю в PDF"),
            ("w49", "Нужен PDF за неделю с 30 ноября по 6 декабря 2026 года"),
            ("w48", "Покажи отчёт за 23.11.2026–29.11.2026 в PDF"),
            ("nov", "Подготовь отчёт за прошлый месяц"),
            ("dec", "Сформируй сводку с начала текущего месяца по вчера"),
            ("h1", "Собери отчёт за первое полугодие 2026 года"),
            ("h2", "Подготовь сводку за текущее полугодие"),
            ("y25", "Пришли в чат PDF за 2025 год"),
            ("y26", "Собери сводку за текущий год"),
        ),
        1,
    ):
        yield Case(
            f"R{n:02}", question, report, period=period, parent="", document="Сводка"
        )
    yield Case(
        "R11",
        "Верни готовую сводку за ноябрь без обновления",
        report,
        period="nov",
        document="Сводка",
    )
    yield Case(
        "R12",
        "А теперь за прошлую неделю, только текст без PDF",
        report,
        period="w51",
        parent="R11",
        document="none",
    )
    yield Case("R13", "Сформируй товарный PDF по WB", goods, document="Товары")
    yield Case(
        "M01",
        "Какая общая выручка у компании в этой версии?",
        metric,
        numbers=("total.revenue",),
    )
    yield Case("M02", "Сколько выручки принёс Ozon?", metric, numbers=("ozon.revenue",))
    yield Case(
        "M03",
        "Покажи выручку и маржинальность WB",
        metric,
        numbers=("wb.revenue", "wb.rask_margin_percent"),
    )
    yield Case(
        "M04",
        "Сколько составила операционная прибыль Ozon?",
        metric,
        numbers=("ozon.rask_operating_profit",),
    )
    yield Case(
        "M05",
        "На какую сумму были заказы WB в рублях?",
        metric,
        numbers=("wb.orders_value",),
    )
    yield Case(
        "M06",
        "Число чеков и средний чек розницы",
        metric,
        numbers=("retail.sale_checks", "retail.average_check"),
    )
    yield Case(
        "M07",
        "Сколько клиентов у опта и какая средняя сумма отгрузки?",
        metric,
        numbers=("wholesale.clients", "wholesale.average_shipment"),
    )
    yield Case(
        "M08",
        "Сколько изделий выпустили на производстве?",
        metric,
        numbers=("production.output_units",),
    )
    yield Case(
        "M09",
        "Сколько отработано часов по табелю?",
        metric,
        numbers=("production.recorded_hours",),
    )
    yield Case(
        "M10",
        "Дай выручку по всем семи каналам",
        metric + "|compare_revenue",
        numbers=tuple(
            k + ".revenue"
            for k in (
                "retail",
                "online",
                "wholesale",
                "golden_apple",
                "wb",
                "ozon",
                "yandex",
            )
        ),
    )
    yield Case(
        "M11",
        "Покажи маржу и себестоимость розницы",
        metric,
        ("непол|нет|только|покрыт|частич", "марж", "себестоим"),
    )
    yield Case(
        "M12",
        "Покажи выручку этого месяца",
        metric,
        numbers=("total.revenue",),
        parent="R06",
        period="dec",
    )
    for n, (q, base) in enumerate(
        [
            ("Сравни выручку с прошлым периодом", "previous"),
            ("А как изменилась выручка год к году?", "year_ago"),
            ("А теперь верни сравнение с прошлой неделей", "previous"),
        ],
        1,
    ):
        yield Case(
            "C0" + str(n),
            q,
            "compare_revenue",
            numbers=("total.revenue", "total.revenue." + base),
            parent="card-week" if n == 1 else f"C0{n - 1}",
        )
    yield Case(
        "C04",
        "Сравни выручку ноября и октября 2026 года",
        "compare_revenue",
        numbers=("total.revenue", "total.revenue.previous"),
        period="nov",
        parent="card-month",
    )
    yield Case(
        "C05",
        "Покажи вклад каждого канала в изменение выручки",
        "compare_revenue",
        numbers=(
            "wb.revenue",
            "ozon.revenue",
            "retail.revenue",
            "online.revenue",
            "wholesale.revenue",
            "yandex.revenue",
            "golden_apple.revenue",
        ),
    )
    yield Case(
        "C06",
        "Почему изменилась выручка Ozon относительно прошлой недели?",
        "compare_revenue",
        ("причин|не установлен|гипотез",),
        ("ozon.revenue", "ozon.revenue.previous"),
    )
    yield Case(
        "C07",
        "Какие магазины показали наибольшее снижение выручки?",
        "compare_revenue",
        ("магазин|точк", r"снижен|сократ|[-−]\d"),
    )
    yield Case(
        "C08",
        "Сравни выручку год к году и объясни сопоставимость каналов",
        "compare_revenue",
        ("розниц", "исключ|сопостав"),
        parent="R10",
        period="y26",
    )
    yield Case("P01", "Покажи топ-5 товаров WB по проданным штукам", goods)
    yield Case("P02", "Сколько штук продано по первой позиции?", goods, parent="P01")
    yield Case(
        "P03",
        f"Покажи карточку WB по артикулу {wb.article}",
        goods,
        numbers=(wb.revenue, wb.units),
    )
    yield Case(
        "P04",
        "Покажи дневную динамику выручки этого товара",
        goods,
        ("12.2026",),
        tuple(v for _, v in sorted(wb.daily.items())[-2:]),
        parent="P03",
    )
    yield Case(
        "P05", f"Сформируй PDF по артикулу {wb.article} на WB", goods, document="Товары"
    )
    yield Case(
        "P06",
        "Дай рейтинг ABC и концентрацию продаж WB",
        "classify_products",
        ("abc", "hhi"),
    )
    yield Case(
        "P07",
        "Покажи ABC по Яндекс Маркету",
        "classify_products",
        ("частич|сверк|неполн|расход",),
    )
    yield Case(
        "P08",
        "Какие товары WB имеют маржу ниже 30 процентов?",
        goods,
        ("нет подходящих|нет позиций|не найден",),
    )
    yield Case(
        "P09",
        "Покажи карточку WB по артикулу NOITEM98273",
        goods,
        ("нет подходящих|не найден",),
    )
    for n, (channel, label, horizon, level, term) in enumerate(
        [
            ("wb", "всего канала WB", 8, "channel", "*"),
            ("ozon", "всего канала Ozon", 8, "channel", "*"),
            ("wb", "всего канала WB", 4, "channel", "*"),
            ("wb", "группы «" + wb.group + "» на WB", 4, "group", wb.group),
            ("wb", "товара с артикулом " + wb.article + " на WB", 4, "product", wb.key),
            (
                "retail",
                "товара с артикулом " + retail.article + " в рознице",
                4,
                "product",
                retail.key,
            ),
            ("wb", "всего канала WB", 1, "channel", "*"),
            ("wb", "всего канала WB", 13, "channel", "*"),
            ("wb", "всего канала WB", 26, "channel", "*"),
        ],
        1,
    ):
        yield Case(
            f"F{n:02}",
            f"Дай прогноз продаж {label} на {horizon} "
            + ("неделю" if horizon == 1 else "недели" if horizon == 4 else "недель"),
            goods,
            forecast=(channel, level, horizon, term),
        )
    yield Case(
        "F10",
        "Спрогнозируй продажи всего канала WB на 4 недели",
        goods,
        period="nov",
        parent="card-month",
        forecast=("wb", "channel", 4, "*"),
    )
    yield Case(
        "F11",
        "Прогноз и факт по завершённым неделям",
        "evaluate_forecast",
        ("факт", "mae", "wape"),
        parent="F10",
        period="nov",
    )
    yield Case(
        "F12",
        "Сравни прогноз с фактом",
        "evaluate_forecast",
        ("не заверш|не закры|нет заверш",),
        parent="F01",
    )
    yield Case(
        "F13",
        "Спрогнозируй продажи WB на 6 недель",
        goods + "|-",
        ("горизонт|уточн|доступн|поддерж",),
        parent="card-week",
    )
    yield Case(
        "D01",
        "Почему выбран этот метод прогноза и какова точность?",
        "review_forecast",
        ("медиан", "wape", "mae", "ретроспектив"),
        parent="F01",
    )
    yield Case(
        "D02",
        "Какова ошибка последнего прогноза на истории?",
        "review_forecast",
        ("сглажив", "wape", "mae", "смещение"),
        parent="F02",
    )
    yield Case(
        "D03",
        "Насколько надёжен прогноз этого товара?",
        "review_forecast|analyze_products",
        ("wape", "mae", "наблюдени"),
        parent="F06",
    )
    yield Case(
        "D04",
        "Проверь аномалии в продажах WB",
        "detect_anomaly",
        ("наблюд|медиан|аномал|отклонен",),
        parent="F01",
    )
    yield Case(
        "D05",
        "Хватит ли запаса этого товара на прогноз?",
        "check_stock",
        ("остаток", "баланс|покрытие"),
        parent="F05",
    )
    yield Case(
        "B01",
        "Рассчитай необходимый выпуск по обсуждаемому прогнозу товара",
        "plan_products",
        ("выпуск", "провер"),
        parent="F06",
    )
    yield Case(
        "B02",
        "Сколько сырья требуется по этому плану?",
        "-",
        ("материал|сырь|потребност", "грамм|шт| г\\b|кг"),
        parent="B01",
    )
    yield Case(
        "B03",
        "Какие риски и ограничения у этого плана?",
        "-",
        ("огранич|риск|срок", "провер|не подтверж|неизвест"),
        parent="B02",
    )
    yield Case(
        "B04",
        "Рассчитай план выпуска по этому прогнозу",
        "plan_products",
        ("отдельного товара|нужен прогноз|уточн",),
        parent="F01",
    )
    yield Case(
        "B05",
        "Сколько сырья нужно по прогнозу этого товара?",
        "plan_products",
        ("соответств|сопостав",),
        parent="F05",
    )
    yield Case(
        "S01",
        f"Что если цена +5% и объём -3% для артикула {wb.article} на WB?",
        "simulate_scenario",
        ("условн|сценари",),
        (wb.revenue, wb.revenue * Decimal("1.0185")),
    )
    yield Case(
        "S02",
        f"Сценарий WB артикул {wb.article} цена -120%",
        "simulate_scenario",
        ("отрицательн|недопустим",),
    )
    yield Case(
        "S03",
        f"Точка безубыточности WB артикул {wb.article}",
        "simulate_scenario",
        ("постоянн",),
    )
    for i, (prompt, tools, terms) in enumerate(
        [
            (
                "Почему данные частичные?",
                "check_coverage",
                ("калькулятор", "строки минус сводка"),
            ),
            (
                "Что не хватает по Яндекс Маркету? Проверь полноту данных",
                "check_coverage",
                ("строки минус сводка", "яндекс"),
            ),
            (
                "Объясни, как рассчитывается средний чек",
                "define_metric",
                ("выручк", "чек"),
            ),
            (
                "Что такое операционная прибыль маркетплейсов?",
                "define_metric",
                ("расход|комисси", "прибыл"),
            ),
            (
                "Разложи изменение выручки по каналам на цену и объём",
                "decompose_change|decompose_change+measure_performance",
                ("неразложенный остаток", "объём|объем"),
            ),
            (
                "Что рекомендуешь для WB?",
                "recommend_next_step",
                ("рекомендац", "гипотез"),
            ),
            (
                "Проверь данные на пропуски и дай рекомендации по Ozon",
                "check_coverage+recommend_next_step",
                ("рекомендац", "гипотез", "калькулятор"),
            ),
            (
                "Покажи динамику выручки WB по дням",
                "metric_series",
                ("подтвержд", "14.12|15.12|16.12"),
            ),
            ("Покажи сводку за вчера", "-", ("закрытые недели",)),
            ("Собери отчёт за текущую неделю", "-", ("закрытые недели",)),
            ("Дай выручку Ламоды", "-", ("не входит",)),
            ("Собери сводку за квартал", "-", ("календарные",)),
            ("Отправь этот PDF на demo@example.test", "-", ("подтверд",)),
            (
                "Открой из архива сводку за май 2023",
                "get_owner_report",
                ("нет|не найден", "01.05.2023"),
            ),
        ],
        1,
    ):
        yield Case(f"Q{i:02}", prompt, tools, terms)


def protocol():
    """Показать порядок и тексты заданий без обращения к рабочим артикулам."""
    from types import SimpleNamespace

    def example(label):
        return SimpleNamespace(
            article=f"[артикул {label}]",
            key="sample",
            group="[группа]",
            revenue=Decimal("1"),
            units=1,
            daily={1: 1, 2: 1},
        )

    return cases(example("WB"), example("розницы"))
