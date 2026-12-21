from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import fcntl

from app.config.settings import resolve_runtime_path, settings
from app.schemas.ai_request import AiRequest
from app.services.actions.event_sink import publish_action_event
from app.services.actions.order_form_delivery import send_order_form_notification
from app.services.document.order_form_generator import (
    OrderFormRequestInvalid,
    create_order_form_from_suggestion,
    validate_order_amounts,
)
from app.services.document.order_form_retention import order_form_retention_state


logger = logging.getLogger(__name__)


class OrderFormRequestConflict(Exception):
    pass


class OrderFormExpired(Exception):
    pass


class OrderFormFileUnavailable(Exception):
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
        new_request = receipt is None
        if receipt is not None and receipt["fingerprint"] != fingerprint:
            raise OrderFormRequestConflict
        retention = order_form_retention_state(paths.workbook)
        if retention == "expired":
            raise OrderFormExpired
        workbook_exists = paths.workbook.is_file()
        if retention == "active" and not workbook_exists:
            raise OrderFormFileUnavailable
        if receipt is not None:
            if "answer" in receipt:
                if not workbook_exists:
                    raise OrderFormFileUnavailable
                return receipt["answer"], receipt["metadata"]
        else:
            if workbook_exists:
                raise OrderFormFileUnavailable
            _validate_approval(req)
            receipt = {"fingerprint": fingerprint}
            _save_receipt(paths.receipt, receipt)

        try:
            answer, metadata = create_order_form_from_suggestion(req, request_path=paths.workbook)
        except OrderFormRequestInvalid:
            if new_request:
                paths.receipt.unlink(missing_ok=True)
            raise
        if not metadata.get("file_name"):
            return answer, metadata
        confirmable_delivery = settings.payment_order_notification_via_spring
        initial_event = {"status": "pending", "retryable": True} if confirmable_delivery else {"status": "unconfirmed"}
        metadata.update({"request_id": request_id, "event_status": initial_event})
        receipt.update({"answer": answer, "metadata": metadata})
        if confirmable_delivery:
            receipt["notification_delivery"] = "spring"
        # Publish only after the workbook and completed receipt can be recovered.
        _save_receipt(paths.receipt, receipt)

    if confirmable_delivery:
        try:
            status = retry_order_form_notification(req.user_id, request_id)
        except OSError:
            # The workbook is committed even if the notification lock is unavailable.
            logger.warning("Could not start the order notification attempt")
            return answer, metadata
        return answer, status.get("metadata", metadata)

    # The webhook may be slow. Retries can return the committed receipt while it is in flight.
    event_status = publish_action_event(
        "payment_order_form_created", {"user_id": req.user_id, "action_id": paths.action_id, **metadata},
    )
    updated_metadata = {**metadata, "event_status": event_status}
    try:
        _save_receipt(paths.receipt, {**receipt, "metadata": updated_metadata})
    except OSError:
        logger.warning("Could not save the order form event status")
        return answer, metadata
    return answer, updated_metadata


def retry_order_form_notification(owner: str, request_id: str) -> dict:
    paths = _paths_for(owner, request_id)
    status = get_order_form_status(owner, request_id)
    if not _can_retry_notification(status):
        return status

    lock_path = paths.lock.with_suffix(".notification.lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return get_order_form_status(owner, request_id)

        status = get_order_form_status(owner, request_id)
        if not _can_retry_notification(status):
            return status
        receipt = _read_receipt(paths.receipt)
        if receipt is None or receipt.get("notification_delivery") != "spring":
            return status
        metadata = status["metadata"]
        unconfirmed = {**metadata, "event_status": {"status": "unconfirmed", "retryable": True}}
        try:
            if unconfirmed != metadata:
                _save_receipt(paths.receipt, {**receipt, "metadata": unconfirmed})
        except OSError:
            logger.warning("Could not record the order notification attempt")
            return status

        if not send_order_form_notification(paths.action_id, request_id, owner):
            return {**status, "metadata": unconfirmed}
        sent = {**metadata, "event_status": {"status": "sent", "retryable": False}}
        try:
            _save_receipt(paths.receipt, {**receipt, "metadata": sent})
        except OSError:
            logger.warning("Could not save the order notification receipt")
            return {**status, "metadata": unconfirmed}
        return {**status, "metadata": sent}


def _can_retry_notification(status: dict) -> bool:
    if status.get("status") != "ready":
        return False
    event = status["metadata"].get("event_status")
    return isinstance(event, dict) and event.get("retryable") is True and event.get("status") in ("pending", "unconfirmed")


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
    validate_order_amounts(items)


def get_order_form_status(owner: str, request_id: str) -> dict:
    paths = _paths_for(owner, request_id)
    try:
        lock = paths.lock.open("rb")
    except FileNotFoundError:
        return _read_order_form_status(paths, processing=False)

    with lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            processing = True
        else:
            processing = False
        return _read_order_form_status(paths, processing=processing)


def _read_order_form_status(paths: _OrderFormPaths, *, processing: bool) -> dict:
    receipt = _read_receipt(paths.receipt)
    retention = order_form_retention_state(paths.workbook)
    if retention == "expired":
        return {"status": "expired"}
    workbook_exists = paths.workbook.is_file()
    if retention == "active" and not workbook_exists:
        return {"status": "unavailable"}
    if receipt is not None and "answer" in receipt:
        if not workbook_exists:
            return {"status": "unavailable"}
        return {"status": "ready", "answer": receipt["answer"], "metadata": receipt["metadata"]}
    if processing:
        return {"status": "processing"}
    if receipt is not None:
        return {"status": "retryable"}
    if workbook_exists:
        return {"status": "unavailable"}
    return {"status": "missing"}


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
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise OrderFormFileUnavailable from exc
    fingerprint = receipt.get("fingerprint") if isinstance(receipt, dict) else None
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise OrderFormFileUnavailable
    if "answer" in receipt:
        metadata = receipt.get("metadata")
        if (not isinstance(receipt["answer"], str) or not isinstance(metadata, dict)
                or metadata.get("file_name") != f"purchase_order_{path.stem}.xlsx"):
            raise OrderFormFileUnavailable
    return receipt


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
