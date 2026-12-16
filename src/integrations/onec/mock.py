"""Синтетический HTTP-контракт; не SQL-движок и не метаданные компании."""

import json

import httpx

from src.integrations.onec.templates import TEMPLATES

ENTRIES = [
    {"ПолноеИмя": "Справочник.АА_ТестовыеТовары", "Синоним": "Синтетические товары"},
    {
        "ПолноеИмя": "Справочник.АА_ТестовыеМагазины",
        "Синоним": "Синтетические магазины",
    },
    {"ПолноеИмя": "Документ.АА_ТестовыеЧеки", "Синоним": "Синтетические чеки"},
]


class OneCMock:
    def __init__(self, scenario="normal"):
        self.scenario, self.calls = scenario, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.scenario == "timeout":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if self.scenario == "forbidden":
            return httpx.Response(
                403, json={"success": False, "error": "synthetic private error"}
            )
        if self.scenario == "source_error":
            return httpx.Response(
                200, json={"success": False, "error": "synthetic private error"}
            )
        if self.scenario == "malformed":
            return httpx.Response(
                200, content=b"not-json", headers={"content-type": "application/json"}
            )
        if self.scenario == "partial" and self.calls > 1:
            return httpx.Response(503)
        params = json.loads(request.content)
        if request.url.path == "/api/execute_query":
            if self.scenario == "empty":
                data = "[]"
                columns = [
                    {"name": n, "types": ["Число"]}
                    for n in (
                        ("Amount", "LargeAmount")
                        if params["query"] == TEMPLATES["numeric_probe_v1"]
                        else ("Probe",)
                    )
                ]
            elif params["query"] == TEMPLATES["numeric_probe_v1"]:
                data = '[{"Amount":0.10,"LargeAmount":123456789012345678.91}]'
                columns = [
                    {"name": n, "types": ["Число"]} for n in ("Amount", "LargeAmount")
                ]
            else:
                amount = params["limit"] if self.scenario == "truncated" else 1
                data = json.dumps([{"Probe": n + 1} for n in range(amount)])
                columns = [{"name": "Probe", "types": ["Число"]}]
            # Числа задаются JSON-лексемами, не через float Python.
            text = (
                '{"success":true,"data":'
                + data
                + ',"schema":'
                + json.dumps({"columns": columns})
                + "}"
            )
            return httpx.Response(
                200, content=text.encode(), headers={"content-type": "application/json"}
            )
        if request.url.path != "/api/get_metadata":
            return httpx.Response(404)
        if params.get("filter"):
            entry = next(
                (e for e in ENTRIES if e["ПолноеИмя"] == params["filter"]), None
            )
            if entry is None:
                return httpx.Response(
                    200,
                    json={"success": False, "error": "Синтетический объект не найден"},
                )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        **entry,
                        "ТипОбъектаМетаданных": params["filter"].split(".")[0],
                        "Имя": params["filter"].split(".")[1],
                        "Реквизиты": [
                            {
                                "Имя": "Ссылка",
                                "Синоним": "ID",
                                "Тип": params["filter"].replace(".", "Ссылка.", 1),
                                "Стандартный": True,
                            },
                            *(
                                [
                                    {
                                        "Имя": "Магазин",
                                        "Синоним": "Магазин",
                                        "Тип": "СправочникСсылка.АА_ТестовыеМагазины",
                                        "Стандартный": False,
                                    },
                                    {
                                        "Имя": "Сумма",
                                        "Синоним": "Сумма",
                                        "Тип": "Число",
                                        "Стандартный": False,
                                    },
                                ]
                                if params["filter"].startswith("Документ.")
                                else []
                            ),
                        ],
                        "ТабличныеЧасти": (
                            [
                                {
                                    "Имя": "Позиции",
                                    "Синоним": "Позиции",
                                    "Реквизиты": [
                                        {
                                            "Имя": "Товар",
                                            "Синоним": "Товар",
                                            "Тип": "СправочникСсылка.АА_ТестовыеТовары",
                                        },
                                        {
                                            "Имя": "Количество",
                                            "Синоним": "Количество",
                                            "Тип": "Число",
                                        },
                                    ],
                                }
                            ]
                            if params["filter"].startswith("Документ.")
                            else []
                        ),
                    },
                },
            )
        entries = (
            []
            if self.scenario == "empty"
            else [
                e
                for e in ENTRIES
                if e["ПолноеИмя"].startswith(params["meta_type"] + ".")
                and params.get("name_mask", "").casefold()
                in (e["ПолноеИмя"] + e["Синоним"]).casefold()
            ]
        )
        entries.sort(key=lambda row: row["ПолноеИмя"].upper())
        start, limit = params["offset"], params["limit"]
        rows = entries[start : start + limit]
        more = start + len(rows) < len(entries)
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": rows,
                "truncated": more,
                "has_more": more,
                "limit": limit,
                "returned": len(rows),
                "count": len(entries),
                "offset": start,
                "next_offset": start + len(rows),
            },
        )
