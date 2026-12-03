import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import closing
from contextvars import copy_context
from math import isfinite
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Any

from app.config.settings import settings
from app.services.rag.policy_access import allowed_policy_audiences, can_read_policy_file
from app.services.rag.policy_document import PolicyExcerpt, PolicyLookup

_embedding_model = None
_embedding_lock = Lock()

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
    return PolicyLookup(_extract_policy_excerpts(results, threshold=settings.similarity_threshold))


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


def _embed_query(text: str, *, timeout: float | None = None) -> list[float]:
    # ── 문제2 수정: embedding_provider 분기 적용 ──────────────────────────
    provider = (settings.embedding_provider or "bge").strip().lower()

    if provider == "openai":
        return _embed_with_openai(text, timeout=timeout)
    if provider in ("watsonx", "ibm"):
        return _embed_with_watsonx(text)
    # 기본값: bge (로컬 SentenceTransformer)
    return _embed_with_bge(text)


def _embed_with_bge(text: str) -> list[float]:
    global _embedding_model
    with _embedding_lock:
        if _embedding_model is None:
            try:
                from sentence_transformers import SentenceTransformer  # type: ignore
                _embedding_model = SentenceTransformer("BAAI/bge-m3")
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


def _extract_policy_excerpts(results: Any, threshold: float) -> list[PolicyExcerpt]:
    if not isinstance(results, list) or not results:
        return []

    first = results[0] if isinstance(results[0], list) else results
    if not isinstance(first, list):
        return []

    docs: list[PolicyExcerpt] = []
    root = Path(settings.rag_source_dir)
    sources: dict[Path, tuple[str, str | None] | None] = {}
    seen_files: set[Path] = set()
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
        if relative.is_absolute() or ".." in relative.parts:
            continue
        path = root / relative
        if path not in sources:
            sources[path] = _current_policy_source(path, root)
        source = sources[path]
        if source is None or row.get("policy_revision") != source[0] or path in seen_files:
            continue
        revision, file_text = source
        text = file_text if file_text is not None else row.get("text")
        if not isinstance(text, str):
            continue
        if text := text.strip():
            if file_text is not None:
                seen_files.add(path)
            title = row.get("title")
            version = row.get("version")
            docs.append(PolicyExcerpt(
                text=text,
                path=relative.as_posix(),
                title=title.strip() if isinstance(title, str) and title.strip() else path.stem,
                version=version.strip() if isinstance(version, str) and version.strip() else revision[:12],
            ))
    return docs


def _current_policy_source(path: Path, root: Path) -> tuple[str, str | None] | None:
    try:
        if can_read_policy_file(path, root):
            raw = path.read_bytes()
            text = raw.decode("utf-8") if path.suffix.lower() in {".txt", ".md"} else None
            return hashlib.sha256(raw).hexdigest(), text
    except (OSError, ValueError):
        return None
    return None


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
