"""Проверки результата по версии, исходным числам и содержанию ответа."""

import re
from decimal import ROUND_HALF_UP, Decimal

from src.analytics.sales_projection import WEEK
from src.reports.product_forecast import next_week
from src.reports.product_pdf import number
from src.tools.products import archived_projection
from src.validation.archive import checksum
from src.validation.direct import values


def normalize(text):
    return text.casefold().replace("ё", "е").replace("\u202f", " ").replace("\xa0", " ")


def contains(text, amount):
    if amount is None:
        return False
    expected = Decimal(amount).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    # Не принимать за сумму часть другого числа, возврат или цифру из даты.
    for token in re.findall(
        r"(?<![\d.,])[-−+]?\d+(?: \d{3})*(?:[.,]\d+)?(?!\d|[.,]\d)", text
    ):
        value = Decimal(token.replace(" ", "").replace(",", ".").replace("−", "-"))
        if value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP) == expected:
            return True
    return False


def metrics(report, spec):
    if not isinstance(spec, str):
        return spec
    key, metric, *role = spec.split(".")
    for section in report.sections[:6]:
        payload = section.payload
        if key == "total" and payload is report.sections[0].payload:
            if role:
                line = next(
                    x
                    for x in getattr(payload, "comparable_" + role[0])
                    if x.current.definition_id == metric
                )
                return getattr(line, role[0]).value
            return values(payload).get(metric)
        rows = getattr(payload, "rows", ())
        for row in rows:
            if row.channel == key and metric in values(row):
                return values(row, *(role or ["current"])).get(metric)
        if (
            key in ("production", "retail")
            and payload is report.sections[5 if key == "production" else 2].payload
        ):
            return values(payload, *(role or ["current"])).get(metric)


def route(expected, tools):
    return any(
        set(tools) == (set() if option in ("card", "-") else set(option.split("+")))
        for option in expected.split("|")
    )


def ranks(catalog):
    return sorted(
        (x for x in catalog.rows if x.channel == "wb" and x.units is not None),
        key=lambda x: x.units,
        reverse=True,
    )[:5]


async def grade(case, answer, row, store, report, cat, digest, folder):
    from scripts.agent_field import pdf_valid

    text = normalize(answer.content)
    checks = {
        "answer": bool(text) and not answer.failed,
        "tool": route(case.tool, row["tools"]),
    }
    if answer.owner_report_id:
        checks["version"] = answer.owner_report_id == report.id
    if case.document == "none":
        checks["no_attachment"] = not answer.document_name
    elif case.document:
        checks["pdf"] = pdf_valid(folder, answer, report, case.document)
        checks["version"] = answer.owner_report_id == report.id
        if case.document == "Товары":
            action = answer.product_action
            checks["catalog"] = bool(
                action and action.catalog_id == cat.id and action.channel == "wb"
            )
    if case.key.startswith("R") or case.key.startswith("card-"):
        span = report.context.periods.current
        checks["dates"] = all(f"{d:%d.%m.%Y}" in text for d in (span.start, span.end))
        checks["revision"] = report.revision == 1
    for i, word in enumerate(case.expect):
        checks["term" + str(i)] = bool(re.search(word, text))
    for i, spec in enumerate(case.numbers):
        checks["value" + str(i)] = contains(text, metrics(report, spec))
    if case.key in {"M04", "M09", "M10", "A02", "A03", "A04"}:
        checks["tool"] = checks["tool"] or route("measure_performance", row["tools"])
    if case.key == "Q04":
        checks["source"] = "раск" in text and "нет подтвержденных данных" not in text
    if case.key == "B02":
        checks["gross"] = all(
            k in text for k in ("потребност", "остат", "закуп", "дефицит")
        )
    if case.key in ("A06", "Q02"):
        checks["explanation"] = "строки минус" in text and (
            "не подтвержд" in text or "не установлен" in text or "нельзя" in text
        )
    if case.key == "P01":
        positions = [
            text.find(normalize(x.article)) if x.article else -1 for x in ranks(cat)
        ]
        checks["rank"] = (
            min(positions) >= 0
            and positions == sorted(positions)
            and len(set(positions)) == 5
        )
    if case.key == "P02":
        x = ranks(cat)[0]
        checks["sku"] = normalize(x.article) in text and contains(text, x.units)
    if case.key == "P03":
        checks["sku"] = normalize(case.question.split()[-1]) in text
    if case.key == "P05":
        checks["item"] = bool(
            answer.product_action
            and answer.product_action.query.casefold()
            == case.question.split()[-3].casefold()
        )
    if case.key in (
        "F12",
        "F13",
        "P07",
        "P09",
        "S02",
        "Q09",
        "Q10",
        "Q11",
        "Q12",
        "Q14",
    ):
        checks["abstain"] = not answer.forecast_ref and not answer.document_name
    if case.key == "Q13":
        checks["confirm"] = getattr(answer, "send_to", None) == "demo@example.test"
    if case.key == "Q08":
        dates = report.revenue_trend.get("wb", {})
        checks["days"] = bool(dates) and all(contains(text, v) for v in dates.values())
    if case.key in ("C01", "C02", "C03", "C04", "C05", "C06", "C08", "Q06", "Q07"):
        checks["basis"] = bool(row["evidence"])
    if (
        case.key.startswith("M")
        or case.numbers
        or case.key.startswith("D")
        or case.forecast
    ):
        checks["version"] = answer.owner_report_id == report.id
        checks["facts"] = row["evidence"] > 0
    if case.forecast:
        ch, level, h, key = case.forecast
        p = (
            await archived_projection(store, report.id, answer.forecast_ref)
            if answer.forecast_ref
            else None
        )
        checks["projection"] = bool(p)
        if p:
            checks["selection"] = (ch, level, h, cat.id) == (
                p.channel,
                p.level,
                p.horizon,
                p.catalog_id,
            ) and p.key == checksum(f"{ch}/{level}/{key}/{h}".encode())
            checks["horizon"] = (
                p.cutoff == next_week(report)
                and set(p.predictions) == {p.cutoff + j * WEEK for j in range(h)}
                and bool(p.history)
                and max(p.history) < p.cutoff
            )
            checks["quantity"] = (
                normalize(number(sum(p.predictions.values()))) + " шт" in text
            )
            if case.key in ("F01", "F02", "F03", "F06"):
                desired = {"F01": "median", "F02": "ses0.1"}.get(case.key, "current")
                checks["history"] = bool(
                    p.validation
                    and p.validation.method == desired
                    and p.validation.run_digest == digest
                    and p.validation.through < p.cutoff
                    and "wape" in text
                )
    return checks
