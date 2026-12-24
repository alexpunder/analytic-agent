"""Сверка срезов, документов и товарной аналитики без повторного сбора."""

from collections import defaultdict
from decimal import ROUND_HALF_UP
from decimal import Decimal as D

from src.analytics.scenarios import parse, simulate
from src.integrations.onec.odata_products import CostSale
from src.reports.assortment import Catalog, abc
from src.reports.owners.models import OwnerReport
from src.validation.archive import PERIODS, compare
from src.validation.coverage import DIRECT, MARKETS
from src.validation.direct import direct, ratio, rounded, values
from src.validation.documents import documents, inspect_pdf
from src.validation.markets import markets, reconcile, splits


def arith(report):
    checks = []
    for section in report.sections:
        for series in section.metric_series():
            now = series.current
            for role in ("previous", "year_ago"):
                prior = getattr(series, role)
                delta = getattr(series, role + "_change")
                if not prior or not delta or prior.value is None or now.value is None:
                    continue
                key = f"{now.id}/{role}"
                diff = now.value - prior.value
                checks.append(compare(key + "/absolute", diff, delta.absolute))
                checks.append(
                    compare(
                        key + "/percent",
                        ratio(diff, abs(prior.value), 100),
                        delta.percent,
                        applies=bool(prior.value) or delta.percent is not None,
                    )
                )
    summary, channels = report.sections[0].payload, report.sections[1].payload
    for role, series in (
        ("current", summary.series),
        ("previous", summary.comparable_previous),
        ("year_ago", summary.comparable_year_ago),
    ):
        scope = (
            summary.total_channels
            if role == "current"
            else getattr(summary, role + "_channels")
        )
        if not scope:
            continue
        line = next((x for x in series if x.current.definition_id == "revenue"), None)
        for tag in dict.fromkeys(("current", role)):
            numbers = [
                values(row, tag).get("revenue")
                for row in channels.rows
                if row.channel in scope
            ]
            expected = (
                sum(numbers)
                if None not in numbers and len(numbers) == len(scope)
                else None
            )
            checks.append(
                compare(
                    role + "/" + tag + "/sum",
                    expected,
                    getattr(line, tag).value if line and getattr(line, tag) else None,
                )
            )
    for row in channels.rows:
        for tag in ("current", "previous", "year_ago"):
            v = values(row, tag)
            prefix = "rask_" if row.channel in MARKETS else ""
            rev = v.get("revenue")
            cost = v.get(prefix + "cost")
            if rev is not None and cost is not None:
                gross = rev - cost
                checks.append(
                    compare(
                        f"{row.channel}/{tag}/gross",
                        gross if prefix else rounded(gross),
                        v.get(prefix + "gross_margin"),
                    )
                )
                checks.append(
                    compare(
                        f"{row.channel}/{tag}/margin",
                        ratio(gross, rev, 100),
                        v.get(prefix + "margin_percent"),
                    )
                )
    return checks


def products(report, catalog, key, run):
    checks = []
    turnover = {}
    span = report.context.periods.current
    days = (span.end - span.start).days + 1
    groups = defaultdict(list)
    for row in catalog.rows:
        groups[row.channel].append(row)
    for row in report.sections[3].payload.rows:
        name = row.channel
        ref = values(row)
        counts = reconcile([x.model_dump() for x in groups[name]], ref)
        if key == "nov":
            for check in splits(run, name, ref):
                check["metric"] = "split/" + check["metric"]
                counts.append(check)
        channel = next(x for x in report.sections[1].payload.rows if x.channel == name)
        counts.append(
            compare(
                "profit",
                ref.get("rask_operating_profit"),
                values(channel).get("rask_operating_profit"),
            )
        )
        for check in counts:
            check["metric"] = name + "/" + check["metric"]
            checks.append(check)
    for name, rows in groups.items():
        if name in catalog.incomplete:
            continue
        eligible = [
            x
            for x in rows
            if x.stock is not None
            and x.stock >= 0
            and x.units is not None
            and x.units >= 0
        ]
        turnover[name] = {
            "eligible": len(eligible),
            "over_90_days": [x.uid for x in eligible if x.stock * days > 90 * x.units],
        }
        ranked = sorted(
            [x for x in rows if x.revenue > 0], key=lambda x: (-x.revenue, x.uid)
        )
        classes = abc(rows)
        volume = sum(x.revenue for x in ranked)
        before = D(0)
        mismatch = 0
        for x in ranked:
            label = (
                "A"
                if before * 100 < volume * 80
                else "B"
                if before * 100 < volume * 95
                else "C"
            )
            mismatch += label != classes[x.uid]
            before += x.revenue
        checks.append(compare(name + "/abc", 0, mismatch, applies=bool(ranked)))
        item = next(
            (
                x
                for x in ranked
                if x.units and x.units > 0 and x.cost is not None and x.article
            ),
            None,
        )
        if item:
            _, after = simulate(
                parse("цена +5%, объём -3%", report, catalog, [item]), [item], "control"
            )
            checks.append(
                compare(
                    name + "/scenario",
                    rounded(item.revenue * D("1.0185")),
                    after.revenue,
                )
            )
            checks.append(
                compare(
                    name + "/scenario-gross",
                    rounded((item.revenue * D("1.05") - item.cost) * D(".97")),
                    after.gross,
                )
            )
    top = report.sections[5].payload.retail_online_top
    stats = [values(x).get("revenue") for x in top]
    if stats and None not in stats:
        checks.append(compare("top5_order", sorted(stats, reverse=True)[:5], stats))
    return {"checks": checks, "turnover": turnover}


def reference(report, control):
    checks = []
    rows = {x.channel: values(x) for x in report.sections[1].payload.rows}
    rows["total"] = values(report.sections[0].payload)
    for channel, amounts in control.items():
        for metric, amount in zip(
            ("revenue", "cost", "gross_margin", "operating_profit"),
            amounts,
            strict=False,
        ):
            name = (
                "rask_" + metric
                if channel in MARKETS and metric != "revenue"
                else metric
            )
            value = rows[channel].get(name)
            checks.append(
                compare(
                    channel + "/" + name,
                    amount,
                    int(value.quantize(D(1), rounding=ROUND_HALF_UP))
                    if value is not None
                    else None,
                )
            )
    return checks


def analytics(run):
    result = {
        "markets": markets(run),
        "periods": {},
        "invoices": {
            ch: run.read("invoice-" + ch)
            for ch in DIRECT
            if "invoice-" + ch in run.meta["files"]
        },
    }
    for key in PERIODS:
        if key not in run.meta["files"]:
            continue
        data = run.read(key)
        report = OwnerReport.model_validate(data["report"])
        catalog = Catalog.model_validate(data["catalog"])
        sales = [CostSale.model_validate(s) for s in data["sales"]]
        row = evaluate(run, key, report, catalog, sales)
        span = report.context.periods.current
        if span.start.year == 2026 and "books" in run.meta["files"]:
            for channel, docs in result["invoices"].items():
                amounts = [
                    x for x in docs if str(span.start) <= x["date"] <= str(span.end)
                ]
                if not amounts:
                    continue
                actual = sum((s.revenue for s in sales if s.channel == channel), D(0))
                checks = row["direct"]["checks"]
                ref = next(x for x in checks if x["metric"] == channel + "/lines")
                checks.extend(
                    [
                        compare(
                            channel + "/headers",
                            sum(D(x["expected"]) for x in amounts),
                            ref["actual"],
                        ),
                        compare(
                            channel + "/stock_rows",
                            sum(
                                D(x["actual"])
                                for x in amounts
                                if x["actual"] is not None
                            ),
                            actual,
                        ),
                    ]
                )
        row["positions"] = len(catalog.rows)
        row["pdf"] = documents(run, key, report, catalog)
        row["presentation"] = inspect_pdf(run, key, report, catalog)
        if key == "w49":
            row["reference"] = reference(
                report,
                run.read("reference") if "reference" in run.meta["files"] else {},
            )
        result["periods"][key] = row
        print("Проверен", key, flush=True)
    return result


def evaluate(run, key, report, catalog, sales):
    return {
        "report": report.id,
        "version": report.revision,
        "catalog": catalog.id,
        "incomplete": catalog.incomplete,
        "arithmetic": arith(report),
        "products": products(report, catalog, key, run),
        "direct": direct(run, key, report, sales),
    }
