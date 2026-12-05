from __future__ import annotations

import logging
import threading

from app.config.settings import settings
from app.services.rag.index_pipeline import reindex_rag

logger = logging.getLogger(__name__)

_lock = threading.Lock()


def trigger_reindex(*, force: bool = False) -> dict:
    with _lock:
        return reindex_rag(force=force)


def run_scheduled_reindex(stop: threading.Event) -> None:
    if not settings.rag_auto_reindex_enabled:
        return
    interval = max(30, int(settings.rag_reindex_interval_seconds))
    while not stop.wait(interval):
        try:
            result = trigger_reindex(force=False)
            status = result.get("status")
            if status not in {"skipped", "ok"}:
                logger.warning("RAG reindex daemon status=%s reason=%s", status, result.get("reason"))
        except Exception as exc:
            logger.warning("RAG reindex daemon failed: %s", exc.__class__.__name__)
