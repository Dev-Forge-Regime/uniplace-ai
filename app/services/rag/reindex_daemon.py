from __future__ import annotations

import logging
import os
import stat
import threading
from contextlib import ExitStack
from pathlib import Path

from app.config.settings import settings
from app.services.rag.index_pipeline import reindex_rag, restore_mode_blocks

logger = logging.getLogger(__name__)

_lock = threading.Lock()


def _lock_manifest(stack: ExitStack) -> None:
    import fcntl

    # The manifest itself is replaced on every publication. Lock a stable sibling.
    path = Path(f"{settings.rag_manifest_path}.lock")
    if path.parent != Path(settings.rag_source_dir):
        path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stack.callback(os.close, fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise OSError("Invalid policy index lock")
    fcntl.flock(fd, fcntl.LOCK_EX)


def trigger_reindex(*, force: bool = False, reconcile: bool = False) -> dict:
    # A paused worker must not create a lock or directory on a volume being restored.
    if restore_mode_blocks(force=force, reconcile=reconcile):
        return {"status": "skipped", "reason": "restore_mode"}
    with _lock, ExitStack() as stack:
        if os.name == "posix" and settings.milvus_uri and settings.milvus_collection:
            # The default manifest is inside the source tree. Do not recreate a missing
            # source directory and mistake a lost mount for an empty set of policies.
            if not Path(settings.rag_source_dir).is_dir():
                return {"status": "skipped", "reason": "source_dir_missing", "documents": 0}
            try:
                _lock_manifest(stack)
            except OSError as exc:
                logger.warning("RAG index lock unavailable type=%s", type(exc).__name__)
                return {"status": "error", "reason": "reindex_lock_unavailable"}
        # Scan sources and compare the latest published fingerprint only after entry.
        return reindex_rag(force=force, reconcile=reconcile)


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
