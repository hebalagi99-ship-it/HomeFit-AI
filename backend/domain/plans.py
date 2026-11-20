import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from ..config import SEOUL
from ..tools.wger import EXERCISE_URL, exercise_page_url
from .strength import Role


LEGACY_WGER_DETAIL = re.compile(rf"{re.escape(EXERCISE_URL)}([1-9][0-9]*)/?")


def seoul_time(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=SEOUL)
    try:
        return value.astimezone(SEOUL)
    except OverflowError as error:
        raise ValueError("한국 시간으로 변환할 수 있는 시각을 입력하세요.") from error


class ChecklistItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exercise_id: int | None = Field(default=None, gt=0)
    name: str = Field(min_length=1, max_length=200)
    original_name: str | None = Field(default=None, max_length=200)
    instruction: str | None = Field(default=None, max_length=400)
    sets: int | None = Field(default=None, gt=0)
    work_seconds: int | None = Field(default=None, gt=0)
    rest_seconds: int | None = Field(default=None, ge=0)
    movement_role: Role | None = None
    equipment_ids: list[int] = Field(default_factory=list)
    source_url: str | None = None
    completed: bool = False

    @field_validator("source_url")
    @classmethod
    def link_to_exercise_page(cls, value: str | None, info: ValidationInfo) -> str | None:
        legacy = LEGACY_WGER_DETAIL.fullmatch(value or "")
        if not legacy:
            return value
        title = info.data.get("original_name")
        if not title and (name := info.data.get("name", "")).isascii():
            title = name
        return exercise_page_url(int(legacy[1]), title)


class PlanDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=120)
    kind: Literal["home", "running"]
    start_at: datetime | None = None
    duration_seconds: int = Field(gt=0, le=86400)
    details: dict[str, Any] = Field(default_factory=dict)
    checklist: list[ChecklistItem] = Field(min_length=1)

    @field_validator("start_at")
    @classmethod
    def normalize_start(cls, value: datetime | None) -> datetime | None:
        return seoul_time(value) if value is not None else None


class PlanPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1, max_length=120)
    start_at: datetime | None = None
    duration_seconds: int | None = Field(default=None, gt=0, le=86400)
    completed: dict[int, bool] = Field(default_factory=dict)

    @field_validator("start_at")
    @classmethod
    def normalize_start(cls, value: datetime | None) -> datetime | None:
        return seoul_time(value) if value is not None else None
