from contextvars import ContextVar
from hmac import compare_digest
from pathlib import Path

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config.settings import settings

_policy_role: ContextVar[str] = ContextVar("policy_role", default="public")
_audiences = {
    "public": ("public",),
    "tenant": ("public", "tenant"),
    "admin": ("public", "tenant", "admin"),
}


def allowed_policy_audiences() -> tuple[str, ...]:
    return _audiences[_policy_role.get()]


def policy_audience(relative: Path) -> str:
    if len(relative.parts) > 1 and relative.parts[0].lower() in ("tenant", "admin"):
        return relative.parts[0].lower()
    return "public"


def can_read_policy_file(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
        if not relative.parts or ".." in relative.parts or path.resolve() != root.resolve() / relative:
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    return policy_audience(relative) in allowed_policy_audiences()


class PolicyAccessMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        roles = headers.getlist("X-Policy-Role")
        tokens = headers.getlist("X-Internal-Token")
        expected = (settings.ai_internal_token or "").strip()
        role = "public"
        if (len(roles) == 1 and roles[0] in ("tenant", "admin") and expected and len(tokens) == 1
                and compare_digest(expected.encode(), tokens[0].encode())):
            role = roles[0]
        context = _policy_role.set(role)
        try:
            await self.app(scope, receive, send)
        finally:
            _policy_role.reset(context)
