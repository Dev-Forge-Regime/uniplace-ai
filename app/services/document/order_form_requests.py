from __future__ import annotations

import hashlib
import json
import os
import re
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


def generate_order_form(req: AiRequest) -> tuple[str, dict]:
    request_id = req.get_slot("request_id")
    if request_id is None:
        return create_order_form_from_suggestion(req)
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise OrderFormRequestInvalid("Invalid order form request id.")
    if not req.user_id:
        raise OrderFormRequestInvalid("An account is required for an order form request id.")

    action_id = _digest([req.user_id, request_id])
    fingerprint = _digest(req.get_slot("order_form_request", req.slots))
    base = resolve_runtime_path(settings.payment_order_output_dir)
    registry = base / ".requests"
    registry.mkdir(mode=0o750, parents=True, exist_ok=True)
    receipt_path = registry / f"{action_id}.json"
    output_path = base / f"purchase_order_{action_id}.xlsx"

    with (registry / f"{action_id}.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if receipt_path.is_file():
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if receipt["fingerprint"] != fingerprint:
                raise OrderFormRequestConflict
            if order_form_expired(output_path):
                raise OrderFormExpired
            if "answer" in receipt:
                return receipt["answer"], receipt["metadata"]
        else:
            receipt = {"fingerprint": fingerprint}
            _save_receipt(receipt_path, receipt)

        answer, metadata = create_order_form_from_suggestion(req, request_path=output_path)
        if not metadata.get("file_name"):
            return answer, metadata
        metadata.update({"request_id": request_id, "event_status": {"status": "unconfirmed"}})
        receipt.update({"answer": answer, "metadata": metadata})
        # Persist the download before attempting the optional webhook. A lost acknowledgement
        # leaves the event unconfirmed and a retry can still download the original file.
        _save_receipt(receipt_path, receipt)
        metadata["event_status"] = publish_action_event(
            "payment_order_form_created", {"user_id": req.user_id, "action_id": action_id, **metadata},
        )
        _save_receipt(receipt_path, receipt)
        return answer, metadata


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
