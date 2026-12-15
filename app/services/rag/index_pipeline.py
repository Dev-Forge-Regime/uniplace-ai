from __future__ import annotations

import hashlib
import json
import logging
import os
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from app.config.settings import settings
from app.integrations.milvus_client import embed_text, embedding_model_identity
from app.services.rag.policy_access import policy_audience
from app.services.rag.policy_document import (
    POLICY_SOURCE_SUFFIXES, chunk_policy_text, is_source_file, policy_row_text, structured_policy_rows,
)

logger = logging.getLogger(__name__)
_BATCH_SIZE = 512
_INDEX_OWNER = "uniplace_policy"
_LEGACY_FIELDS = ("source", "version", "updated_at", "title")
_RECORD_FINGERPRINT = "policy_record_fingerprint"


class _EmbeddingFailed(Exception):
    pass


class _ForeignRowConflict(Exception):
    pass


def _milvus_client():
    from pymilvus import MilvusClient

    return MilvusClient(
        uri=settings.milvus_uri,
        token=settings.milvus_token or None,
        db_name=settings.milvus_db_name or "default",
    )


def get_rag_status() -> dict[str, Any]:
    manifest = _load_manifest()
    milvus_collection_exists = False
    milvus_doc_count = 0
    if settings.milvus_uri and settings.milvus_collection:
        try:
            with closing(_milvus_client()) as client:
                milvus_collection_exists = client.has_collection(collection_name=settings.milvus_collection)
                if milvus_collection_exists:
                    stats = client.get_collection_stats(collection_name=settings.milvus_collection)
                    milvus_doc_count = int((stats or {}).get("row_count", 0))
        except Exception as e:
            logger.warning("Milvus status check failed type=%s", type(e).__name__)
    return {
        "source_dir": str(Path(settings.rag_source_dir).resolve()),
        "manifest_path": str(Path(settings.rag_manifest_path).resolve()),
        "restore_mode": settings.rag_restore_mode,
        "milvus_collection": settings.milvus_collection,
        "milvus_configured": bool(settings.milvus_uri and settings.milvus_collection),
        "milvus_collection_exists": milvus_collection_exists,
        "milvus_doc_count": milvus_doc_count,
        "manifest": manifest,
    }


def restore_mode_blocks(*, force: bool, reconcile: bool) -> bool:
    return settings.rag_restore_mode and (force or not reconcile)


def reindex_rag(*, force: bool = False, reconcile: bool = False) -> dict[str, Any]:
    if restore_mode_blocks(force=force, reconcile=reconcile):
        return {"status": "skipped", "reason": "restore_mode"}
    source_dir = Path(settings.rag_source_dir)
    if not source_dir.is_dir():
        return {"status": "skipped", "reason": "source_dir_missing", "documents": 0}

    try:
        docs = _load_source_documents(source_dir)
    except (OSError, ValueError) as exc:
        logger.warning("RAG source read failed: %s", exc.__class__.__name__)
        return {"status": "error", "reason": "source_read_failed"}

    model = embedding_model_identity()
    result = {
        "documents": len(docs),
        "fingerprint": _fingerprint([settings.milvus_uri, settings.milvus_db_name, settings.milvus_collection, model, docs]),
    }
    if not settings.milvus_uri or not settings.milvus_collection:
        return {**result, "status": "skipped", "reason": "milvus_not_configured"}
    if reconcile and not docs:
        # An empty mount during recovery must not retire every indexed policy.
        return {**result, "status": "error", "reason": "empty_restore_source", "indexed": 0}

    # A restored collection can exist under the same name but predate the manifest.
    if not reconcile and _matches_index(_load_manifest(), result["fingerprint"], force=force):
        return {**result, "status": "skipped", "reason": "no_changes"}

    try:
        _sync_collection(docs, model, result, force=force, reconcile=reconcile)
    except _EmbeddingFailed:
        return {**result, "status": "error", "reason": "embedding_failed", "indexed": 0}
    except _ForeignRowConflict:
        return {**result, "status": "error", "reason": "policy_id_conflict", "indexed": 0}
    except Exception as exc:
        logger.warning("RAG reindex failed: %s", exc.__class__.__name__)
        result.update({"status": "error", "reason": exc.__class__.__name__, "indexed": 0})
        _save_manifest(result)
        return result

    result.update({
        "status": "ok",
        "indexed": len(docs),
        "reindexed_at": datetime.utcnow().isoformat() + "Z",
    })
    _save_manifest(result)
    return result


def _matches_index(previous: dict[str, Any], fingerprint: str, *, force: bool) -> bool:
    if force or previous.get("status") != "ok" or previous.get("fingerprint") != fingerprint:
        return False
    try:
        with closing(_milvus_client()) as client:
            return client.has_collection(collection_name=settings.milvus_collection)
    except Exception:
        return False


def _sync_collection(
    docs: list[dict[str, Any]], model: tuple[str, ...], result: dict[str, Any], *, force: bool, reconcile: bool,
) -> None:
    collection = settings.milvus_collection
    with closing(_milvus_client()) as client:
        exists = client.has_collection(collection_name=collection)
        rebuild = exists and bool(docs) and not reconcile and settings.rag_reindex_strategy.strip().lower() == "rebuild"
        fingerprints = {doc["id"]: _fingerprint([model, doc]) for doc in docs}
        stale_ids, unchanged_ids = [], set()
        if exists and not rebuild:
            stale_ids, unchanged_ids = _compare_rows(client, collection, fingerprints, force=force)

        records = []
        for doc in docs:
            if doc["id"] in unchanged_ids:
                continue
            vector = embed_text(doc["text"])
            if not vector:
                raise _EmbeddingFailed
            records.append({
                **doc, "vector": vector, "index_owner": _INDEX_OWNER,
                _RECORD_FINGERPRINT: fingerprints[doc["id"]],
            })

        _save_manifest({**result, "status": "reindexing"})
        if rebuild:
            client.drop_collection(collection_name=collection)
            exists = False
        if not exists and records:
            client.create_collection(
                collection_name=collection, dimension=len(records[0]["vector"]),
                metric_type="COSINE", consistency_level="Strong",
            )

        for start in range(0, len(records), _BATCH_SIZE):
            client.upsert(collection_name=collection, data=records[start:start + _BATCH_SIZE])
        for start in range(0, len(stale_ids), _BATCH_SIZE):
            client.delete(collection_name=collection, ids=stale_ids[start:start + _BATCH_SIZE])
        if reconcile:
            result.update(reused=len(unchanged_ids), upserted=len(records), removed=len(stale_ids))


def _compare_rows(
    client, collection: str, fingerprints: dict[int, str], *, force: bool,
) -> tuple[list[int], set[int]]:
    iterator = client.query_iterator(
        collection_name=collection, batch_size=_BATCH_SIZE,
        output_fields=["id", "index_owner", _RECORD_FINGERPRINT, *_LEGACY_FIELDS],
        consistency_level="Strong",
    )
    try:
        stale = []
        unchanged = set()
        while rows := iterator.next():
            for row in rows:
                row_id = row["id"]
                if not _owned_by_index(row):
                    if row_id in fingerprints:
                        raise _ForeignRowConflict
                    continue
                if row_id not in fingerprints:
                    stale.append(row_id)
                elif not force and row.get(_RECORD_FINGERPRINT) == fingerprints[row_id]:
                    unchanged.add(row_id)
        return stale, unchanged
    finally:
        iterator.close()


def _owned_by_index(row: dict[str, Any]) -> bool:
    owner = row.get("index_owner")
    if owner is not None:
        return owner == _INDEX_OWNER
    # The previous pipeline wrote positional IDs and all four metadata fields.
    return row["id"] >= 0 and all(isinstance(row.get(field), str) for field in _LEGACY_FIELDS)


def _raise_scan_error(error: OSError) -> None:
    raise error


def _load_source_documents(source_dir: Path) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    files = sorted(
        Path(directory) / name
        for directory, _, names in os.walk(source_dir, onerror=_raise_scan_error)
        for name in names
    )
    for path in files:
        suffix = path.suffix.lower()
        if suffix not in POLICY_SOURCE_SUFFIXES or not is_source_file(path):
            continue
        raw = path.read_bytes()
        content = raw.decode("utf-8")
        meta = _source_meta(path, source_dir, raw)
        if suffix in {".md", ".txt"}:
            chunks = chunk_policy_text(content, max_chars=max(400, settings.rag_chunk_size))
            rows = [{"text": chunk} for chunk in chunks]
        else:
            rows = structured_policy_rows(content, suffix)
        docs.extend(_rows_to_docs(rows, path.stem, meta))
    return docs


def _rows_to_docs(rows: list[Any], file_title: str, default_meta: dict[str, str]) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        text = policy_row_text(row)
        if not text:
            continue
        source = str(row.get("source") or default_meta["source"])
        version = str(row.get("version") or default_meta["version"])
        updated_at = str(row.get("updated_at") or default_meta["updated_at"])
        title = str(row.get("title") or file_title)
        docs.append(
            {
                "id": _chunk_id(default_meta["source"], index),
                "text": text,
                "title": title,
                "source": source,
                "version": version,
                "updated_at": updated_at,
                "policy_audience": default_meta["policy_audience"],
                "policy_path": default_meta["source"],
                "policy_revision": default_meta["policy_revision"],
            }
        )
    return docs


def _chunk_id(source: str, index: int) -> int:
    digest = hashlib.sha256(f"{source}\x00{index}".encode("utf-8")).digest()
    # Negative INT64 keys keep generated chunks distinct from legacy positional IDs.
    return -(int.from_bytes(digest[:8], "big") >> 1) - 1


def _source_meta(path: Path, base_dir: Path, raw: bytes) -> dict[str, str]:
    relative = path.relative_to(base_dir)
    updated_at = datetime.utcfromtimestamp(path.stat().st_mtime).isoformat() + "Z"
    revision = hashlib.sha256(raw).hexdigest()
    return {
        "source": relative.as_posix(), "updated_at": updated_at, "version": revision[:12],
        "policy_audience": policy_audience(relative), "policy_revision": revision,
    }


def _fingerprint(data: list[Any]) -> str:
    raw = json.dumps(data, ensure_ascii=True, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_manifest() -> dict[str, Any]:
    path = Path(settings.rag_manifest_path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_manifest(data: dict[str, Any]) -> None:
    path = Path(settings.rag_manifest_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(data, file, ensure_ascii=True, indent=2)
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
