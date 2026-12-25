"""Проект выпуска по выбранным товарным прогнозам без права менять 1С."""

import sqlite3
from typing import Annotated

from pydantic import Field

from src.reports.assortment import latest
from src.reports.owners.base import ID, Contract
from src.reports.owners.discussion import TextFilter, snapshot_ref
from src.reports.owners.summary import OwnerReportView, ReportFactView
from src.reports.product_forecast import selection
from src.reports.product_links import link_for
from src.reports.product_planning import create_product_plan
from src.reports.production_plan import material_totals, review_flags
from src.tools.products import Channel, Horizon, archived_projection, matching_products


class PlanItem(Contract):
    channel: Channel
    query: TextFilter


def register_working_plan(registry, app, store, active_report, active_forecast):
    async def plan_products(
        items: Annotated[list[PlanItem], Field(min_length=1, max_length=5000)]
        | None = None,
        horizon: Horizon | None = None,
        report_id: ID | None = None,
    ) -> OwnerReportView:
        """Рассчитать локальный проект выпуска и сырья по подтверждённым прогнозам товаров.

        Для набора нужны подтверждённые связи с 1С. Недостающие прогнозы сохраняются
        локально по истории 1С и РАСК. Сбор большой истории может занять время.
        Сырьё учитывается совместно во всех пакетах, при конфликте остатков расчёт прекращается.
        Читает 1С через GET. Не изменяет остатки, заказы и спецификации.
        Срок поставки из вопроса в днях или неделях даёт только условную дату первой закупки. При пробелах требует уточнения. Проект проверяет ответственный сотрудник.

        Args:
            items: Для обсуждаемого прогноза опусти. Для набора до 5000 строк передай канал и точный артикул или название каждой позиции.
            horizon: Общий горизонт в неделях, для набора по умолчанию 4.
            report_id: Версия сводки. По умолчанию используется обсуждаемая.

        Returns:
            Выпуск и потребность по неделям, итог по первым пяти материалам, единицы, риски или причина отказа. Итоги включают только рассчитанные строки данной версии.
        """
        from src.chat.events import progress

        progress.get()("Проверяю прогноз и сопоставления с 1С…")
        ident = report_id or active_report
        if not ident or not (report := await store.get(ident)):
            return OwnerReportView(
                notice="Для выпуска нужен отчёт и актуальный прогноз товара."
            )
        from src.chat.intents import current

        intent = current.get()
        if intent and (
            report_id
            and report_id != active_report
            or not any(a in intent.actions for a in ("plan", "scenario"))
            and not active_forecast
        ):
            return OwnerReportView(
                notice="Уточните прогноз и версию отчёта для плана выпуска."
            )
        try:
            if (
                intent
                and active_forecast
                and "прогноз" in intent.prompt.lower()
                and not intent.article
            ):
                items = None
            pinned = None
            if items is None:
                if ident == active_report and active_forecast:
                    pinned = await archived_projection(store, ident, active_forecast)
                if (
                    not pinned
                    or pinned.level != "product"
                    or horizon not in (None, pinned.horizon)
                ):
                    return OwnerReportView(
                        notice="Нужен прогноз отдельного товара на выбранный горизонт."
                    )
                horizon = pinned.horizon
            catalog = await latest(
                store, ident, version=pinned.catalog_id if pinned else None
            )
            if not catalog or catalog.report_id != ident:
                return OwnerReportView(
                    notice="Нет проверенного каталога для расчёта выпуска."
                )
            selected = []
            if pinned:
                selected = [
                    row
                    for row in catalog.rows
                    if row.channel == pinned.channel
                    and selection(row, "product", horizon) == pinned.key
                ]
                if (
                    intent
                    and intent.article
                    and selected
                    and intent.article.casefold()
                    not in {
                        selected[0].article.casefold(),
                        selected[0].label.casefold(),
                    }
                ):
                    return OwnerReportView(
                        clarification_required=True,
                        notice="Указанный товар не совпадает с прогнозом.",
                    )
                if len(selected) != 1:
                    return OwnerReportView(notice="Уточните один товар в прогнозе.")
            else:
                for choice in items:
                    matches = matching_products(
                        catalog, choice.query, choice.channel, "product"
                    )
                    if len(matches) != 1 or choice.query.strip().casefold() not in (
                        matches[0].article.casefold(),
                        matches[0].label.casefold(),
                    ):
                        return OwnerReportView(
                            notice="Уточните точный артикул и канал для каждой позиции."
                        )
                    selected.extend(matches)
            if len({r.uid for r in selected}) != len(selected):
                return OwnerReportView(
                    notice="В списке повторяется товар одного канала."
                )
            for row in selected:
                if row.channel in catalog.incomplete:
                    return OwnerReportView(
                        notice="Отбор заблокирован до сверки товарного отчёта."
                    )
                if not await link_for(store, report, row):
                    return await match_required(store, ident, row)
            progress.get()("Рассчитываю выпуск и потребность в сырье…")
            saved = await create_product_plan(
                app, store, report, catalog, selected, horizon or 4, pinned=pinned
            )
        except (ValueError, OSError, sqlite3.Error, KeyError):
            return OwnerReportView(
                notice="Проверьте доступность 1С, соответствия, спецификации и прогнозы отдельных товаров на текущую неделю."
            )
        plan = saved.plan
        flags = review_flags(plan)
        notes = ["Локальный проект требует проверки ответственного сотрудника.", *flags]
        ordered = sorted(
            plan.rows, key=lambda r: (r.week, r.role != "manufacture", r.key)
        )
        if len(ordered) > 15:
            notes.append(f"Показано 15 из {len(ordered)} строк плана.")
        from itertools import islice

        facts = [
            ReportFactView(
                id=f"material-{n}",
                text=line[:500],
                section="Проект выпуска и сырья",
                source_refs=(plan.id,),
            )
            for n, line in enumerate(
                islice(material_totals(plan, intent.prompt if intent else ""), 5)
            )
        ]
        for index, row in enumerate(ordered[:15]):
            item = plan.items[row.key]
            action = "Выпуск" if row.role == "manufacture" else "Потребность в закупке"
            value = (
                f"{row.quantity:f} {item.unit}"
                if row.quantity is not None
                else "расчёт недоступен"
            )
            text = f"{action} с {row.week:%d.%m.%Y} · {item.label[:120]} — {value}. {' '.join(row.issues)}"
            if row.role == "purchase":
                from src.reports.production_plan import material_balance

                text = material_balance(plan, row)
            facts.append(
                ReportFactView(
                    id=f"plan-{index}",
                    text=text[:500],
                    section="Проект выпуска и сырья",
                    source_refs=(plan.id,),
                )
            )
        return OwnerReportView(
            run=snapshot_ref(report),
            facts=tuple(facts),
            show_all=True,
            plan_id=plan.id,
            notice=" ".join(notes)[:500],
        )

    registry.register(
        plan_products,
        sequential=True,
        creates_local_snapshot=True,
        idempotent=False,
        open_world=True,
    )


async def match_required(store, ident, row):
    from src.tools.products import product_facts

    return await product_facts(
        store, ident, row.article or row.label, row.channel, "product", 4, "match"
    )
