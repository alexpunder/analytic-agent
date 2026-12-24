"""Независимая арифметика по документам, строкам продаж и карточкам калькулятора."""

from collections import defaultdict
from decimal import ROUND_HALF_UP
from decimal import Decimal as D

from src.reports.owners.workbooks import CostProfile, normalized
from src.validation.archive import compare
from src.validation.coverage import DIRECT


def rounded(value):
    return value.quantize(D(".01"), rounding=ROUND_HALF_UP)


def ratio(n, d, scale=1):
    if n is not None and d:
        return rounded(D(n) * scale / d)
    return None


def values(part, role="current"):
    return {
        s.current.definition_id: getattr(s, role).value
        for s in part.series
        if getattr(s, role) is not None
    }


def audit_cost(rows, books, channel, period):
    profile = CostProfile.model_validate(books["profile"])
    applies = (
        profile.valid_from
        <= period.start
        <= period.end
        <= (profile.pilot_through or profile.valid_through)
    )
    book = books["book"]
    cards = defaultdict(list)
    for link in profile.links:
        cards[link.item].append(link)
    missing = []
    controls = []
    known = direct = positive = total = count = pieces = weighted = D(0)
    for row in rows:
        qty = row.units
        total += max(D(0), row.revenue)
        pieces += abs(qty or 0)
        amount = None
        reason = "нет карточки"
        options = cards[row.item]
        selected = next((x for x in options if x.channel == channel), None) or next(
            (x for x in options if x.channel is None), None
        )
        if (
            not selected
            and options
            and len({(normalized(x.label), normalized(x.card)) for x in options}) == 1
            and all(x.factor == x.divisor for x in options)
        ):
            selected = options[0]
        if not applies:
            reason = "период цен"
        elif row.coffee:
            amount = row.revenue / 4
        elif channel == "wholesale" and row.item in profile.wholesale_at_revenue:
            amount = row.revenue
        elif (
            channel == "golden_apple"
            and row.item in profile.reseller_packs
            and qty is not None
        ):
            amount = qty * D(
                book["boxes"][normalized(profile.reseller_packs[row.item])]
            )
        elif (
            selected
            and qty is not None
            and normalized(selected.label) == normalized(row.label)
        ):
            card = book["cards"].get(normalized(selected.card))
            if card:
                amount = (
                    (sum(map(D, card)) + D(book["labor"]))
                    * qty
                    * selected.factor
                    / selected.divisor
                )
            else:
                reason = "карточка отсутствует в книге"
        elif (
            row.kind == "Услуга" or row.item in profile.weighted_cost_items
        ) and row.revenue:
            weighted += row.revenue
            reason = "косвенная оценка"
        elif qty is None:
            reason = "нет штучной единицы"
        elif selected:
            reason = "несовпадение наименования"
        if amount is None:
            if row.revenue or qty:
                missing.append([str(row.item), reason])
            if row.cost is not None:
                controls.append(compare(str(row.item), None, row.cost))
        else:
            direct += amount
            positive += max(D(0), row.revenue)
            known += row.revenue
            count += abs(qty or 0)
            controls.append(compare(str(row.item), rounded(amount), row.cost))
    full = applies and rows and not any(m[1] != "косвенная оценка" for m in missing)
    net = (
        rounded(direct + weighted * direct / known)
        if full and weighted and known > 0
        else rounded(direct)
        if full and not weighted
        else None
    )
    return {
        "period": [period.start, period.end],
        "pilot": applies and period.end > profile.valid_through,
        "skus": len(rows),
        "covered": len(controls),
        "piece_coverage": ratio(count, pieces, 100),
        "revenue_coverage": ratio(positive, total, 100),
        "cost": net,
        "covered_cost": rounded(direct) if applies else None,
        "missing": missing,
        "checks": controls,
    }


def direct(run, key, report, sales):
    checks = []
    costs = {}
    files = run.meta["files"]
    summary, channels, retail, _, commercial, production, _ = [
        x.payload for x in report.sections
    ]
    revenue = {row.channel: values(row).get("revenue") for row in channels.rows}
    if "books" in files:
        books = run.read("books")
        for ch in DIRECT:
            lines = [s for s in sales if s.channel == ch]
            info = costs[ch] = audit_cost(
                lines, books, ch, report.context.periods.current
            )
            actual = values(next(x for x in channels.rows if x.channel == ch))
            checks.append(
                compare(
                    ch + "/lines",
                    sum((s.revenue for s in lines), D(0)) if lines else None,
                    revenue[ch],
                )
            )
            for expected, metric in [
                ("cost", "cost"),
                ("covered_cost", "cost_covered_rows"),
                ("revenue_coverage", "cost_revenue_coverage"),
            ]:
                checks.append(
                    compare(
                        ch + "/" + metric,
                        info[expected],
                        actual.get(metric),
                        applies=info["covered_cost"] is not None,
                    )
                )
    if "register-" + key in files:
        reg = run.read("register-" + key)
        checks.append(
            compare("register", "matched", (reg["register_check"] or {}).get("status"))
        )
        source = reg["audit"]["candidate"]
        if source:
            checks.append(
                compare(
                    "retail/net",
                    D(source["sales_after_exclusions"])
                    - D(source["returns_after_exclusions"]),
                    revenue["retail"],
                )
            )
        stores = {s["store_id"]: s["candidate"] for s in reg["stores"] or []}
        for item in [retail, *retail.stores]:
            name = "retail" if item is retail else item.entity.id
            data = source if item is retail else stores.get(name)
            if not data:
                checks.append(compare(name, None, values(item).get("revenue")))
                continue
            n = data["sale_documents_with_included_lines"]
            units = D(data["net_quantity_including_services"])
            money = D(data["net_revenue"])
            for metric, num in (
                ("average_check", ratio(money, n)),
                ("items_per_check", ratio(units, n)),
                ("sale_checks", n),
                ("units", units),
                ("revenue", money),
            ):
                checks.append(
                    compare(name + "/" + metric, num, values(item).get(metric))
                )
    if "invoices-" + key in files:
        invoices = run.read("invoices-" + key)
        ids = [doc["id"] for rows in invoices.values() for doc in rows]
        checks.append(compare("duplicate_invoices", 0, len(ids) - len(set(ids))))
        totals = []
        for row in commercial.rows:
            if row.channel not in invoices:
                continue
            docs = invoices[row.channel]
            buyers = defaultdict(D)
            for x in docs:
                buyers[x["buyer"]] += D(x["amount"])
            amount = sum(buyers.values(), D(0))
            totals.append(amount)
            expected = {
                "revenue": amount,
                "average_shipment": ratio(amount, len(docs)),
                "clients": len(buyers),
                "shipment_documents": len(docs),
                "revenue_per_client": ratio(amount, len(buyers)),
            }
            if row.channel == "wholesale":
                expected["top5_share"] = ratio(
                    sum(sorted(buyers.values())[-5:]), amount, 100
                )
            for metric, num in expected.items():
                checks.append(
                    compare(row.channel + "/" + metric, num, values(row).get(metric))
                )
        checks.append(
            compare(
                "shipment_total",
                sum(totals),
                values(summary).get("onec_shipment_revenue"),
            )
        )
    if "hours-" + key in files and "assemblies-" + key in files:
        hours = run.read("hours-" + key)
        output = run.read("assemblies-" + key)["output"] or {}
        for row in production.areas:
            area = row.entity.id
            data = values(row)
            qty = output.get(area)
            raw = hours["hours"].get(area)
            h = D(raw) if raw is not None else None
            checks.append(
                compare(
                    area + "/output_units",
                    qty,
                    data.get("output_units")
                    if data.get("output_units") is not None
                    else data.get("recorded_output_units"),
                )
            )
            if h is None:
                checks.append(compare(area + "/hours", None, data.get("hours")))
                continue
            used = (
                data["hours"]
                if data.get("hours") is not None
                else data.get("recorded_hours")
            )
            checks.append(compare(area + "/hours_before_assignment", h, used))
            if "allocated-" + key in files:
                assigned = run.read("allocated-" + key)["hours"].get(area)
                checks.append(
                    compare(
                        area + "/hours_after_assignment",
                        D(assigned) if assigned is not None else None,
                        used,
                    )
                )
            if used is not None:
                pay = rounded(
                    used
                    * D(
                        {"candles": "486.5", "diffusers": "503.1", "body": "490.8"}[
                            area
                        ]
                    )
                )
                for metric, num in (
                    ("productivity", ratio(qty, used)),
                    ("estimated_labor", pay),
                    ("labor_per_item", ratio(pay, qty)),
                ):
                    alt = "recorded_" + metric.removeprefix("estimated_")
                    checks.append(
                        compare(
                            area + "/" + metric,
                            num,
                            data.get(metric)
                            if data.get(metric) is not None
                            else data.get(alt),
                        )
                    )
    return {"checks": checks, "costs": costs}
