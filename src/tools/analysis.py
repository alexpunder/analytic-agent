"""Предметные операции с фиксированным поручением и проверяемыми ссылками."""

import re
from dataclasses import dataclass

from src.analytics.business import concentration, inventory
from src.chat import strategy
from src.chat.events import progress
from src.chat.intents import current
from src.chat.selection import remember
from src.reports.assortment import latest
from src.reports.owners.constants import METRIC_SPECS
from src.reports.owners.coverage import coverage
from src.reports.owners.discussion import methodology_facts, snapshot_ref
from src.reports.owners.labels import metric_value
from src.reports.owners.presentation import CHANNELS, missing_reason
from src.reports.owners.summary import OwnerReportView, ReportFactView
from src.reports.product_pdf import number
from src.tools import products
from src.tools.calendar import PeriodIssue

TITLES = {
    **strategy.TITLES,
    "compare_revenue": "Вклад каналов в изменение выручки",
    "decompose_change": "Факторы изменения выручки и маржи",
    "detect_anomaly": "Отклонения от истории",
    "product_contributions": "Вклад товаров",
    "review_forecast": "Проверка прогноза",
    "evaluate_forecast": "Прогноз и факт",
    "simulate_scenario": "Условный вариант",
    "recommend_next_step": "Основания и рекомендации",
    "check_coverage": "Полнота и источники",
    "define_metric": "Методика расчёта",
    "measure_performance": "Показатели и сравнение",
    "classify_products": "Структура продаж",
    "metric_series": "Динамика показателя",
    "check_stock": "Запасы и прогноз",
}


def tasks(intent):
    if not intent:
        return []
    if getattr(intent, "study_action", None) in strategy.TITLES:
        return [intent.study_action]
    if getattr(intent, "drill", None):
        return ["product_contributions"]
    if getattr(intent, "proposed", ()):
        return [
            {
                "measure": "measure_performance",
                "compare": "measure_performance",
                "coverage": "check_coverage",
                "recommend": "recommend_next_step",
            }[key]
            for key in intent.proposed
        ]
    s = intent.prompt.lower().replace("ё", "е")

    def has(pattern):
        return bool(re.search(pattern, s))

    jobs = []
    if (
        has("главн.*вывод|ключев.*вывод|сделай вывод|что важн|на что обратить внимание")
        and not intent.article
        and not set(intent.actions).intersection({"forecast", "scenario", "plan"})
    ):
        return ["recommend_next_step"]
    if "scenario" in intent.actions:
        jobs.append("simulate_scenario")
        if "quality" in intent.actions:
            jobs.append("check_coverage")
        return jobs
    if (
        has("по дням|по месяцам|временной ряд|дневн.*выруч")
        and not intent.article
        and "product" not in intent.actions
    ):
        jobs.append("metric_series")
    if has(
        "разлож.*(?:марж|цен|структур|фактор|выручк)|факторн|цен.+объ[её]м|влияни.*чек|драйвер|почему.*марж|причин.*марж|цен.*структур.*продаж"
    ) and not (intent.article or intent.group):
        jobs.append("decompose_change")
    if has("аномал|выброс|нетипичн"):
        jobs.append("detect_anomaly")
    if has("вклад.*(?:товар|артикул|sku)|товар.*(?:вклад|потянул.*выручк)"):
        jobs.append("product_contributions")
    if has(
        r"ошибк.*(?:закрыт|завершивш)\w* прогноз|прогноз.*(?:факт|сбыл|сбыва|оправдал)|факт.*прогноз|план.факт прогноз"
    ):
        jobs.append("evaluate_forecast")
    elif (
        "forecast" in intent.actions
        and not has("сырь|план выпуск|запас|покрыти|аномал|выброс")
        and has(
            r"гарант|смещен|откуда|обосн|почему|объясни метод|последн\w* прогноз|(?:перв|втор|трет|четверт|последн|следующ)\w* недел|\d+-(?:ю|ую|й|я|ой) недел|недел\w* №|(?:с |недел\w* )\d+\s*(?:-й )?(?:по|до|[-–—])\s*\d+|по неделям|все недели|весь горизонт"
        )
    ) or has(
        "готовност.*истор|пригодн.*истор|сравни метод|альтернатив.*прогноз|wape|mae|объясни прогноз|непрерывн.*истор|(?:довер|ошиб|точн|над[её]жн|качеств|достоверн).*прогноз|прогноз.*(?:довер|ошиб|точн|над[её]жн|качеств|достоверн)"
    ):
        jobs.append("review_forecast")
    if "quality" in intent.actions:
        jobs.append("check_coverage")
    if (
        has(
            r"как (?:счит|рассчит|рассчитыв)|формул|определение|что такое|что значит|методик"
        )
        and intent.metrics
    ):
        jobs.append("define_metric")
    if "top5_share" in intent.metrics:
        return ["measure_performance"]
    if has(r"\b(?:abc|авс|абс|xyz|hhi)\b|концентраци|дол[яию] топ"):
        jobs.append("classify_products")
    if has(
        r"покрыти\w* (?:запас|спрос|прогноз)|хватит ли|дефицит|остат[ок]+.*прогноз|оборачиваемост|реализаци.*остатк|продаж.*остатк"
    ):
        jobs.append("check_stock")
    # У вопроса о числе есть проверяемый адрес. Не поручать модели поиск
    # нужного показателя по первым строкам произвольного раздела.
    precise = (
        not set(intent.actions).intersection(
            {"forecast", "plan", "refresh", "open", "product"}
        )
        and ("recommend" not in intent.actions or "compare" in intent.actions)
        and (
            not getattr(intent, "pdf", False)
            or "report" in intent.actions
            and bool(intent.channels)
        )
    )
    compare_revenue = intent.metrics == ("revenue",) and (
        "compare" in intent.actions
        or intent.baseline == "year_ago"
        and not intent.channels
        or has("почему|вклад|как измен|снижени")
    )
    if (
        precise
        and intent.metrics
        and not intent.article
        and (
            not jobs or jobs == ["check_coverage"] and has("покаж|сколько|назови|вывед")
        )
        and not has("по магазинам|какие магазины")
        and (intent.detail == "channels" or not has("топ|рейтинг"))
        and (
            not compare_revenue
            or intent.channel
            and not intent.reference
            and not has("почему|причин|вклад|фактор")
            or (has("по каналам") or len(intent.channels) > 1)
            and not intent.channel_contribution
            and intent.reference is None
            and not has("вклад|почему|причин|сопоставимость")
            and not intent.direction
        )
    ):
        jobs.insert(0, "measure_performance")
    if "recommend" in intent.actions:
        jobs.append("recommend_next_step")
    return jobs


def measure(report, intent):
    """Выдать все запрошенные срезы со ссылкой и причиной каждого пропуска."""
    from src.chat.requirements import AnswerRequirements

    result = AnswerRequirements.from_intent(report, intent).validate(report)
    facts = []

    def add(text, refs):
        facts.append(
            ReportFactView(
                id=f"measure-{len(facts)}",
                text=text,
                section=TITLES["measure_performance"],
                source_refs=tuple(dict.fromkeys(refs)) or (report.id,),
            )
        )

    for slot, m in result.rows:
        key, channel = slot
        name = CHANNELS.get(channel, "Компания")
        label = f"{name} · {METRIC_SPECS[key][0]}"
        if m is None:
            reason = (
                "разные значения в разделах, нужна сверка"
                if slot in result.conflicts
                else "нет подтверждённых данных"
            )
            add(f"{label} — {reason}.", ())
            continue
        p = m.current
        refs = list(p.source_refs)
        text = f"{label} — {metric_value(p)}"
        if p.value is None:
            text = f"{label} — нет данных. {missing_reason(p).rstrip('.')}"
        elif intent.baseline != "selected":
            base = getattr(m, intent.baseline)
            delta = getattr(m, intent.baseline + "_change")
            if (
                base
                and base.value is not None
                and base.channel == p.channel
                and base.definition_id == key
                and base.unit == p.unit
                and delta
                and delta.absolute is not None
            ):
                refs.extend(base.source_refs)
                text += f". За {base.period.start:%d.%m.%Y}–{base.period.end:%d.%m.%Y} — {metric_value(base)}"
                if p.unit == "percent":
                    text += f", изменение {number(p.value - base.value)} п.п."
                elif delta.percent is not None:
                    text += f", изменение {number(delta.percent)} %"
                else:
                    text += ", процент не определён"
            elif "compare" in intent.actions:
                text += ". Сопоставимой базы нет"
        add(text.rstrip(".") + ".", refs)
    if any(
        slot == ("revenue", None) and m and m.current.value is None
        for slot, m in result.rows
    ):
        # У компании может отсутствовать общий итог при наличии части каналов.
        coverage_result = AnswerRequirements(
            report.id, (("covered_revenue", None),)
        ).validate(report)
        partial = coverage_result.rows[0][1]
        summary = report.sections[0].payload
        if partial and partial.current.value is not None and summary.total_channels:
            text = "Выручка только по доступным каналам — " + metric_value(
                partial.current
            )
            text += ". Учтены " + ", ".join(CHANNELS[c] for c in summary.total_channels)
            if summary.missing_revenue_channels:
                text += ". Нет сопоставимых сумм по каналам " + ", ".join(
                    CHANNELS[c] for c in summary.missing_revenue_channels
                )
            add(text + ".", partial.current.source_refs)
    if {"orders_value", "revenue"} <= set(intent.metrics):
        add(
            "Заказы — сумма оформленных заказов. Выручка отражает реализации за вычетом возвратов. Заказ и реализация могут приходиться на разные недели. По этим суммам нельзя определить выкуп одной группы заказов.",
            (report.id,),
        )
    if (
        len(intent.metrics) == 1
        and len(result.rows) > 1
        and re.search(
            "больше|меньше|лидер|рейтинг|сравни|сопостав", intent.prompt, re.I
        )
    ):
        values = [
            (m.current.value, CHANNELS[c], m.current)
            for (_, c), m in result.rows
            if c and m and m.current.value is not None
        ]
        if (
            len(values) == len(result.rows)
            and len({(p.unit, p.currency) for _, _, p in values}) == 1
        ):
            low = "меньше" in intent.prompt.lower()
            values.sort(key=lambda t: t[0], reverse=not low)
            names = ", ".join(n for v, n, p in values if v == values[0][0])
            highest = "Минимум" if low else "Максимум"
            add(
                f"{highest} среди выбранных каналов — {names}.",
                tuple(ref for _, _, p in values for ref in p.source_refs),
            )
    if len(facts) > 56:
        raise PeriodIssue("Уточните не более восьми показателей для всех каналов.")
    return OwnerReportView(
        run=snapshot_ref(report),
        facts=tuple(facts),
        show_all=True,
        notice=None
        if result.status == "complete"
        else "Часть значений не подтверждена. Пропуски не равны нулю.",
    )


@dataclass
class Analysis:
    app: object
    store: object
    report: object
    intent: object
    forecast: object
    previous: str | None
    catalog: object = None
    projection: object = None
    actuals: dict | None = None
    rows: tuple = ()
    refs: tuple = ()

    async def load(self, *, all_rows=False, forecast=False):
        i = self.intent
        if forecast and self.forecast:
            self.projection = await products.archived_projection(
                self.store, self.report.id, self.forecast
            )
        version = i.catalog_id or (
            self.projection.catalog_id if self.projection else None
        )
        cat = await latest(self.store, self.report.id, version=version)
        if not cat and not version and "open" not in i.actions:
            cat = await products.collect_catalog(
                self.store, self.report.id, progress=progress.get()
            )
        if not cat or cat.report_id != self.report.id:
            raise PeriodIssue("Каталог этой версии недоступен.")
        self.catalog = cat
        if bad := set(cat.incomplete).intersection(i.channels or cat.incomplete):
            labels = ", ".join(CHANNELS[c] for c in sorted(bad))
            raise PeriodIssue(
                f"Товарные строки не прошли сверку со сводкой по каналам {labels}. Уточните другой канал или обновите данные. Итог по позициям не подтверждён."
            )
        rows = [r for r in cat.rows if not i.channels or r.channel in i.channels]
        if not all_rows:
            rows = [
                r
                for r in rows
                if (i.uid and i.uid == r.uid)
                or (
                    not i.uid
                    and i.article
                    and i.article.casefold()
                    in {r.article.casefold(), r.label.casefold()}
                )
            ]
            if len(rows) != 1:
                raise PeriodIssue(
                    "Уточните один точный артикул и канал или номер позиции из рейтинга."
                )
        if (
            not rows
            or any(c in cat.incomplete for c in (i.channels or cat.incomplete))
            or any(r.coverage for r in rows)
        ):
            raise PeriodIssue(
                "Нужен проверенный ассортимент выбранного канала. Сверка неполная или позиций нет."
            )
        self.rows = tuple(rows)
        self.refs = (cat.id,)
        if self.projection:
            from src.reports.product_forecast import selection

            f = self.projection
            if cat.id != f.catalog_id or not any(
                r.channel == f.channel and selection(r, f.level, f.horizon) == f.key
                for r in rows
            ):
                self.projection = None
            else:
                self.refs += (f.id,)

    async def execute(self, name):
        i = self.intent
        r = self.report
        refs = ()
        from src.analytics.drivers import anomaly, breakdown, product_changes

        if name in strategy.TITLES:
            from src.reports.decisions import decide

            return await decide(self, name)
        if name == "recommend_next_step":
            from src.reports.recommendations import advise

            lines, refs = await advise(self)
        elif name == "simulate_scenario":
            from src.reports.scenario import scenario

            lines, refs = await scenario(self)
        elif name in {"evaluate_forecast", "review_forecast"}:
            from src.reports.forecast_review import review

            lines, refs = await review(self, name == "evaluate_forecast")
            from src.chat.charts import forecast_chart
            from src.chat.visuals import with_chart

            view = evidence(r, name, lines, refs, limit=56).model_copy(
                update={"forecast_ref": self.forecast}
            )
            if self.projection and self.projection.predictions:
                return with_chart(
                    view, lambda: forecast_chart(self.projection, self.actuals)
                )
            return view
        elif name == "decompose_change" and not re.search(
            "марж|цен.*структур|структур.*цен", i.prompt.lower()
        ):
            lines, refs = breakdown(r, i)
        elif name == "detect_anomaly":
            if (
                not self.forecast
                or not (
                    f := await products.archived_projection(
                        self.store, r.id, self.forecast
                    )
                )
                or (i.channel and i.channel != f.channel)
            ):
                raise PeriodIssue(
                    "Сначала выберите прогноз с историей продаж этого канала."
                )
            if i.article:
                await self.load(forecast=True)
                if self.projection is None or f.level != "product":
                    raise PeriodIssue("Прогноз относится к другой позиции.")
            lines = [f.label + " · " + anomaly(f.history)]
            refs = (f.id,)
        elif name == "product_contributions" and i.drill:
            from src.reports.product_drilldown import drilldown

            lines, refs = await drilldown(self)
        elif name in ("product_contributions", "decompose_change"):
            from src.reports.owners.comparison import _points

            span = getattr(r.context.periods, i.baseline, None)
            match = next(
                (
                    v
                    for v in await self.store.recent_ready(all_versions=True)
                    if v.period == span
                ),
                None,
            )
            if (
                not match
                or not (other := await self.store.get(match.id))
                or not (old := await latest(self.store, match.id))
            ):
                raise PeriodIssue(
                    "Нужны два сохранённых каталога за сопоставимые периоды."
                )
            await self.load(all_rows=True)
            now, base = _points(r, "current"), _points(other, "current")
            channels = i.channels or tuple(
                {row.channel for row in (*self.rows, *old.rows)}
            )
            if any(
                c not in now
                or c not in base
                or now[c][0] != base[c][0]
                or c in old.incomplete
                for c in channels
            ):
                raise PeriodIssue("Источники или состав каналов несопоставимы.")
            before = [row for row in old.rows if row.channel in channels]
            if any(row.coverage for row in before):
                raise PeriodIssue("Базовый каталог неполон.")
            if name == "decompose_change":
                from src.analytics.margin import explain_margin

                if "марж" in i.prompt.lower():
                    lines = explain_margin(before, self.rows)
                else:
                    from src.analytics.margin import revenue_mix

                    lines = revenue_mix(before, self.rows)
            else:
                lines = product_changes(before, self.rows)
                if i.direction == "down" or re.search(
                    "причин|гипотез|замещен", i.prompt, re.I
                ):
                    from src.reports.product_drilldown import alternatives

                    lines.extend(alternatives(old, self.catalog, base, now, channels))
            refs = (self.catalog.id, other.id, old.id)
        elif name == "metric_series":
            if i.metrics and i.metrics != ("revenue",):
                raise PeriodIssue(
                    "В снимке доступен ряд выручки. Уточните товар для динамики продаж."
                )
            lines = []
            for c, values in r.revenue_trend.items():
                if i.channels and c not in i.channels:
                    continue
                points = [f"{d:%d.%m} — {number(v)}" for d, v in sorted(values.items())]
                lines.extend(
                    f"{CHANNELS[c]} · выручка, ₽. " + ", ".join(points[j : j + 10])
                    for j in range(0, len(points), 10)
                )
            if lines:
                lines.insert(
                    0,
                    "Только подтверждённые даты. Отсутствие точки не означает нулевые продажи.",
                )
        elif name == "check_coverage":
            from src.reports.owners.coverage import explain_gaps

            lines = coverage(r) + explain_gaps(r, i.channels, i.metrics)
            refs = tuple(s.id for s in r.sources)
            catalog = await latest(self.store, r.id, version=i.catalog_id)
            if catalog and catalog.report_id == r.id and catalog.incomplete:
                from src.reports.historical_evidence import catalog_gaps

                lines = catalog_gaps(r, catalog, i.channels) + lines
                refs = (catalog.id, *refs)
        elif name == "define_metric":
            lines = []
            for key in i.metrics:
                if key == "operating_profit":
                    lines.append(
                        "Операционная прибыль маркетплейса — реализация за вычетом себестоимости и учтённых расходов площадки по РАСК. Это не полная прибыль компании. Состав расходов зависит от канала."
                    )
                else:
                    lines.extend(f.text for f in methodology_facts(r, key).facts[:1])
        elif name == "measure_performance":
            return measure(r, i)
        elif name == "classify_products" and re.search(
            r"по каналам|концентраци\w* канал|hhi канал", i.prompt, re.I
        ):
            from src.analytics.business import channel_shares

            lines, refs = channel_shares(r, i.channels)
            return evidence(r, name, lines, refs)
        elif name == "classify_products":
            await self.load(all_rows=True)
            count = re.search(r"топ[ -]?(\d+)", i.prompt, re.I)
            top, lines = concentration(
                self.rows, min(10, max(1, int(count[1]))) if count else 5
            )
            remember(self.catalog, top)
        elif name == "check_stock":
            await self.load(forecast=True)
            row = self.rows[0]
            remember(self.catalog, [row])
            lines = inventory(
                row,
                self.projection
                if self.projection and self.projection.level == "product"
                else None,
            )
            if re.search("оборачиваемост|связан|паден|причин|влия", i.prompt, re.I):
                from src.analytics.business import stock_diagnosis
                from src.reports.owners.comparison import _points

                older = None
                span = r.context.periods.previous
                for previous in await self.store.recent_ready(all_versions=True):
                    if previous.period != span:
                        continue
                    past = await self.store.get(previous.id)
                    if not past:
                        continue
                    left = _points(past, "current").get(row.channel)
                    right = _points(r, "current").get(row.channel)
                    if not left or not right or left[0] != right[0]:
                        continue
                    catalog = await latest(self.store, past.id)
                    if not catalog or row.channel in catalog.incomplete:
                        continue
                    match = [
                        p for p in catalog.rows if p.uid == row.uid and not p.coverage
                    ]
                    if len(match) == 1:
                        older = match[0]
                        refs = (*self.refs, past.id, catalog.id)
                        break
                lines.extend(stock_diagnosis(older, row))
        else:
            raise PeriodIssue("Уточните задачу.")
        view = evidence(
            r,
            name,
            lines,
            refs or self.refs,
            limit=22 if name == "product_contributions" else 15,
        )
        if (
            name == "check_stock"
            and self.projection
            and self.projection.level == "product"
        ):
            view = view.model_copy(update={"forecast_ref": self.forecast})
        if name == "classify_products":
            from src.chat.visuals import product_ranking, with_chart

            return with_chart(view, lambda: product_ranking(top, "revenue"))
        return view


def evidence(report, name, lines, refs, *, limit=15):
    facts = tuple(
        ReportFactView(
            id=f"{name}-{j}",
            section=TITLES[name],
            text=line[:500],
            source_refs=refs or (report.id,),
        )
        for j, line in enumerate(lines[:limit], 1)
    )
    return OwnerReportView(
        run=snapshot_ref(report),
        facts=facts,
        show_all=True,
        notice=f"Показаны первые {limit} результатов. Уточните разрез."
        if len(lines) > limit
        else None
        if facts
        else "Нет подтверждённых показателей.",
    )


def register_analysis(registry, app, store, focus, forecast, resolve):
    intent = current.get()
    cached = None

    def tool(name):
        async def analyze() -> OwnerReportView:
            nonlocal cached
            progress.get()(TITLES[name] + "…")
            if not cached:
                ident = focus[0] if focus else None
                if intent.period:
                    p = intent.period
                    view = await resolve(
                        calendar_kind=p.kind,
                        week_start=p.start if p.kind == "week" else None,
                        month_start=p.start if p.kind != "week" else None,
                        refresh="refresh" in intent.actions,
                    )
                    if not view.run or not p.matches(view.run.period):
                        return view
                    ident = view.run.id
                if not ident or not (report := await store.get(ident)):
                    return OwnerReportView(
                        notice="Для анализа укажите период или откройте сводку.",
                        period_required=not ident and not intent.period,
                        clarification_required=True,
                    )
                cached = report
            try:
                analysis = Analysis(
                    app,
                    store,
                    cached,
                    intent,
                    forecast,
                    focus[1] if len(focus) > 1 else None,
                )
                return await analysis.execute(name)
            except ValueError as exc:
                return OwnerReportView(
                    notice=str(exc)
                    if isinstance(exc, PeriodIssue)
                    else "Недостаточно проверенных данных для расчёта.",
                    clarification_required=True,
                )

        analyze.__name__ = name
        analyze.__doc__ = TITLES[name] + ". Параметры зафиксированы в текущем вопросе."
        descriptions = {
            "review_forecast": "Объяснить метод и ошибку выбранного прогноза продаж, выдать любую неделю или диапазон внутри горизонта 1–26 из вопроса с точной ссылкой forecast_ref. Ретроспектива в штуках и WAPE в процентах относится к сохранённой версии и горизонту. Без подтверждённых окон нельзя обещать точность. Для сверки с наступившим фактом нужен evaluate_forecast.",
            "check_coverage": "Проверить полноту источников сводки и доступной товарной версии, показать причины пробелов по каналу и периодам сравнения. Отличие строк от итога площадки в рублях и штуках ограничивает доли и расчёт выпуска. Отсутствие каталога не означает совпадения.",
        }
        descriptions["measure_performance"] = (
            "Показать только запрошенные показатели по всей компании, каналам и периоду из вопроса. Выводи все строки с единицами, источниками и явными пропусками. Расхождение значений требует сверки."
        )
        descriptions.update(
            {
                "define_metric": "Дать определение и единицы запрошенного показателя. Не подменять отсутствие числа определением.",
                "recommend_next_step": "Выделить до трёх изменений сопоставимой выручки или обосновать следующий шаг. Причины остаются гипотезами. Заказы и цены не изменяются.",
                "simulate_scenario": "Рассчитать условный вариант по конкретным изменениям либо прочитать закреплённый вариант этой версии без пересчёта плана. Не обещает прибыль и не меняет цены.",
                "decompose_change": "Разложить изменение выручки или валовой маржи в рублях на сопоставимой базе и назвать неразложенный остаток. Для маржи нужны два сверенных каталога, непокрытые позиции исключаются из обоих. Это не установление причин.",
                "classify_products": "Рассчитать доли и HHI по доступным каналам или концентрацию и классы для подтверждённого каталога. Неполные строки требуют сверки.",
                "metric_series": "Показать подтверждённые точки выручки. Пропущенная дата не означает нулевую выручку.",
                "check_stock": "Сопоставить остаток и подтверждённый прогноз товара в штуках без предполагаемых поступлений. По двум каталогам доступна оценка оборачиваемости. Конечный остаток не доказывает потерю продаж.",
                "product_contributions": "Найти вклад товаров в рублях по двум полным каталогам отчётов. Для детализации лидера после compare_revenue выбрать один сопоставимый канал по абсолютной сумме роста или снижения. При равенстве запросить канал. Новые и отсутствующие позиции учитывать отдельно. При падении сверить реализацию, цену, остатки и признаки замещения. Рост в другом канале не доказывает переход покупателей. Без покрытия сообщить ограничение, причина изменения не установлена. Для недостающего каталога возможны чтение источников и локальное сохранение.",
                "detect_anomaly": "Проверить возможный выброс в истории выбранного прогноза. Аномалия не объясняет причину.",
            }
        )
        if name in strategy.DESCRIPTIONS:
            descriptions[name] = (
                strategy.DESCRIPTIONS[name]
                + " Условные показатели в штуках, часах и рублях, тестовые данные обозначены явно. Источники и версия в source_refs. Используй только подтверждённые результаты. Сохраняет локальную версию при новом расчёте."
            )
        if name in descriptions:
            analyze.__doc__ = (
                descriptions[name]
                + """
            Используй параметры текущего вопроса. Явный календарный период по Москве
            может потребовать чтения источников и сохранения сводки. При неполноте
            передай ограничения, при неоднозначности запроси уточнение.

            Args:
                Аргументов нет. Версию задают выбранный отчёт и диалог.

            Returns:
                OwnerReportView с версией и статусом run, фактами facts и ссылками
                source_refs. Если данных нет, проверь notice и clarification_required.
            """
            )
        return analyze

    for name in tasks(intent):
        registry.register(
            tool(name), sequential=True, creates_local_snapshot=True, open_world=True
        )
