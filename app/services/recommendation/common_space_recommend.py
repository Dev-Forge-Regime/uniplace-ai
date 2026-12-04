from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.schemas.ai_request import AiRequest

SEOUL = ZoneInfo("Asia/Seoul")


def recommend_common_space(req: AiRequest) -> tuple[str, list[dict]]:
    if req.get_slot("auth_required"):
        return "공용시설을 추천받으려면 로그인해 주세요.", []
    if req.get_slot("no_active_contract"):
        return "선택한 이용일에 해당 건물의 활성 계약이 있어야 공용시설을 예약할 수 있습니다.", []
    preferred_space_id = _to_int(req.get_slot("space_id"))
    building_id = _to_int(req.get_slot("building_id"))
    usage_pattern = str(req.get_slot("usage_pattern") or "").lower()
    requested_start = req.get_slot("sr_start_at")
    preferred_hour = _extract_hour(requested_start)
    start_time, end_time = _parse_local_datetime(requested_start), _parse_local_datetime(req.get_slot("sr_end_at"))
    requested_duration = end_time - start_time if start_time and end_time and end_time > start_time else None
    requested_date = req.get_slot("date")
    people = _to_int(req.get_slot("sr_no_people"))
    source_items = _load_items(req)

    if not source_items:
        return "현재 예약 가능한 공용시설 정보가 없습니다.", []

    now = datetime.now(SEOUL)
    filtered = []
    for slot in source_items:
        space_id = _to_int(_item_value(slot, "space_id", "spaceId"))
        item_building_id = _to_int(_item_value(slot, "building_id", "buildingId"))

        if preferred_space_id is not None and space_id != preferred_space_id:
            continue
        if building_id is not None and item_building_id != building_id:
            continue
        capacity = _to_int(_item_value(slot, "capacity", "spaceCapacity", "space_capacity"))
        if people is not None and capacity is not None and capacity < people:
            continue
        match = _first_matching_slot(slot.get("available_slots", [slot]), now, requested_date,
                                     preferred_hour, usage_pattern, requested_duration)
        if match is None:
            continue
        start_at, end_at, start, end = match
        option = {
            "space_id": space_id or 0, "building_id": item_building_id or 0,
            "space_name": str(_item_value(slot, "space_name", "spaceNm", "space_nm") or "공용시설"),
            "start_at": start_at, "end_at": end_at,
        }
        filtered.append((_to_int(slot.get("score")) or 0, option, start, end))

    if not filtered:
        return "현재 조건에 맞는 공용시설 예약 가능 시간대가 없습니다. 시간대를 조정해서 다시 문의해 주세요.", []

    filtered.sort(key=lambda candidate: -candidate[0])
    top = filtered[:3]

    parts = [f"예약 가능한 공용시설이 {len(filtered)}개 있습니다. 추천 목록:"]
    for idx, (_, item, start, end) in enumerate(top, 1):
        parts.append(f"{idx}. {item['space_name']} | {start:%Y-%m-%d %H:%M} ~ {end:%Y-%m-%d %H:%M}")

    options = [item for _, item, _, _ in top]
    return "\n".join(parts), options


def _first_matching_slot(times, now: datetime, requested_date, preferred_hour: int | None,
                         usage_pattern: str, duration: timedelta | None) -> tuple[str, str, datetime, datetime] | None:
    if not isinstance(times, list):
        return None
    for slot in times:
        if not isinstance(slot, dict):
            continue
        start_at = _item_value(slot, "start_at", "startAt")
        end_at = _item_value(slot, "end_at", "endAt")
        start, end = _parse_local_datetime(start_at), _parse_local_datetime(end_at)
        if start is None or end is None or start <= now or end <= start:
            continue
        if requested_date and start.date().isoformat() != requested_date:
            continue
        if duration is not None and end - start < duration:
            continue
        if _matches_time(start.hour, preferred_hour, usage_pattern):
            return start_at, end_at, start, end
    return None


def _parse_local_datetime(value) -> datetime | None:
    if not isinstance(value, str) or len(value) <= 10 or value[10] not in ("T", " "):
        return None
    # Python 3.10 expects an explicit UTC offset where Java Instant writes a trailing Z.
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=SEOUL)
        return parsed.astimezone(SEOUL)
    except (ValueError, OverflowError):
        return None


def _to_int(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError, OverflowError):
        return None


def _extract_hour(value) -> int | None:
    text = str(value or "").strip()
    if len(text) > 10 and text[10] in ("T", " "):
        parsed = _parse_local_datetime(text)
        return parsed.hour if parsed else None
    try:
        hour = int(text.split(":", 1)[0][:2])
    except ValueError:
        return None
    return hour if 0 <= hour <= 23 else None

def _matches_time(hour: int, preferred_hour: int | None, usage_pattern: str) -> bool:
    return ((preferred_hour is None or abs(hour - preferred_hour) <= 2)
            and ("evening" not in usage_pattern or hour >= 17)
            and ("morning" not in usage_pattern or hour <= 12))

def _load_items(req: AiRequest) -> list[dict]:
    items = req.get_slot("items")
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

def _item_value(item, *keys):
    for k in keys:
        if k in item: return item[k]
    return None
