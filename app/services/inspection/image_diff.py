# app/services/inspection/image_diff.py
"""
OpenCV 기반 Before/After 이미지 비교 서비스

- image_diff  : 두 이미지의 차이를 감지하고, 차이 영역을 빨간 사각형으로 강조한 이미지를 반환
- change_percent : 전체 픽셀 중 변화된 픽셀의 비율(%)
"""

import base64
import io
import logging
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_ENCODED_IMAGE_BYTES = 4 * ((MAX_IMAGE_BYTES + 2) // 3)
MAX_IMAGE_PIXELS = 20_000_000
MAX_DIFF_EDGE = 2048
INSPECTION_IMAGE_FORMATS = ("JPEG", "PNG", "GIF", "WEBP")


class InvalidInspectionImage(ValueError):
    pass


class InspectionImageTooLarge(InvalidInspectionImage):
    pass


@dataclass
class DiffResult:
    """이미지 비교 결과"""
    change_percent: float        # 변화율 (0.0 ~ 100.0)
    diff_image_b64: str          # 차이 강조 이미지 (base64 PNG)
    has_significant_change: bool # 의미 있는 변화 여부 (기준: 1% 이상)


def decode_inspection_image(encoded: str) -> np.ndarray:
    if len(encoded) > MAX_ENCODED_IMAGE_BYTES:
        raise InspectionImageTooLarge
    try:
        image_bytes = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise InvalidInspectionImage from None
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise InspectionImageTooLarge

    try:
        with Image.open(io.BytesIO(image_bytes), formats=INSPECTION_IMAGE_FORMATS) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise InspectionImageTooLarge
            image.verify()
        # Pillow verifies the file and decodes the first frame, including GIFs.
        with Image.open(io.BytesIO(image_bytes), formats=INSPECTION_IMAGE_FORMATS) as image:
            rgb = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    except Image.DecompressionBombError:
        raise InspectionImageTooLarge from None
    except InspectionImageTooLarge:
        raise
    except (OSError, SyntaxError, ValueError, cv2.error):
        raise InvalidInspectionImage from None


def _encode_bgr_to_b64(img: np.ndarray) -> str:
    """OpenCV BGR 이미지 → base64 PNG 문자열로 변환"""
    success, buffer = cv2.imencode(".png", img)
    if not success:
        raise ValueError("이미지 인코딩에 실패했습니다.")
    return base64.b64encode(buffer).decode("utf-8")


def compare_images(before_bgr: np.ndarray, after_bgr: np.ndarray) -> DiffResult:
    """
    Before / After 이미지를 비교하여 변화 영역을 감지합니다.

    처리 흐름:
    두 이미지의 크기를 맞춘 뒤 흑백 밝기 차이를 비교합니다.
    일정 수준 이상 변화한 영역에 사각형을 표시하고 전체 변화율을 계산합니다.

    Args:
        before_bgr: 디코딩과 입력 검증을 마친 이전 점검 이미지
        after_bgr: 디코딩과 입력 검증을 마친 금번 점검 이미지

    Returns:
        DiffResult: 변화율, 강조 이미지(base64), 유의미 변화 여부
    """
    logger.info("[IMAGE_DIFF] 이미지 비교 시작")

    # ── 2. 크기 통일 ────────────────────────────────────────────────────────
    # 두 이미지 크기가 다르면 비교 불가 → after 크기 기준으로 before를 맞춤
    h, w = after_bgr.shape[:2]
    if before_bgr.shape[:2] != (h, w):
        logger.warning("[IMAGE_DIFF] 이미지 크기 불일치 → 리사이즈 적용")
        before_bgr = cv2.resize(before_bgr, (w, h), interpolation=cv2.INTER_AREA)

    # ── 3. 그레이스케일 변환 ────────────────────────────────────────────────
    before_gray = cv2.cvtColor(before_bgr, cv2.COLOR_BGR2GRAY)
    after_gray  = cv2.cvtColor(after_bgr,  cv2.COLOR_BGR2GRAY)

    # ── 4. 픽셀 차이 계산 (absdiff = absolute difference) ──────────────────
    diff = cv2.absdiff(before_gray, after_gray)

    # ── 5. 이진화 (threshold) ───────────────────────────────────────────────
    # 30 이상의 차이만 '변화'로 인정 → 조명 변화 등 미세한 노이즈 무시
    # THRESH_BINARY: 30 이상 → 255(흰색), 미만 → 0(검정)
    _, thresh = cv2.threshold(diff, 30, 255, cv2.THRESH_BINARY)

    # ── 6. 모폴로지 팽창 (Dilation) ─────────────────────────────────────────
    # 작은 점들을 연결해서 하나의 덩어리로 만듦 → 더 정확한 영역 감지
    kernel  = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    dilated = cv2.dilate(thresh, kernel, iterations=2)

    # ── 7. 윤곽선 찾기 (findContours) ───────────────────────────────────────
    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    # ── 8. 변화 영역 강조 ────────────────────────────────────────────────────
    # after 이미지에 빨간 사각형(bounding box)을 그려서 변화 영역 표시
    result_img = after_bgr.copy()
    MIN_CONTOUR_AREA = 200  # 너무 작은 점(노이즈)은 무시

    for contour in contours:
        if cv2.contourArea(contour) < MIN_CONTOUR_AREA:
            continue
        x, y, cw, ch = cv2.boundingRect(contour)
        cv2.rectangle(result_img, (x, y), (x + cw, y + ch), (0, 0, 255), 2)  # 빨간 사각형

    # ── 9. 변화율 계산 ────────────────────────────────────────────────────────
    total_pixels   = h * w
    changed_pixels = int(np.sum(thresh > 0))
    change_percent = round((changed_pixels / total_pixels) * 100, 2)

    logger.info(f"[IMAGE_DIFF] 변화율: {change_percent}%, 변화 픽셀: {changed_pixels}/{total_pixels}")

    if max(h, w) > MAX_DIFF_EDGE:
        scale = MAX_DIFF_EDGE / max(h, w)
        result_img = cv2.resize(result_img, (max(1, round(w * scale)), max(1, round(h * scale))),
                                interpolation=cv2.INTER_AREA)

    return DiffResult(
        change_percent=change_percent,
        diff_image_b64=_encode_bgr_to_b64(result_img),
        has_significant_change=(change_percent >= 1.0),  # 1% 이상을 유의미한 변화로 판단
    )
