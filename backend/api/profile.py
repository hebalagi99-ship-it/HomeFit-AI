from datetime import datetime
from os import getenv
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, computed_field

from ..agent.running import RunningCourse, resolve_running_course
from ..db import HomeFitDB, RecordConflict
from ..domain.meals import ActivityLevel, NutritionSex, estimated_maintenance_kcal
from ..domain.running import RunningPace
from ..tools.common import ToolResult, invoke_tool
from ..tools.kakao import Coordinates, WalkRouteMode, search_places
from .chat import ProfileEquipmentId
from .dependencies import PROFILE_ID, get_db


router = APIRouter(prefix="/api", tags=["프로필과 러닝 코스"])
PREVIEW_LIMIT = 32


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    goal: str = Field(default="", max_length=100)
    level: Literal["beginner", "intermediate", "advanced"] = "beginner"
    equipment_ids: list[ProfileEquipmentId] = Field(default_factory=list, max_length=13)
    excluded_exercises: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=20)
    workout_days: list[Literal[0, 1, 2, 3, 4, 5, 6]] = Field(default_factory=list, max_length=7)
    available_minutes: int | None = Field(default=None, ge=1, le=1440)
    running_pace: RunningPace | None = None
    max_rain_probability_pct: int | None = Field(default=None, ge=0, le=100)
    allow_indoor: bool = False
    weight_kg: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    height_cm: float | None = Field(default=None, ge=90, le=250, allow_inf_nan=False)
    age_years: int | None = Field(default=None, ge=19, le=120)
    nutrition_sex: NutritionSex | None = None
    activity_level: ActivityLevel | None = None
    meal_style: str = Field(default="", max_length=100)
    excluded_foods: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=20)


class Profile(ProfileUpdate):
    id: str
    excluded_exercise_names: dict[str, str] = Field(default_factory=dict)

    @computed_field
    @property
    def estimated_maintenance_kcal(self) -> int | None:
        return estimated_maintenance_kcal({
            "weight_kg": self.weight_kg, "height_cm": self.height_cm, "age_years": self.age_years,
            "nutrition_sex": self.nutrition_sex, "activity_level": self.activity_level,
        })


class ExcludedExercise(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class NamedPoint(Coordinates):
    name: str = Field(min_length=1, max_length=100)


class CourseSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    start: NamedPoint
    turnaround: NamedPoint
    waypoint: NamedPoint | None = None
    route_mode: WalkRouteMode | None = None


class SaveCourse(CourseSelection):
    name: str = Field(min_length=1, max_length=100)


class ApplyCoursePreview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    preview_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class CourseDetails(RunningCourse):
    start_name: str | None = None
    turnaround_name: str | None = None
    waypoint_name: str | None = None


class StoredCourse(BaseModel):
    name: str
    course: CourseDetails
    updated_at: datetime


class CoursePreview(BaseModel):
    preview_id: str
    course: CourseDetails


class CourseMapConfig(BaseModel):
    javascript_key: str | None


class Place(Coordinates):
    place_id: str
    name: str
    address: str | None
    map_url: str | None


class PlaceSearch(BaseModel):
    items: list[Place]
    total_count: int


def tool_data(result: ToolResult) -> dict:
    if result["ok"]:
        return result["data"]
    error = result["error"]
    status = {
        "AUTH_ERROR": 503, "TIMEOUT": 504, "RATE_LIMITED": 429,
        "INVALID_INPUT": 422, "NO_ROUTE": 422,
    }.get(error["code"], 502)
    raise HTTPException(status_code=status, detail=error)


def get_selected_course(payload: CourseSelection) -> dict:
    options = {}
    if payload.waypoint is not None:
        options["waypoint"] = payload.waypoint.model_dump(exclude={"name"})
    if payload.route_mode is not None:
        options["route_mode"] = payload.route_mode
    result = resolve_running_course(
        payload.start.model_dump(exclude={"name"}),
        payload.turnaround.model_dump(exclude={"name"}),
        **options,
    )
    return {
        **tool_data(result),
        "start_name": payload.start.name,
        "turnaround_name": payload.turnaround.name,
        "waypoint_name": payload.waypoint.name if payload.waypoint else None,
    }


@router.get("/profile", response_model=Profile)
def get_profile(db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.get_profile(PROFILE_ID)


@router.put("/profile", response_model=Profile)
def update_profile(payload: ProfileUpdate, db: Annotated[HomeFitDB, Depends(get_db)]):
    changes = payload.model_dump(mode="json", exclude_unset=True)
    return db.update_profile(PROFILE_ID, changes)


@router.put("/profile/excluded-exercises/{exercise_id}", response_model=Profile)
def exclude_exercise(exercise_id: int, payload: ExcludedExercise, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.set_exercise_exclusion(PROFILE_ID, exercise_id, name=payload.name)


@router.delete("/profile/excluded-exercises", response_model=Profile)
def remove_excluded_exercise(value: Annotated[str, Query(min_length=1, max_length=100)], db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.set_exercise_exclusion(PROFILE_ID, value)


@router.get("/places", response_model=PlaceSearch)
def find_places(
    query: Annotated[str, Query(min_length=1, max_length=100)],
    region: Annotated[str | None, Query(max_length=100)] = None,
):
    return tool_data(invoke_tool(search_places, {"query": query, "region": region}))


@router.get("/running-course", response_model=StoredCourse | None)
def get_running_course(db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.get_course(PROFILE_ID)


@router.get("/running-course/map-config", response_model=CourseMapConfig)
def get_course_map_config(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"javascript_key": getenv("KAKAO_JAVASCRIPT_KEY", "").strip() or None}


@router.post("/running-course/preview", response_model=CoursePreview)
def preview_running_course(payload: CourseSelection, request: Request):
    course = get_selected_course(payload)
    preview_id = uuid4().hex
    previews = request.app.state.course_previews
    with request.app.state.course_preview_lock:
        if len(previews) >= PREVIEW_LIMIT:
            previews.pop(next(iter(previews)))
        previews[preview_id] = course
    return {"preview_id": preview_id, "course": course}


@router.put("/running-course", response_model=StoredCourse)
def save_running_course(
    payload: ApplyCoursePreview | SaveCourse, request: Request, db: Annotated[HomeFitDB, Depends(get_db)],
):
    if isinstance(payload, ApplyCoursePreview):
        with request.app.state.course_preview_lock:
            course = request.app.state.course_previews.get(payload.preview_id)
        if course is None:
            raise RecordConflict("미리보기를 다시 조회한 뒤 저장해 주세요.")
    else:
        course = get_selected_course(payload)
    return db.save_course(PROFILE_ID, payload.name, course)
