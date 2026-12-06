import json
import logging
import os
import re
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from unicodedata import normalize

from app.config.settings import settings
from app.integrations.milvus_client import search_policy_vectors
from app.schemas.ai_request import AiRequest
from app.schemas.ai_response import AiResponse
from app.services.rag.policy_access import allowed_policy_audiences
from app.services.rag.policy_document import (
    PolicyExcerpt, PolicyLookup, chunk_policy_text, read_policy_file,
)

logger = logging.getLogger(__name__)
NO_POLICY_EVIDENCE = "확인할 수 있는 정책 문서를 찾지 못했습니다. 자세한 내용은 고객센터에 문의해 주세요."
POLICY_SEARCH_UNAVAILABLE = "정책 검색을 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요."
_QUESTION_WORDS = {
    "궁금", "궁금해요", "해요", "알려", "알려줘", "주세요", "싶어요", "있나요", "없나요",
    "뭐야", "뭔가요", "인가요", "인지", "어떻게", "어떤", "하나요", "되나요", "확인", "대해", "대한", "관한",
    "정책", "규정", "안내", "관련", "내용", "방법", "절차", "알려주세요", "얼마예요",
}
_PARTICLE = re.compile(r"(이|가|은|는|을|를|에|의|도|로|으로|에서|과|와|하고|이랑|란|이란)$")
_SECTION_START = re.compile(r"(?m)(?=^(?:==[^\n]+==|#{1,6}[ \t]+[^\n]+)$)")
_MAX_POLICY_SOURCES = 3


def policy_query(req: AiRequest) -> str:
    prompt = (req.prompt or "").strip() or str(req.get_slot("query") or "").strip()
    topic = str(req.get_slot("topic") or "").strip()
    keyword = str(req.get_slot("keyword") or "").strip()
    return " ".join(part for part in (prompt, topic, keyword) if part)


def policy_tool_query(arguments: object) -> str | None:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            return None
    if isinstance(arguments, dict):
        query = arguments.get("query")
        if isinstance(query, str) and query.strip():
            return query.strip()
    return None


def answer_policy_tool(arguments: Iterable[object], prompt: str) -> AiResponse:
    query = next((query for argument in arguments if (query := policy_tool_query(argument))), prompt)
    return policy_answer(retrieve_policy(query))


def retrieve_policy(query: str) -> PolicyLookup:
    query = normalize("NFKC", query)
    words = re.findall(r"[가-힣a-zA-Z0-9]{2,}", query.lower())
    terms = {
        stripped for word in words if word not in _QUESTION_WORDS
        if len(stripped := _PARTICLE.sub("", word)) >= 2 and stripped not in _QUESTION_WORDS
    }
    if not terms:
        return PolicyLookup([])
    root = Path(settings.rag_source_dir)
    try:
        with os.scandir(root):
            pass
    except OSError as exc:
        logger.warning("Policy source directory unavailable type=%s", type(exc).__name__)
        return PolicyLookup([], source_unavailable=True)

    vector = search_policy_vectors(query)
    excerpts = _relevant_excerpts(vector.excerpts, terms)
    remaining = _MAX_POLICY_SOURCES - len(excerpts)
    if not remaining:
        return PolicyLookup(excerpts, vector.vector_error, vector.source_unavailable)

    indexed_entries = {(excerpt.path, excerpt.entry) for excerpt in excerpts}
    indexed_revisions = {excerpt.path: excerpt.revision for excerpt in excerpts}
    indexed_text_files = {path for path in indexed_revisions if Path(path).suffix.lower() in (".txt", ".md")}
    fallback = _policy_files(root, indexed_text_files)
    candidates = [
        excerpt for excerpt in fallback.excerpts
        if (excerpt.path, excerpt.entry) not in indexed_entries
        and indexed_revisions.get(excerpt.path, excerpt.revision) == excerpt.revision
    ]
    excerpts.extend(_relevant_excerpts(candidates, terms)[:remaining])
    return PolicyLookup(excerpts, vector.vector_error, vector.source_unavailable or fallback.source_unavailable)


def policy_metadata(lookup: PolicyLookup) -> dict:
    sources = {
        (excerpt.path, excerpt.revision, excerpt.entry): {
            "path": excerpt.path, "title": excerpt.title, "version": excerpt.version,
            "revision": excerpt.revision, "entry": excerpt.entry,
        }
        for excerpt in lookup.excerpts
    }
    empty_status = "temporarily_unavailable" if lookup.vector_error or lookup.source_unavailable else "no_evidence"
    metadata = {"policy_status": "source_found" if sources else empty_status, "policy_sources": list(sources.values())}
    if lookup.vector_error:
        metadata["policy_vector_error"] = lookup.vector_error
    if lookup.source_unavailable:
        metadata["policy_source_unavailable"] = True
    return metadata


def empty_policy_message(lookup: PolicyLookup) -> str:
    return POLICY_SEARCH_UNAVAILABLE if lookup.vector_error or lookup.source_unavailable else NO_POLICY_EVIDENCE


def policy_answer(lookup: PolicyLookup) -> AiResponse:
    excerpts = lookup.excerpts
    answer = empty_policy_message(lookup)
    if excerpts:
        lines = [f"{excerpt.title}\n{excerpt.text}" for excerpt in excerpts]
        answer = "정책 문서에서 찾은 내용입니다.\n\n" + "\n\n".join(lines)
    return AiResponse(
        answer=answer,
        confidence=0.85 if excerpts else 0.0,
        metadata={**policy_metadata(lookup), "docs": len(excerpts)},
    )


def policy_tool_context(lookup: PolicyLookup) -> list[str]:
    return [f"{excerpt.title}\n{excerpt.text}" for excerpt in lookup.excerpts] or [
        empty_policy_message(lookup) + " 확인되지 않은 정책을 추정하지 마세요."
    ]


def _relevant_excerpts(documents: list[PolicyExcerpt], terms: set[str]) -> list[PolicyExcerpt]:
    ranked = []
    for document in documents:
        title = normalize("NFKC", document.title).lower().replace(" ", "")
        for chunk in _policy_sections(document.text):
            text = normalize("NFKC", chunk).lower().replace(" ", "")
            if all(term in title or term in text for term in terms):
                heading = text.split("\n", 1)[0]
                score = sum(2 * (term in title) + 2 * (term in heading) + (term in text) for term in terms)
                ranked.append((score, replace(document, text=chunk)))

    chosen: dict[tuple[str, int], PolicyExcerpt] = {}
    for _, document in sorted(ranked, key=lambda item: -item[0]):
        chosen.setdefault((document.path, document.entry), document)
        if len(chosen) == _MAX_POLICY_SOURCES:
            break
    return list(chosen.values())


def _policy_sections(text: str) -> list[str]:
    return [
        chunk
        for section in _SECTION_START.split(text)
        for chunk in chunk_policy_text(section, max_chars=1500)
    ]


def _policy_files(root: Path, excluded: set[str]) -> PolicyLookup:
    source_unavailable = False

    def record_error(error: OSError) -> None:
        nonlocal source_unavailable
        source_unavailable = True
        logger.warning("Policy source traversal failed type=%s", type(error).__name__)

    paths = []
    audiences = allowed_policy_audiences()
    for directory, subdirectories, files in os.walk(root, onerror=record_error):
        relative = Path(directory).relative_to(root)
        if not relative.parts:
            subdirectories[:] = [
                name for name in subdirectories if name.lower() not in ("tenant", "admin") or name.lower() in audiences
            ]
        paths.extend(relative / name for name in files)

    excerpts = []
    for path in sorted(paths):
        if path.as_posix() in excluded:
            continue
        result = read_policy_file(path, root)
        excerpts.extend(result.excerpts)
        source_unavailable |= result.source_unavailable
    return PolicyLookup(excerpts, source_unavailable=source_unavailable)
