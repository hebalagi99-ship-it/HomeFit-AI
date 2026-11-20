from datetime import date, datetime, time, timedelta
from typing import Any

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from typing_extensions import TypedDict

from ..domain.running import RunningPace, pace_in_seconds, running_estimate
from ..domain.workouts import BODYWEIGHT_ID, EQUIPMENT_IDS, check_equipment, timed_checklist
from ..tools.common import ToolResult, failure, invoke_tool, success
from ..tools.kakao import Coordinates, WalkingRouteInput, WalkRouteMode, get_walking_route
from ..tools.weather import SEOUL, get_weather
from ..tools.wger import get_exercise_details, search_exercises
from .events import emit, trace_node
from .tool_run import ToolRun, record_tool_plan, tool_step


MAX_REPLANS = 3
DETAIL_LIMIT = 3
RUNNING_NOTE = "운동 계획과 소모량은 참고용이며 전문가의 개별 조언을 대신하지 않아요."
RAIN_PROBABILITY_LIMIT = 60
RAIN_HOURLY_LIMIT_MM = 1.0
WET_GROUND_LIMIT_MM = 10.0
HOUR = timedelta(hours=1)


class CourseLeg(BaseModel):
    distance_m: int = Field(gt=0)
    walking_time_seconds: int | None = Field(default=None, ge=0)
    map_url: str | None = None
    guidance: list[str] = Field(default_factory=list)
    path_points: list[tuple[float, float]] = Field(default_factory=list)


class RunningCourse(BaseModel):
    start: Coordinates
    turnaround: Coordinates
    outward: CourseLeg
    returning: CourseLeg
    waypoint: Coordinates | None = None
    route_mode: WalkRouteMode | None = None

    @model_validator(mode="after")
    def check_distinct_points(self) -> "RunningCourse":
        if self.start == self.turnaround:
            raise ValueError("출발점과 반환점은 서로 달라야 해요.")
        if self.waypoint in (self.start, self.turnaround):
            raise ValueError("경유지는 출발점과 반환점 사이의 다른 지점으로 선택해 주세요.")
        return self


class RunningPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pace: RunningPace
    available_minutes: int = Field(gt=0, strict=True)
    hard_limit_minutes: int | None = Field(default=None, gt=0, strict=True)
    weight_kg: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_rain_probability_pct: int | None = Field(default=None, ge=0, le=100)
    allow_indoor: bool = False
    indoor_if_rain: bool = False
    indoor_equipment_id: int | None = Field(default=None, strict=True)

    def target_distance_m(self) -> int:
        minutes = min(self.available_minutes, self.hard_limit_minutes or self.available_minutes)
        return round(minutes * 60_000 / pace_in_seconds(self.pace))


class RunningConditions(RunningPreferences):
    course: RunningCourse

    def estimate(self) -> dict[str, Any]:
        return running_estimate(
            self.course.outward.distance_m + self.course.returning.distance_m,
            pace_in_seconds(self.pace), self.available_minutes, self.weight_kg,
            hard_limit_minutes=self.hard_limit_minutes,
        )


class RunningRequest(RunningConditions):
    start_at: datetime

    @field_validator("start_at")
    @classmethod
    def use_seoul_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=SEOUL)
        try:
            return value.astimezone(SEOUL)
        except OverflowError as error:
            raise ValueError("한국 시간으로 변환할 수 있는 시각을 입력하세요.") from error


class RunningState(TypedDict, total=False):
    request: RunningRequest
    estimate: dict[str, Any]
    weather: dict[str, Any] | None
    weather_error: dict[str, str]
    weather_condition: str
    rain_summary: dict[str, Any]
    tool_plan: list[dict[str, Any]]
    workout_end_at: datetime | None
    replans: list[dict[str, Any]]
    examined_ids: list[int]
    next_offset: int | None
    alternative: dict[str, Any]
    status: str
    reason: str
    message: str
    result: dict[str, Any]


def resolve_running_course(
    start: dict, turnaround: dict, *, waypoint: dict | None = None, route_mode: WalkRouteMode | None = None,
) -> ToolResult:
    """Resolve the outward and return routes through the selected points."""
    try:
        points = WalkingRouteInput(start=start, end=turnaround, waypoint=waypoint, route_mode=route_mode)
    except ValidationError:
        return failure("INVALID_INPUT", "출발점·반환점·경유지를 서로 다른 위치로 선택해 주세요.")

    tools = ToolRun(invoke=invoke_tool)
    start = points.start.model_dump()
    end = points.end.model_dump()
    options = points.model_dump(exclude={"start", "end"}, exclude_none=True)
    outward = tools.call(get_walking_route, {"start": start, "end": end, **options})
    if not outward["ok"]:
        return outward
    returning = tools.call(get_walking_route, {"start": end, "end": start, **options})
    if not returning["ok"]:
        return returning
    return success(
        {"start": start, "turnaround": end, "outward": outward["data"], "returning": returning["data"], **options}
    )


def _weather_decision(forecast: dict[str, Any], start: datetime, end: datetime) -> tuple[str, str, dict]:
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [(datetime.fromisoformat(row["precipitation_start_at"]), datetime.fromisoformat(row["at"]), row)
            for row in forecast["hourly"]]
    active = [row for left, right, row in rows if right > start and left < end]
    before = [row for left, right, row in rows if right > start - HOUR and left < start and right <= start]
    after = [row for left, right, row in rows if right > end and left < end + HOUR and left >= end]
    day_amounts = [row["precipitation_mm"] for left, right, row in rows
                   if midnight <= left < right <= start and row.get("precipitation_mm") is not None]
    expected_day_hours = (start - midnight) // HOUR

    def peak(bucket, key):
        return max((row[key] for row in bucket if row.get(key) is not None), default=None)

    probabilities = {"before": peak(before, "precipitation_probability_pct"),
                     "during": peak(active, "precipitation_probability_pct"),
                     "after": peak(after, "precipitation_probability_pct")}
    accumulated = round(sum(day_amounts), 2)
    expected_active_hours = ((end - start.replace(minute=0, second=0, microsecond=0)) + HOUR - timedelta(microseconds=1)) // HOUR
    covered_active_hours = sum(row.get("precipitation_probability_pct") is not None for row in active)
    summary = {
        "window_start": (start - HOUR).isoformat(), "window_end": (end + HOUR).isoformat(),
        "probabilities": probabilities, "prior_rain_mm": accumulated if day_amounts or not expected_day_hours else None,
        "prior_hours_checked": len(day_amounts), "prior_hours_expected": expected_day_hours,
        "outside_coverage_complete": forecast["coverage_complete"] and bool(before) and bool(after),
        "after_only_risk": (probabilities["after"] or 0) >= RAIN_PROBABILITY_LIMIT
        and max(probabilities["during"] or 0, probabilities["before"] or 0) < RAIN_PROBABILITY_LIMIT,
        "wet_ground_risk": accumulated >= WET_GROUND_LIMIT_MM,
    }
    during_rain = peak(active, "precipitation_mm") or 0
    if (probabilities["during"] or 0) >= RAIN_PROBABILITY_LIMIT or during_rain >= RAIN_HOURLY_LIMIT_MM:
        return "exceeded", "운동 시간대에 강수가 예상돼요.", summary
    if summary["wet_ground_risk"]:
        return "exceeded", f"운동 전 누적 강수량이 확인 범위에서 {accumulated:g}mm로, 젖은 노면이나 물웅덩이가 남아 있을 수 있어요.", summary
    if not active or covered_active_hours < expected_active_hours:
        return "unknown", "운동 시간 전체의 강수확률을 확인하지 못했어요.", summary
    reason = "운동 시간에 강수 위험이 높게 나타나지 않았어요."
    if summary["after_only_risk"]:
        reason += " 운동이 끝난 뒤 시간대에는 비가 올 가능성이 높아요."
    elif (probabilities["before"] or 0) >= RAIN_PROBABILITY_LIMIT:
        reason += " 운동 전 강수 가능성이 높으니 출발할 때 노면을 확인해 주세요."
    return "met", reason, summary


def _build_running_graph(tools: ToolRun):
    def plan(state: RunningState) -> RunningState:
        request = state["request"]
        estimate = request.estimate()
        try:
            end = request.start_at + timedelta(seconds=estimate["expected_moving_seconds"])
            midnight = request.start_at.replace(hour=0, minute=0, second=0, microsecond=0)
            forecast = {**request.course.start.model_dump(), "start_at": min(midnight, request.start_at - HOUR).isoformat(),
                        "end_at": (end + HOUR).isoformat()}
        except OverflowError:
            end, forecast = None, {}
        steps = [tool_step("get_weather", forecast, when="허용 시간 안에 코스를 완주할 수 있을 때")]
        if request.allow_indoor:
            fallback_when = ("강수나 젖은 노면으로 실내 대안이 필요할 때" if request.indoor_if_rain
                             else "강수·노면 위험 또는 시간 초과로 실내 대안이 필요할 때")
            steps += [tool_step("search_exercises", {"equipment_id": request.indoor_equipment_id},
                               when=fallback_when),
                      tool_step("get_exercise_details", {"exercise_id": "검색 결과의 미검증 ID"}, after=["search_exercises"],
                                when="확인할 실내 후보가 있을 때")]
        return {"estimate": estimate, "tool_plan": record_tool_plan(steps), "workout_end_at": end}

    def evaluate(state: RunningState) -> RunningState:
        request = state["request"]
        estimate = state["estimate"]
        updates: RunningState = {"estimate": estimate, "weather": None, "replans": []}
        if not estimate["fits_time_limit"]:
            return {
                **updates,
                "status": "replan_required",
                "reason": "예상 이동 시간이 허용 시간을 초과해요.",
            }

        end = state["workout_end_at"]
        if end is None:
            return {**updates, "status": "invalid_input", "reason": "운동 시각을 확인해 주세요."}
        forecast = tools.call(get_weather, state["tool_plan"][0]["arguments"])
        if not forecast["ok"]:
            return {
                **updates,
                "status": "weather_unknown",
                "weather_condition": "unknown",
                "weather_error": forecast["error"],
                "reason": "날씨 조건을 확인하지 못했어요.",
            }
        condition, reason, rain_summary = _weather_decision(forecast["data"], request.start_at, end)
        status = {
            "exceeded": "replan_required",
            "unknown": "weather_unknown",
        }.get(condition, "proposed")
        return {
            **updates, "weather": forecast["data"], "weather_condition": condition,
            "reason": reason, "status": status, "rain_summary": rain_summary,
        }

    def replan(state: RunningState) -> RunningState:
        request = state["request"]
        equipment_id = request.indoor_equipment_id
        attempt = len(state["replans"]) + 1
        emit("REPLAN_TRIGGERED", {"attempt": attempt, "reason": state["reason"]})
        if equipment_id not in EQUIPMENT_IDS and equipment_id != BODYWEIGHT_ID:
            return {"status": "needs_clarification", "message": "실내에서 쓸 장비나 맨몸 운동 여부를 알려 주세요."}

        replans = state["replans"].copy()
        examined = set(state.get("examined_ids", []))
        arguments = {"equipment_id": equipment_id}
        if attempt == 1:
            arguments["category_id"] = 9
        if attempt > 2:
            arguments["offset"] = state["next_offset"]

        search = tools.call(search_exercises, arguments)
        entry = {"attempt": attempt, "search_arguments": arguments, "exercise_ids": []}
        replans.append(entry)
        if not search["ok"]:
            entry["error_code"] = search["error"]["code"]
            return {
                "replans": replans,
                "status": "unavailable",
                "message": search["error"]["message"],
            }

        candidates = []
        owned = {EQUIPMENT_IDS[equipment_id]} if equipment_id in EQUIPMENT_IDS else set()
        unique_ids = dict.fromkeys(
            item["exercise_id"] for item in search["data"]["items"]
        )
        fresh = [exercise_id for exercise_id in unique_ids if exercise_id not in examined]
        for exercise_id in fresh[:DETAIL_LIMIT]:
            if not tools.time_remaining:
                break
            examined.add(exercise_id)
            entry["exercise_ids"].append(exercise_id)
            detail = tools.call(get_exercise_details, {"exercise_id": exercise_id})
            if detail["ok"]:
                status, reason = check_equipment(detail["data"], owned)
                emit("DECISION_MADE", {
                    "by": "rules", "exercise_id": exercise_id, "decision": status, "reason": reason,
                })
                if status == "eligible":
                    candidates.append(detail["data"])

        updates: RunningState = {"replans": replans, "examined_ids": sorted(examined)}
        alternative = timed_checklist(candidates, request.available_minutes)
        if alternative is not None:
            return {
                **updates, "status": "replanned",
                "alternative": {"start_at": request.start_at.isoformat(), **alternative},
            }

        next_offset = search["data"].get("next_offset")
        if (
            attempt < MAX_REPLANS
            and tools.time_remaining
            and (attempt == 1 or next_offset is not None)
        ):
            return {**updates, "status": "replan_required", "next_offset": next_offset}
        return {
            **updates, "status": "unavailable",
            "message": f"실내 대안을 {attempt}번 탐색했지만 장비와 시간 조건에 맞는 운동을 확인하지 못했어요.",
        }

    def respond(state: RunningState) -> RunningState:
        status = state["status"]
        emit("DECISION_MADE", {"by": "rules", "decision": status, "reason": state["reason"]})
        message = state.get("message") or state["reason"]
        if status == "replanned":
            message += " 같은 시각과 가용 시간으로 실내 대안을 준비했어요."
        return {
            "result": {
                "status": status,
                "message": f"{message} {RUNNING_NOTE}",
                "reason": state["reason"],
                "start_at": state["request"].start_at.isoformat(),
                "estimate": state["estimate"],
                "weather_condition": state.get("weather_condition"),
                "weather": state["weather"],
                "weather_error": state.get("weather_error"),
                "rain_summary": state.get("rain_summary"),
                "alternative": state.get("alternative"),
                "replans": state["replans"],
                "search_adjustments": [
                    "하체 후보만으로 실내 대안을 구성하기 어려워 부위 제한을 풀고 다시 조회했어요. 사용할 장비와 가용 시간은 유지했어요."
                ] if len(state["replans"]) > 1 else [],
                "tool_calls": tools.trace,
                "tool_plan": state["tool_plan"],
                "model_calls": 0,
            }
        }

    def next_step(state: RunningState) -> str:
        request = state["request"]
        if (state["status"] == "replan_required" and request.allow_indoor
                and (not request.indoor_if_rain or state.get("weather_condition") == "exceeded")):
            return "replan"
        return "respond"

    graph = StateGraph(RunningState)
    graph.add_node("plan", trace_node("plan", plan))
    graph.add_node("evaluate", trace_node("evaluate", evaluate))
    graph.add_node("replan", trace_node("replan", replan))
    graph.add_node("respond", trace_node("respond", respond))
    graph.add_edge(START, "plan")
    graph.add_edge("plan", "evaluate")
    destinations = {"replan": "replan", "respond": "respond"}
    graph.add_conditional_edges("evaluate", next_step, destinations)
    graph.add_conditional_edges("replan", next_step, destinations)
    graph.add_edge("respond", END)
    return graph.compile()


def evening_rain_preview(course: RunningCourse, day: date) -> dict:
    start = datetime.combine(day, time(18), SEOUL)
    end = datetime.combine(day, time(22), SEOUL)
    tools = ToolRun.for_request(invoke_tool)
    args = {**course.start.model_dump(), "start_at": start.isoformat(), "end_at": end.isoformat()}
    steps = record_tool_plan([tool_step("get_weather", args, when="시각 미정 러닝의 저녁 참고 예보가 필요할 때")])
    forecast = tools.call(get_weather, args)
    probabilities = []
    if forecast["ok"]:
        probabilities = [
            row["precipitation_probability_pct"] for row in forecast["data"]["hourly"]
            if row.get("precipitation_probability_pct") is not None
            and start < datetime.fromisoformat(row["at"]) <= end
        ]
    preview = "저녁 참고 예보(18:00~22:00)는 현재 확인하지 못했어요."
    if probabilities:
        preview = f"저녁 참고 예보(18:00~22:00)에서 확인한 최고 강수확률은 {max(probabilities):g}%예요."
        if len(probabilities) < 4:
            preview += " 일부 시간대의 예보는 비어 있어요."
    return {"weather_preview": preview, "tool_plan": steps, "tool_calls": tools.trace}


def run_running_workout(request: dict[str, Any]) -> dict[str, Any]:
    """Check a user-selected course and, if permitted, propose an indoor alternative."""
    try:
        inputs = RunningRequest.model_validate(request)
    except ValidationError:
        return {
            "status": "invalid_input",
            "message": "코스, 운동 시각, 가용 시간과 페이스 입력을 확인해 주세요.",
        }
    tools = ToolRun.for_request(invoke_tool)
    return _build_running_graph(tools).invoke({"request": inputs})["result"]
