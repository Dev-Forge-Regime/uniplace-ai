# app/services/inspection/damage_analyzer.py
"""
Gemini Vision 기반 건물 손상 분석 서비스

차이 이미지(diff image)와 after 이미지를 Gemini Vision에 전달하여
어떤 종류의 건물 손상이 발생했는지 분석합니다.

Vision LLM: 텍스트뿐만 아니라 이미지도 이해할 수 있는 AI 모델.
Gemini는 Google의 Vision LLM으로 무료 API 키로 사용 가능.
"""

import asyncio
import base64
import io
import itertools
import json
import logging
import re
from dataclasses import dataclass, field

import httpx
from anyio.lowlevel import checkpoint
from PIL import Image, ImageOps
from starlette.concurrency import run_in_threadpool

from app.config.settings import settings
from app.core.request_trace import time_async_model_call
from app.integrations.chat_model_client import gemini_api_keys

logger = logging.getLogger(__name__)

MODEL_TIMEOUT_SECONDS = 20.0
_request_index = itertools.count()


class InspectionAnalysisUnavailable(RuntimeError):
    pass

# ── 감지 가능한 문제 유형 ─────────────────────────────────────────────────────
# Gemini가 이 목록 안에서 issue_type을 반환하도록 프롬프트에 명시
ISSUE_TYPES = [
    # ── 건물 손상 ──────────────────────────────────────
    "wall_crack",        # 벽 균열
    "water_leak",        # 누수
    "ceiling_stain",     # 천장 얼룩
    "broken_light",      # 조명 파손
    "structural_damage", # 구조적 손상
    "paint_peeling",     # 도장 벗겨짐
    "mold",              # 곰팡이
    "floor_damage",      # 바닥 손상
    "window_damage",     # 창문 손상
    "door_damage",       # 문 손상
    "general_wear",      # 일반적인 노후화
    # ── 객실 생활 손상 ─────────────────────────────────
    "room_disorder",     # 객실 무단 훼손 / 심각한 무질서
    "furniture_damage",  # 가구 손상 또는 파손
    "trash_left",        # 쓰레기 방치
    "stain_on_surface",  # 바닥·벽·가구 표면 오염
    "missing_item",      # 비품 분실 또는 무단 이동
    "unauthorized_use",  # 객실 무단 사용 흔적
]

GEMINI_VISION_BASE_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
)

def _resize_image_b64(b64_str: str, max_size: int = 768) -> str:
    """
    이미지를 max_size 이하로 줄여서 Gemini 토큰 사용량 절약
    768px 정도면 AI 분석에 충분하고 토큰은 약 70% 절감
    """
    buf = io.BytesIO()
    with Image.open(io.BytesIO(base64.b64decode(b64_str))) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        image.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


@dataclass
class DetectedIssue:
    """AI가 감지한 개별 문제"""
    issue_type: str    # 문제 유형 (ISSUE_TYPES 중 하나)
    severity: str      # 심각도: low / medium / high / critical
    description: str   # 한국어 설명


@dataclass
class DamageAnalysisResult:
    """Gemini Vision 분석 결과"""
    detected_issues: list[DetectedIssue] = field(default_factory=list)
    ai_summary: str = ""      # 전체 요약 (한국어)


async def _call_gemini(request_body: dict, keys: tuple[str, ...]) -> httpx.Response:
    url = f"{GEMINI_VISION_BASE_URL}{settings.gemini_model}:generateContent"
    first = next(_request_index) % len(keys)
    async with asyncio.timeout(MODEL_TIMEOUT_SECONDS), httpx.AsyncClient(timeout=MODEL_TIMEOUT_SECONDS) as client:
        response = await time_async_model_call(
            client.post, url, headers={"x-goog-api-key": keys[first]}, json=request_body,
        )
        if response.status_code == 429 and len(keys) > 1:
            await checkpoint()
            alternate = keys[(first + 1) % len(keys)]
            response = await time_async_model_call(
                client.post, url, headers={"x-goog-api-key": alternate}, json=request_body,
            )
        response.raise_for_status()
        return response


async def analyze_damage(
    after_image_b64: str,
    diff_image_b64: str,
    change_percent: float,
) -> DamageAnalysisResult:
    """
    Gemini Vision에 before/after 차이 이미지와 after 이미지를 전송하여
    건물 손상 여부를 분석합니다.

    Args:
        after_image_b64 : 금번 점검 이미지 (base64 JPEG/PNG)
        diff_image_b64  : OpenCV가 생성한 차이 강조 이미지 (base64 PNG)
        change_percent  : OpenCV가 계산한 변화율(%)

    Returns:
        DamageAnalysisResult: 감지된 문제 목록, 요약
    """
    keys = gemini_api_keys()
    if not keys:
        raise InspectionAnalysisUnavailable("Model key is not configured")

    # ── 이미지 리사이즈 (토큰 절약) ──────────────────────────────────────────
    after_image_b64 = await run_in_threadpool(_resize_image_b64, after_image_b64)
    diff_image_b64 = await run_in_threadpool(_resize_image_b64, diff_image_b64)
    logger.info("[DAMAGE_ANALYZER] 이미지 리사이즈 완료 (768px)")

    # ── 프롬프트 작성 ─────────────────────────────────────────────────────────
    prompt = f"""
당신은 숙박 시설 유지보수 및 객실 관리 전문가 AI입니다.

첨부된 두 이미지를 분석해 주세요:
1. **after_image**: 최근 점검에서 촬영한 실제 이미지
2. **diff_image**: OpenCV가 이전 점검 이미지와 비교하여 변화된 영역을 빨간 사각형으로 표시한 이미지

OpenCV 변화율: {change_percent}%

감지 대상은 두 가지입니다:
- **건물 손상**: 벽 균열, 누수, 천장 얼룩, 곰팡이, 바닥 손상 등 구조적·물리적 손상
- **객실 생활 손상**: 쓰레기 방치, 가구 파손, 심각한 무질서, 표면 오염, 비품 분실 등 입주자로 인한 손상

아래 형식의 JSON만 응답하세요. 설명이나 마크다운 없이 JSON만:

{{
  "detected_issues": [
    {{
      "issue_type": "<아래 목록 중 하나>",
      "severity": "<low|medium|high|critical>",
      "description": "<한국어로 구체적인 설명, 50자 이내>"
    }}
  ],
  "ai_summary": "<전체 점검 결과 한국어 요약, 100자 이내>"
}}

issue_type은 반드시 아래 목록 중 하나를 사용하세요:
{', '.join(ISSUE_TYPES)}

변화율이 1% 미만이거나 이상이 없으면 detected_issues는 빈 배열([])로 반환하세요.
severity 기준:
- low: 즉각 조치 불필요, 정기 점검 시 확인
- medium: 1개월 내 조치 권장
- high: 1주일 내 조치 필요
- critical: 즉각 조치 필요 (안전 위험 또는 심각한 재산 손해)
""".strip()

    # ── Gemini API 요청 본문 구성 ────────────────────────────────────────────
    # Gemini Vision은 텍스트와 이미지를 함께 받는 멀티모달(multimodal) 요청
    request_body = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        # after 이미지
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": after_image_b64,
                        }
                    },
                    {
                        # diff 이미지 (OpenCV가 변화 영역을 강조한 이미지)
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": diff_image_b64,
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.1,      # 낮을수록 일관된 응답 (0.0~1.0)
            "maxOutputTokens": 4096,
        },
    }

    try:
        response = await _call_gemini(request_body, keys)
        raw_text = response.json()["candidates"][0]["content"]["parts"][0]["text"]
        match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw_text.strip(), re.DOTALL)
        parsed = json.loads(match[1] if match else raw_text)
        issues = parsed["detected_issues"]
        summary = parsed["ai_summary"]
        if not isinstance(issues, list) or not isinstance(summary, str):
            raise ValueError("Unexpected analysis response")
        return DamageAnalysisResult(
            detected_issues=[
                DetectedIssue(
                    issue_type=_safe_issue_type(item.get("issue_type", "general_wear")),
                    severity=_safe_severity(item.get("severity", "medium")),
                    description=item["description"][:500],
                )
                for item in issues
            ],
            ai_summary=summary,
        )
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        logger.warning("Inspection model call failed type=%s", type(exc).__name__)
        raise InspectionAnalysisUnavailable from None


def _safe_issue_type(value: str) -> str:
    """Gemini가 잘못된 issue_type을 반환할 경우 기본값으로 대체"""
    return value if value in ISSUE_TYPES else "general_wear"


def _safe_severity(value: str) -> str:
    """Gemini가 잘못된 severity를 반환할 경우 기본값으로 대체"""
    return value if value in ("low", "medium", "high", "critical") else "medium"
