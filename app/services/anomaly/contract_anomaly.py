from datetime import datetime
from math import isfinite

from app.core.business_time import SEOUL, parse_seoul_datetime
from app.schemas.ai_request import AiRequest
from app.services.actions.event_sink import publish_action_event


def detect_contract_anomaly(req: AiRequest) -> tuple[float, str, dict]:
    items = _load_items(req.get_slot("items"))
    score = _to_float(req.get_slot("pattern_score"))
    if score is None:
        score = 0.35
    contract_count = _to_int(req.get_slot("contract_count"))
    if contract_count is None:
        contract_count = len(items)

    contract_st = str(req.get_slot("contract_st") or "").upper()
    if not contract_st and items:
        contract_st = str(items[0].get("contract_st") or "").upper()

    created_at = req.get_slot("created_at")
    if created_at is None and items:
        created_at = items[0].get("created_at")
    created = _to_datetime(created_at)

    score += _count_boost(contract_count)
    if contract_count >= 5 and contract_st in {"REQUESTED", "PENDING", "CREATED"}:
        score += 0.1
    if created is not None and 0 <= created.hour <= 5:
        score += 0.1
    score += _burst_boost(items)

    score = min(max(score, 0.0), 1.0)
    if score >= 0.8:
        message = "Anomalous contract request pattern detected. Admin review required."
        event = publish_action_event(
            "contract_anomaly_detected",
            {
                "user_id": req.user_id,
                "score": score,
                "contract_count": contract_count,
                "contract_st": contract_st,
                "created_at": str(created_at or ""),
            },
        )
        return score, message, {"action": "ALERT", "event_status": event}
    if score >= 0.6:
        return score, "Suspicious contract activity detected. Additional monitoring is recommended.", {"action": "MONITOR"}
    return score, "No strong anomaly detected.", {"action": "ALLOW"}


def _count_boost(contract_count: int) -> float:
    if contract_count >= 10:
        return 0.35
    if contract_count >= 5:
        return 0.2
    if contract_count >= 3:
        return 0.1
    return 0.0


def _to_int(value: object) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _to_float(value: object) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _load_items(value: object) -> list[dict]:
    if not isinstance(value, list):
        return []

    normalized: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        normalized.append(
            {
                "contract_st": str(_item_value(item, "contract_st", "contractSt") or "").upper(),
                "created_at": _item_value(item, "created_at", "createdAt"),
            }
        )
    return normalized


def _item_value(item: dict, *keys: str) -> object:
    for key in keys:
        if key in item:
            return item[key]
    return None


def _burst_boost(items: list[dict]) -> float:
    if not items:
        return 0.0

    now = datetime.now(SEOUL)
    within_24h = 0
    within_1h = 0
    requested_like = 0

    for item in items:
        status = str(item.get("contract_st") or "").upper()
        if status in {"REQUESTED", "APPROVED", "PENDING", "CREATED"}:
            requested_like += 1

        created_at = _to_datetime(item.get("created_at"))
        if created_at is None:
            continue
        age_seconds = (now - created_at).total_seconds()
        if 0 <= age_seconds <= 3600:
            within_1h += 1
        if 0 <= age_seconds <= 86400:
            within_24h += 1

    total = len(items)
    boost = 0.0
    if within_24h >= 3:
        boost += 0.1
    if within_1h >= 2:
        boost += 0.08
    if total > 0 and requested_like / total >= 0.7:
        boost += 0.05
    return boost


def _to_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    # The admin overview also supplies date-only values, historically read as midnight.
    return parse_seoul_datetime(text + "T00:00" if len(text) == 10 else text)
