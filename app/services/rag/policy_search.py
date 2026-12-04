import hashlib
import re
from dataclasses import replace
from pathlib import Path

from app.config.settings import settings
from app.integrations.milvus_client import search_policy_vectors
from app.schemas.ai_request import AiRequest
from app.schemas.ai_response import AiResponse
from app.services.rag.policy_access import can_read_policy_file
from app.services.rag.policy_document import (
    POLICY_SOURCE_SUFFIXES, PolicyExcerpt, PolicyLookup, VectorError, chunk_policy_text,
    policy_row_text, structured_policy_rows,
)

NO_POLICY_EVIDENCE = "확인할 수 있는 정책 문서를 찾지 못했습니다. 자세한 내용은 고객센터에 문의해 주세요."
POLICY_SEARCH_UNAVAILABLE = "정책 검색을 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요."
_QUESTION_WORDS = {
    "궁금", "궁금해요", "해요", "알려", "알려줘", "주세요", "싶어요", "있나요", "없나요",
    "뭐야", "뭔가요", "인가요", "인지", "어떻게", "어떤", "하나요", "되나요", "확인", "대해", "대한", "관한",
    "정책", "규정", "안내", "관련", "내용", "방법", "절차", "알려주세요", "얼마예요",
}
_PARTICLE = re.compile(r"(이|가|은|는|을|를|에|의|도|로|으로|에서|과|와|하고|이랑|란|이란)$")
_SECTION_START = re.compile(r"(?m)(?=^(?:==[^\n]+==|#{1,6}[ \t]+[^\n]+)$)")


def policy_query(req: AiRequest) -> str:
    prompt = (req.prompt or "").strip() or str(req.get_slot("query") or "").strip()
    topic = str(req.get_slot("topic") or "").strip()
    keyword = str(req.get_slot("keyword") or "").strip()
    return " ".join(part for part in (prompt, topic, keyword) if part)


def retrieve_policy(query: str) -> PolicyLookup:
    words = re.findall(r"[가-힣a-zA-Z0-9]{2,}", query.lower())
    terms = {
        stripped for word in words if word not in _QUESTION_WORDS
        if len(stripped := _PARTICLE.sub("", word)) >= 2 and stripped not in _QUESTION_WORDS
    }
    if not terms:
        return PolicyLookup([])
    vector = search_policy_vectors(query)
    excerpts = _relevant_excerpts(vector.excerpts, terms) or _relevant_excerpts(_policy_files(), terms)
    return PolicyLookup(excerpts, vector.vector_error)


def policy_metadata(excerpts: list[PolicyExcerpt], vector_error: VectorError | None = None) -> dict:
    sources = {
        (excerpt.path, excerpt.version): {
            "path": excerpt.path, "title": excerpt.title, "version": excerpt.version,
        }
        for excerpt in excerpts
    }
    empty_status = "temporarily_unavailable" if vector_error else "no_evidence"
    metadata = {"policy_status": "source_found" if sources else empty_status, "policy_sources": list(sources.values())}
    if vector_error:
        metadata["policy_vector_error"] = vector_error
    return metadata


def empty_policy_message(vector_error: VectorError | None) -> str:
    return POLICY_SEARCH_UNAVAILABLE if vector_error else NO_POLICY_EVIDENCE


def policy_answer(lookup: PolicyLookup) -> AiResponse:
    excerpts = lookup.excerpts
    answer = empty_policy_message(lookup.vector_error)
    if excerpts:
        lines = [f"{excerpt.title}\n{excerpt.text}" for excerpt in excerpts]
        answer = "정책 문서에서 찾은 내용입니다.\n\n" + "\n\n".join(lines)
    return AiResponse(
        answer=answer,
        confidence=0.85 if excerpts else 0.0,
        metadata={**policy_metadata(excerpts, lookup.vector_error), "docs": len(excerpts)},
    )


def policy_tool_context(lookup: PolicyLookup) -> list[str]:
    return [f"{excerpt.title}\n{excerpt.text}" for excerpt in lookup.excerpts] or [
        empty_policy_message(lookup.vector_error) + " 확인되지 않은 정책을 추정하지 마세요."
    ]


def _relevant_excerpts(documents: list[PolicyExcerpt], terms: set[str]) -> list[PolicyExcerpt]:
    ranked = []
    for document in documents:
        title = document.title.lower().replace(" ", "")
        for chunk in _policy_sections(document.text):
            text = chunk.lower().replace(" ", "")
            if all(term in title or term in text for term in terms):
                heading = text.split("\n", 1)[0]
                score = sum(2 * (term in title) + 2 * (term in heading) + (term in text) for term in terms)
                ranked.append((score, replace(document, text=chunk)))

    chosen: dict[str, PolicyExcerpt] = {}
    for _, document in sorted(ranked, key=lambda item: -item[0]):
        chosen.setdefault(document.path, document)
        if len(chosen) == 3:
            break
    return list(chosen.values())


def _policy_sections(text: str) -> list[str]:
    return [
        chunk
        for section in _SECTION_START.split(text)
        for chunk in chunk_policy_text(section, max_chars=1500)
    ]


def _policy_files() -> list[PolicyExcerpt]:
    root = Path(settings.rag_source_dir)
    manifest = Path(settings.rag_manifest_path).resolve()
    results = []
    for path in sorted(root.rglob("*")):
        suffix = path.suffix.lower()
        if suffix not in POLICY_SOURCE_SUFFIXES:
            continue
        try:
            if not path.is_file() or not can_read_policy_file(path, root) or path.resolve() == manifest:
                continue
            raw = path.read_bytes()
            content = raw.decode("utf-8")
            if suffix in {".txt", ".md"}:
                rows = [{"text": content}]
            else:
                rows = structured_policy_rows(content, suffix)
        except (OSError, ValueError):
            continue
        relative = path.relative_to(root).as_posix()
        revision = hashlib.sha256(raw).hexdigest()[:12]
        for row in rows:
            if text := policy_row_text(row):
                results.append(PolicyExcerpt(
                    text=text, path=relative, title=str(row.get("title") or path.stem),
                    version=str(row.get("version") or revision),
                ))
    return results
