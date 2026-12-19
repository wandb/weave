"""OpenTelemetry-backed tracing primitives; the trace server in wandb/core has its own copy.

This module is the OTel-equivalent of the `ddtrace`-flavored helpers in the
trace server's `datadog.py` (wandb/core). It exists so call sites can decorate functions
with `@traced(name=...)` without importing `ddtrace` directly.

Contract for `@traced(name)`:
  - The span name is exactly `name` (no auto-derivation from `__qualname__`).
    Dashboards in DD are keyed on this name, so it MUST match the historical
    `@ddtrace.tracer.wrap(name="X")` value 1:1 during the migration.
  - Both `def` and `async def` shapes are supported.
  - A raised `Exception` propagates and marks the span ERROR. OTel's
    `start_as_current_span` handles this on `__exit__`; the decorator does
    not. `BaseException` subclasses (`GeneratorExit`, `CancelledError`,
    `KeyboardInterrupt`, `SystemExit`) pass through without marking the
    span errored — cancellation is normal control flow.
  - Generator / async-generator functions are refused at decoration time
    because `with start_as_current_span(...)` would end the span when the
    wrapper returns the generator object, not when iteration ends. Use
    `traced_generator` for streaming.

Contract for `traced_generator(name)`:
  - Like `@traced` but `yield from`s inside the span body so the span covers
    the full iteration lifetime.
  - `GeneratorExit` (consumer disconnect) is treated as normal completion.
  - Async generators are refused — `yield from` doesn't work on them and we
    don't have a streaming-async use case today.
"""

from __future__ import annotations

import asyncio.coroutines
import inspect
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from functools import wraps
from typing import Any, TypeVar, cast

from opentelemetry import context as otel_context
from opentelemetry import trace

from weave.trace.otel_context_keys import WEAVE_SERVER_SPAN_KEY

F = TypeVar("F", bound=Callable[..., Any])

# Module-scope tracer: re-resolving `get_tracer(...)` per wrapper call costs
# ~7us/span (measured), and these decorators run on hot CH-query paths with
# dozens of spans per request. Tests swap this binding via
# `monkeypatch.setattr(tracing, "_tracer", ...)`.
_tracer = trace.get_tracer("weave.trace_server")


@contextmanager
def _server_span(name: str) -> Iterator[None]:
    """Open the span and mark the context for the duration it is current.

    The mark is how the client SDK tells one of our spans from an agent's when
    it records the invoking span on a call; without it a call created under an
    in-process server would claim Weave's own telemetry as its caller.
    """
    with _tracer.start_as_current_span(name) as span:
        token = otel_context.attach(otel_context.set_value(WEAVE_SERVER_SPAN_KEY, span))
        try:
            yield
        finally:
            otel_context.detach(token)


# Before `inspect.markcoroutinefunction` (Python 3.12), libraries such as
# asgiref marked sync callables that return awaitables by setting this
# attribute. `asyncio.iscoroutinefunction` honours it, `inspect` does not, so
# we keep checking it ourselves to stay compatible with those callables.
_LEGACY_COROUTINE_MARKER = getattr(asyncio.coroutines, "_is_coroutine", None)


def _is_coroutine_function(fn: Callable[..., Any]) -> bool:
    """`inspect.iscoroutinefunction`, plus the legacy `_is_coroutine` marker.

    Same answer as the deprecated `asyncio.iscoroutinefunction`, without its
    `DeprecationWarning` on Python 3.14+.
    """
    if inspect.iscoroutinefunction(fn):
        return True
    return (
        _LEGACY_COROUTINE_MARKER is not None
        and getattr(fn, "_is_coroutine", None) is _LEGACY_COROUTINE_MARKER
    )


def _reject_unsupported_shape(
    fn: Callable[..., Any], decorator_name: str, *, allow: str
) -> None:
    """Raise `TypeError` at decoration time for function shapes we can't trace.

    `allow` describes what shape IS accepted, included in the error message
    so the user knows which decorator to reach for instead.
    """
    if inspect.isgeneratorfunction(fn) and "generator" not in allow:
        raise TypeError(
            f"{decorator_name} cannot decorate generator function "
            f"{fn.__qualname__!r}: the span would end on generator-creation "
            "rather than on exhaustion. Use @traced_generator instead."
        )
    if inspect.isasyncgenfunction(fn):
        raise TypeError(
            f"{decorator_name} cannot decorate async generator function "
            f"{fn.__qualname__!r}: `yield from` does not work on async "
            "generators. No streaming-async use case is supported today."
        )


def traced(name: str) -> Callable[[F], F]:
    """Wrap a function in an OTel span named `name`.

    Args:
        name: The span name. Becomes the DD APM `resource_name` via the
            OTel→DD bridge, so it MUST match the historical
            `@ddtrace.tracer.wrap(name="X")` value during the migration.

    Raises:
        TypeError: If applied to a generator or async-generator function.
            Use `traced_generator` for those.
    """

    def deco(fn: F) -> F:
        _reject_unsupported_shape(fn, "@traced", allow="sync, async")

        if _is_coroutine_function(fn):

            @wraps(fn)
            async def awrap(*args: Any, **kwargs: Any) -> Any:
                with _server_span(name):
                    return await fn(*args, **kwargs)

            return cast(F, awrap)

        @wraps(fn)
        def swrap(*args: Any, **kwargs: Any) -> Any:
            with _server_span(name):
                return fn(*args, **kwargs)

        return cast(F, swrap)

    return deco


def traced_generator(
    name: str,
) -> Callable[
    [Callable[..., Iterator[Any]]], Callable[..., Generator[Any, None, None]]
]:
    """Wrap a generator function in an OTel span that spans the full iteration.

    Drop-in replacement for the trace server's `datadog.generator_trace`. Use
    on streaming endpoints where the function `yield`s rows incrementally.

    `GeneratorExit` (consumer calling `gen.close()` or HTTP client disconnect)
    is treated as normal completion: OTel's `use_span` only catches
    `Exception`, not `BaseException`.
    """

    def decorator(
        fn: Callable[..., Iterator[Any]],
    ) -> Callable[..., Generator[Any, None, None]]:
        _reject_unsupported_shape(fn, "@traced_generator", allow="generator")

        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Generator[Any, None, None]:
            with _server_span(name):
                yield from fn(*args, **kwargs)

        return wrapper

    return decorator
