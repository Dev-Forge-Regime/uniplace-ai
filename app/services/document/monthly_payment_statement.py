"""Export a complete month of Spring-authorized payment facts without a model or draft."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from app.services.document.backend_file_uploader import upload_generated_file
from app.services.document.payment_summary_doc import PAYMENT_STATUS_LABELS


_SEOUL = ZoneInfo("Asia/Seoul")
_TARGETS = {
    "order": "룸서비스", "monthly_charge": "월세", "space_rental": "공간대여",
    "tour": "방문예약", "contract": "계약",
}


def _decimal(value: object) -> Decimal:
    if not isinstance(value, str) or len(value) > 48 or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("Expected a plain decimal string")
    return Decimal(value)


def _seoul_time(value: object) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("Expected a payment timestamp")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is not None:
        try:
            stamp = stamp.astimezone(_SEOUL).replace(tzinfo=None)
        except OverflowError:
            raise ValueError("Invalid payment timestamp") from None
    return stamp


Money = Annotated[Decimal, BeforeValidator(_decimal)]
Timestamp = Annotated[datetime, BeforeValidator(_seoul_time)]
Currency = Annotated[str, Field(pattern="^[A-Z]{3}$")]


class _Facts(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", alias_generator=to_camel)


class _Amounts(_Facts):
    currency: Currency
    unit: Literal["major"]
    requested: Money | None
    captured: Money | None
    refunded: Money | None


class _Payment(_Facts):
    payment_id: int = Field(gt=0, le=2**31 - 1)
    target_type: str = Field(min_length=1, max_length=64)
    payment_st: str = Field(min_length=1, max_length=64)
    paid_at: Timestamp | None = None
    created_at: Timestamp | None = None
    payment_amounts: _Amounts
    net_paid: Money | None


class _Total(_Facts):
    currency: Currency
    captured: Money | None
    refunded: Money | None
    net_paid: Money | None
    unresolved_count: int = Field(ge=0)


class MonthlyStatement(_Facts):
    month: str = Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    target_type: Literal["order", "monthly_charge"] | None = None
    payments: list[_Payment] = Field(min_length=1, max_length=2000)
    totals: list[_Total] = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def verify_month(self) -> MonthlyStatement:
        if len({row.payment_id for row in self.payments}) != len(self.payments):
            raise ValueError("Repeated payment")
        groups = defaultdict(list)
        # Check the snapshot before displaying Spring's totals. Allow for both decimal
        # scales and for summing up to 2,000 rows without context rounding.
        with localcontext() as context:
            context.prec = 100
            for row in self.payments:
                stamp = row.paid_at or row.created_at
                if not stamp or stamp.strftime("%Y-%m") != self.month:
                    raise ValueError("Payment outside selected month")
                if self.target_type and self.target_type != row.target_type:
                    raise ValueError("Payment outside selected type")
                amounts = row.payment_amounts
                captured, refunded = amounts.captured, amounts.refunded
                known = captured is not None and refunded is not None and 0 <= refunded <= captured
                if row.net_paid != (captured - refunded if known else None):
                    raise ValueError("Inconsistent net payment")
                groups[amounts.currency].append(row)
            if len(groups) != len(self.totals) or groups.keys() != {t.currency for t in self.totals}:
                raise ValueError("Expected one total per currency")
            for total in self.totals:
                rows = groups[total.currency]
                unresolved = sum(row.net_paid is None for row in rows)
                captures = [row.payment_amounts.captured for row in rows]
                captured = None if None in captures else sum(captures)
                refunded = None if unresolved else sum(row.payment_amounts.refunded for row in rows)
                net = None if unresolved else sum(row.net_paid for row in rows)
                if (captured, refunded, net, unresolved) != (
                    total.captured, total.refunded, total.net_paid, total.unresolved_count,
                ):
                    raise ValueError("Inconsistent monthly total")
        return self


def _write_row(sheet, row: int, values) -> None:
    for index, value in enumerate(values, start=1):
        cell = sheet.cell(row, index, value)
        if value is None:
            cell.value = "-"
        elif isinstance(value, Decimal):
            # Excel rounds numeric cells beyond 15 significant digits.
            if len(value.as_tuple().digits) > 15:
                cell.value = format(value, "f")
            else:
                places = -value.as_tuple().exponent
                cell.number_format = "#,##0" + ("." + "0" * places if places else "")
        elif isinstance(value, datetime):
            cell.number_format = "yyyy-mm-dd hh:mm:ss"
        elif isinstance(value, str):
            cell.data_type = "s"


def _header(sheet, labels, widths) -> None:
    sheet.append(labels)
    for cell, width in zip(sheet[sheet.max_row], widths):
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E79")
        cell.alignment = Alignment(horizontal="center")
        sheet.column_dimensions[get_column_letter(cell.column)].width = width
    sheet.freeze_panes = f"A{sheet.max_row + 1}"


def _write_workbook(statement: MonthlyStatement, path: Path) -> None:
    wb = Workbook()
    summary = wb.active
    summary.title = "월별 요약"
    summary.merge_cells("A1:E1")
    scope = _TARGETS.get(statement.target_type, "전체")
    summary["A1"] = f"{statement.month} 결제 내역 · {scope} · {len(statement.payments):,}건"
    summary["A1"].font = Font(size=14, bold=True)
    summary.row_dimensions[1].height = 24
    _header(
        summary,
        ["통화", "실결제금액", "확정 환불액", "환불 후 결제금액", "금액 미확인 건수"],
        [10, 22, 22, 24, 22],
    )
    for index, total in enumerate(statement.totals, start=3):
        _write_row(summary, index, [
            total.currency, total.captured, total.refunded, total.net_paid, total.unresolved_count,
        ])
    summary.append([])
    summary.append(["환불은 원래 결제한 달에 반영됩니다. 미확인 금액은 대시(-)로 표시합니다."])

    details = wb.create_sheet("거래 내역")
    _header(
        details,
        ["결제 ID", "항목", "상태", "결제일시 (KST)", "요청일시 (KST)", "통화",
         "결제 요청 금액", "실결제금액", "확정 환불액", "환불 후 결제금액"],
        [14, 16, 15, 24, 24, 10, 22, 22, 22, 24],
    )
    for index, row in enumerate(statement.payments, start=2):
        amounts = row.payment_amounts
        _write_row(details, index, [
            row.payment_id, _TARGETS.get(row.target_type, row.target_type),
            PAYMENT_STATUS_LABELS.get(row.payment_st, "미확인"), row.paid_at, row.created_at,
            amounts.currency, amounts.requested, amounts.captured, amounts.refunded, row.net_paid,
        ])
    details.auto_filter.ref = details.dimensions
    wb.save(path)


def export_statement(statement: MonthlyStatement, owner: str) -> str:
    filename = f"payment_summary_monthly_{statement.month.replace('-', '')}_{uuid4().hex}.xlsx"
    with TemporaryDirectory() as folder:
        path = Path(folder) / filename
        _write_workbook(statement, path)
        uploaded = upload_generated_file(path, file_parent_type="AI_DOCUMENT", document_owner_id=owner)
    url = uploaded.get("download_url")
    if not isinstance(url, str) or not re.fullmatch(r"/api/files/[1-9][0-9]*/download", url):
        raise RuntimeError("Invalid statement download link")
    return url
