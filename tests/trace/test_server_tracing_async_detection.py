"""`traced` must pick the async wrapper for every callable `asyncio` treated as one."""

from __future__ import annotations

import asyncio
import asyncio.coroutines
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from weave.trace import server_tracing


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    recorded: list[str] = []
    monkeypatch.setattr(server_tracing, "_server_span", _recording_span(recorded))
    return recorded


def _recording_span(recorded: list[str]):
    @contextmanager
    def _span(name: str) -> Iterator[None]:
        recorded.append("start")
        try:
            yield
        finally:
            recorded.append("end")

    return _span


def test_span_covers_the_body_of_an_async_def(events: list[str]) -> None:
    @server_tracing.traced(name="t")
    async def work() -> int:
        await asyncio.sleep(0)
        events.append("body")
        return 1

    assert asyncio.run(work()) == 1
    assert events == ["start", "body", "end"]


@pytest.mark.skipif(
    getattr(asyncio.coroutines, "_is_coroutine", None) is None,
    reason="this Python has no legacy coroutine marker",
)
def test_span_covers_the_body_of_a_legacy_marked_callable(events: list[str]) -> None:
    """Sync callables marked the pre-3.12 way (as asgiref does) stay async-wrapped."""

    async def _body() -> int:
        await asyncio.sleep(0)
        events.append("body")
        return 2

    def work() -> object:
        return _body()

    work._is_coroutine = asyncio.coroutines._is_coroutine  # type: ignore[attr-defined]

    traced_work = server_tracing.traced(name="t")(work)

    assert asyncio.run(traced_work()) == 2
    assert events == ["start", "body", "end"]


def test_sync_function_is_not_treated_as_async(events: list[str]) -> None:
    @server_tracing.traced(name="t")
    def work() -> int:
        events.append("body")
        return 3

    assert work() == 3
    assert events == ["start", "body", "end"]
