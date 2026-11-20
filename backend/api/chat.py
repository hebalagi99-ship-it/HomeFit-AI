from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..agent.chat import ChatService
from ..agent.nutrition import NutritionRequest
from ..db import HomeFitDB
from ..domain.meals import MealStyle, NutritionUnit
from ..domain.plans import PlanDraft
from ..domain.schedule import ScheduleItem
from .dependencies import PROFILE_ID, get_db
from .logs import ExecutionEvent


router = APIRouter(prefix="/api/chat", tags=["AI 대화"])
SessionId = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")]
EquipmentId = Literal[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]
ProfileEquipmentId = Literal[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]


class RunningChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_at: datetime | None = None
    pace: str | None = Field(default=None, pattern=r"^[0-9]{1,3}:[0-5][0-9]$")
    available_minutes: int | None = Field(default=None, ge=1, le=1440)
    hard_limit_minutes: int | None = Field(default=None, ge=1, le=1440)
    weight_kg: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_rain_probability_pct: int | None = Field(default=None, ge=0, le=100)
    allow_indoor: bool | None = None
    indoor_equipment_id: EquipmentId | None = None


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    session_id: SessionId
    message: str = Field(default="", max_length=1000)
    running: RunningChanges | None = None
    nutrition: NutritionRequest | None = None
    target_plan_id: int | None = Field(default=None, gt=0)
    target_meal_plan_id: int | None = Field(default=None, gt=0)
    week_start: date | None = None
    default_date: date | None = None

    @model_validator(mode="after")
    def check_message_or_running(self):
        if self.target_meal_plan_id is not None and (
            not self.message or self.running is not None or self.nutrition is not None or self.target_plan_id is not None
        ):
            raise ValueError("선택한 식단을 바꿀 내용을 채팅에 입력해 주세요.")
        if self.nutrition is not None and (self.running is not None or self.target_plan_id is not None):
            raise ValueError("식단 요청과 운동 일정 요청을 각각 입력해 주세요.")
        if not self.message and self.running is None and self.nutrition is None and self.target_plan_id is None:
            raise ValueError("운동 요청이나 러닝 조건을 입력해 주세요.")
        return self


class ToolCall(BaseModel):
    name: str
    arguments: dict[str, Any]
    ok: bool
    elapsed_ms: int
    error_code: str | None = None


class Nutrients(BaseModel):
    energy_kcal: float | None
    carbohydrate_g: float | None
    protein_g: float | None
    fat_g: float | None


class FoodInfo(Nutrients):
    food_code: str
    food_name: str
    basis_amount: float | None
    basis_unit: NutritionUnit | None
    source: str
    source_url: str


class FoodPortion(BaseModel):
    amount: float
    unit: NutritionUnit


class CalculatedPortion(FoodPortion):
    food_code: str
    nutrients: Nutrients


class FoodLookup(BaseModel):
    items: list[FoodInfo]
    total_count: int
    requested_amount: FoodPortion | None
    calculation: CalculatedPortion | None


class MealItem(FoodPortion):
    name: str
    nutrients: Nutrients
    food: FoodInfo


class MealRecommendation(BaseModel):
    recommendation_id: str
    menu_id: str
    meal_style: MealStyle
    name: str
    primary_ingredient: str
    items: list[MealItem]
    totals: Nutrients
    reason: str
    steps: list[str] = Field(default_factory=list)
    applied_conditions: list[str] = Field(default_factory=list)
    recommended_at: datetime | None = None


class DailyMealEntry(BaseModel):
    slot: Literal["breakfast", "lunch", "dinner"]
    meal: MealRecommendation


class DailyMeals(BaseModel):
    entries: list[DailyMealEntry] = Field(min_length=2, max_length=3)
    date: date | None
    estimated_maintenance_kcal: int | None
    primary_condition: str | None = None
    totals: Nutrients


class WeeklyWorkout(BaseModel):
    schedule: ScheduleItem
    status: str
    message: str
    proposal_id: str | None = None
    proposal: PlanDraft | None = None
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    chair_retry_message: str | None = None
    rain_summary: dict[str, Any] | None = None
    weather_error: dict[str, str] | None = None
    weather_preview: str | None = None
    search_adjustments: list[str] = Field(default_factory=list)
    daily_meals: DailyMeals | None = None
    meal: MealRecommendation | None = None
    meal_message: str | None = None


class SavedWorkoutRef(BaseModel):
    id: int
    kind: Literal["home", "running"]
    workout_date: date
    start_at: datetime | None
    schedule_status: Literal["confirmed", "draft"]
    proposal_id: str | None = None
    overlaps: list[dict[str, Any]] = Field(default_factory=list)


class SavedMealRef(BaseModel):
    id: int
    kind: Literal["meal"]
    recommendation_id: str
    meal_date: date
    start_at: datetime | None
    occupied: bool


class ChatResponse(BaseModel):
    status: str
    message: str
    session_id: str
    execution_id: str
    events: list[ExecutionEvent]
    proposal: PlanDraft | None = None
    changed_conditions: dict[str, Any] = Field(default_factory=dict)
    memory_warning: str | None = None
    conditions: dict[str, Any] | None = None
    decisions: list[dict[str, Any]] = Field(default_factory=list)
    stages: list[str] = Field(default_factory=list)
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_plan: list[dict[str, Any]] = Field(default_factory=list)
    search_adjustments: list[str] = Field(default_factory=list)
    model_calls: int | None = None
    token_usage: dict[str, int] = Field(default_factory=dict)
    reason: str | None = None
    start_at: datetime | None = None
    estimate: dict[str, Any] | None = None
    target_distance_m: int | None = None
    needs_running_course: bool = False
    weather_condition: str | None = None
    weather: dict[str, Any] | None = None
    weather_error: dict[str, str] | None = None
    weather_preview: str | None = None
    rain_summary: dict[str, Any] | None = None
    replans: list[dict[str, Any]] = Field(default_factory=list)
    schedule_items: list[ScheduleItem] = Field(default_factory=list)
    weekly_items: list[WeeklyWorkout] = Field(default_factory=list)
    revision_items: list[str] = Field(default_factory=list)
    saved_plans: list[SavedWorkoutRef] = Field(default_factory=list)
    draft_plans: list[SavedWorkoutRef] = Field(default_factory=list)
    saved_meals: list[SavedMealRef] = Field(default_factory=list)
    target_plan_id: int | None = None
    food_lookup: FoodLookup | None = None
    meal: MealRecommendation | None = None
    meal_day: date | None = None
    daily_meals: DailyMeals | None = None
    meal_notice: str | None = None


@router.post("", response_model=ChatResponse)
def chat(payload: ChatRequest, db: Annotated[HomeFitDB, Depends(get_db)]):
    return ChatService(db).run(
        PROFILE_ID,
        payload.session_id,
        payload.message,
        running_changes=payload.running.model_dump(mode="json", exclude_unset=True) if payload.running else None,
        target_plan_id=payload.target_plan_id,
        week_start=payload.week_start,
        nutrition=payload.nutrition,
        default_date=payload.default_date,
        target_meal_plan_id=payload.target_meal_plan_id,
    )
