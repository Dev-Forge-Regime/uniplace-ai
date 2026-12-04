from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile

import fcntl

from app.config.settings import resolve_runtime_path, settings
from app.schemas.ai_request import AiRequest
from app.services.actions.event_sink import publish_action_event
from app.services.document.order_form_generator import create_order_form_from_suggestion
from app.services.document.order_form_retention import order_form_expired


class OrderFormRequestConflict(Exception):
    pass


class OrderFormRequestInvalid(Exception):
    pass


class OrderFormExpired(Exception):
    pass


@dataclass(frozen=True)
class _OrderFormPaths:
    action_id: str
    lock: Path
    receipt: Path
    workbook: Path


def generate_order_form(req: AiRequest) -> tuple[str, dict]:
    request_id = req.get_slot("request_id")
    if request_id is None:
        return create_order_form_from_suggestion(req)
    paths = _paths_for(req.user_id, request_id)
    fingerprint = _digest(req.get_slot("order_form_request", req.slots))
    paths.lock.parent.mkdir(mode=0o750, parents=True, exist_ok=True)

    with paths.lock.open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        receipt = _read_receipt(paths.receipt)
        if receipt is not None:
            if receipt["fingerprint"] != fingerprint:
                raise OrderFormRequestConflict
            if order_form_expired(paths.workbook):
                raise OrderFormExpired
            if "answer" in receipt:
                return receipt["answer"], receipt["metadata"]
        else:
            _validate_approval(req)
            receipt = {"fingerprint": fingerprint}
            _save_receipt(paths.receipt, receipt)

        answer, metadata = create_order_form_from_suggestion(req, request_path=paths.workbook)
        if not metadata.get("file_name"):
            return answer, metadata
        metadata.update({"request_id": request_id, "event_status": {"status": "unconfirmed"}})
        receipt.update({"answer": answer, "metadata": metadata})
        # Persist the download before attempting the optional webhook. A lost acknowledgement
        # leaves the event unconfirmed and a retry can still download the original file.
        _save_receipt(paths.receipt, receipt)
        metadata["event_status"] = publish_action_event(
            "payment_order_form_created", {"user_id": req.user_id, "action_id": paths.action_id, **metadata},
        )
        _save_receipt(paths.receipt, receipt)
        return answer, metadata


def _validate_approval(req: AiRequest) -> None:
    if req.get_slot("approved") is not True:
        raise OrderFormRequestInvalid("An approved purchase order is required.")
    items = req.get_slot("approved_items")
    if items is None:
        items = req.get_slot("items")
    if not isinstance(items, list) or not items:
        raise OrderFormRequestInvalid("At least one approved item is required.")
    for item in items:
        name = item.get("prod_nm") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise OrderFormRequestInvalid("Every approved item must have a product name.")
        quantity = item.get("order_qty")
        if quantity is None:
            quantity = item.get("qty")
        if quantity is None:
            continue
        message = "An explicit order quantity must be a positive whole number of up to 15 digits."
        try:
            value = Decimal(str(quantity).replace(",", ""))
        except InvalidOperation:
            raise OrderFormRequestInvalid(message) from None
        if not value.is_finite() or not 0 < value <= 999_999_999_999_999 or value != value.to_integral_value():
            raise OrderFormRequestInvalid(message)


def get_order_form_status(owner: str, request_id: str) -> dict:
    paths = _paths_for(owner, request_id)
    try:
        lock = paths.lock.open("rb")
    except FileNotFoundError:
        return {"status": "missing"}

    with lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            processing = True
        else:
            processing = False
        receipt = _read_receipt(paths.receipt)
        if order_form_expired(paths.workbook):
            return {"status": "expired"}
        if receipt is not None and "answer" in receipt:
            if not paths.workbook.is_file():
                return {"status": "unavailable"}
            return {"status": "ready", "answer": receipt["answer"], "metadata": receipt["metadata"]}
        if processing:
            return {"status": "processing"}
        return {"status": "missing" if receipt is None else "retryable"}


def _paths_for(owner: str | None, request_id: object) -> _OrderFormPaths:
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise OrderFormRequestInvalid("Invalid order form request id.")
    if not owner:
        raise OrderFormRequestInvalid("An account is required for an order form request id.")
    action_id = _digest([owner, request_id])
    base = resolve_runtime_path(settings.payment_order_output_dir)
    registry = base / ".requests"
    return _OrderFormPaths(
        action_id, registry / f"{action_id}.lock", registry / f"{action_id}.json",
        base / f"purchase_order_{action_id}.xlsx",
    )


def _read_receipt(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode("utf-8")).hexdigest()


def _save_receipt(path: Path, receipt: dict) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(receipt, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
