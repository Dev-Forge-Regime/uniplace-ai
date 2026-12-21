# app/services/monitor/stock_alert_service.py
"""
재고 부족 알림 서비스.
- 한국시간 오전 9시 이후 조회하고 실패하면 재시도
- 해당 날짜의 첫 성공 결과를 메모리 또는 지정한 공유 저장소에 보관
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, date
from typing import Optional
from zoneinfo import ZoneInfo

from app.config.settings import settings
from app.services.monitor.stock_alert_state import StockAlertState
from app.services.tools.tool_executor import execute_tool

logger = logging.getLogger(__name__)

_LOW_STOCK_THRESHOLD = 5
_CHECK_HOUR = 9
_SEOUL = ZoneInfo("Asia/Seoul")

_writer = threading.Lock()
_last_alert: Optional[dict] = None   # {"date": date, "rows": [...], "message": str}
_started = False


def _query_low_stock() -> list[dict] | None:
    result = execute_tool("list_low_stock_alerts", {})
    if result.get("success") is not True or not isinstance(result.get("data"), list):
        logger.warning("[StockAlert] Stock lookup failed")
        return None
    return result["data"]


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


def _today() -> date | None:
    now = datetime.now(_SEOUL)
    return now.date() if now.hour >= _CHECK_HOUR else None


def _current(store: StockAlertState | None, day: date) -> dict | None:
    if store is not None:
        return store.read(day)
    alert = _last_alert
    return alert if alert is not None and alert["date"] == day else None


def run_check_now() -> dict | None:
    """Keep the first successful lookup, including a day with no shortages."""
    global _last_alert
    if _today() is None:
        return None
    store = StockAlertState() if settings.stock_alert_state_dir else None
    with store.writer() if store is not None else _writer:
        # Another worker may have published while this one waited for the lock.
        day = _today()
        if day is None:
            return None
        current = _current(store, day)
        if current is not None:
            return current
        rows = _query_low_stock()
        if rows is None or _today() != day:
            return None
        message = _format_message(rows, day)
        alert = {"date": day, "message": message}
        if store is not None:
            store.publish(day, message)
        else:
            alert["rows"] = rows
            _last_alert = alert
        logger.info("[StockAlert] 체크 완료: %d개 부족", len(rows))
        return alert


def get_pending_alert(admin_id: str) -> Optional[str]:
    """오늘의 알림을 반환한다. 읽음 상태는 브라우저에서 관리한다."""
    day = _today()
    if day is None:
        return None
    store = StockAlertState() if settings.stock_alert_state_dir else None
    alert = _current(store, day)
    if not alert or _today() != day:
        return None
    return alert["message"] or None


# ── 백그라운드 데몬 ──────────────────────────────────────────────────────────

def _loop() -> None:
    last_checked: Optional[date] = None

    while True:
        now = datetime.now(_SEOUL)
        today = now.date()
        if now.hour >= _CHECK_HOUR and last_checked != today:
            try:
                result = run_check_now()
                if result is not None:
                    last_checked = result["date"]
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
