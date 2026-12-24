"""Фоновый запуск для временного интерфейса Streamlit."""

import asyncio
from concurrent.futures import Future
from threading import Event, Thread


class Job:
    def __init__(self, operation):
        self.result = Future()
        self.status = "Начинаю…"
        self.stop = Event()
        self.loop = None
        self.task = None
        self.thread = Thread(target=self._run, args=(operation,), daemon=True)
        self.thread.start()

    def update(self, value):
        self.status = value

    def _run(self, operation):
        async def execute():
            self.loop = asyncio.get_running_loop()
            self.task = asyncio.current_task()
            if self.stop.is_set():
                raise asyncio.CancelledError
            return await operation(self.update)

        try:
            self.result.set_result(asyncio.run(execute()))
        except (Exception, asyncio.CancelledError) as exc:
            self.result.set_exception(exc)

    def cancel(self):
        if self.stop.is_set():
            return
        self.stop.set()
        if self.loop and self.task and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self.task.cancel)
            except RuntimeError:
                pass
