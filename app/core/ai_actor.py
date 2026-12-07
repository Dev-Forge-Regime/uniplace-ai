from base64 import b64decode, urlsafe_b64encode
from contextvars import ContextVar
from hmac import compare_digest

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config.settings import settings

AI_ACTOR_HEADER = "X-AI-Actor"
_actor: ContextVar[str | None] = ContextVar("ai_actor", default=None)


def authenticated_actor(claimed_user_id: str | None) -> str | None:
    actor = _actor.get()
    return actor if actor == claimed_user_id else None


def encode_actor(actor: str) -> str:
    return urlsafe_b64encode(actor.encode()).decode("ascii")


class AiActorMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        actor = None
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            tokens = headers.getlist("X-Internal-Token")
            actors = headers.getlist(AI_ACTOR_HEADER)
            expected = (settings.ai_internal_token or "").strip()
            if expected and len(tokens) == 1 and len(actors) == 1 and compare_digest(
                expected.encode(), tokens[0].encode(),
            ):
                try:
                    decoded = b64decode(actors[0], altchars=b"-_", validate=True).decode("utf-8")
                    if decoded.strip():
                        actor = decoded
                except ValueError:
                    pass

        context = _actor.set(actor)
        try:
            await self.app(scope, receive, send)
        finally:
            _actor.reset(context)
