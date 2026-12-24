"""Дополнительные контрольные выборки РАСК. Отбор по ключу, без ранжирования по будущим продажам."""

from datetime import date

from src.integrations.marketplaces.rask_live import LiveRask
from src.reports.assortment import market_products
from src.validation.archive import checksum
from src.validation.collect import END, START
from src.validation.controls import previous


async def samples(run, service, sellers):
    previous(run)
    archived = (
        [x for x in run.read("first") if x["kind"] == "catalog"]
        if "first" in run.meta["files"]
        else []
    )
    async with LiveRask(service.marketplace.rask_api_key) as api:
        for market, seller in sellers.items():
            dates = [
                (date(2025, 11, 1), date(2025, 11, 30)),
                (date(2026, 11, 1), date(2026, 11, 15)),
                (date(2026, 11, 16), date(2026, 11, 30)),
            ]
            baseline = []
            for a, b in dates:
                key = f"split-{market}-{a}"
                if key not in run.meta["files"]:
                    try:
                        rows = await api.products(market, seller, a, b)
                        products = market_products(market, rows, a, b)
                        run.put(
                            key,
                            {
                                "source_rows": len(rows),
                                "products": [
                                    p.model_dump(mode="json") for p in products
                                ],
                            },
                        )
                    except (ValueError, TypeError, KeyError, TimeoutError) as e:
                        run.issue(key, type(e).__name__)
                        continue
                if a.year == 2025:
                    baseline = run.read(key)["products"]
            frame = baseline or (archived[-1]["data"]["rows"] if archived else [])
            for level, attr in (("product", "article"), ("group", "group")):
                options = sorted(
                    {
                        x[attr].strip()
                        for x in frame
                        if x["channel"] == market and x[attr].strip()
                    },
                    key=lambda s: checksum(s.encode()),
                )
                for i, label in enumerate(options[:3]):
                    key = f"sample-{market}-{level}-{i}"
                    if key in run.meta["files"]:
                        continue
                    try:
                        result = await api.weekly(
                            market,
                            seller,
                            START,
                            END,
                            article=label if level == "product" else None,
                            category=label if level == "group" else None,
                        )
                        run.put(
                            key,
                            {
                                "channel": market,
                                "level": level,
                                "selector": label,
                                "historical_frame": bool(baseline),
                                "parts": {
                                    str(a): [b, row.model_dump(mode="json")]
                                    for a, (b, row) in result.items()
                                },
                            },
                        )
                        print(key, len(result), flush=True)
                    except (ValueError, TimeoutError) as e:
                        run.issue(key, type(e).__name__)
