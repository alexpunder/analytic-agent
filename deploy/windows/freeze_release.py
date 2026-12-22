"""Собрать Windows-версию фоновой команды синтетического выпуска."""

import argparse
import sys
from pathlib import Path

from cx_Freeze import Executable, setup


def main() -> None:
    """Собрать exe и используемые командой ресурсы в отдельный каталог."""
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=root / "dist" / "analytic-weekly"
    )
    args = parser.parse_args()
    sys.path.insert(0, str(root))
    assets = (
        "src/analytics/assets",
        "src/integrations/marketplaces/assets",
        "src/integrations/wildberries/assets",
        "src/reports/owners/assets",
    )
    setup(
        name="analytic-weekly",
        version="0.1.0",
        packages=[],
        executables=[
            Executable(
                str(root / "scripts" / "run_demo_release.py"),
                target_name="analytic-weekly.exe",
            )
        ],
        options={
            "build_exe": {
                "build_exe": str(args.output.resolve()),
                "include_files": [(str(root / name), f"lib/{name}") for name in assets],
                "packages": ["tzdata"],
                "excludes": [
                    "streamlit",
                    "plotly",
                    "pydantic_ai",
                    "tkinter",
                    "numpy",
                    "PIL",
                    "pytest",
                    "_pytest",
                ],
            }
        },
        script_args=["build_exe"],
    )


if __name__ == "__main__":
    main()
