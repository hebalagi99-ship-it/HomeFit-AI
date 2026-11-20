from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field

from ..agent.chat import ChatService
from ..config import SEOUL
from ..db import HomeFitDB, RecordConflict
from ..domain.plans import ChecklistItem, PlanDraft, PlanPatch, seoul_time
from .chat import ChatResponse, MealRecommendation, SessionId
from .dependencies import PROFILE_ID, get_db


router = APIRouter(prefix="/api/plans", tags=["주간 플래너"])


class ApplyPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: SessionId
    execution_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    proposal_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    start_at: datetime | None = None


class SavedExercise(ChecklistItem):
    id: int


class StoredWorkout(PlanDraft):
    id: int
    profile_id: str
    workout_date: date
    start_at: datetime | None
    end_at: datetime | None
    created_at: datetime
    updated_at: datetime
    checklist: list[SavedExercise]


class SavedPlan(StoredWorkout):
    schedule_status: Literal["confirmed"]
    start_at: datetime
    end_at: datetime


class UnscheduledPlan(StoredWorkout):
    schedule_status: Literal["draft"]
    start_at: None
    end_at: None


class PlanOverlap(BaseModel):
    id: int
    title: str
    start_at: datetime
    end_at: datetime


class PlanResult(BaseModel):
    plan: SavedPlan
    overlaps: list[PlanOverlap]


class DeletedSchedule(BaseModel):
    workouts: int
    meals: int


class PlanStartTime(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_at: datetime


class RunningDraftStart(PlanStartTime):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    session_id: SessionId
    title: str | None = Field(default=None, min_length=1, max_length=120)
    available_minutes: int | None = Field(default=None, ge=1, le=1440)


class RunningDraftResult(BaseModel):
    check: ChatResponse | None = None
    confirmation: PlanResult | None = None


class SaveMealPlan(PlanStartTime):
    recommendation_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class SavedMealPlan(BaseModel):
    id: int
    kind: Literal["meal"]
    title: str
    meal_date: date
    start_at: datetime | None
    created_at: datetime
    meal: MealRecommendation


def week_bounds(week: date | None) -> tuple[date, date]:
    anchor = week or datetime.now(SEOUL).date()
    try:
        first_day = anchor - timedelta(days=anchor.weekday())
        last_day = first_day + timedelta(days=6)
    except OverflowError as error:
        raise ValueError("조회할 주의 날짜 범위를 확인해 주세요.") from error
    return first_day, last_day


@router.get("", response_model=list[SavedPlan])
def list_plans(db: Annotated[HomeFitDB, Depends(get_db)], week: date | None = None):
    first_day, last_day = week_bounds(week)
    return db.list_plans(PROFILE_ID, first_day, last_day)


@router.post("", response_model=PlanResult)
def apply_plan(payload: ApplyPlanRequest, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.apply_proposal(
        PROFILE_ID, payload.session_id, payload.execution_id, start_at=payload.start_at,
        proposal_id=payload.proposal_id,
    )


@router.delete("/week", response_model=DeletedSchedule)
def delete_schedule_week(week: date, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.delete_schedule(PROFILE_ID, week=week_bounds(week))


@router.delete("/all", response_model=DeletedSchedule)
def delete_all_schedule(db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.delete_schedule(PROFILE_ID)


@router.get("/drafts", response_model=list[UnscheduledPlan])
def list_drafts(db: Annotated[HomeFitDB, Depends(get_db)], week: date | None = None):
    return db.list_plans(PROFILE_ID, *week_bounds(week), draft=True)


@router.get("/drafts/{plan_id}", response_model=UnscheduledPlan)
def get_draft(plan_id: int, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.get_plan(PROFILE_ID, plan_id, draft=True)


@router.patch("/drafts/{plan_id}", response_model=PlanResult)
def confirm_draft(plan_id: int, payload: PlanStartTime, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.confirm_draft(PROFILE_ID, plan_id, payload.start_at)


@router.post("/drafts/{plan_id}/running-start", response_model=RunningDraftResult)
@router.post("/{plan_id}/running-start", response_model=RunningDraftResult)
def check_running_start(plan_id: int, payload: RunningDraftStart, db: Annotated[HomeFitDB, Depends(get_db)]):
    plan = db.get_plan(PROFILE_ID, plan_id)
    start_at = seoul_time(payload.start_at)
    if plan["kind"] != "running":
        raise RecordConflict("날씨를 확인할 러닝 일정을 선택해 주세요.")
    if (plan["start_at"] and start_at == datetime.fromisoformat(plan["start_at"])
            and payload.title in (None, plan["title"]) and payload.available_minutes is None):
        return {"confirmation": db.confirm_draft(PROFILE_ID, plan_id, start_at)}
    changes = {"start_at": start_at.isoformat()}
    if payload.available_minutes is not None:
        changes["available_minutes"] = payload.available_minutes
    check = ChatService(db).run(
        PROFILE_ID, payload.session_id, "플래너에서 러닝 시작 시각을 정했어요.",
        running_changes=changes, target_plan_id=plan_id, running_title=payload.title,
    )
    confirmation = None
    if check["status"] == "proposed" and check["proposal"]:
        confirmation = db.apply_proposal(PROFILE_ID, payload.session_id, check["execution_id"])
    return {"check": check, "confirmation": confirmation}


@router.delete("/drafts/{plan_id}", status_code=204)
def delete_draft(plan_id: int, db: Annotated[HomeFitDB, Depends(get_db)]):
    db.delete_plan(PROFILE_ID, plan_id, draft=True)
    return Response(status_code=204)


@router.get("/meals", response_model=list[SavedMealPlan])
def list_meal_plans(db: Annotated[HomeFitDB, Depends(get_db)], week: date | None = None):
    return db.list_meal_plans(PROFILE_ID, *week_bounds(week))


@router.post("/meals", response_model=SavedMealPlan)
def save_meal_plan(payload: SaveMealPlan, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.save_meal_plan(PROFILE_ID, payload.recommendation_id, payload.start_at)


@router.get("/meals/{plan_id}", response_model=SavedMealPlan)
def get_meal_plan(plan_id: int, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.get_meal_plan(PROFILE_ID, plan_id)


@router.patch("/meals/{plan_id}", response_model=SavedMealPlan)
def update_meal_plan(plan_id: int, payload: PlanStartTime, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.update_meal_plan(PROFILE_ID, plan_id, payload.start_at)


@router.delete("/meals/{plan_id}", status_code=204)
def delete_meal_plan(plan_id: int, db: Annotated[HomeFitDB, Depends(get_db)]):
    db.delete_meal_plan(PROFILE_ID, plan_id)
    return Response(status_code=204)


@router.get("/{plan_id}", response_model=SavedPlan)
def get_plan(plan_id: int, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.get_plan(PROFILE_ID, plan_id, draft=False)


@router.patch("/{plan_id}", response_model=PlanResult)
def update_plan(plan_id: int, payload: PlanPatch, db: Annotated[HomeFitDB, Depends(get_db)]):
    return db.update_plan(PROFILE_ID, plan_id, payload)


@router.delete("/{plan_id}", status_code=204)
def delete_plan(plan_id: int, db: Annotated[HomeFitDB, Depends(get_db)]):
    db.delete_plan(PROFILE_ID, plan_id)
    return Response(status_code=204)
