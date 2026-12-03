# app/services/monitor/stock_alert_service.py
"""
재고 부족 알림 서비스.
- 한국시간 오전 9시 이후 조회하고 실패하면 재시도
- 해당 날짜의 첫 성공 결과를 메모리에 보관하고 챗봇을 열 때 반환
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, date
from typing import Optional
from zoneinfo import ZoneInfo

from app.services.tools.tool_executor import execute_tool

logger = logging.getLogger(__name__)

_LOW_STOCK_THRESHOLD = 5
_CHECK_HOUR = 9
_SEOUL = ZoneInfo("Asia/Seoul")

_lock = threading.Lock()
_last_alert: Optional[dict] = None   # {"date": date, "rows": [...], "message": str}
_started = False

def _query_low_stock() -> list[dict] | None:
    result = execute_tool("list_low_stock_alerts", {})
    if not result.get("success"):
        logger.warning("[StockAlert] Stock lookup failed")
        return None
    return result.get("data") or []


def _format_message(rows: list[dict], checked_on: date) -> str:
    if not rows:
        return ""   # 부족 없으면 빈 문자열 → 챗봇 알림 없음

    lines = [f"⚠️ **재고 부족 알림** ({checked_on.isoformat()} 기준, {_LOW_STOCK_THRESHOLD}개 미만)\n"]
    current_building = None
    for row in rows:
        building = row.get("building_nm", "알 수 없음")
        prod = row.get("prod_nm", "-")
        stock = row.get("stock", 0)
        if building != current_building:
            lines.append(f"\n🏢 **{building}**")
            current_building = building
        stock_str = "⛔ 품절" if int(stock) == 0 else f"⚠️ {stock}개"
        lines.append(f"  • {prod}: {stock_str}")

    lines.append(f"\n📦 재고 부족 항목 {len(rows)}개 표시")
    return "\n".join(lines)


def run_check_now() -> dict | None:
    """즉시 재고 체크 실행 후 결과 반환."""
    global _last_alert
    checked_on = datetime.now(_SEOUL).date()
    rows = _query_low_stock()
    if rows is None:
        return None
    alert = {"date": checked_on, "rows": rows, "message": _format_message(rows, checked_on)}
    with _lock:
        _last_alert = alert
    logger.info("[StockAlert] 체크 완료: %d개 부족", len(rows))
    return alert


def get_pending_alert(admin_id: str) -> Optional[str]:
    """오늘의 알림을 반환한다. 읽음 상태는 브라우저에서 관리한다."""
    with _lock:
        alert = _last_alert

    if not alert or not alert.get("message"):
        return None

    # 오늘 날짜 알림인지 확인
    if alert.get("date") != datetime.now(_SEOUL).date():
        return None

    return alert["message"]


# ── 백그라운드 데몬 ──────────────────────────────────────────────────────────

def _loop() -> None:
    last_checked: Optional[date] = None

    while True:
        now = datetime.now(_SEOUL)
        today = now.date()
        if now.hour >= _CHECK_HOUR and last_checked != today:
            try:
                if run_check_now() is not None:
                    last_checked = today
            except Exception as exc:
                logger.warning("[StockAlert] Stock check failed type=%s", type(exc).__name__)
        time.sleep(60 * 10)   # 10분마다 조건 확인


def start_stock_alert_daemon() -> None:
    global _started
    if _started:
        return
    _started = True
    t = threading.Thread(target=_loop, name="stock-alert-daemon", daemon=True)
    t.start()
    logger.info("[StockAlert] 데몬 시작 (매일 %d시, 임계값 %d개)", _CHECK_HOUR, _LOW_STOCK_THRESHOLD)
