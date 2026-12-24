"""Шифрование профиля текущим пользователем Windows. Настройки общие для GUI и CLI."""

import ctypes
import io
import json
import os
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
from dotenv.parser import parse_stream

from src.core.config import PROJECT_ROOT

ALIASES = {
    "LINK_1C": "ONEC_ODATA_WEB_URL",
    "LOGIN_1C": "ONEC_ODATA_USERNAME",
    "PASSWORD_1C": "ONEC_ODATA_PASSWORD",
    "PASSORD_1C": "ONEC_ODATA_PASSWORD",
}
PRIVATE = {
    "ONEC_ODATA_PASSWORD",
    "RASK_API_KEY",
    "SMTP_API_KEY",
    "YANDEX_AISTUDIO_API_KEY",
}
KNOWN = PRIVATE | {
    "ONEC_ODATA_ENABLED",
    "ONEC_ODATA_ARCHIVE_2025",
    "ONEC_ODATA_WEB_URL",
    "ONEC_ODATA_USERNAME",
    "ONEC_ODATA_REPORT_FROM",
    "ONEC_ODATA_REPORT_THROUGH",
    "ONEC_ODATA_SHIPMENTS_PROFILE_PATH",
    "ONEC_ODATA_PRODUCTION_PROFILE_PATH",
    "AGENT_PRODUCTION_PROFILE_PATH",
    "AGENT_PRODUCTION_PLANNING_ENABLED",
    "RASK_MODE",
    "SMTP_HOSTNAME",
    "SMTP_PORT",
    "SMTP_LOGIN",
    "SMTP_FROM",
    "SMTP_SECURITY",
    "SMTP_RECIPIENT",
    "YANDEX_AISTUDIO_FOLDER_ID",
    "AGENT_OWNER_TIMESHEET_PATH",
    "AGENT_OWNER_COST_BOOK_PATH",
    "AGENT_OWNER_COST_PROFILE_PATH",
    "SVODKA_SCHEDULE",
    "SVODKA_WEEKDAY",
    "SVODKA_TIME",
    "SVODKA_AUTO_SEND",
}


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def protect(data: bytes, *, decrypt=False) -> bytes:
    if os.name != "nt":
        raise OSError("Для защиты профиля требуется учётная запись Windows.")
    buf = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.addressof(buf))
    dest = _Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(dest)):
        raise OSError("Не удалось открыть профиль текущего пользователя Windows.")
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dest.data))


def atomic_write(path: Path, payload: bytes, verify=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(uuid4().hex + ".tmp")
    try:
        temp.write_bytes(payload)
        if verify:
            verify(temp)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Profile:
    def __init__(self, root=PROJECT_ROOT):
        self.root = Path(root)
        self.path = self.root / "config" / "settings.dpapi"
        self.env = self.root / ".env"

    def _protected(self):
        if not self.path.is_file():
            return {}
        values = json.loads(protect(self.path.read_bytes(), decrypt=True))
        if not isinstance(values, dict) or any(
            k not in KNOWN or not isinstance(v, str) or "\0" in v
            for k, v in values.items()
        ):
            raise ValueError("Повреждён профиль приложения.")
        return values

    def values(self):
        env = dotenv_values(self.env, encoding="utf-8-sig")
        result = {k: v for k, v in env.items() if k in KNOWN and v is not None}
        for old, new in ALIASES.items():
            if env.get(old) and not result.get(new):
                result[new] = env[old]
        return result | self._protected()

    def activate(self):
        """Перенести только разрешённые параметры из защищённого профиля в процесс."""
        os.environ.update(self._protected())

    def save(self, updates: dict[str, str], *, migrate=False):
        if any(
            k not in KNOWN or not isinstance(v, str) or "\0" in v
            for k, v in updates.items()
        ):
            raise ValueError("Недопустимый параметр профиля.")
        values = self.values() | updates

        def verify(path):
            if json.loads(protect(path.read_bytes(), decrypt=True)) != values:
                raise ValueError("Проверка сохранённого профиля не прошла.")

        atomic_write(
            self.path, protect(json.dumps(values, ensure_ascii=False).encode()), verify
        )
        verify(self.path)
        if migrate and self.env.is_file():
            original = self.env.read_bytes()
            bindings = list(parse_stream(io.StringIO(original.decode("utf-8-sig"))))
            if any(b.error for b in bindings):
                raise ValueError(
                    "Старый файл содержит ошибки и оставлен без изменений."
                )
            keep = "".join(
                b.original.string
                for b in bindings
                if ALIASES.get(b.key, b.key) not in PRIVATE
            )
            if self.env.read_bytes() != original:
                raise ValueError("Настройки изменились во время сохранения.")
            atomic_write(self.env, keep.encode())
