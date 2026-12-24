"""Печатная карточка и отфильтрованный каталог из локального снимка."""

from html import escape
from string import Template

from src.reports.assortment import abc
from src.reports.owners.labels import period_label
from src.reports.owners.pdf_exports import weasyprint_executable
from src.reports.owners.presentation import CHANNELS
from src.reports.owners.weasy_pdf import ASSETS, render_html_pdf


def number(value):
    if value is None:
        return "—"
    return f"{value:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00")


def catalog_classes(rows, incomplete, assigned=None):
    if any(r.channel in incomplete or r.coverage for r in rows):
        return {}
    return abc(rows) if assigned is None else assigned


def product_html(report, catalog, rows, forecast=None, *, classes=None):
    if report.id != catalog.report_id or not rows:
        raise ValueError("Выберите непустой набор товаров из того же отчёта")
    classes = catalog_classes(
        catalog.rows if len(rows) == 1 and classes is None else rows,
        catalog.incomplete,
        classes,
    )
    title = rows[0].label if len(rows) == 1 else "Товарный отчёт"
    scope = period_label(report.context.periods.current)
    body = [f"<h1>{escape(title)}</h1><p>{escape(scope)}</p>"]
    cards = [
        ("Позиций", len(rows)),
        ("Выручка, ₽", sum(r.revenue for r in rows)),
        (
            "Реализация, шт.",
            sum(r.units for r in rows)
            if all(r.units is not None for r in rows)
            else None,
        ),
        ("Каналов", len({r.channel for r in rows})),
    ]
    body.append(
        '<div class="cards">'
        + "".join(
            f'<aside class="card"><p>{label}</p><h2>{number(value)}</h2></aside>'
            for label, value in cards
        )
        + "</div>"
    )
    if not classes:
        body.append(
            '<p class="callout">Показаны только доступные строки. Для этой выборки нет подтверждённой базы ABC.</p>'
        )
    for note in catalog.warnings:
        body.append(f'<p class="callout">{escape(note)}</p>')

    def table(labels, records):
        head = "".join(f"<th>{escape(title)}</th>" for title in labels)
        lines = "".join(
            "<tr>"
            + "".join(f"<td>{escape(str(value))}</td>" for value in values)
            + "</tr>"
            for values in records
        )
        return f"<table><thead><tr>{head}</tr></thead><tbody>{lines}</tbody></table>"

    body.append("<h2>Продажи и маржа</h2>")
    body.append(
        table(
            [
                "Товар и артикул",
                "Канал",
                "Шт.",
                "Выручка, ₽",
                "Цена, ₽",
                "Себест., ₽",
                "Маржа, %",
                "ABC",
            ],
            [
                (
                    f"{r.label} · {r.article}",
                    CHANNELS[r.channel],
                    number(r.units),
                    number(r.revenue),
                    number(r.price),
                    number(r.cost),
                    number(r.margin_percent),
                    classes.get(r.uid, "—"),
                )
                for r in rows
            ],
        )
    )
    if len(rows) == 1:
        row = rows[0]
        body.append("<h2>Экономика товара</h2>")
        body.append(
            table(
                [
                    "Заказы, шт.",
                    "Возвраты, шт.",
                    "Услуги, ₽",
                    "Валовая маржа, ₽",
                    "Опер. прибыль, ₽",
                    "Остаток, шт.",
                ],
                [
                    [
                        number(v)
                        for v in (
                            row.orders,
                            row.returned,
                            row.expenses,
                            row.margin,
                            row.profit,
                            row.stock,
                        )
                    ]
                ],
            )
        )
        if row.intervals:
            body.append("<h2>История реализации по неделям</h2>")
            body.append(
                table(
                    ["Период", "Выручка, ₽", "Продажи нетто, шт."],
                    [
                        (f"{a:%d.%m.%Y} – {b:%d.%m.%Y}", number(rev), number(qty))
                        for a, (b, rev, qty) in sorted(row.intervals.items())
                    ],
                )
            )
        if row.daily:
            body.append("<h2>Динамика за доступные даты</h2>")
            body.append(
                table(
                    ["Дата", "Выручка, ₽", "Продажи нетто, шт."],
                    [
                        (
                            d.strftime("%d.%m.%Y"),
                            number(v),
                            number(row.daily_units.get(d)),
                        )
                        for d, v in sorted(row.daily.items())
                    ],
                )
            )
    if forecast:
        body.append("<h2>Прогноз продаж · " + escape(forecast.label) + "</h2>")
        body.append(f"<p>{escape(forecast.description())}</p>")
        body.append(
            table(
                ["Начало недели", "Прогноз, шт."],
                [
                    (d.strftime("%d.%m.%Y"), number(v))
                    for d, v in sorted(forecast.predictions.items())
                ],
            )
        )
    body.append(
        '<aside class="callout">1С · товарные строки в штуках, без услуг. РАСК · реализация до СПП, расходы в базе площадки. База ABC — положительная выручка проверенной выборки. Прочерк означает отсутствие подтверждённого значения.</aside>'
    )
    css = (
        (ASSETS / "owner_print.css").read_text(encoding="utf-8")
        + "h1,h2{margin:12pt 0 7pt;overflow-wrap:anywhere} .cards{margin-top:12pt} .card{min-height:48pt} .callout{margin:9pt 0} td,th{font-size:8pt;text-align:right} td:first-child,th:first-child{text-align:left;width:22%}"
    )
    return Template(
        (ASSETS / "owner_print.html").read_text(encoding="utf-8")
    ).substitute(
        title=escape(title),
        period=escape(scope),
        snapshot=escape(f"Товары · {catalog.id}"),
        css=css,
        content="".join(body),
    )


def product_pdf(report, catalog, rows, forecast=None, *, classes=None):
    return render_html_pdf(
        product_html(report, catalog, rows, forecast, classes=classes),
        weasyprint_executable(),
    )
