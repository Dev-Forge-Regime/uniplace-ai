import hashlib
import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.config.settings import settings
from app.services.rag.policy_access import can_read_policy_file


POLICY_SOURCE_SUFFIXES = {".md", ".txt", ".json", ".jsonl"}
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PolicyExcerpt:
    text: str
    path: str
    title: str
    version: str
    revision: str
    entry: int


VectorError = Literal["timeout", "busy", "unavailable"]


@dataclass(frozen=True)
class PolicyLookup:
    excerpts: list[PolicyExcerpt]
    vector_error: VectorError | None = None
    source_unavailable: bool = False

    def merge(self, other: "PolicyLookup") -> "PolicyLookup":
        return PolicyLookup(
            self.excerpts + other.excerpts,
            self.vector_error or other.vector_error,
            self.source_unavailable or other.source_unavailable,
        )


def is_source_file(path: Path) -> bool:
    """Exclude the live manifest and its aliases from both indexing and retrieval."""
    candidate = path.lstat()
    if not stat.S_ISREG(candidate.st_mode):
        return False
    try:
        manifest = os.stat(settings.rag_manifest_path)
    except FileNotFoundError:
        # The initial source scan runs before the first manifest is written.
        return True
    return not os.path.samestat(candidate, manifest)


def read_policy_file(relative: Path, root: Path) -> PolicyLookup:
    path = root / relative
    suffix = path.suffix.lower()
    if relative.is_absolute() or suffix not in POLICY_SOURCE_SUFFIXES or not can_read_policy_file(path, root):
        return PolicyLookup([])
    try:
        if not is_source_file(path):
            return PolicyLookup([])
        raw = path.read_bytes()
        content = raw.decode("utf-8")
        rows = [{"text": content}] if suffix in {".txt", ".md"} else structured_policy_rows(content, suffix)
    except FileNotFoundError:
        return PolicyLookup([])
    except OSError as exc:
        logger.warning("Policy source read failed type=%s", type(exc).__name__)
        return PolicyLookup([], source_unavailable=True)
    except (RuntimeError, ValueError):
        return PolicyLookup([])
    revision = hashlib.sha256(raw).hexdigest()
    return PolicyLookup([
        PolicyExcerpt(text=text, path=relative.as_posix(), title=str(row.get("title") or path.stem),
                      version=str(row.get("version") or revision[:12]), revision=revision, entry=entry)
        for entry, row in enumerate(rows) if (text := policy_row_text(row))
    ])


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
