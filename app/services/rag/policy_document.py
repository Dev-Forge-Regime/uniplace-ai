import json
from dataclasses import dataclass
from typing import Any, Literal


POLICY_SOURCE_SUFFIXES = {".md", ".txt", ".json", ".jsonl"}


@dataclass(frozen=True)
class PolicyExcerpt:
    text: str
    path: str
    title: str
    version: str


VectorError = Literal["timeout", "busy", "unavailable"]


@dataclass(frozen=True)
class PolicyLookup:
    excerpts: list[PolicyExcerpt]
    vector_error: VectorError | None = None


def structured_policy_rows(content: str, suffix: str) -> list[Any]:
    if suffix == ".jsonl":
        return [json.loads(line) for line in content.splitlines() if line.strip()]
    rows = json.loads(content)
    if isinstance(rows, dict):
        rows = rows.get("documents")
    return rows if isinstance(rows, list) else []


def policy_row_text(row: Any) -> str:
    if not isinstance(row, dict):
        return ""
    for key in ("text", "content", "chunk", "body"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def chunk_policy_text(text: str, *, max_chars: int) -> list[str]:
    chunks: list[str] = []
    buffer = ""
    for paragraph in (line.strip() for line in text.splitlines() if line.strip()):
        candidate = f"{buffer}\n{paragraph}" if buffer else paragraph
        if len(candidate) <= max_chars:
            buffer = candidate
            continue
        if buffer:
            chunks.append(buffer)
        if len(paragraph) <= max_chars:
            buffer = paragraph
            continue
        chunks.extend(paragraph[i:i + max_chars] for i in range(0, len(paragraph), max_chars))
        buffer = ""
    if buffer:
        chunks.append(buffer)
    return chunks
