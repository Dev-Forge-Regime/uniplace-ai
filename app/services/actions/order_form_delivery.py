import logging

import httpx

from app.config.settings import settings
from app.core.request_trace import request_id_headers


logger = logging.getLogger(__name__)


def send_order_form_notification(action_id: str, request_id: str, owner: str) -> bool:
    base_url = settings.spring_base_url.strip().rstrip("/")
    token = settings.ai_internal_token.strip()
    if not base_url or not token:
        return False

    try:
        response = httpx.post(
            f"{base_url}/api/v1/ai/order-notifications",
            json={"actionId": action_id, "requestId": request_id, "ownerId": owner},
            headers={"X-Internal-Token": token, **request_id_headers()},
            timeout=max(1, settings.action_webhook_timeout_seconds),
        )
        if response.status_code != 200:
            logger.warning("Order notification receipt was not confirmed status=%s", response.status_code)
            return False
        receipt = response.json()
        return isinstance(receipt, dict) and receipt.get("status") == "accepted" and receipt.get("actionId") == action_id
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.warning("Order notification receipt could not be verified type=%s", type(exc).__name__)
        return False
