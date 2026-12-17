"""Извлечь минимальный локальный snapshot из предоставленного Ozon Swagger, без сети."""

import argparse
import hashlib
import json
from pathlib import Path

from src.integrations.marketplaces.constants import OZON_METHODS


def extract(source: Path, target: Path) -> None:
    """Сохранить выбранные схемы с раскрытыми refs и журналом vendor-особенностей.

    Args:
        source: Локальный JSON OpenAPI 3.0. Исходный файл не изменяется.
        target: JSON snapshot для runtime и тестов; существующий файл заменяется явно.

    Убираются описания/примеры и некорректное enum:null; известный placeholder
    pattern " YYYY-MM-DD" заменяется ISO-date с журналом. Значения enum вместо null
    не выдумываются. required не дополняется; недостающие семантические
    проверки — ответственность адаптера. Внешние/циклические refs запрещены.
    """
    raw = source.read_bytes()
    spec = json.loads(raw)
    if spec.get("openapi") != "3.0.0":
        raise ValueError("Ожидается OpenAPI 3.0.0")
    patches = {}

    def resolve(value, stack=(), location="root"):
        if isinstance(value, list):
            return [
                resolve(item, stack, f"{location}/{i}") for i, item in enumerate(value)
            ]
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            ref = value["$ref"]
            if not ref.startswith("#/components/schemas/") or ref in stack:
                raise ValueError("Внешняя или циклическая ссылка")
            item = spec
            for part in ref[2:].split("/"):
                item = item[part.replace("~1", "/").replace("~0", "~")]
            return resolve(item, (*stack, ref), ref)
        result = {}
        for key, item in value.items():
            if key == "properties":
                result[key] = {
                    name: resolve(schema, stack, f"{location}/properties/{name}")
                    for name, schema in item.items()
                }
                continue
            if key in {"description", "summary", "example", "examples", "externalDocs"}:
                continue
            if key == "enum" and item is None:
                path = f"{location}/enum"
                patches[path] = {"path": path, "action": "remove_enum_null"}
                continue
            if key == "pattern" and item == " YYYY-MM-DD":
                path = f"{location}/pattern"
                replacement = r"^\d{4}-\d{2}-\d{2}$"
                patches[path] = {
                    "path": path,
                    "action": "normalize_date_placeholder",
                    "original": item,
                    "replacement": replacement,
                    "format": "date",
                }
                result["pattern"] = replacement
                result["format"] = "date"
                continue
            result[key] = resolve(item, stack, f"{location}/{key}")
        return result

    endpoints = {}
    for kind, path in OZON_METHODS.items():
        operation = spec["paths"][path]["post"]
        request = (
            operation.get("requestBody", {})
            .get("content", {})
            .get("application/json", {})
            .get("schema")
        )
        responses = {
            str(code): resolve(body["content"]["application/json"]["schema"])
            for code, body in operation["responses"].items()
            if "application/json" in body.get("content", {})
        }
        endpoints[kind] = {
            "method": "POST",
            "path": path,
            "request": resolve(request),
            "responses": responses,
        }
    snapshot = {
        "openapi": "3.0.0",
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "source_version": str(spec.get("info", {}).get("version")),
        "normalizations": [patches[path] for path in sorted(patches)],
        "endpoints": endpoints,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("docs/ozon-swagger.json"))
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("src/integrations/marketplaces/assets/ozon_contracts.json"),
    )
    args = parser.parse_args()
    extract(args.source, args.output)
