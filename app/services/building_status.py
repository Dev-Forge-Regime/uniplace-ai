"""Summarize Spring-authorized counts without looking up a building or sending data to a model."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


_STATUS_LABELS = {
    "CONTRACT_READ": ("계약", {
        "requested": "신청", "approved": "승인", "active": "진행 중", "ended": "종료", "cancelled": "취소",
    }),
    "INSPECTION_READ": ("점검", {
        "issue_detected": "문제 감지", "analysis_failed": "분석 실패", "analysis_pending": "분석 대기",
        "analysis_running": "분석 중", "analysis_cancelled": "분석 취소",
        "no_change": "변화 없음", "completed": "완료",
    }),
}


class BuildingStatusCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["CONTRACT_READ", "INSPECTION_READ"]
    counts: dict[str, Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]]

    @model_validator(mode="after")
    def validate_statuses(self) -> "BuildingStatusCounts":
        _, labels = _STATUS_LABELS[self.scope]
        if self.counts.keys() - labels.keys():
            raise ValueError("Unknown status for this scope")
        return self

    def summary(self) -> str:
        subject, labels = _STATUS_LABELS[self.scope]
        total = sum(self.counts.values())
        if not total:
            return f"이 건물에 조회할 {subject} 기록이 없습니다."
        breakdown = ", ".join(
            f"{label} {self.counts[key]:,}건" for key, label in labels.items() if self.counts.get(key)
        )
        return f"{subject} 총 {total:,}건입니다. {breakdown}입니다."
