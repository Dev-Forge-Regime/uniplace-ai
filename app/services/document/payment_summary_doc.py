from __future__ import annotations

import logging
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.config.settings import resolve_runtime_path, settings
from app.schemas.ai_request import AiRequest
from app.services.actions.event_sink import publish_action_event
from app.services.document.backend_file_uploader import upload_generated_file
from app.services.document.draft_writer import write_document_draft
from app.services.document.payment_excel_loader import load_payment_slots_from_excel


logger = logging.getLogger(__name__)
_SEOUL = ZoneInfo("Asia/Seoul")
PAYMENT_STATUS_LABELS = {
    "paid": "결제완료", "ready": "결제대기", "pending": "처리중", "cancelled": "취소됨",
    "failed": "결제실패", "disputed": "분쟁중",
}


def make_payment_summary(req: AiRequest, *, enrich_from_excel: bool = True) -> tuple[str, dict]:
    if enrich_from_excel:
        _enrich_slots_from_excel(req)
    if req.intent == "PAYMENT_STATUS_SUMMARY":
        answer, payload = _build_payment_status_summary(req)
        event_summary = {key: payload[key] for key in ("billing_month", "payment_status", "charge_status", "due_text")}
        draft_path, event = _record_payment_draft("payment_status_summary", req.user_id, payload, event_summary)
        return answer, {
            "draft_path": draft_path, "draft_type": "payment_status_summary", "event_status": event,
            "payment_status_summary": payload,
        }

    answer, payload = _build_payment_document_summary(req)

    xlsx_fname = None
    file_id = None
    try:
        xlsx_path = _write_summary_xlsx(payload, user_id=req.user_id or "admin")
        building_id = _to_int(req.get_slot("building_id"))
        try:
            uploaded = upload_generated_file(
                xlsx_path,
                file_parent_type="AI_DOCUMENT",
                file_parent_id=building_id if building_id is not None else 0,
                document_owner_id=req.user_id,
            )
        finally:
            xlsx_path.unlink(missing_ok=True)

        xlsx_fname = uploaded["file_name"]
        file_id = uploaded["file_id"]
        payload["file_id"] = file_id
        payload["xlsx_file_name"] = xlsx_fname
        payload["download_url"] = uploaded["download_url"]
        payload["view_url"] = uploaded["view_url"]
    except Exception as exc:
        logger.warning("Payment summary export failed type=%s", type(exc).__name__)
        xlsx_fname = None

    draft_path, event = _record_payment_draft("payment_summary_document", req.user_id, payload, payload)
    heading = "결제 요약서가 준비되었습니다." if payload.get("download_url") else "결제 내역 요약입니다."
    return f"{heading}\n{answer}", {
        "draft_path": draft_path,
        "draft_type": "payment_summary_document",
        "event_status": event,
        "file_id": file_id,
        "xlsx_file_name": xlsx_fname,
        "download_url": payload.get("download_url"),
        "payment_amounts": payload["payment_amounts"],
        "payment_source": payload["payment_source"],
    }


def _record_payment_draft(
    kind: str, user_id: str | None, payload: dict, event_summary: dict,
) -> tuple[str | None, dict]:
    try:
        draft_path = write_document_draft(kind, payload=payload, user_id=user_id)
    except OSError as exc:
        logger.warning("Payment summary draft could not be saved type=%s", type(exc).__name__)
        return None, {"status": "skipped", "reason": "draft_unavailable"}
    return draft_path, publish_action_event(
        f"{kind}_created", {"user_id": user_id, "draft_path": draft_path, "summary": event_summary},
    )


def _write_summary_xlsx(payload: dict[str, Any], user_id: str = "admin") -> Path:
    out = resolve_runtime_path(settings.payment_order_output_dir)
    out.mkdir(parents=True, exist_ok=True)

    generated_at = datetime.now(timezone.utc)
    ts = generated_at.strftime("%Y%m%dT%H%M%SZ")
    safe_user = _safe(user_id)
    month_tag = _safe(str(payload.get("month") or payload.get("billing_month") or "")).replace("-", "")
    fname = f"payment_summary_{month_tag}_{safe_user}_{ts}_{uuid4().hex[:6]}.xlsx"
    fpath = out / fname

    wb = Workbook()
    ws = wb.active
    ws.title = "결제 요약"

    HDR_FILL = PatternFill("solid", fgColor="1F4E79")
    HDR_FONT = Font(bold=True, color="FFFFFF", size=11)
    TOTAL_FILL = PatternFill("solid", fgColor="D9E1F2")
    BORDER = Border(
        left=Side(style="thin"), right=Side(style="thin"),
        top=Side(style="thin"),  bottom=Side(style="thin"),
    )
    CENTER = Alignment(horizontal="center", vertical="center")
    LEFT   = Alignment(horizontal="left",   vertical="center")

    def hdr(c, v):
        c.value = v; c.font = HDR_FONT
        c.fill = HDR_FILL; c.alignment = CENTER; c.border = BORDER

    def cel(c, v, bold=False, align=None):
        c.value = v; c.font = Font(bold=bold, size=10)
        if isinstance(v, str):
            c.data_type = "s"
        c.alignment = align or LEFT; c.border = BORDER

    ws.merge_cells("A1:H1")
    ws["A1"].value = "결제 내역 요약서"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A1"].alignment = CENTER

    ws.merge_cells("A2:H2")
    ws["A2"].value = f"생성: {generated_at.astimezone(_SEOUL):%Y-%m-%d %H:%M} (KST)  |  담당: {user_id}"
    ws["A2"].alignment = CENTER
    ws["A2"].font = Font(size=9, color="666666")

    ws.append([])

    ws.append(["항목", "내용"])
    hdr(ws.cell(ws.max_row, 1), "항목")
    hdr(ws.cell(ws.max_row, 2), "내용")

    amounts = payload["payment_amounts"]
    currency = amounts.get("currency")
    source = payload.get("payment_source") or {}
    fields = [
        ("정산 월",    payload.get("month") or payload.get("billing_month") or "-"),
        ("결제 ID",    payload.get("payment_id") or "-"),
        ("결제 상태",  payload.get("payment_status_label") or "미확인"),
        ("결제 항목",  payload.get("service_goods_name") or "-"),
        ("결제 일자",  _format_paid_at(payload.get("paid_at"))),
        ("결제 요청 금액", _format_amount(amounts.get("requested"), currency)),
        ("실결제금액", _format_amount(amounts.get("captured"), currency)),
    ]
    fields.extend(_refund_fields(amounts))
    fields.extend([
        ("공급업체",   payload.get("supplier_name") or "-"),
        ("연락처",     payload.get("supplier_contact") or "-"),
        ("문서 유형",  payload.get("target_type") or "-"),
        ("원본 파일",  payload.get("source_file") or "-"),
    ])
    if source:
        fields.extend([
            ("금액 출처", source.get("source") or "-"),
            ("조회 기준 시각", source.get("as_of") or "-"),
        ])
    for label, value in fields:
        ws.append([label, str(value)])
        r = ws.max_row
        cel(ws.cell(r, 1), label, bold=True)
        cel(ws.cell(r, 2), str(value))

    ws.append([])

    items = payload.get("items") or []
    if items:
        headers = ["No.", "품명", "규격", "수량", "단가", "공급가액", "세액", "비고"]
        ws.append(headers)
        hr = ws.max_row
        for ci, h in enumerate(headers, 1):
            hdr(ws.cell(hr, ci), h)

        total_supply = 0
        for idx, item in enumerate(items, 1):
            supply = item.get("supply_amount") or item.get("amount") or 0
            tax    = item.get("tax_amount") or 0
            total_supply += supply or 0
            row_data = [
                idx,
                item.get("prod_nm") or "",
                item.get("spec") or "",
                item.get("qty") or "",
                f"{item['unit_price']:,}" if item.get("unit_price") else "",
                f"{supply:,}" if supply else "",
                f"{tax:,}" if tax else "",
                item.get("note") or "",
            ]
            ws.append(row_data)
            r = ws.max_row
            for ci, v in enumerate(row_data, 1):
                cel(ws.cell(r, ci), v, align=CENTER if ci in (1, 4) else LEFT)

        ws.append(["", "합   계", "", "", "", f"{total_supply:,}", "", ""])
        r = ws.max_row
        for ci in range(1, 9):
            c = ws.cell(r, ci)
            c.font = Font(bold=True, size=10); c.border = BORDER
            c.fill = TOTAL_FILL
            c.alignment = CENTER if ci != 2 else LEFT

    for i, w in enumerate([24, 28, 12, 6, 12, 14, 12, 18], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 28
    ws.freeze_panes = "A4"

    wb.save(fpath)
    return fpath


def _enrich_slots_from_excel(req: AiRequest) -> None:
    loaded = load_payment_slots_from_excel(req)
    if not loaded:
        return
    for key, value in loaded.items():
        if req.get_slot(key) in (None, "") and value not in (None, ""):
            req.slots[key] = value


def _build_payment_document_summary(req: AiRequest) -> tuple[str, dict]:
    month       = str(req.get_slot("month") or req.get_slot("billing_month") or "N/A")
    payment_id  = str(req.get_slot("payment_id") or "N/A")
    total_price = _to_int(req.get_slot("total_price"))
    amounts = _payment_amounts(req, total_price)
    raw_source = req.get_slot("payment_source")
    payment_source = raw_source if isinstance(raw_source, dict) else None
    paid_at     = str(req.get_slot("paid_at") or "-")
    payment_status = str(req.get_slot("payment_st") or "unknown").strip().lower()
    status_label = PAYMENT_STATUS_LABELS.get(payment_status, "미확인")
    target_type = str(req.get_slot("target_type") or "general")
    supplier    = str(req.get_slot("supplier_name") or "")
    items       = req.get_slot("items") or []

    answer = (
        f"📅 정산월: {month} | 🔖 결제ID: {payment_id}\n"
        f"결제 상태: {status_label}\n"
        f"{_payment_amount_text(amounts)} | 결제일: {_format_paid_at(paid_at)}"
        + (f" | 🏢 공급업체: {supplier}" if supplier else "")
        + (f"\n📦 품목 수: {len(items)}건" if items else "")
    )
    payload = {
        "month": month, "payment_id": payment_id,
        "total_price": total_price, "paid_at": paid_at,
        "payment_status": payment_status, "payment_status_label": status_label,
        "service_goods_name": req.get_slot("service_goods_nm"),
        "payment_amounts": amounts, "payment_source": payment_source,
        "target_type": target_type,
        "supplier_name": req.get_slot("supplier_name"),
        "supplier_contact": req.get_slot("supplier_contact"),
        "source_file": req.get_slot("source_file"),
        "items": items if isinstance(items, list) else [],
    }
    return answer, payload


def _format_amount(value: object, currency: object) -> str:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return "-"
    if not amount.is_finite() or not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        return "-"
    formatted = f"{amount:,f}"
    return f"{formatted}원" if currency == "KRW" else f"{formatted} {currency}"


def _format_paid_at(value: object) -> str:
    if not isinstance(value, str):
        return "-"
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        timestamp = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
        seoul_time = timestamp.astimezone(_SEOUL) if timestamp.tzinfo is not None else timestamp
        return f"{seoul_time:%Y-%m-%d %H:%M:%S} (KST)"
    except (ValueError, OverflowError):
        return "-"


def _payment_amounts(req: AiRequest, total_price: int | None) -> dict:
    amounts = req.get_slot("payment_amounts")
    if isinstance(amounts, dict):
        return amounts
    return {"currency": "KRW", "unit": "major",
            "requested": str(total_price) if total_price is not None else None, "captured": None}


def _refund_fields(amounts: dict) -> list[tuple[str, str]]:
    if "refunded" not in amounts:
        return []
    captured, refunded = amounts.get("captured"), amounts["refunded"]
    currency = amounts.get("currency")
    net = "-"
    if amounts.get("unit") == "major" and all(
        isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value)
        for value in (captured, refunded)
    ):
        # Align both decimal scales without rounding at Decimal's default 28 digits.
        with localcontext() as context:
            context.prec = len(captured) + len(refunded)
            remaining = Decimal(captured) - Decimal(refunded)
            if remaining >= 0:
                net = _format_amount(remaining, currency)
    return [("확정 환불액", _format_amount(refunded, currency)), ("환불 후 결제금액", net)]


def _payment_amount_text(amounts: dict) -> str:
    currency = amounts.get("currency")
    requested = _format_amount(amounts.get("requested"), currency)
    captured = _format_amount(amounts.get("captured"), currency)
    text = f"요청 금액: {requested} | 실결제금액: {captured}"
    for label, value in _refund_fields(amounts):
        text += f" | {label}: {value}"
    return text


def _deadline_text(due: date | None, paid: bool, today: date) -> str:
    if due is None:
        return "N/A"
    if paid:
        return "납부 완료"
    days = (due - today).days
    if days < 0:
        return f"연체 {-days}일"
    return "오늘 마감" if days == 0 else f"D-{days}"


def _rent_schedule(value: object, today: date) -> list[dict]:
    # Never turn an incomplete batch into a statement about just the first month.
    if not isinstance(value, list) or not 1 <= len(value) <= 50:
        return []
    rows = []
    for item in value:
        if not isinstance(item, dict):
            return []
        month = item.get("billingMonth", item.get("billing_month"))
        deadline = item.get("dueDate", item.get("due_date"))
        status = str(item.get("chargeStatus", item.get("charge_status"))).upper()
        due = _to_date(deadline)
        if (status not in {"PAID", "UNPAID", "OVERDUE"} or due is None
                or deadline != due.isoformat() or month != deadline[:7]):
            return []
        due_text = _deadline_text(due, status == "PAID", today)
        if status == "OVERDUE" and due >= today:
            due_text = "연체"
        rows.append({
            "billing_month": month, "charge_status": status, "due_date": deadline,
            "due_text": due_text,
        })
    return sorted(rows, key=lambda row: row["due_date"])


def _build_payment_status_summary(req: AiRequest) -> tuple[str, dict]:
    billing_month = str(req.get_slot("billing_month") or req.get_slot("month") or "N/A")
    payment_st = str(req.get_slot("payment_st") or "UNKNOWN").upper()
    charge_status = str(req.get_slot("charge_status") or "UNKNOWN").upper()
    today = datetime.now(_SEOUL).date()
    schedule = _rent_schedule(req.get_slot("charge_schedule"), today)
    upcoming = False
    if schedule:
        states = {row["charge_status"] for row in schedule}
        charge_status = schedule[0]["charge_status"] if len(states) == 1 else "UNKNOWN"
        due_text = schedule[0]["due_text"] if len(schedule) == 1 else "N/A"
    else:
        due = _to_date(req.get_slot("due_date"))
        paid = payment_st == "PAID" or charge_status == "PAID"
        due_text = _deadline_text(due, paid, today)
        upcoming = charge_status == "UNPAID" and not paid and due is not None and due > today

    paid_at = req.get_slot("paid_at")
    amounts = _payment_amounts(req, _to_int(req.get_slot("total_price")))
    parts = [f"결제 현황 요약: 조회월={billing_month}, 결제상태={payment_st}."]
    if upcoming:
        parts.append(f"납부 예정 ({due_text})")
    elif not schedule and charge_status != "UNKNOWN":
        parts.append(f"연결 청구 상태: {charge_status}")
    paid_at_text = _format_paid_at(paid_at)
    if paid_at_text != "-":
        parts.append(f"결제일: {paid_at_text}")
    if schedule:
        for row in schedule:
            status = row["due_text"]
            if row["charge_status"] == "UNPAID":
                label = "납부 예정" if date.fromisoformat(row["due_date"]) > today else "미납"
                status = f"{label} ({status})"
            parts.append(f'{row["billing_month"]} 월세 · 납부 기한 {row["due_date"]} · {status}')
    elif not upcoming and due_text != "N/A":
        parts.append(f"납부 마감: {due_text}")
    parts.append(_payment_amount_text(amounts))
    return "\n".join(parts), {
        "billing_month": billing_month, "payment_status": payment_st, "charge_status": charge_status,
        "payment_id": req.get_slot("payment_id"), "paid_at": paid_at, "due_text": due_text,
        **({"charge_schedule": schedule} if schedule else {}),
        "payment_amounts": amounts, "payment_source": req.get_slot("payment_source"),
    }


def _safe(value: str) -> str:
    text = "".join(c if c.isalnum() or c in "-_" else "_" for c in (value or "").lower().strip())
    return text.strip("_") or "unknown"


def _to_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_date(value: object) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None
