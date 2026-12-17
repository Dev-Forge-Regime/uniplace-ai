"""Route shopping requests and render Spring's ordered, in-stock selections."""
import re
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.schemas.ai_response import AiResponse


def is_roomservice_recommend(prompt: str) -> bool:
    text = "".join(normalize("NFKC", prompt).split()).casefold()
    if any(term in text for term in (
        "투어", "사전방문", "견학", "예약", "공용공간", "공용시설", "재계약",
        "게시글", "커뮤니티", "후기", "리뷰", "말고", "취소", "환불", "내역",
        "주문해", "주문하고싶", "주문할게", "배달해", "갖다줘", "가져다줘", "시켜줘",
    )):
        return False
    if re.search(r"(방|호실|건물|숙소|아파트|원룸|공간)(을|를|좀)?추천", text):
        return False
    if "룸서비스" in text or "roomservice" in text:
        return any(term in text for term in (
            "추천", "살만한", "뭐살", "뭐가좋", "뭐좋", "사면좋", "어떤걸살", "어떤거살",
            "뭐주문하면", "뭐주문할까", "뭐시킬까", "뭘살", "뭘시킬까", "인기상품", "인기품목",
        ))
    # Keep short shopping requests, without matching general questions like
    # "뭐가 좋아?" or "살 만한 방 추천해 줘".
    return bool(re.fullmatch(
        r"(?:(?:살거|살것|물품|품목|상품)(?:을|를)?(?:좀)?추천|추천(?:물품|품목|상품))"
        r"(?:좀|해줘|해줘요|해주세요|부탁해|부탁해요|알려줘|알려주세요)?[.!?~]*",
        text,
    ))


class _Product(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", str_strip_whitespace=True)

    prod_id: int = Field(gt=0)
    prod_nm: str = Field(min_length=1, max_length=200)
    prod_price: int = Field(gt=0, le=2_147_483_647)
    building_id: int = Field(gt=0)
    building_nm: str = Field(min_length=1, max_length=200)
    my_quantity: int = Field(ge=0, le=2**63 - 1)

    @field_validator("prod_nm", "building_nm")
    @classmethod
    def plain_label(cls, value: str) -> str:
        if not value.isprintable() or re.search(r"__|[<>]|\]\(|://", value):
            raise ValueError("Invalid product or building label")
        return value


def recommendation_response(result: object) -> AiResponse:
    if isinstance(result, dict) and result.get("error") == "AUTH_REQUIRED":
        return AiResponse(
            answer="룸서비스 추천은 로그인 후 이용할 수 있습니다.",
            confidence=1.0,
            metadata={"action_buttons": [{"label": "로그인하기", "url": "/login", "icon": "🔐"}]},
        )

    metadata = {"action_buttons": [{"label": "룸서비스 바로가기", "url": "/me?tab=roomservice", "icon": "🛒"}]}
    rows = result.get("data") if isinstance(result, dict) and result.get("success") is True else None
    if rows == []:
        return AiResponse(
            answer="현재 계약 중인 건물에서 추천할 수 있는 룸서비스 상품이 없습니다.",
            confidence=1.0, metadata=metadata,
        )

    lines = []
    seen = set()
    if isinstance(rows, list):
        for row in rows[:10]:
            try:
                product = _Product.model_validate(row)
            except ValidationError:
                continue
            key = (product.building_id, product.prod_id)
            if key in seen:
                continue
            seen.add(key)
            line = f"- {product.building_nm} · {product.prod_nm} · {product.prod_price:,}원"
            if product.my_quantity:
                line += f" (내 구매 수량 {product.my_quantity:,}개)"
            lines.append(line)
    if not lines:
        return AiResponse(
            answer="룸서비스 추천 상품을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.",
            confidence=0.0, metadata=metadata,
        )
    return AiResponse(
        answer="현재 주문 가능한 룸서비스 상품을 추천해 드릴게요.\n" + "\n".join(lines),
        confidence=1.0, metadata=metadata,
    )
