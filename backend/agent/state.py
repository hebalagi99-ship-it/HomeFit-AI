from typing import Any

from typing_extensions import TypedDict

from ..domain.home_preferences import HomePreferences
from ..domain.strength import Role


class HomeWorkoutState(TypedDict, total=False):
    message: str
    context: dict[str, Any]
    available_minutes: int | None
    home_preferences: HomePreferences
    category_id: int | None
    equipment_id: int | None
    owned: list[str]
    declared_equipment_ids: list[int]
    missing_equipment: bool
    search_adjustments: list[str]
    search_arguments: dict[str, Any]
    tool_plan: list[dict[str, Any]]
    next_searches: list[dict[str, Any]]
    remaining_ids: list[int]
    examined_ids: list[int]
    eligible_candidates: list[dict[str, Any]]
    replans: list[dict[str, Any]]
    api_error: str
    budget_exhausted: bool
    full_body: bool
    chair_confirmed: bool
    chair_fallback_search: dict[str, Any]
    strength_days: list[list[Role]]
    strength_anchor: Role | None
    strength_gears: list[int]
    strength_attempts: list[dict[str, Any]]
    strength_retry: list[dict[str, Any]]
    missing_strength_roles: list[Role]
    strength_plans: list[dict[str, Any] | None]
    candidates: list[dict[str, Any]]
    verified_candidates: list[dict[str, Any]]
    decisions: list[dict[str, Any]]
    workout_plan: dict[str, Any]
    status: str
    reply: str
    stages: list[str]
    tool_calls: list[dict[str, Any]]
    tool_run: Any
    model_calls: int
    token_usage: dict[str, int]
    result: dict[str, Any]
