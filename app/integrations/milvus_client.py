import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import closing
from contextvars import copy_context
from math import isfinite
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Any

from app.config.settings import settings
from app.services.rag.policy_access import allowed_policy_audiences
from app.services.rag.policy_document import PolicyExcerpt, PolicyLookup, read_policy_file

_embedding_model = None
_embedding_lock = Lock()
_BGE_MODEL = "BAAI/bge-m3"

logger = logging.getLogger(__name__)
_vector_slots = BoundedSemaphore(settings.rag_vector_concurrency)
_vector_workers = ThreadPoolExecutor(
    max_workers=settings.rag_vector_concurrency, thread_name_prefix="policy-vector",
)


def search_policy_vectors(query: str) -> PolicyLookup:
    if not query or not settings.milvus_uri or not settings.milvus_collection:
        return PolicyLookup([])

    slots = _vector_slots
    if not slots.acquire(blocking=False):
        logger.warning("Policy vector search busy")
        return PolicyLookup([], "busy")

    deadline = monotonic() + settings.rag_vector_timeout_seconds
    try:
        future = _vector_workers.submit(copy_context().run, _lookup_policy_vectors, query, deadline)
    except RuntimeError:
        slots.release()
        return PolicyLookup([], "unavailable")
    # A timed-out request leaves its slot occupied until the underlying call finishes.
    future.add_done_callback(lambda _: slots.release())

    try:
        return future.result(timeout=_remaining(deadline))
    except (FutureTimeout, TimeoutError):
        future.cancel()
        logger.warning("Policy vector search timed out")
        return PolicyLookup([], "timeout")
    except Exception as exc:
        logger.warning("Policy vector search failed: %s", exc.__class__.__name__)
        return PolicyLookup([], "unavailable")


def _lookup_policy_vectors(query: str, deadline: float) -> PolicyLookup:
    vector = _embed_query(query, timeout=_remaining(deadline))
    if not vector:
        return PolicyLookup([], "unavailable")

    # The caller can time out while embedding is still running.
    _remaining(deadline)
    from pymilvus import MilvusClient

    with closing(MilvusClient(
        uri=settings.milvus_uri,
        token=settings.milvus_token or None,
        db_name=settings.milvus_db_name or "default",
        timeout=_remaining(deadline),
    )) as client:
        if not client.has_collection(collection_name=settings.milvus_collection, timeout=_remaining(deadline)):
            logger.warning("Milvus collection '%s' not found", settings.milvus_collection)
            return PolicyLookup([], "unavailable")

        results = client.search(
            collection_name=settings.milvus_collection,
            data=[vector],
            limit=max(1, settings.top_k),
            filter=f"policy_audience in {json.dumps(allowed_policy_audiences())}",
            output_fields=["text", "policy_path", "policy_revision", "title", "version"],
            search_params={"metric_type": "COSINE", "params": {"nprobe": 10}},
            consistency_level="Strong",
            timeout=_remaining(deadline),
        )
    return _extract_policy_excerpts(results, threshold=settings.similarity_threshold)


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def embed_text(text: str) -> list[float]:
    normalized = (text or "").strip()
    if not normalized:
        return []
    return _embed_query(normalized)


def embedding_model_identity() -> tuple[str, ...]:
    provider = (settings.embedding_provider or "bge").strip().lower()
    if provider == "openai":
        return "openai", settings.openai_embedding_model, os.getenv("OPENAI_BASE_URL", "")
    if provider in ("watsonx", "ibm"):
        return "watsonx", settings.watsonx_embedding_model_id, settings.watsonx_url, settings.watsonx_project_id
    return "bge", _BGE_MODEL


def _embed_query(text: str, *, timeout: float | None = None) -> list[float]:
    provider = embedding_model_identity()[0]
    if provider == "openai":
        return _embed_with_openai(text, timeout=timeout)
    if provider == "watsonx":
        return _embed_with_watsonx(text)
    return _embed_with_bge(text)


def _embed_with_bge(text: str) -> list[float]:
    global _embedding_model
    with _embedding_lock:
        if _embedding_model is None:
            try:
                from sentence_transformers import SentenceTransformer  # type: ignore
                _embedding_model = SentenceTransformer(_BGE_MODEL)
                logger.info("BGE 임베딩 모델 로딩 완료")
            except Exception as exc:
                logger.warning("SentenceTransformer load failed: %s", exc.__class__.__name__)
                return []

    vec = _embedding_model.encode(text)
    return vec.tolist() if hasattr(vec, "tolist") else list(vec)


def _embed_with_openai(text: str, *, timeout: float | None) -> list[float]:
    if not settings.openai_api_key:
        return []
    try:
        from openai import OpenAI  # type: ignore

        with OpenAI(
            api_key=settings.openai_api_key, timeout=timeout or 20.0, max_retries=0,
        ) as client:
            resp = client.embeddings.create(model=settings.openai_embedding_model, input=text)
        if resp.data and resp.data[0].embedding:
            return list(resp.data[0].embedding)
    except Exception as exc:
        logger.warning("OpenAI embedding failed: %s", exc.__class__.__name__)
    return []


def _embed_with_watsonx(text: str) -> list[float]:
    if not settings.watsonx_api_key or not settings.watsonx_project_id or not settings.watsonx_embedding_model_id:
        return []
    try:
        from ibm_watsonx_ai.credentials import Credentials  # type: ignore
        from ibm_watsonx_ai.foundation_models.embeddings import Embeddings  # type: ignore

        credentials = Credentials(url=settings.watsonx_url, api_key=settings.watsonx_api_key)
        model = Embeddings(
            model_id=settings.watsonx_embedding_model_id,
            credentials=credentials,
            project_id=settings.watsonx_project_id,
        )
        vector = model.embed_query(text)
        return list(vector) if isinstance(vector, list) else []
    except Exception as exc:
        logger.warning("watsonx embedding failed: %s", exc.__class__.__name__)
    return []


def _extract_policy_excerpts(results: Any, threshold: float) -> PolicyLookup:
    if not isinstance(results, list) or not results:
        return PolicyLookup([])

    first = results[0] if isinstance(results[0], list) else results
    if not isinstance(first, list):
        return PolicyLookup([])

    docs: dict[tuple[Path, int], PolicyExcerpt] = {}
    root = Path(settings.rag_source_dir)
    sources: dict[Path, PolicyLookup] = {}
    for hit in first:
        if not isinstance(hit, dict):
            continue

        score = _to_float(hit.get("distance", hit.get("score")))
        if score is None or not isfinite(score) or score < threshold:
            continue

        row = hit.get("entity")
        if not isinstance(row, dict) or not isinstance(row.get("policy_path"), str):
            continue
        relative = Path(row["policy_path"])
        if relative not in sources:
            sources[relative] = read_policy_file(relative, root)
        excerpts = sources[relative].excerpts
        if not excerpts or row.get("policy_revision") != excerpts[0].revision:
            continue
        if relative.suffix.lower() in {".txt", ".md"}:
            excerpt = excerpts[0]
        else:
            excerpt = next((entry for entry in excerpts if (entry.text, entry.title, entry.version)
                            == (row.get("text"), row.get("title"), row.get("version"))), None)
        if excerpt is not None:
            docs.setdefault((relative, excerpt.entry), excerpt)
    return PolicyLookup(list(docs.values()), source_unavailable=any(
        source.source_unavailable for source in sources.values()
    ))


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
