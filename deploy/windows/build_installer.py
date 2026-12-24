"""Сборка MSI «Сводки» с закреплённой Windows-версией WeasyPrint."""

import argparse
import hashlib
import sys
import tomllib
from contextlib import chdir
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from cx_Freeze import Executable, setup

ROOT = Path(__file__).resolve().parents[2]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"][
    "version"
]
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
    parser.add_argument(
        "--prepare-renderer",
        action="store_true",
        help="Подготовить WeasyPrint для запуска из виртуального окружения",
    )
    args = parser.parse_args()
    if args.prepare_renderer:
        if sys.prefix == sys.base_prefix:
            parser.error("Нужно виртуальное окружение проекта")

        with TemporaryDirectory() as tmp:
            for source, target in include_renderer(Path(tmp), args.weasyprint_archive):
                dst = Path(sys.prefix) / target
                dst.parent.mkdir(exist_ok=True, parents=True)
                with open(source, "rb") as original, dst.open("wb") as file:
                    copyfileobj(original, file)
        return
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    archive = args.weasyprint_archive.resolve() if args.weasyprint_archive else None
    with TemporaryDirectory(prefix="svodka-build-") as tmp, chdir(tmp):
        build(Path(tmp), output, archive)


def build(work: Path, output: Path, archive: Path | None) -> None:
    """Сборка в пустой временной папке, включая служебные файлы cx_Freeze."""
    renderer = include_renderer(work, archive)
    sys.path.insert(0, str(ROOT))
    assets = (
        "skills",
        "src/reports/owners/assets",
    )
    launch = Path(__file__).resolve().with_name("launch_svodka.py")
    from importlib.metadata import distribution

    from PySide6.QtWidgets import QApplication

    from src.desktop.widgets import icon

    app = QApplication([])
    image = str(work / "svodka.ico")
    if not icon().pixmap(64, 64).save(image):
        raise RuntimeError("Не удалось создать значок.")
    app.quit()
    pg = distribution("pyqtgraph")
    license_file = next(
        pg.locate_file(f) for f in pg.files if str(f).endswith("licenses/LICENSE.txt")
    )
    setup(
        name="Svodka",
        version=VERSION,
        packages=[],
        executables=[
            Executable(
                str(launch),
                base="gui",
                icon=image,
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
                "replace_paths": [("*", "")],
                "include_files": [
                    *renderer,
                    *((str(ROOT / name), f"lib/{name}") for name in assets),
                    (str(ROOT / "deploy/windows/licenses"), "licenses"),
                    (str(license_file), "licenses/pyqtgraph.txt"),
                    (str(ROOT / ".env.example"), "lib/svodka.env.example"),
                ],
                "includes": [
                    "pydoc",
                    "PySide6.QtOpenGL",
                    "PySide6.QtOpenGLWidgets",
                    "PySide6.QtCore",
                    "PySide6.QtGui",
                    "PySide6.QtWidgets",
                ],
                "packages": ["src", "tzdata", "unittest", "pyqtgraph"],
                "excludes": [
                    "pyqtgraph.examples",
                    "pyqtgraph.tests",
                    "pyqtgraph.opengl",
                    "pyqtgraph.jupyter",
                    "src.desktop.__main__",
                    "streamlit",
                    "plotly",
                    "fastapi",
                    "pyarrow",
                    "pandas",
                    "pymupdf",
                    "onnxruntime",
                    "scipy",
                    "jupyter",
                    "OpenGL",
                    "PyQt5",
                    "PyQt6",
                    "PySide2",
                    "tkinter",
                    "pytest",
                    "_pytest",
                    "IPython",
                    "matplotlib",
                ],
            },
            "bdist_msi": {
                "bdist_dir": str(work / "msi-stage"),
                "dist_dir": str(output),
                "output_name": f"Svodka-{VERSION}-windows-x64.msi",
                "product_name": "Svodka",
                "initial_target_dir": r"[LocalAppDataFolder]Programs\Svodka",
                "upgrade_code": "{45E3ED27-4F69-4F77-8165-C1EC87CC5229}",
                "data": {
                    "Directory": [
                        ("ProgramMenuFolder", "TARGETDIR", "."),
                        ("DesktopFolder", "TARGETDIR", "."),
                    ],
                    "Shortcut": [
                        (
                            "S_DESKTOP",
                            "DesktopFolder",
                            "Сводка",
                            "TARGETDIR",
                            "[TARGETDIR]Svodka.exe",
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            "TARGETDIR",
                        )
                    ],
                },
                "launch_on_finish": True,
            },
        },
        script_args=["bdist_msi"],
    )


if __name__ == "__main__":
    main()
