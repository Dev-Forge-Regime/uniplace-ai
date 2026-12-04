from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai import AsyncOpenAI

from app.config.settings import settings
from app.core.request_trace import time_model_call

logger = logging.getLogger(__name__)
_MODEL_UNAVAILABLE_CODES = {"model_not_found", "model_decommissioned", "model_not_supported"}


@dataclass(frozen=True)
class ChatEndpoint:
    api_key: str = field(repr=False)
    base_url: str | None = None


def gemini_api_keys() -> tuple[str, ...]:
    keys = (settings.gemini_api_key, settings.gemini_api_key_2, settings.gemini_api_key_3)
    return tuple(dict.fromkeys(key.strip() for key in keys if key.strip()))


def configured_chat_endpoint(provider: str) -> ChatEndpoint | None:
    if provider == "gemini":
        keys = gemini_api_keys()
        return ChatEndpoint(keys[0], settings.gemini_base_url) if keys else None
    if provider == "groq" and settings.groq_api_key.strip():
        return ChatEndpoint(settings.groq_api_key.strip(), settings.groq_base_url)
    if provider == "openai" and settings.openai_api_key.strip():
        return ChatEndpoint(settings.openai_api_key.strip())
    return None


class _BudgetExhausted(Exception):
    pass


class _ChatModelSession:
    def __init__(self) -> None:
        self.failure: str | None = None
        self._deadline: float | None = None
        self._attempts = settings.chat_model_max_attempts
        self._loop: asyncio.AbstractEventLoop | None = None
        self._clients: dict[ChatEndpoint, AsyncOpenAI] = {}

    def complete(self, endpoint: ChatEndpoint, model: str, options: dict):
        now = monotonic()
        if self._deadline is None:
            self._deadline = now + settings.chat_model_budget_seconds
        remaining = self._deadline - now
        if remaining <= 0:
            raise _BudgetExhausted("timeout")
        if self._attempts == 0:
            raise _BudgetExhausted("attempt_limit")
        self._attempts -= 1
        timeout = min(remaining, settings.chat_model_attempt_seconds)
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        return time_model_call(
            self._loop.run_until_complete,
            asyncio.wait_for(self._send(endpoint, model, {**options, "timeout": timeout}), timeout=timeout),
        )

    async def _send(self, endpoint: ChatEndpoint, model: str, options: dict):
        if endpoint not in self._clients:
            from openai import AsyncOpenAI

            self._clients[endpoint] = AsyncOpenAI(
                api_key=endpoint.api_key, base_url=endpoint.base_url, max_retries=0,
            )
        return await self._clients[endpoint].chat.completions.create(model=model, **options)

    def close(self) -> None:
        if self._loop is None:
            return

        async def close_clients() -> None:
            await asyncio.gather(*(client.close() for client in self._clients.values()), return_exceptions=True)

        try:
            self._loop.run_until_complete(close_clients())
        finally:
            self._loop.close()


_model_session: ContextVar[_ChatModelSession] = ContextVar("chat_model_session")


@contextmanager
def chat_model_session():
    session = _ChatModelSession()
    context = _model_session.set(session)
    try:
        yield session
    finally:
        _model_session.reset(context)
        session.close()


def model_failure_metadata(failure: str | None) -> dict:
    if not failure:
        return {}
    return {
        "error_kind": "AI_MODEL_UNAVAILABLE",
        "model_failure": failure,
    }


def complete_with_fallback(endpoint: ChatEndpoint, provider: str, models: list[str], options: dict):
    from openai import APIConnectionError, APIResponseValidationError, APIStatusError, APITimeoutError

    session = _model_session.get()
    endpoints = [endpoint]
    if provider == "gemini":
        endpoints.extend(ChatEndpoint(key, endpoint.base_url) for key in gemini_api_keys() if key != endpoint.api_key)

    for model in models:
        for candidate in endpoints:
            try:
                response = session.complete(candidate, model, options)
            except _BudgetExhausted as exc:
                session.failure = str(exc)
                return None, models[0]
            except (asyncio.TimeoutError, APITimeoutError):
                session.failure = "timeout"
            except APIConnectionError:
                session.failure = "connection"
            except APIResponseValidationError:
                session.failure = "upstream_error"
            except APIStatusError as exc:
                if exc.status_code == 404 or (isinstance(exc.code, str) and exc.code in _MODEL_UNAVAILABLE_CODES):
                    session.failure = "model_unavailable"
                    break
                if exc.status_code == 429:
                    session.failure = "rate_limited"
                elif exc.status_code in (408, 409) or exc.status_code >= 500:
                    session.failure = "upstream_error"
                else:
                    session.failure = "provider_rejected"
                    return None, models[0]
            else:
                if response.choices:
                    session.failure = None
                    return response, model
                session.failure = "upstream_error"
            logger.warning("Chat model attempt failed model=%s reason=%s", model, session.failure)
    return None, models[0]
