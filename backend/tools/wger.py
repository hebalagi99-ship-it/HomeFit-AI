import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from unicodedata import normalize

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from .common import ToolResult, failure, get_json, success


EXERCISE_URL = "https://wger.de/api/v2/exerciseinfo/"
EXERCISE_PAGE_URL = "https://wger.de/ko/exercise/"
WGER_TIMEOUT = (3.05, 5.0)
ENGLISH_LANGUAGE_ID = 2
_search_snapshot: ContextVar[dict[int, dict] | None] = ContextVar("wger_search_snapshot", default=None)


@contextmanager
def reuse_search_details():
    """Reuse full exerciseinfo records within one role-based search pass."""
    token = _search_snapshot.set({})
    try:
        yield
    finally:
        _search_snapshot.reset(token)


def exercise_page_url(exercise_id: int, name: str | None = None) -> str:
    url = f"{EXERCISE_PAGE_URL}{exercise_id}/view"
    if not name:
        return url
    ascii_name = normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^\w\s-]", "", ascii_name.lower())
    slug = re.sub(r"[-\s]+", "-", cleaned).strip("-_")
    return f"{url}/{slug}" if slug else url


class SearchExercisesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str | None = Field(default=None, min_length=1, description="영어 운동명")
    category_id: int | None = Field(
        default=None, gt=0, strict=True, description="wger 운동 분류 ID. 하체는 9"
    )
    equipment_id: int | None = Field(
        default=None, gt=0, strict=True, description="wger 장비 ID. 덤벨은 3, 맨몸 태그는 7"
    )
    limit: int = Field(
        default=5, ge=1, le=5, strict=True, description="한 페이지의 최대 후보 수"
    )
    offset: int = Field(
        default=0, ge=0, strict=True, description="검색에서 건너뛸 후보 수"
    )


class ExerciseDetailsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exercise_id: int = Field(gt=0, strict=True, description="후보 검색에서 받은 운동 ID")


def _text(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def _english_translation(exercise: dict[str, Any]) -> dict[str, Any]:
    translations = exercise.get("translations")
    if isinstance(translations, list):
        for translation in translations:
            if (
                isinstance(translation, dict)
                and translation.get("language") == ENGLISH_LANGUAGE_ID
                and _text(translation.get("name"))
            ):
                return translation
    return {}


def _named_reference(value: object) -> dict[str, int | str] | None:
    if isinstance(value, dict):
        item_id = value.get("id")
        name = _text(value.get("name"))
        if type(item_id) is int and item_id > 0 and name is not None:
            return {"id": item_id, "name": name}
    return None


def _equipment(value: object) -> list[dict[str, int | str]] | None:
    if not isinstance(value, list) or not value:
        return None

    items = []
    for item in value:
        equipment = _named_reference(item)
        if equipment is None:
            return None
        items.append(equipment)
    return items


def _muscle_names(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None

    names = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        if name is not None:
            names.append(name)
    return names or None


def _description_license(
    exercise: dict[str, Any], translation: dict[str, Any]
) -> dict[str, Any] | None:
    license_id = translation.get("license")
    if type(license_id) is not int:
        return None

    exercise_license = exercise.get("license")
    if isinstance(exercise_license, dict) and exercise_license.get("id") == license_id:
        return {
            "id": license_id,
            "name": _text(exercise_license.get("short_name")),
            "url": _text(exercise_license.get("url")),
        }
    return {"id": license_id, "name": None, "url": None}


@tool(args_schema=SearchExercisesInput)
def search_exercises(
    query: str | None = None,
    category_id: int | None = None,
    equipment_id: int | None = None,
    limit: int = 5,
    offset: int = 0,
) -> ToolResult:
    """운동 요청에 맞는 후보가 필요할 때 이름·부위·장비로 wger를 검색한다."""
    params: dict[str, str | int | float] = {
        "language__code": "en",
        "limit": limit,
        "offset": offset,
    }
    if query is not None:
        params["name__exact"] = query
    if category_id is not None:
        params["category"] = category_id
    if equipment_id is not None:
        params["equipment"] = equipment_id

    response = get_json(EXERCISE_URL, timeout=WGER_TIMEOUT, params=params)
    if not response["ok"]:
        return response

    page = response["data"]
    total_count = page.get("count")
    results = page.get("results")
    if type(total_count) is not int or total_count < 0 or not isinstance(results, list):
        return failure("INVALID_RESPONSE", "wger 운동 목록을 읽을 수 없어요.")

    items = []
    for exercise in results:
        if not isinstance(exercise, dict):
            continue
        exercise_id = exercise.get("id")
        name = _text(_english_translation(exercise).get("name"))
        if type(exercise_id) is int and exercise_id > 0 and name is not None:
            items.append({"exercise_id": exercise_id, "name_en": name})
            snapshot = _search_snapshot.get()
            if (snapshot is not None and exercise.get("category") and "equipment" in exercise
                    and _text(_english_translation(exercise).get("description_source"))):
                snapshot[exercise_id] = exercise

    if results and not items:
        return failure("INVALID_RESPONSE", "wger 운동 후보의 이름이나 ID가 비어 있어요.")

    return success(
        {
            "items": items,
            "total_count": total_count,
            "next_offset": offset + limit if results and page.get("next") else None,
        }
    )


@tool(args_schema=ExerciseDetailsInput)
def get_exercise_details(exercise_id: int) -> ToolResult:
    """검색에서 얻은 운동 ID의 부위·장비·수행 설명이 필요할 때 조회한다."""
    snapshot = _search_snapshot.get()
    exercise = snapshot.get(exercise_id) if snapshot is not None else None
    if exercise is None:
        url = f"{EXERCISE_URL}{exercise_id}/"
        response = get_json(url, timeout=WGER_TIMEOUT)
        if not response["ok"]:
            return response
        exercise = response["data"]
    translation = _english_translation(exercise)
    name = _text(translation.get("name"))
    detail_id = exercise.get("id")
    if type(detail_id) is not int or detail_id != exercise_id or name is None:
        return failure("INVALID_RESPONSE", "wger 운동 상세의 이름이나 ID를 확인할 수 없어요.")

    return success(
        {
            "exercise_id": exercise_id,
            "name_en": name,
            "category": _named_reference(exercise.get("category")),
            "primary_muscles": _muscle_names(exercise.get("muscles")),
            "secondary_muscles": _muscle_names(exercise.get("muscles_secondary")),
            "equipment": _equipment(exercise.get("equipment")),
            "description_en": _text(translation.get("description_source")),
            "source_url": exercise_page_url(exercise_id, name),
            "author": _text(translation.get("license_author")),
            "license": _description_license(exercise, translation),
        }
    )
