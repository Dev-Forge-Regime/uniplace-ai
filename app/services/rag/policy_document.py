from dataclasses import dataclass
from typing import Literal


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
