from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from app.schemas.ai_request import AiRequest

_SEOUL = ZoneInfo("Asia/Seoul")
_MAX_RENT = 999_999_999_999
_RENT_WINDOW = 200_000


def recommend_contract_rooms(req: AiRequest) -> tuple[str, list[dict]]:
    building_id = _integer(req.get_slot("building_id"))
    current_room = _integer(req.get_slot("room_id"))
    current_rent = _integer(req.get_slot("rent_price"))
    raw_items = req.get_slot("items")
    candidates = []
    for item in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(item, dict):
            continue
        room = _normalize_item(item)
        if room is None:
            continue
        if current_room is not None and room["room_id"] == current_room:
            continue
        if building_id is not None and room["building_id"] != building_id:
            continue
        if current_rent is not None:
            room["rent_difference"] = room["rent_price"] - current_rent
            if abs(room["rent_difference"]) > _RENT_WINDOW:
                continue
        candidates.append(room)

    if not candidates:
        return "죄송합니다. 현재 조건에 맞는 재계약 추천 방을 찾지 못했습니다.", []

    candidates.sort(key=lambda room: (
        abs(room["rent_difference"] or 0), -room["popularity"], room["room_id"] or 0,
    ))
    as_of = _seoul_date(req.get_slot("as_of_date")) or datetime.now(_SEOUL).date()
    day_text = _contract_day_text(_seoul_date(req.get_slot("contract_end")), as_of)
    lines = [day_text, "현재 입주 가능한 재계약 추천 방 목록입니다."]
    recommendations = []
    for index, room in enumerate(candidates[:3], start=1):
        difference = room["rent_difference"]
        comparison = f" (기준 월세 대비 {difference:+,}원)" if difference is not None else ""
        lines.append(f"{index}. {room['name']} | 월세 {room['rent_price']:,}원{comparison}")
        recommendations.append({key: value for key, value in room.items() if key != "popularity"})

    return "\n".join(lines), recommendations


def _normalize_item(item: dict) -> dict | None:
    rent = _integer(_item_value(item, "rent_price", "rentPrice"))
    status = _item_value(item, "room_st", "roomSt")
    if rent is None or (status is not None and status != "available"):
        return None
    return {
        "room_id": _integer(_item_value(item, "room_id", "roomId")),
        "name": _item_value(item, "name", "room_name", "roomName", "building_nm", "buildingNm") or "알 수 없는 방",
        "building_id": _integer(_item_value(item, "building_id", "buildingId")),
        "rent_price": rent,
        "rent_difference": None,
        "popularity": _integer(item.get("popularity")) or 0,
    }


def _contract_day_text(end: date | None, as_of: date) -> str:
    if end is None:
        return "계약 만료일을 확인할 수 없습니다."
    days = (end - as_of).days
    if days < 0:
        return f"계약이 {-days}일 전에 만료되었습니다."
    if days == 0:
        return "계약 만료일은 오늘입니다. (D-0)"
    if days <= 7:
        return f"계약 만료까지 {days}일 남았습니다. (D-{days})"
    return f"계약 만료까지 {days}일 남았습니다."


def _item_value(item: dict, *keys):
    return next((item[key] for key in keys if key in item), None)


def _integer(value) -> int | None:
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 <= amount <= _MAX_RENT and amount == amount.to_integral_value():
            return int(amount)
    except InvalidOperation:
        pass
    return None


def _seoul_date(value) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone(_SEOUL).date() if parsed.tzinfo else parsed.date()
