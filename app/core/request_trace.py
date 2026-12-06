import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter
from typing import Awaitable, Callable, ParamSpec, TypeVar
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_FORMAT = re.compile(r"[A-Za-z0-9_-]{1,64}")
logger = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")


@dataclass
class _ModelTiming:
    calls: int = 0
    seconds: float = 0


_model_timing: ContextVar[_ModelTiming | None] = ContextVar("model_timing", default=None)
_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def request_id_headers() -> dict[str, str]:
    request_id = _request_id.get()
    return {REQUEST_ID_HEADER: request_id} if request_id else {}


def time_model_call(call: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    with _model_call_timing():
        return call(*args, **kwargs)


async def time_async_model_call(call: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs) -> T:
    with _model_call_timing():
        return await call(*args, **kwargs)


@contextmanager
def _model_call_timing():
    timing = _model_timing.get()
    if timing is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        timing.calls += 1
        timing.seconds += perf_counter() - started


class RequestTraceMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        supplied = Headers(scope=scope).getlist(REQUEST_ID_HEADER)
        request_id = (supplied[0] if len(supplied) == 1 and _REQUEST_ID_FORMAT.fullmatch(supplied[0])
                      else str(uuid4()))
        scope.setdefault("state", {})["request_id"] = request_id
        timing = _ModelTiming()
        context = _model_timing.set(timing)
        request_context = _request_id.set(request_id)
        started = perf_counter()
        status = 500
        response_started = False
        error_type = "-"

        async def traced_send(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, traced_send)
        except Exception as exc:
            error_type = type(exc).__name__
            if response_started:
                raise RuntimeError("AI response stream failed") from None
            await PlainTextResponse("Internal Server Error", status_code=500)(scope, receive, traced_send)
        finally:
            elapsed = perf_counter() - started
            _model_timing.reset(context)
            _request_id.reset(request_context)
            logger.info(
                "ai_request request_id=%s method=%s route=%s status=%s elapsed_ms=%.1f model_ms=%.1f "
                "non_model_ms=%.1f model_calls=%d error_type=%s",
                request_id, scope["method"], getattr(scope.get("route"), "path", "-"), status, elapsed * 1000,
                timing.seconds * 1000, max(0, elapsed - timing.seconds) * 1000, timing.calls, error_type,
            )
