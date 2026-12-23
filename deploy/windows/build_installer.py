"""Сборка MSI «Сводки» с закреплённой Windows-версией WeasyPrint."""

import argparse
import hashlib
import os
import sys
from pathlib import Path
from shutil import copyfileobj
from urllib.request import urlopen
from zipfile import ZipFile

from cx_Freeze import Executable, setup

ROOT = Path(__file__).resolve().parents[2]
VERSION = "0.1.1"
RENDERER_RELEASE = "70.0"
ARCHIVE_NAME = "weasyprint-windows-onefile.zip"
ARCHIVE_SHA256 = "1f62721d818f963c3eb82e92ba0851e31d0fc0550224e5eb4c073cb295bc4f3d"
ARCHIVE_URL = (
    "https://github.com/Kozea/WeasyPrint/releases/download/"
    f"v{RENDERER_RELEASE}/{ARCHIVE_NAME}"
)


def include_renderer(work: Path, local_archive: Path | None) -> list[tuple[str, str]]:
    """Проверить и распаковать официальный EXE и его лицензию для сборки."""
    archive = local_archive or work / ARCHIVE_NAME
    if not archive.is_file():
        if local_archive:
            raise ValueError(f"Архив WeasyPrint недоступен: {local_archive}")
        partial = archive.with_suffix(".part")
        with urlopen(ARCHIVE_URL, timeout=60) as response, partial.open("wb") as file:
            copyfileobj(response, file)
        partial.replace(archive)
    with archive.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    if digest != ARCHIVE_SHA256:
        raise ValueError("Контрольная сумма архива WeasyPrint не совпала.")
    sources = {"onefile/weasyprint.exe": "weasyprint.exe", "LICENSE": "LICENSE"}
    renderer = work / "renderer"
    renderer.mkdir(exist_ok=True)
    with ZipFile(archive) as package:
        for member, name in sources.items():
            with package.open(member) as source, (renderer / name).open("wb") as target:
                copyfileobj(source, target)
    return [(str(renderer / name), f"renderer/{name}") for name in sources.values()]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--weasyprint-archive", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    work = ROOT / "data" / "windows-installer-build"
    work.mkdir(parents=True, exist_ok=True)
    renderer = include_renderer(work, args.weasyprint_archive)
    sys.path.insert(0, str(ROOT))
    assets = (
        "skills",
        "src/analytics/assets",
        "src/integrations/marketplaces/assets",
        "src/integrations/wildberries/assets",
        "src/reports/owners/assets",
    )
    launch = Path(__file__).resolve().with_name("launch_svodka.py")
    os.chdir(work)
    setup(
        name="Svodka",
        version=VERSION,
        packages=[],
        executables=[
            Executable(
                str(launch),
                base="gui",
                target_name="Svodka.exe",
                shortcut_name="Сводка",
                shortcut_dir="ProgramMenuFolder",
            ),
            Executable(str(launch), target_name="Svodka-cli.exe"),
        ],
        options={
            "build_exe": {
                "build_exe": str(work / "application"),
                "include_msvcr": True,
                "include_files": [
                    *renderer,
                    *((str(ROOT / name), f"lib/{name}") for name in assets),
                    (str(ROOT / "src" / "main.py"), "lib/svodka_ui.py"),
                    (str(ROOT / ".env.example"), "lib/svodka.env.example"),
                ],
                "includes": ["pyarrow.vendored.version"],
                "packages": ["src", "streamlit", "tzdata", "unittest"],
                "excludes": ["tkinter", "pytest", "_pytest", "IPython", "matplotlib"],
            },
            "bdist_msi": {
                "bdist_dir": str(work / "msi-stage"),
                "dist_dir": str(output),
                "output_name": f"Svodka-{VERSION}-windows-x64.msi",
                "product_name": "Svodka",
                "initial_target_dir": r"[LocalAppDataFolder]Programs\Svodka",
                "upgrade_code": "{45E3ED27-4F69-4F77-8165-C1EC87CC5229}",
                "data": {"Directory": [("ProgramMenuFolder", "TARGETDIR", ".")]},
                "launch_on_finish": True,
            },
        },
        script_args=["bdist_msi"],
    )


if __name__ == "__main__":
    main()
