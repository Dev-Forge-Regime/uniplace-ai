import logging
import re
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter
from typing import Callable, ParamSpec, TypeVar
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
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


def time_model_call(call: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    timing = _model_timing.get()
    if timing is None:
        return call(*args, **kwargs)
    started = perf_counter()
    try:
        return call(*args, **kwargs)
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
        started = perf_counter()
        status = 500

        async def traced_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, traced_send)
        finally:
            elapsed = perf_counter() - started
            _model_timing.reset(context)
            logger.info(
                "ai_request request_id=%s method=%s route=%s status=%s elapsed_ms=%.1f model_ms=%.1f "
                "non_model_ms=%.1f model_calls=%d",
                request_id, scope["method"], getattr(scope.get("route"), "path", "-"), status, elapsed * 1000,
                timing.seconds * 1000, max(0, elapsed - timing.seconds) * 1000, timing.calls,
            )
