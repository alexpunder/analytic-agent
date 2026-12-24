from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from src.reports.assortment import Catalog, Product, abc, market_products
from src.reports.owners.models import WeekPeriod
from src.reports.product_links import suggestions
from src.reports.product_pdf import product_html


def test_inventory_abc_and_escaping():
    start, end = date(2026, 12, 14), date(2026, 12, 20)
    rows = market_products(
        "ozon",
        [
            {
                "artikulPostavschika": "abc",
                "naimenovanie": "<iframe>",
                "realizatsiyaSht": 3,
                "realizatsiyaDoSppSum": 100,
                "sebestoimostRealizovannogoTovaraSum": Decimal("80.00000000001"),
            },
            {
                "artikulPostavschika": "abc",
                "realizatsiyaSht": -1,
                "realizatsiyaDoSppSum": -20,
                "sebestoimostRealizovannogoTovaraSum": -15,
            },
            {
                "artikulPostavschika": "",
                "realizatsiyaSht": 1,
                "realizatsiyaDoSppSum": 5,
            },
        ],
        start,
        end,
    )
    assert rows[0].margin == 15 and rows[0].price == 40
    assert rows[1].margin is None and not rows[1].article
    assert abc(rows) == {rows[0].uid: "A", rows[1].uid: "B"}
    catalog = Catalog(
        id="v1", report_id="one", captured="2026-12-22T00:00:00Z", rows=rows
    )
    report = SimpleNamespace(
        id="one",
        context=SimpleNamespace(
            periods=SimpleNamespace(current=WeekPeriod(start=start, end=end))
        ),
    )
    html = product_html(report, catalog, [rows[0]])
    assert "<iframe>" not in html and "&lt;iframe&gt;" in html


def test_shared_article_does_not_confirm_identity():
    rows = [
        Product(channel="retail", label="Name", article="A", key=str(n), revenue=10)
        for n in range(2)
    ]
    assert suggestions(SimpleNamespace(rows=rows), rows[0], ["1"]) == {
        "0": "артикул",
        "1": "артикул, штрихкод",
    }
