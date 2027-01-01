import re
from decimal import Decimal, InvalidOperation

from app.schemas.ai_request import AiRequest

_ROOM_TYPE_LABELS = {
    "SINGLE": "원룸", "DOUBLE": "투룸", "TRIPLE": "쓰리룸", "LOFT": "로프트(복층)", "SHARE": "쉐어",
}
_RENT_TYPE_LABELS = {"monthly_rent": "월세", "stay": "단기"}
_DIRECTION_LABELS = {"n": "북향", "s": "남향", "e": "동향", "w": "서향"}
_PARKING_OPTIONS = {"parking", "park", "주차", "주차 가능", "주차가능"}


def _integer_filter(value: object, label: str, minimum: int | None = None) -> int | None:
    if value in (None, ""):
        return None
    number = _to_int(value)
    if number is None or not -(2**31) <= number < 2**31:
        raise ValueError(f"{label} 조건을 정수로 입력해 주세요.")
    if minimum is not None and number < minimum:
        raise ValueError(f"{label} 조건을 {minimum} 이상의 정수로 입력해 주세요.")
    return number


def _size_filter(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    area = _to_decimal(value)
    if area is None or area < 0:
        raise ValueError("면적 조건을 0㎡ 이상의 숫자로 입력해 주세요.")
    return area


def recommend_rooms(req: AiRequest) -> tuple[str, list[dict]]:
    building_nm = str(req.get_slot("building_nm") or req.get_slot("buildingNm") or "").strip()
    building_addr = str(req.get_slot("building_addr") or req.get_slot("buildingAddr") or "").strip().lower()
    try:
        building_id = _integer_filter(req.get_slot("building_id"), "건물 번호", 1)
        room_no = _integer_filter(req.get_slot("room_no"), "호수", 1)
        floor = _integer_filter(req.get_slot("floor"), "층수")
        min_capacity = _integer_filter(req.get_slot("min_room_capacity"), "최소 정원", 1)
        if min_capacity is None:
            min_capacity = _integer_filter(req.get_slot("room_capacity"), "정원", 1)
        max_capacity = _integer_filter(req.get_slot("max_room_capacity"), "최대 정원", 1)
        min_parking = _integer_filter(req.get_slot("min_parking_capacity"), "주차 대수", 0)
        min_size = _size_filter(req.get_slot("min_room_size"))
        max_size = _size_filter(req.get_slot("max_room_size"))
    except ValueError as error:
        return str(error), []
    if min_capacity is not None and max_capacity is not None and min_capacity > max_capacity:
        return "최소 정원이 최대 정원보다 큽니다. 인원 범위를 다시 입력해 주세요.", []
    if min_size is not None and max_size is not None and min_size > max_size:
        return "최소 면적이 최대 면적보다 큽니다. 면적 범위를 다시 입력해 주세요.", []

    room_type = _normalize_room_type(req.get_slot("room_type"))
    rent_type = _option(req.get_slot("rent_type"))
    direction = _option(req.get_slot("sun_direction"))
    pet_value = req.get_slot("pet_allowed_yn")
    pet_required = _to_yes_no(pet_value)
    if room_type and room_type not in _ROOM_TYPE_LABELS:
        return "방 유형을 다시 선택해 주세요.", []
    if rent_type and rent_type not in _RENT_TYPE_LABELS:
        return "임대 유형을 월세 또는 단기로 선택해 주세요.", []
    if direction and direction not in _DIRECTION_LABELS:
        return "방향을 동향, 서향, 남향, 북향 중에서 선택해 주세요.", []
    if pet_value not in (None, "") and not pet_required:
        return "반려동물 허용 여부를 다시 선택해 주세요.", []
    option_text = str(req.get_slot("option") or "").lower()
    if _PARKING_OPTIONS.intersection(re.split(r"\s*[,;/]\s*", option_text.strip())):
        min_parking = max(min_parking or 0, 1)

    cond_parts = []
    if rent_type:
        cond_parts.append(_RENT_TYPE_LABELS[rent_type])
    if direction:
        cond_parts.append(_DIRECTION_LABELS[direction])
    if pet_required:
        cond_parts.append("반려동물 허용" if pet_required == "Y" else "반려동물 불가")
    source_items = _load_items(req)
    rent_label = _rent_label(rent_type)
    if not rent_type and any(_lease_type(room) == "stay" for room in source_items):
        rent_label = "임대료"
    budget = {}
    for slot, component, label in (
        ("rent_price", "rent", rent_label),
        ("manage_fee", "managementFee", "관리비"),
        ("deposit", "refundableDeposit", "보증금"),
    ):
        lower = req.get_slot(f"min_{slot}")
        upper = req.get_slot(f"max_{slot}")
        if slot == "rent_price" and upper in (None, ""):
            upper = req.get_slot("rent_price")
        if lower in (None, "") and upper in (None, ""):
            continue
        minimum, maximum = _cost_amount(lower), _cost_amount(upper)
        if ((lower not in (None, "") and minimum is None)
                or (upper not in (None, "") and maximum is None)):
            return f"{label} 조건을 0원 이상의 금액으로 입력해 주세요.", []
        if minimum is not None and maximum is not None and minimum > maximum:
            return f"{label} 최솟값이 최댓값보다 큽니다. 금액 범위를 다시 입력해 주세요.", []
        budget[component] = (minimum, maximum)
        limits = [label]
        if minimum is not None:
            limits.append(f"{_format_decimal(minimum)}원 이상")
        if maximum is not None:
            limits.append(f"{_format_decimal(maximum)}원 이하")
        cond_parts.append(" ".join(limits))
    if building_nm:
        cond_parts.append(building_nm)
    if room_no is not None:
        cond_parts.append(f"{room_no}호")
    if floor is not None:
        cond_parts.append(f"{floor}층")
    if min_capacity:
        cond_parts.append(f"{min_capacity}인 이상")
    if max_capacity:
        cond_parts.append(f"{max_capacity}인 이하")
    cond_text = ", ".join(cond_parts) if cond_parts else "입주 가능"

    if not source_items:
        return f"[{cond_text}] 현재 조건에서 조회 가능한 방 정보가 없습니다.", []

    filtered = []
    for room in source_items:
        item_nm   = str(_item_value(room, "building_nm", "buildingNm") or "").lower()
        item_addr = str(_item_value(room, "building_addr", "buildingAddr") or "").lower()
        item_room_type = _normalize_room_type(_item_value(room, "room_type", "roomType"))
        costs = _read_costs(room)
        item_rent = _cost_amount(costs.get("rent"))
        item_capacity = _to_int(_item_value(room, "room_capacity", "roomCapacity"))
        item_size = _to_decimal(_item_value(room, "room_size", "roomSize"))
        if item_size is not None and item_size < 0:
            item_size = None
        item_floor = _to_int(room.get("floor"))
        item_pet = _to_yes_no(_item_value(room, "pet_allowed_yn", "petAllowedYn"))
        item_parking = _to_int(_item_value(room, "parking_capacity", "parkingCapacity"))
        if "parking_capacity" not in room and "parkingCapacity" not in room:
            flag = str(room.get("parking")).strip().lower()
            if flag in {"y", "yes", "true", "1", "n", "no", "false", "0"}:
                item_parking = int(_to_bool(flag))

        if any(_option(room[key]) != "available" for key in ("room_st", "roomSt") if key in room):
            continue
        if building_id is not None and _to_int(_item_value(room, "building_id", "buildingId")) != building_id:
            continue
        if room_no is not None and _to_int(_item_value(room, "room_no", "roomNo")) != room_no:
            continue
        if rent_type and _lease_type(room) != rent_type:
            continue
        if direction and _option(_item_value(room, "sun_direction", "sunDirection")) != direction:
            continue
        if building_nm and building_nm.lower() not in item_nm:
            continue
        if building_addr and building_addr not in item_addr:
            continue
        if room_type and room_type != item_room_type:
            continue
        if budget and not _within_budget(costs, budget):
            continue
        if min_capacity is not None and (item_capacity is None or item_capacity < min_capacity):
            continue
        if max_capacity is not None and (item_capacity is None or item_capacity < 1 or item_capacity > max_capacity):
            continue
        if min_size is not None and (item_size is None or item_size < min_size):
            continue
        if max_size is not None and (item_size is None or item_size > max_size):
            continue
        if floor is not None and item_floor != floor:
            continue
        if pet_required and item_pet != pet_required:
            continue
        if min_parking is not None and (item_parking is None or item_parking < min_parking):
            continue

        enriched = dict(room)
        enriched["_rent"] = item_rent
        enriched["_costs"] = costs
        enriched["_popularity"] = _to_int(_item_value(room, "popularity")) or 0
        enriched["_capacity"] = item_capacity
        enriched["_room_type"] = item_room_type
        enriched["_floor"] = item_floor
        enriched["_size"] = item_size
        enriched["_pet"] = item_pet
        enriched["_parking"] = item_parking
        filtered.append(enriched)

    if not filtered:
        return f"[{cond_text}] 조건에 맞는 방을 찾지 못했습니다.", []

    max_rent = budget.get("rent", (None, None))[1]
    if max_rent is not None:
        # The budget filter guarantees a known rent at or below the ceiling.
        # Comparing rents directly avoids rounding away small differences during subtraction.
        filtered.sort(key=lambda r: (r["_rent"], r["_popularity"]), reverse=True)
    else:
        filtered.sort(key=lambda r: (r["_rent"] is not None, r["_popularity"]), reverse=True)
    top = filtered[:5]

    matched_count = _to_int(req.get_slot("matched_room_count"))
    if matched_count is None or len(filtered) != len(source_items) or matched_count < len(filtered):
        matched_count = len(filtered)
    parts = [f"[{cond_text}] 조건에 맞는 방이 총 {matched_count}개 있습니다. 추천 방 목록:"]
    options = []
    for i, room in enumerate(top, 1):
        b_nm   = _item_value(room, "building_nm", "buildingNm") or "알 수 없음"
        number = _item_value(room, "room_no", "roomNo")
        r_no   = f" {number}호" if number else ""
        costs  = room["_costs"]
        currency = costs.get("currency") if costs.get("unit") == "major" else None
        cap = f"{room['_capacity']}인" if room["_capacity"] is not None else "정원 미정"
        pet = {"Y": "가능", "N": "불가"}.get(room["_pet"], "미정")
        spaces = room["_parking"]
        parking = "미정" if spaces is None or spaces < 0 else ("가능" if spaces else "불가")
        rtype = _ROOM_TYPE_LABELS.get(room["_room_type"], "유형 미정")
        level = f"{room['_floor']}층" if room["_floor"] is not None else "층수 미정"
        area = f"{_format_decimal(room['_size'])}㎡" if room["_size"] is not None else "면적 미정"
        parts.append(
            f"{i}. {b_nm}{r_no} | {rtype} | {level} | {area}"
            f" | {_rent_label(_lease_type(room))} {_format_cost(costs.get('rent'), currency)}"
            f" | 관리비 {_format_cost(costs.get('managementFee'), currency)}"
            f" | 보증금 {_format_cost(costs.get('refundableDeposit'), currency)}"
            f" | {cap} | 반려동물 {pet} | 주차 {parking}"
        )
        options.append({"room_id": _item_value(room, "room_id", "roomId"), "rental_costs": costs})

    return "\n".join(parts), options


def _lease_type(room: dict) -> str:
    return _option(_item_value(room, "rent_type", "rentType"))


def _rent_label(lease_type: str) -> str:
    # Older monthly listings omit the lease type.
    if lease_type == "stay":
        return "단기 이용료"
    return "월세" if lease_type in ("", "monthly_rent") else "임대료"


def _read_costs(room: dict) -> dict:
    costs = _item_value(room, "rental_costs", "rentalCosts")
    if isinstance(costs, dict):
        return costs
    return {
        "currency": room.get("currency", "KRW"),
        "unit": room.get("unit", "major"),
        "rent": _item_value(room, "rent_price", "rentPrice"),
        "managementFee": _item_value(room, "manage_fee", "manageFee"),
        "refundableDeposit": room.get("deposit"),
    }


def _cost_amount(value: object) -> Decimal | None:
    # Decimal accepts underscores in strings, unlike the room search in Spring.
    if isinstance(value, str) and "_" in value:
        return None
    amount = _to_decimal(value)
    if amount is None or amount < 0:
        return None
    return amount if amount else Decimal(0)


def _within_budget(costs: dict, budget: dict[str, tuple[Decimal | None, Decimal | None]]) -> bool:
    if costs.get("currency") != "KRW" or costs.get("unit") != "major":
        return False
    for component, (minimum, maximum) in budget.items():
        value = _cost_amount(costs.get(component))
        if value is None:
            return False
        if minimum is not None and value < minimum:
            return False
        if maximum is not None and value > maximum:
            return False
    return True


def _format_decimal(amount: Decimal) -> str:
    text = f"{amount:,f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _format_cost(value: object, currency: object) -> str:
    amount = _cost_amount(value)
    if amount is None or not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        return "미정"
    text = _format_decimal(amount)
    return f"{text}원" if currency == "KRW" else f"{text} {currency}"


def _to_int(value: object) -> int | None:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return None
    if isinstance(value, Decimal) and (not value.is_finite() or value != value.to_integral_value()):
        return None
    if isinstance(value, str) and not re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _to_decimal(value: object) -> Decimal | None:
    try:
        amount = Decimal(str(value))
        # Bound expansion of exponent notation before formatting as fixed point.
        if amount.is_finite() and abs(amount.as_tuple().exponent) <= 100:
            return amount
        return None
    except InvalidOperation:
        return None


def _to_yes_no(value: object) -> str:
    text = str(value).strip().upper()
    if text in {"Y", "YES", "TRUE"}:
        return "Y"
    if text in {"N", "NO", "FALSE"}:
        return "N"
    return ""


def _load_items(req: AiRequest) -> list[dict]:
    items = req.get_slot("items")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _item_value(item: dict, *keys: str) -> object:
    for key in keys:
        if key in item:
            return item[key]
    return None


def _option(value: object) -> str:
    return "" if value is None else str(value).strip().lower()


def _normalize_room_type(value: object) -> str:
    text = _option(value).upper()
    if text in {"ONE_ROOM", "SINGLE", "ONE", "원룸"}:
        return "SINGLE"
    if text in {"TWO_ROOM", "DOUBLE", "TWO", "투룸"}:
        return "DOUBLE"
    if text in {"THREE_ROOM", "TRIPLE", "THREE", "쓰리룸"}:
        return "TRIPLE"
    if text in {"로프트", "복층", "로프트(복층)"}:
        return "LOFT"
    if text == "쉐어":
        return "SHARE"
    return text


def _to_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    return text in {"y", "yes", "true", "1"}
