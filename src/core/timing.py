"""Локальные длительности одного хода. Без адресов, запросов и ответов."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

elapsed: ContextVar[dict[str, int] | None] = ContextVar("turn_timings", default=None)


def record(label, start):
    values = elapsed.get()
    if values is not None:
        values[label] = values.get(label, 0) + round((perf_counter() - start) * 1000)


@contextmanager
def duration(label):
    start = perf_counter()
    try:
        yield
    finally:
        record(label, start)


async def begin(request):
    if elapsed.get() is not None:
        request.extensions["svodka_start"] = perf_counter()


def received(label):
    """Суммарное ожидание заголовков HTTP. Не прибавлять к длительности инструмента."""

    async def end(response):
        if start := response.request.extensions.get("svodka_start"):
            record(label, start)

    return end
