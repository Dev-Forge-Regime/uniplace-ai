import re
from pathlib import Path

from app.config.settings import settings
from app.services.rag.policy_access import can_read_policy_file

_QUESTION_WORDS = {"궁금", "해요", "알려", "주세요", "싶어요", "있나요", "없나요", "뭐야", "뭔가요", "인가요", "인지"}
_PARTICLE = re.compile(r"(이|가|은|는|을|를|에|의|도|로|으로|에서|과|와|하고|이랑|란|이란)$")


def search_policy_files(query: str) -> list[str]:
    words = re.findall(r"[가-힣a-zA-Z]{2,}", query.lower())
    keywords = {_PARTICLE.sub("", word) for word in words} - _QUESTION_WORDS
    keywords = {word for word in keywords if len(word) >= 2}
    if not keywords:
        return []

    root = Path(settings.rag_source_dir)
    results = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() not in {".txt", ".md"}:
            continue
        try:
            if not path.is_file() or not can_read_policy_file(path, root):
                continue
            content = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        text = (path.stem + "\n" + content).lower().replace(" ", "")
        if any(word in text for word in keywords):
            results.append(content[:1500])
            if len(results) == 3:
                break
    return results
