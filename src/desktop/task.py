"""Одна пользовательская операция со своим циклом asyncio."""

import asyncio

from PySide6.QtCore import QThread, Signal


class Task(QThread):
    progress = Signal(str)
    chunk = Signal(str)

    def __init__(self, parent, operation, cancellable=True):
        super().__init__(parent)
        self.operation = operation
        self.cancellable = cancellable
        self.loop = None
        self.active = None
        self.failed = False
        self.value = None

    def run(self):
        async def execute():
            self.loop = asyncio.get_running_loop()
            self.active = asyncio.current_task()
            if self.isInterruptionRequested():
                raise asyncio.CancelledError
            self.value = await self.operation(self)

        try:
            asyncio.run(execute())
        except asyncio.CancelledError:
            self.value = "Запрос остановлен."
        except Exception:
            self.failed = True

    def cancel(self):
        if not self.cancellable or self.isInterruptionRequested():
            return
        self.requestInterruption()
        if self.active:
            try:
                self.loop.call_soon_threadsafe(self.active.cancel)
            except RuntimeError:
                pass
