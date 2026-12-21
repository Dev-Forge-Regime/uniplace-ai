# app/services/tools/tool_executor.py
"""
Spring Boot /api/v1/ai/tools/execute 에 tool 실행 요청을 보내는 클라이언트.
"""
import logging
from typing import Any

import httpx

from app.config.settings import settings
from app.core.ai_actor import AI_ACTOR_HEADER, authenticated_actor, encode_actor
from app.core.request_trace import REQUEST_ID_HEADER, request_id_headers
from app.services.tools.tool_definitions import AUTH_REQUIRED_TOOLS, tool_log_name

logger = logging.getLogger(__name__)


def execute_tool(tool_name: str, tool_args: dict, user_id: str | None = None) -> dict[str, Any]:
    """
    Spring에 tool 실행 요청을 보내고 결과를 반환합니다.

    Returns:
        {"success": True, "data": [...], "meta": {...}}
        {"success": False, "error": "AUTH_REQUIRED" | "오류 메시지"}
    """
    actor_headers = {}
    if tool_name in AUTH_REQUIRED_TOOLS:
        user_id = authenticated_actor(user_id)
        if user_id is None:
            return {"success": False, "error": "AUTH_REQUIRED"}
        actor_headers[AI_ACTOR_HEADER] = encode_actor(user_id)

    payload = {
        "tool":    tool_name,
        "args":    tool_args,
        "userId":  user_id,
    }

    base_url = settings.spring_base_url
    internal_token = (settings.ai_internal_token or "").strip()
    url = f"{base_url}/api/v1/ai/tools/execute"
    log_name = tool_log_name(tool_name)
    trace = request_id_headers()
    request_id = trace.get(REQUEST_ID_HEADER, "-")

    if not internal_token:
        logger.error("[ToolExecutor] missing AI internal token")
        return {"success": False, "error": "INTERNAL_AUTH_MISCONFIGURED"}

    try:
        import json as _json
        # ensure_ascii=False: 한글이 \uXXXX escape 없이 UTF-8 그대로 전송
        payload_bytes = _json.dumps(payload, ensure_ascii=False).encode("utf-8")

        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                url,
                content=payload_bytes,
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "X-Internal-Token": internal_token,
                    **actor_headers,
                    **trace,
                },
            )

            if resp.status_code == 401:
                return {"success": False, "error": "AUTH_REQUIRED"}

            resp.raise_for_status()
            result = resp.json()
            rows = result.get("data") or []
            logger.info("[ToolExecutor] request_id=%s tool=%s success=%s rows=%d",
                        request_id, log_name, result.get("success") is True, len(rows))
            return result

    except httpx.TimeoutException:
        logger.warning("[ToolExecutor] Timeout request_id=%s tool=%s", request_id, log_name)
        return {"success": False, "error": "도구 실행 시간 초과"}

    except httpx.HTTPStatusError as e:
        logger.warning("[ToolExecutor] request_id=%s status=%d tool=%s", request_id, e.response.status_code, log_name)
        return {"success": False, "error": f"서버 오류 ({e.response.status_code})"}

    except Exception as e:
        logger.warning("[ToolExecutor] Tool request failed request_id=%s tool=%s type=%s",
                       request_id, log_name, type(e).__name__)
        return {"success": False, "error": "도구 실행 중 오류가 발생했습니다."}
