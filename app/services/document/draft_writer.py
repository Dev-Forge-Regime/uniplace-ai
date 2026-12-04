from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

from app.config.settings import resolve_runtime_path, settings

logger = logging.getLogger(__name__)
_PAYMENT_DRAFT_KINDS = ("payment_summary_document", "payment_status_summary")


def write_document_draft(kind: str, payload: dict[str, Any], user_id: str | None = None) -> str:
    output_dir = resolve_runtime_path(settings.document_output_dir)
    output_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
    _apply_permissions(output_dir, is_dir=True)

    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y%m%dT%H%M%SZ")
    user = (user_id or "anonymous").strip() or "anonymous"
    safe_kind = _normalize_name(kind)
    safe_user = _normalize_name(user)
    path = output_dir / f"{safe_kind}_{safe_user}_{timestamp}_{uuid4().hex[:8]}.json"

    body = {
        "kind": kind,
        "user_id": user_id,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "payload": payload,
    }
    if kind in _PAYMENT_DRAFT_KINDS:
        body["expires_at"] = (now + timedelta(days=settings.ai_document_retention_days)).isoformat()

    with NamedTemporaryFile(dir=output_dir, prefix=".draft-", mode="w", encoding="utf-8", delete=False) as file:
        staged = Path(file.name)
        try:
            json.dump(body, file, ensure_ascii=True, indent=2)
            file.close()
            _apply_permissions(staged, is_dir=False)
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)
    return str(path)


def purge_expired_payment_drafts() -> None:
    output_dir = resolve_runtime_path(settings.document_output_dir)
    now = datetime.now(timezone.utc)
    for kind in _PAYMENT_DRAFT_KINDS:
        for draft in output_dir.glob(f"{kind}_*.json"):
            try:
                if draft.is_symlink() or not draft.is_file():
                    continue
                body = json.loads(draft.read_text(encoding="utf-8"))
                expires_at = body.get("expires_at") if isinstance(body, dict) and body.get("kind") == kind else None
                if not isinstance(expires_at, str):
                    continue
                deadline = datetime.fromisoformat(expires_at)
                if deadline.tzinfo is not None and deadline <= now:
                    draft.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                logger.warning("Could not check or purge a payment draft expiration")


def _normalize_name(value: str) -> str:
    lowered = value.strip().lower()
    if not lowered:
        return "unknown"
    allowed = []
    for ch in lowered:
        if ch.isalnum() or ch in {"-", "_"}:
            allowed.append(ch)
        else:
            allowed.append("_")
    return "".join(allowed).strip("_") or "unknown"


def _apply_permissions(path: Path, *, is_dir: bool) -> None:
    mode = 0o750 if is_dir else 0o640
    try:
        os.chmod(path, mode)
    except OSError:
        pass
