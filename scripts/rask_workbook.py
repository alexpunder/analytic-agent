"""Создать или прочитать учебную Excel-книгу RASK локально."""

import argparse
from pathlib import Path

from src.integrations.marketplaces.rask_workbook import (
    RaskWorkbookError,
    demo_workbook_bytes,
    read_demo_workbook,
)


def main() -> None:
    """Создать новый XLSX или напечатать в JSON точный учебный снимок."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="Создать учебную XLSX-книгу").add_argument(
        "file", type=Path
    )
    commands.add_parser("read", help="Прочитать учебную XLSX-книгу").add_argument(
        "file", type=Path
    )
    args = parser.parse_args()
    try:
        if args.command == "demo":
            if args.file.suffix.casefold() != ".xlsx":
                raise RaskWorkbookError("Для учебной книги нужен путь .xlsx")
            args.file.parent.mkdir(parents=True, exist_ok=True)
            content = demo_workbook_bytes()
            with args.file.open("xb") as stream:
                stream.write(content)
        else:
            print(read_demo_workbook(args.file).model_dump_json(indent=2))
    except FileExistsError:
        parser.exit(2, "Файл уже существует. Выберите новый путь.\n")
    except OSError:
        parser.exit(2, "Путь к файлу недоступен.\n")
    except RaskWorkbookError as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
