from datetime import datetime
from zoneinfo import ZoneInfo

from app.schemas.ai_request import AiRequest

SEOUL = ZoneInfo("Asia/Seoul")


def recommend_common_space(req: AiRequest) -> tuple[str, list[dict]]:
    if req.get_slot("auth_required"):
        return "공용시설을 추천받으려면 로그인해 주세요.", []
    if req.get_slot("no_active_contract"):
        return "선택한 이용일에 해당 건물의 활성 계약이 있어야 공용시설을 예약할 수 있습니다.", []
    preferred_space_id = _to_int(req.get_slot("space_id"))
    building_id        = _to_int(req.get_slot("building_id"))
    usage_pattern      = str(req.get_slot("usage_pattern") or "").lower()
    preferred_start    = _extract_hour(req.get_slot("sr_start_at"))
    requested_date = req.get_slot("date")
    people = _to_int(req.get_slot("sr_no_people"))
    source_items = _load_items(req)

    if not source_items:
        return "현재 예약 가능한 공용시설 정보가 없습니다.", []

    now = datetime.now(SEOUL)
    filtered = []
    for slot in source_items:
        space_id         = _to_int(_item_value(slot, "space_id", "spaceId"))
        item_building_id = _to_int(_item_value(slot, "building_id", "buildingId"))

        if preferred_space_id is not None and space_id != preferred_space_id: continue
        if building_id is not None and item_building_id != building_id: continue
        capacity = _to_int(_item_value(slot, "capacity", "spaceCapacity", "space_capacity"))
        if people is not None and capacity is not None and capacity < people:
            continue
        times = slot.get("available_slots", [slot])
        if not isinstance(times, list):
            continue
        match = next((t for t in times if isinstance(t, dict)
                      and _is_available_start(_item_value(t, "start_at", "startAt"), now, requested_date)
                      and _item_value(t, "end_at", "endAt")
                      and not _is_time_mismatch(str(_item_value(t, "start_at", "startAt")),
                                                preferred_start, usage_pattern)), None)
        if match is None:
            continue
        enriched = dict(slot)
        enriched["_space_id"]   = space_id or 0
        enriched["_building_id"]= item_building_id or 0
        enriched["_space_name"] = str(_item_value(slot, "space_name", "spaceNm", "space_nm") or "공용시설")
        enriched["_start_at"]   = str(_item_value(match, "start_at", "startAt"))
        enriched["_end_at"]     = str(_item_value(match, "end_at", "endAt"))
        enriched["_score"]      = _to_int(_item_value(slot, "score")) or 0
        filtered.append(enriched)

    if not filtered:
        return "현재 조건에 맞는 공용시설 예약 가능 시간대가 없습니다. 시간대를 조정해서 다시 문의해 주세요.", []

    filtered.sort(key=lambda i: -i["_score"])
    top = filtered[:3]

    parts = [f"예약 가능한 공용시설이 {len(filtered)}개 있습니다. 추천 목록:"]
    for idx, item in enumerate(top, 1):
        start = item["_start_at"].replace("T", " ")[:16]
        end   = item["_end_at"].replace("T", " ")[:16]
        parts.append(f"{idx}. {item['_space_name']} | {start} ~ {end}")

    options = [{"space_id": i["_space_id"], "building_id": i["_building_id"],
                "space_name": i["_space_name"], "start_at": i["_start_at"], "end_at": i["_end_at"]}
               for i in top]
    return "\n".join(parts), options


def _is_available_start(value, now: datetime, requested_date) -> bool:
    if not isinstance(value, str):
        return False
    try:
        start = _parse_local_datetime(value)
    except ValueError:
        return False
    return start > now and (not requested_date or start.date().isoformat() == requested_date)


def _parse_local_datetime(value: str) -> datetime:
    # Python 3.10 expects an explicit UTC offset where Java Instant writes a trailing Z.
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=SEOUL)
    return parsed.astimezone(SEOUL)


def _to_int(value) -> int | None:
    try: return int(value) if value not in (None, "") else None
    except: return None

def _extract_hour(value) -> int | None:
    text = str(value or "").strip()
    if len(text) > 10 and text[10] in ("T", " "):
        try:
            return _parse_local_datetime(text).hour
        except ValueError:
            return None
    try:
        hour = int(text.split(":", 1)[0][:2])
    except ValueError:
        return None
    return hour if 0 <= hour <= 23 else None

def _is_time_mismatch(start_at, preferred_start, usage_pattern) -> bool:
    hour = _extract_hour(start_at)
    if preferred_start is not None and hour is not None and abs(hour - preferred_start) > 2: return True
    if "evening" in usage_pattern and hour is not None and hour < 17: return True
    if "morning" in usage_pattern and hour is not None and hour > 12: return True
    return False

def _load_items(req: AiRequest) -> list[dict]:
    items = req.get_slot("items")
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

def _item_value(item, *keys):
    for k in keys:
        if k in item: return item[k]
    return None
