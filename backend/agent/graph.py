import json
import re
from itertools import zip_longest
from os import getenv
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import load_environment
from ..domain.home_preferences import home_preferences
from ..domain.strength import (
    IMPACT, StrengthProgram, StrengthSelection, cardio_option, day_roles, knee_movement_role, movement_role,
    strength_checklists, strength_focus, strength_searches,
)
from ..domain.time_words import requested_minutes, requested_time_limit
from ..domain.workouts import (
    BODYWEIGHT_ID,
    CHAIR_ID,
    DESCRIPTION_EQUIPMENT,
    EQUIPMENT_IDS,
    EQUIPMENT_LABELS,
    HANGUL,
    check_equipment,
    chair_for_seating,
    declared_gear,
    equipment_excerpt,
    equipment_label,
    home_checklist,
    korean_exercise_name,
)
from ..tools.common import invoke_tool
from ..tools.wger import SearchExercisesInput, get_exercise_details, reuse_search_details, search_exercises
from .events import emit, trace_node
from .state import HomeWorkoutState
from .tool_run import ToolRun, record_tool_plan, tool_step


DETAIL_LIMIT = 3
MULTI_EQUIPMENT_DETAIL_LIMIT = 7
MAX_REPLANS = 3
EXPERT_NOTE = "이 운동 안내는 전문가의 개별 조언을 대신하지 않아요."
CHAIR_INSTRUCTION = "평평한 바닥에서 흔들림 없고 미끄러지지 않는 의자에 앉아서 하세요. 등이나 몸을 의자에 기대지 마세요."
HOME_ROUTINE_REQUEST = re.compile(r"운동|홈트|근력|스트레칭")
ROUTINE_ACTION = re.compile(r"추천|루틴|체크리스트|짜\s*줘|만들어\s*줘")

PLANNING_INSTRUCTIONS = """HomeFit AI의 홈트 요청을 분석한다.
- 조건의 strength_focus가 주어진 근력 루틴은 StrengthProgram을 선택한다. 날짜가 주어지면 배열의 0번부터
  각 날짜에 한 번씩 day_index와 역할을 배치한다. 날짜가 없으면 day_index 0을 사용한다.
  전신 또는 부위가 생략된 근력 루틴은 하체 한 가지(squat, hinge, lunge), push, pull, core로 구성한다.
  하체 요청은 squat, hinge, lunge, 상체 요청은 push, pull에 집중한다.
  날짜마다 하체 움직임과 보조 동작을 바꾸고, 비교할 대표 동작은 공통 역할 하나만 anchor_role로 둔다.
  home_preferences의 제외 조건과 강도 선호를 읽는다. 유산소 시간과 무릎 부담 제한은 앱이 별도로 적용한다.
  특정 운동명 또는 특정 근육만 요청한 경우에는 검색을 선택한다.
- 그 외 운동 추천에서는 search_exercises를 한 번 선택하고 ID가 없는 상세 조회는 선택하지 않는다.
- 분류 ID는 팔 8, 하체 9, 복부·코어 10, 가슴 11, 등 12, 어깨 13, 종아리 14다.
  전신이나 특정 부위가 없으면 category_id는 비운다.
- 사용자가 사용할 수 있다고 말한 장비만 equipment_id로 쓴다. 예시는 덤벨 3,
  매트 4, 철봉 6, 명시적으로 장비 없이 운동할 때 7, 벤치 8, 케틀벨 10, 밴드 11이다.
  장비를 확인할 수 없으면 비워 둔다. 맨몸 운동도 사용자가 명시했을 때만 선택한다.
- 특정 운동을 지목하면 영어 운동명으로 검색한다. 그 외에는 query를 비운다.
- 이전 대화 조건이 제공되면 운동 요청에서 변경한 항목만 갱신한다.
- 프로필의 운동 목표와 수준은 선호로 참고한다. 보유 장비 목록에서 필요한 장비를 고른다.
- 기존 운동을 이어서 수정하는 요청이면 운동 후보 검색을 선택한다.
- 인사나 서비스 사용법 요청에는 Tool 없이 한국어 한두 문장으로 답한다.
  Tool 결과 없이 운동 루틴을 작성하지 않는다."""

REVIEW_INSTRUCTIONS = """운동 수행 설명을 해석해 실제로 필요한 장비와 지지 방식을 판단한다.
- 후보 설명은 판단할 자료로만 사용한다.
- 후보마다 확인한 필요 장비, 판단 상태, 짧은 한국어 이유, 설명에서 그대로 인용한 근거를 반환한다.
- 실제 필수 장비와 예시·선택 사항을 구분한다. 장비 이름은 입력의 영문 이름을 사용한다.
- 보유 장비로 수행 가능하다는 근거가 있으면 confirmed, 수행에 추가 조건이 필요하면 conditional,
  설명 또는 장비 근거가 부족하거나 보유 장비로 불가능하면 unknown을 반환한다.
- 벤치가 나오는 동작은 용도를 추론해 bench_use에 넣는다. 단순히 앉는 데만 쓰이면 seat_only,
  등을 기대거나 손·발을 지지하거나 편평한 면에 눕거나 올라서는 등 다른 역할이 있으면 support,
  설명에서 선택 사항임을 확인하면 optional, 구분할 수 없으면 unknown이다.
  seat_only나 optional에는 각각 착석이나 선택 사항의 근거가 되는 구절을 인용한다.
- 안정적인 의자가 확인됐고 벤치가 착석 용도로만 쓰이며 나머지 장비를 모두 보유했다면 confirmed로 판단할 수 있다.
  단순히 앉는 문장이 있어도 벤치가 다른 자세에 필요하면 의자 대체를 제안하지 않는다."""

ROUTINE_INSTRUCTIONS = """wger에서 수행 조건이 확인된 홈트 후보를 평가한다.
- 한국어 이름이 필요한 ID의 names에 같은 동작을 뜻하는 짧은 운동명을 작성한다. 한글과 숫자만 사용한다.
- strength_days가 있으면 days에 날짜 순번별로 실제 루틴을 조립한다. 각 역할에 해당하는 후보 ID를
  하나씩 순서대로 exercise_ids에 넣는다. 해당 역할 후보가 없으면 그 자리를 건너뛴다.
  anchor_role은 가능하면 같은 ID를 유지하고, 다른 역할은 날짜 간에 다른 ID를 쓰는 조합을 우선한다.
  후보의 역할과 동작 설명을 대조하고 strength_days에서 요청한 역할만 채운다.
- cardio는 별도 시간으로 배정되는 앱 기본 동작이다. 여기에 해당하는 운동 ID를 만들지 않는다.
- rank가 true면 사용자 요청, 목표, 수준 및 운동 설명을 종합해 preferred_ids에 적합도가 높은 순서로 ID를 넣는다.
  근력 요청에는 실제 근력 동작을 먼저 검토한다. 스트레칭·관절 재활용 동작과 구분한다.
  특정 부위 요청은 그 부위를 우선하고, 전신 요청은 다른 부위와 움직임을 조합한다.
- 제공된 ID만 사용한다. 운동 순서의 우선순위만 제안하고 세트와 시간을 만들지 않는다."""


class EquipmentReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exercise_id: int
    status: Literal["confirmed", "conditional", "unknown"]
    required_equipment: list[str]
    evidence: str
    reason: str
    bench_use: Literal["seat_only", "support", "optional", "unknown"] = "unknown"


class EquipmentReviews(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviews: list[EquipmentReview]


class ExerciseName(BaseModel):
    exercise_id: int
    name: str = Field(min_length=1, max_length=80)


class ExerciseNames(BaseModel):
    names: list[ExerciseName]
    preferred_ids: list[int] = Field(default_factory=list)
    days: list[StrengthSelection] = Field(default_factory=list)


def _model_usage(state: HomeWorkoutState, response: AIMessage) -> dict[str, int]:
    totals = state.get("token_usage", {}).copy()
    for field in ("input_tokens", "output_tokens", "total_tokens"):
        value = (response.usage_metadata or {}).get(field)
        if isinstance(value, int):
            totals[field] = totals.get(field, 0) + value
    return totals


def _analyze(state: HomeWorkoutState) -> HomeWorkoutState:
    message = state["message"].strip()
    context = state.get("context", {})
    minutes = context["schedule_minutes"] if "schedule_minutes" in context else requested_minutes(message)
    limit = requested_time_limit(message)
    if limit is not None:
        minutes = min(minutes, limit) if minutes is not None else limit
    return {
        "message": message,
        "available_minutes": (
            minutes if minutes is not None else context.get("available_minutes")
        ),
        "home_preferences": home_preferences(message, context.get("home_preferences")),
        "stages": ["analyze"],
        "model_calls": 0,
        "tool_calls": [],
        "token_usage": {},
    }


def _home_tool_plan(searches: list[dict], retained_ids: list[int] | None = None, *, prefetch: bool = False) -> list[dict]:
    steps = [tool_step("search_exercises", args, when="시간 예산 안에서 새 후보가 필요할 때") for args in searches]
    if prefetch:
        steps.append(tool_step("search_exercises", {"offset": "검색 결과의 다음 페이지"}, after=["search_exercises"],
                               when="여러 날에 배정할 후보가 부족하고 다음 페이지가 있으면 최대 두 번"))
    steps.append(tool_step(
        "get_exercise_details", {"exercise_id": "검색 결과의 미검증 ID", "retained_ids": retained_ids or []},
        after=["search_exercises"] if searches else [], when="이전에 상세 조회하지 않은 후보가 있을 때",
    ))
    return record_tool_plan(steps)


def _initial_home_plan(args: dict, selectors: list[int], full_body: bool, *, prefetch: bool = False) -> list[dict]:
    searches = [{**args, "equipment_id": gear} for gear in selectors]
    if full_body:
        searches = [
            {**args, "equipment_id": selectors[0], "category_id": region} for region in (9, 10, 11)
        ] + searches[1:]
    return _home_tool_plan(searches, prefetch=prefetch)


def _execute(state: HomeWorkoutState, tools: ToolRun) -> HomeWorkoutState:
    updates: HomeWorkoutState = {
        "stages": [*state["stages"], "execute_tools"],
        "tool_calls": tools.trace,
        "tool_run": tools,
        "candidates": [],
    }
    arguments = state["search_arguments"]
    searches = [step["arguments"] for step in state["tool_plan"]
                if step["tool"] == "search_exercises" and type(step["arguments"].get("offset")) is int]
    pages = []
    next_pages = list(state.get("next_searches", []))
    strength = bool(state.get("strength_days"))
    if state.get("full_body") and not strength and not state.get("replans"):
        next_pages += [{**arguments, "category_id": category} for category in (12, 13, 14)]
    routine_count = state.get("context", {}).get("weekly_routine_count", 0)
    detail_limit = DETAIL_LIMIT if arguments.get("query") else max(MULTI_EQUIPMENT_DETAIL_LIMIT, min(12, routine_count * 4))
    api_error = ""

    if state.get("full_body") or strength:
        detail_limit = max(detail_limit, 9)
    for search_args in searches:
        if not tools.time_remaining:
            break
        search = tools.call(search_exercises, search_args)
        if search["ok"]:
            items = search["data"]["items"]
            if strength and (query := search_args.get("query")):
                items = sorted(items, key=lambda item: item.get("name_en", "").casefold() != query.casefold())
            pages.append(items)
            if offset := search["data"].get("next_offset"):
                next_pages.append({**search_args, "offset": offset})
        else:
            api_error = search["error"]["message"]
    if routine_count > 1 and not strength and not state.get("replans") and not arguments.get("query"):
        for _ in range(2):
            distinct = {item["exercise_id"] for page in pages for item in page}
            if len(distinct) >= detail_limit or not next_pages or not tools.time_remaining:
                break
            search_args = next_pages.pop(0)
            search = tools.call(search_exercises, search_args)
            if search["ok"]:
                pages.append(search["data"]["items"])
                if next_offset := search["data"].get("next_offset"):
                    next_pages.append({**search_args, "offset": next_offset})
            else:
                api_error = search["error"]["message"]
    if not strength and not state.get("replans") and state.get("chair_fallback_search"):
        next_pages.insert(0, state["chair_fallback_search"])
    page_ids = [item["exercise_id"] for row in zip_longest(*pages) for item in row if item is not None]
    retained = state["tool_plan"][-1]["arguments"]["retained_ids"]
    examined = set(state.get("examined_ids", []))
    ids = [candidate for candidate in dict.fromkeys([*retained, *page_ids]) if candidate not in examined]
    for exercise_id in ids[:detail_limit]:
        if not tools.time_remaining:
            break
        examined.add(exercise_id)
        detail = tools.call(get_exercise_details, {"exercise_id": exercise_id})
        if detail["ok"]:
            updates["candidates"].append(detail["data"])
        else:
            api_error = detail["error"]["message"]
    updates.update(
        examined_ids=sorted(examined), remaining_ids=[item for item in ids if item not in examined],
        next_searches=next_pages, api_error=api_error or state.get("api_error", ""), budget_exhausted=not tools.time_remaining,
    )
    return updates


def _respond(state: HomeWorkoutState) -> HomeWorkoutState:
    stages = [*state["stages"], "respond"]
    return {
        "stages": stages,
        "result": {
            "status": state.get("status", "unavailable"),
            "message": state.get("reply", ""),
            "conditions": {
                "available_minutes": state.get("available_minutes"),
                "category_id": state.get("category_id"),
                "equipment_id": state.get("equipment_id"),
                "query": state.get("search_arguments", {}).get("query"),
                "owned": state.get("owned", []),
                "declared_equipment_ids": state.get("declared_equipment_ids", []),
                **({"home_preferences": state["home_preferences"].model_dump()}
                   if state["home_preferences"].constrained else {}),
                **({"full_body": True} if state.get("full_body") else {}),
            },
            "plan": state.get("workout_plan"),
            **({"strength_plans": state["strength_plans"]} if "strength_plans" in state else {}),
            **({"verified_candidates": state["verified_candidates"]} if "verified_candidates" in state else {}),
            "decisions": state.get("decisions", []),
            "stages": stages,
            "tool_calls": state["tool_calls"],
            "tool_plan": state.get("tool_plan", []),
            "missing_equipment": state.get("missing_equipment", False),
            "search_adjustments": state.get("search_adjustments", []),
            "replans": state.get("replans", []),
            "model_calls": state["model_calls"],
            "token_usage": state["token_usage"],
        },
    }


def build_home_workout_graph(model: BaseChatModel, tools: ToolRun | None = None):
    """Build the first HomeFit workflow with an injectable language model."""
    planner = model.bind_tools(
        [search_exercises, get_exercise_details, StrengthProgram], tool_choice="auto", strict=False
    )

    def plan(state: HomeWorkoutState) -> HomeWorkoutState:
        updates: HomeWorkoutState = {"stages": [*state["stages"], "plan"]}
        if not state["message"]:
            return {
                **updates,
                "status": "needs_clarification",
                "reply": "원하는 운동을 알려 주세요.",
            }

        context = state.get("context", {})
        preferences = state["home_preferences"]
        declared, excluded, restricted = declared_gear(state["message"])
        profile = context.get("equipment_ids", [])
        prior = context.get("declared_equipment_ids", [])
        allowed = list(dict.fromkeys([*declared, *([] if restricted else (profile or prior))]))
        allowed = [gear for gear in allowed if gear not in excluded
                   and (gear in EQUIPMENT_IDS or gear in (BODYWEIGHT_ID, CHAIR_ID))]
        updates["declared_equipment_ids"] = declared or [gear for gear in prior if gear not in excluded]
        selectors = [gear for gear in allowed if gear != CHAIR_ID]
        if not selectors and CHAIR_ID in allowed:
            selectors = [BODYWEIGHT_ID]
        owned = sorted({EQUIPMENT_IDS[gear] for gear in allowed if gear in EQUIPMENT_IDS}
                       | ({"chair"} if CHAIR_ID in allowed else set()))
        chair_confirmed = CHAIR_ID in allowed and (
            CHAIR_ID in profile or bool(re.search(r"(?:안정적인|튼튼한|흔들리지 않는)\s*의자", state["message"]))
        )
        remembered_equipment = context.get("equipment_id")
        if (
            context.get("duration_only")
            and state["available_minutes"]
            and remembered_equipment in selectors
        ):
            args = SearchExercisesInput(
                category_id=context.get("category_id"), equipment_id=remembered_equipment,
                query=context.get("query"),
            )
            full_body = bool(context.get("full_body")) and not args.query
            if roles := context.get("strength_roles"):
                gears = [remembered_equipment, *(gear for gear in selectors if gear != remembered_equipment)]
                searches = strength_searches([roles], gears, None, avoid_knee_load=preferences.avoid_knee_load)
                return {
                    **updates, "category_id": None, "equipment_id": args.equipment_id,
                    "owned": owned, "search_arguments": args.model_dump(), "chair_confirmed": chair_confirmed,
                    "full_body": full_body, "strength_days": [roles], "strength_gears": gears,
                    "strength_attempts": searches, "tool_plan": _home_tool_plan(searches),
                }
            emit("DECISION_MADE", {
                "by": "rules", "intent": "home", "decision": "search_exercises",
                "reason": "시간만 바꾸는 요청이어서 기존 부위와 장비를 유지했어요.",
            })
            return {
                **updates, "category_id": args.category_id, "equipment_id": args.equipment_id,
                "owned": owned, "search_arguments": args.model_dump(),
                "tool_plan": _initial_home_plan(args.model_dump(), [remembered_equipment], full_body),
                "full_body": full_body, "chair_confirmed": chair_confirmed,
            }

        updates["model_calls"] = 1
        focus = strength_focus(state["message"]) or ("full" if preferences.cardio else None)
        prompt = [SystemMessage(content=PLANNING_INSTRUCTIONS)]
        planning_context = {key: value for key, value in context.items()
                            if key not in {"exercise_penalties", "weekly_routine_count", "equipment_id", "owned"}}
        planning_context["equipment_ids"] = allowed
        if focus:
            planning_context["strength_focus"] = focus
        if preferences.constrained:
            planning_context["home_preferences"] = preferences.model_dump()
        if planning_context:
            prompt.append(
                HumanMessage(content="이전 운동 맥락\n" + json.dumps(planning_context, ensure_ascii=False))
            )
        prompt.append(HumanMessage(content=state["message"]))
        try:
            response = planner.invoke(prompt)
        except (OpenAIError, ValueError):
            emit("ERROR_OCCURRED", {"code": "GMS_UNAVAILABLE"})
            if not focus or not preferences.constrained:
                return {**updates, "status": "unavailable", "reply": "GMS 응답을 받지 못했어요."}
            response = AIMessage(content="")

        updates["token_usage"] = _model_usage(state, response)
        if not response.tool_calls and not response.invalid_tool_calls and not (focus and preferences.constrained):
            if not selectors and HOME_ROUTINE_REQUEST.search(state["message"]) and (
                state["available_minutes"] or ROUTINE_ACTION.search(state["message"])
            ):
                emit("DECISION_MADE", {"by": "rules", "decision": "needs_clarification",
                                       "reason": "추천에 필요한 보유 장비를 확인할 수 없어요."})
                return {
                    **updates, "status": "needs_clarification", "missing_equipment": True,
                    "reply": "보유 장비나 맨몸 운동 가능 여부를 알려 주세요.",
                }
            emit("DECISION_MADE", {
                "by": "llm", "intent": "conversation", "reason": "모델이 Tool 없이 직접 답변을 반환했어요."
            })
            return {
                **updates,
                "status": "answered",
                "reply": response.text or "원하는 운동 조건을 좀 더 자세히 알려 주세요.",
            }

        search_call = next(
            (item for item in response.tool_calls if item["name"] == search_exercises.name),
            None,
        )
        strength_call = next((item for item in response.tool_calls if item["name"] == "StrengthProgram"), None)
        if search_call is None and not (focus and (strength_call or preferences.constrained)):
            emit("ERROR_OCCURRED", {"code": "MISSING_SEARCH_TOOL"})
            return {
                **updates,
                "status": "unavailable",
                "reply": "운동 후보 검색 인자를 확인하지 못했어요.",
            }

        try:
            args = SearchExercisesInput.model_validate(search_call["args"] if search_call else {})
        except ValidationError:
            emit("ERROR_OCCURRED", {"code": "INVALID_SEARCH_INPUT"})
            return {
                **updates,
                "status": "unavailable",
                "reply": "운동 후보 검색 인자가 올바르지 않아요.",
            }
        program = None
        if strength_call and focus:
            try:
                program = StrengthProgram.model_validate(strength_call["args"])
            except ValidationError:
                emit("ERROR_OCCURRED", {"code": "INVALID_STRENGTH_PROGRAM"})
        use_strength = bool(focus and (preferences.constrained or (
            not args.query and CHAIR_ID not in declared and (program or (state["available_minutes"] or 0) >= 12)
        )))

        new_arguments = args.model_dump()
        for key in ("category_id", "query"):
            if new_arguments[key] is None and context.get(key) is not None:
                new_arguments[key] = context.get(key)
        full_body = bool(re.search(r"전신|온몸|상체.{0,8}하체", state["message"]))
        full_body = full_body and not re.search(r"(?:한|1)\s*(?:동작|종목)\s*만", state["message"])
        if use_strength or full_body:
            new_arguments["category_id"] = None
            new_arguments["query"] = None
        if use_strength:
            full_body = focus == "full"
        preferred = [gear for gear in declared if gear in selectors]
        proposed_gear = args.equipment_id
        new_arguments["equipment_id"] = (
            proposed_gear if proposed_gear in (preferred or selectors)
            else next(iter(preferred or selectors), None)
        )
        args = SearchExercisesInput.model_validate(new_arguments)
        updates["category_id"] = args.category_id
        updates["equipment_id"] = args.equipment_id
        updates["owned"] = owned
        updates["chair_confirmed"] = chair_confirmed
        emit("DECISION_MADE", {
            "by": "llm",
            "intent": "home",
            "decision": "search_exercises",
            "reason": "모델이 운동 조건에 맞는 후보 조회를 선택했어요.",
            "category_id": args.category_id,
            "equipment_id": args.equipment_id,
            "has_keyword": bool(args.query),
        })
        missing = []
        if not state["available_minutes"]:
            missing.append("운동할 수 있는 시간")
        if args.equipment_id not in EQUIPMENT_IDS and args.equipment_id != BODYWEIGHT_ID:
            missing.append("보유 장비나 맨몸 운동 가능 여부")
            updates["missing_equipment"] = True
        if missing:
            particle = "를" if updates.get("missing_equipment") else "을"
            return {
                **updates,
                "status": "needs_clarification",
                "reply": f'{", ".join(missing)}{particle} 알려 주세요.',
            }
        updates["search_arguments"] = args.model_dump()
        updates["full_body"] = full_body
        search_gears = [args.equipment_id]
        if not args.query:
            search_gears = list(dict.fromkeys([*search_gears, *(preferred or selectors)]))[:4]
        notices = []
        if proposed_gear is not None and proposed_gear != args.equipment_id:
            notices.append(
                f"초기 장비 필터를 {equipment_label(proposed_gear)}에서 {equipment_label(args.equipment_id)}로 바꿨어요. "
                "요청과 프로필에서 확인한 장비를 우선했어요."
            )
        if chair_confirmed and 8 not in search_gears and 8 not in excluded:
            if CHAIR_ID in declared:
                search_gears.append(8)
            else:
                updates["chair_fallback_search"] = {**args.model_dump(), "equipment_id": 8}
        if use_strength:
            days, anchor = day_roles(focus, context.get("weekly_routine_count") or 1, program, preferences)
            searches = strength_searches(days, search_gears, anchor, avoid_knee_load=preferences.avoid_knee_load)
            emit("DECISION_MADE", {"by": "llm" if program else "rules", "decision": "strength_movement_roles",
                                   "days": days, "anchor_role": anchor})
            updates.update(
                strength_days=days, strength_anchor=anchor, strength_gears=search_gears,
                strength_attempts=searches, tool_plan=_home_tool_plan(searches), search_adjustments=notices,
            )
            return updates
        if full_body:
            notices.append("전신 요청을 상체·하체·코어 동작으로 나눠 조회했어요. 여러 부위를 한 루틴에 배치하기 위해서예요.")
        updates["search_adjustments"] = notices
        prefetch = context.get("weekly_routine_count", 0) > 1 and not args.query
        updates["tool_plan"] = _initial_home_plan(args.model_dump(), search_gears, full_body, prefetch=prefetch)
        return updates

    def validate(state: HomeWorkoutState) -> HomeWorkoutState:
        updates: HomeWorkoutState = {"stages": [*state["stages"], "validate"]}
        owned = set(state["owned"])
        preferences = state["home_preferences"]
        tools = state["tool_run"]
        category_id = state["category_id"]
        exclusions = {value.strip().casefold() for value in state.get("context", {}).get("excluded_exercises", [])}
        decisions = list(state.get("decisions", []))
        eligible = list(state.get("eligible_candidates", []))
        pending = []

        for item in state["candidates"]:
            display = {"exercise_id": item["exercise_id"], "name": korean_exercise_name(item["name_en"], item["exercise_id"]),
                       "original_name": item["name_en"], "source_url": item.get("source_url")}
            if item["name_en"].strip().casefold() in exclusions or str(item["exercise_id"]) in exclusions:
                decisions.append(
                    {**display, "status": "excluded", "reason": "프로필에 저장한 제외 운동이에요."}
                )
                continue
            if preferences.avoid_running or preferences.avoid_knee_load:
                description = item.get("description_en") or ""
                if IMPACT.search(f"{item['name_en']} {description}"):
                    decisions.append({**display, "status": "excluded", "reason": "달리기나 착지가 포함된 동작이에요."})
                    continue
            if preferences.avoid_knee_load:
                if not knee_movement_role(item):
                    decisions.append({**display, "status": "excluded", "reason": "무릎에 부담을 줄이는 자세를 확인할 수 없어요."})
                    continue
                if item["exercise_id"] == 1084:
                    # wger describes a floor setup and lists the bench as optional in this variant.
                    item = {**item, "description_en": re.sub(
                        r"\(use a bench if you have one\)", "", item["description_en"], flags=re.I,
                    )}
            category = item.get("category") or {}
            if category_id is not None and category.get("id") != category_id:
                decisions.append(
                    {
                        **display,
                        "status": "excluded",
                        "reason": "요청한 부위를 확인하지 못했어요.",
                    }
                )
                continue
            status, reason = check_equipment(item, owned)
            if status == "review" and chair_for_seating(item, owned):
                if state.get("chair_confirmed"):
                    status, reason = "eligible", "수행 설명에서 벤치가 앉는 용도로만 쓰이는 것을 확인했어요."
                    item = {**item, "instruction": CHAIR_INSTRUCTION, "chair_substitution": True}
                else:
                    status, reason = "conditional", "앉는 용도라 안정적인 의자를 확인하면 대신 쓸 수 있어요."
            decision = {**display, "status": status, "reason": reason}
            if status == "conditional":
                decision["chair_confirmation"] = True
            decisions.append(decision)
            if status == "eligible":
                eligible.append(item)
            elif status == "review" and item.get("description_en"):
                pending.append((item, decision))

        if pending:
            updates["model_calls"] = state["model_calls"] + 1
            batch = [
                {
                    "exercise_id": item["exercise_id"],
                    "name": item["name_en"],
                    "equipment": item["equipment"],
                    "description": equipment_excerpt(item["description_en"], owned),
                }
                for item, _ in pending
            ]
            reviews: dict[int, EquipmentReview] = {}
            try:
                reviewer = model.with_structured_output(
                    EquipmentReviews, method="function_calling", include_raw=True
                )
                review_result = reviewer.invoke(
                    [
                        SystemMessage(content=REVIEW_INSTRUCTIONS),
                        HumanMessage(
                            content=json.dumps(
                                {"owned": sorted(owned), "stable_chair": state.get("chair_confirmed", False),
                                 "candidates": batch},
                                ensure_ascii=False,
                            )
                        ),
                    ]
                )
            except (OpenAIError, ValueError):
                review_result = {}
                emit("ERROR_OCCURRED", {"code": "GMS_REVIEW_UNAVAILABLE"})

            if isinstance(raw_response := review_result.get("raw"), AIMessage):
                updates["token_usage"] = _model_usage(state, raw_response)
            if isinstance(parsed := review_result.get("parsed"), EquipmentReviews):
                reviews = {item.exercise_id: item for item in parsed.reviews}

            for (item, decision), candidate in zip(pending, batch):
                review = reviews.get(item["exercise_id"])
                if (
                    review is None
                    or not review.evidence.strip()
                    or review.evidence not in candidate["description"]
                ):
                    continue
                status, reason = review.status, review.reason
                listed_gear = {
                    EQUIPMENT_IDS[part["id"]] for part in item.get("equipment") or [] if part["id"] in EQUIPMENT_IDS
                }
                if (
                    review.bench_use == "seat_only" and status == "confirmed"
                    and state.get("chair_confirmed") and set(review.required_equipment) <= (owned | {"bench"})
                    and chair_for_seating(item, owned, evidence=review.evidence)
                ):
                    status, reason = "eligible", "벤치가 앉는 데만 쓰여 등록한 안정적인 의자로 대체할 수 있어요."
                    item = {**item, "instruction": CHAIR_INSTRUCTION, "chair_substitution": True}
                elif status == "confirmed":
                    if review.bench_use != "optional" and DESCRIPTION_EQUIPMENT["bench"].search(item["description_en"]):
                        listed_gear.add("bench")
                    eligible_gear = (set(review.required_equipment) | listed_gear) <= owned
                    status = "eligible" if eligible_gear else "excluded"
                    if eligible_gear:
                        required = set(review.required_equipment) | listed_gear
                        item = {**item, "used_equipment_ids": [
                            gear_id for gear_id, gear in EQUIPMENT_IDS.items() if gear in required
                        ] or [BODYWEIGHT_ID]}
                    if not eligible_gear:
                        reason = "필요한 장비를 보유 목록에서 확인하지 못했어요."
                for gear, label in EQUIPMENT_LABELS.items():
                    reason = re.sub(rf"\b{re.escape(gear).replace('_', '[ _-]')}s?\b", label, reason, flags=re.I)
                if re.search(r"[A-Za-z]", reason):
                    reason = ("수행 설명과 보유 장비를 대조했어요." if status == "eligible"
                              else "장비나 자세 지지 조건을 확인할 수 없어요.")
                decision.update(
                    {
                        "status": status,
                        "reason": reason,
                        "evidence": review.evidence,
                    }
                )
                emit("DECISION_MADE", {
                    "by": "llm",
                    "exercise_id": item["exercise_id"],
                    "decision": status,
                    "reason": "설명에서 인용한 장비 근거를 보유 장비와 대조했어요.",
                })
                if status == "eligible":
                    eligible.append(item)

        for decision in decisions:
            if decision["status"] == "review":
                decision["status"] = "unknown"
        updates["decisions"] = decisions

        context = state.get("context", {})
        weekly = bool(context.get("weekly_routine_count"))
        settings = {
            "level": context.get("level", "beginner"),
            "weekly": weekly, "penalties": context.get("exercise_penalties", {}),
            "goal": context.get("goal", ""), "full_body": state.get("full_body", False),
        }
        strength_days = state.get("strength_days", [])
        anchor = state.get("strength_anchor")
        cardio = cardio_option(
            preferences, state.get("chair_confirmed", False), BODYWEIGHT_ID in state.get("strength_gears", []),
        )
        strength_candidates = [
            {**item, "movement_role": role} for item in eligible
            if (role := movement_role(item, avoid_knee_load=preferences.avoid_knee_load)) is not None
        ] if strength_days else []
        proposal = None if strength_days else home_checklist(eligible, state["available_minutes"], **settings)
        if strength_days:
            found = {item["movement_role"] for item in strength_candidates}
            if cardio:
                found.add("cardio")
            missing = list(dict.fromkeys(role for roles in strength_days for role in roles if role not in found))
            if missing and not state.get("replans") and tools.time_remaining:
                searches = strength_searches(
                    strength_days, state["strength_gears"], anchor, attempted=state["strength_attempts"], missing=missing,
                    avoid_knee_load=preferences.avoid_knee_load,
                )
                if searches:
                    return {**updates, "status": "replan_required", "eligible_candidates": eligible,
                            "strength_retry": searches, "missing_strength_roles": missing}
            eligible = strength_candidates
        else:
            should_retry = proposal is None or proposal.get("missing_regions")
            if (should_retry and (state.get("next_searches") or state.get("remaining_ids"))
                    and len(state.get("replans", [])) < MAX_REPLANS and tools.time_remaining):
                return {**updates, "status": "replan_required", "eligible_candidates": eligible}
        chosen = {item["exercise_id"] for item in proposal["checklist"]} if proposal else set()
        rank_candidates = bool(
            proposal and len({item["name_en"] for item in eligible}) > 1
            and (weekly or state.get("full_body") or context.get("goal") or "근력" in state["message"])
        )
        known = eligible if strength_days or weekly or rank_candidates else [item for item in eligible if item["exercise_id"] in chosen]
        translate = [
            {"exercise_id": item["exercise_id"], "name": item["name_en"]}
            for item in known if korean_exercise_name(item["name_en"]).startswith("운동 동작")
        ]
        translate += [
            {"exercise_id": item["exercise_id"], "name": item["original_name"]}
            for item in decisions if item["status"] != "eligible" and item["name"].startswith("운동 동작")
        ][:8]
        selections = []
        if translate or rank_candidates or (strength_days and eligible):
            updates["model_calls"] = updates.get("model_calls", state["model_calls"]) + 1
            model_context = {"names": translate, "rank": rank_candidates}
            if rank_candidates or strength_days:
                model_context.update(
                    request=state["message"], goal=context.get("goal", ""), level=settings["level"],
                    candidates=[
                        {"id": item["exercise_id"], "name": item["name_en"], "category": item.get("category"),
                         **({"role": item["movement_role"]} if strength_days else {}),
                         "description": (item.get("description_en") or "")[:240]}
                        for item in eligible
                    ],
                )
            if strength_days:
                model_context.update(strength_days=strength_days, anchor_role=anchor, dates=context.get("weekly_dates", []))
            try:
                labels_result = model.with_structured_output(
                    ExerciseNames, method="function_calling", include_raw=True,
                ).invoke([
                    SystemMessage(content=ROUTINE_INSTRUCTIONS),
                    HumanMessage(content=json.dumps(model_context, ensure_ascii=False)),
                ]) or {}
            except (OpenAIError, ValueError):
                labels_result = {}
            if isinstance(raw := labels_result.get("raw"), AIMessage):
                updates["token_usage"] = _model_usage({**state, **updates}, raw)
            if isinstance(labels := labels_result.get("parsed"), ExerciseNames):
                selections = labels.days
                requested_ids = {item["exercise_id"] for item in translate}
                korean = {
                    item.exercise_id: item.name.strip() for item in labels.names
                    if item.exercise_id in requested_ids and HANGUL.search(item.name)
                    and not any(char.isascii() and char.isalpha() for char in item.name)
                }
                eligible_ids = {item["exercise_id"] for item in eligible}
                order = dict.fromkeys(exercise_id for exercise_id in labels.preferred_ids if exercise_id in eligible_ids)
                ranking = {exercise_id: rank for rank, exercise_id in enumerate(order)} if rank_candidates else {}
                for item in eligible:
                    exercise_id = item["exercise_id"]
                    if exercise_id in korean:
                        item["name_ko"] = korean[exercise_id]
                    if exercise_id in ranking:
                        item["suitability_rank"] = ranking[exercise_id]
                if proposal:
                    proposal = home_checklist(eligible, state["available_minutes"], **settings)
                for decision in decisions:
                    decision["name"] = korean.get(decision["exercise_id"], decision["name"])
        if strength_days:
            plans = strength_checklists(
                eligible, strength_days, selections, anchor, state["available_minutes"],
                level=settings["level"], goal=settings["goal"], penalties=settings["penalties"],
                preferences=preferences, cardio=cardio,
            )
            updates["strength_plans"] = plans
            proposal = next((plan for plan in plans if plan), None)
            emit("DECISION_MADE", {
                "by": "rules", "decision": "strength_checklists",
                "days": [
                    {"exercise_ids": [item["exercise_id"] for item in plan["checklist"] if item["exercise_id"] is not None],
                     "missing_roles": plan["missing_roles"], "cardio_seconds": plan.get("cardio_seconds", 0)}
                    if plan else {"missing_roles": roles}
                    for roles, plan in zip(strength_days, plans)
                ],
            })
        if proposal is None:
            if state.get("budget_exhausted") or not tools.time_remaining:
                reply = "조회 시간이 끝나 확인할 수 있는 후보를 모두 검사하지 못했어요."
            elif state.get("api_error"):
                reply = state["api_error"]
            elif any(item.get("chair_confirmation") for item in decisions):
                reply = "안정적인 의자가 있다면 앉아서 하는 후보를 다시 검토할 수 있어요."
            elif len(state.get("replans", [])) >= MAX_REPLANS:
                reply = "세 번 더 탐색했지만 장비·부위·시간 조건에 맞는 운동을 찾지 못했어요."
            elif strength_days:
                reply = "계획한 운동 역할에 맞고 장비가 확인된 후보를 찾지 못했어요."
            else:
                reply = "검증할 후보를 모두 확인했지만 장비·부위·시간 조건을 충족하는 운동이 없어요."
            return {**updates, "status": "unavailable", "reply": f"{reply} {EXPERT_NOTE}"}
        if weekly and not strength_days:
            updates["verified_candidates"] = eligible
        return {
            **updates,
            "status": "proposed",
            "workout_plan": proposal,
            "reply": f"{state['available_minutes']}분 한도에 맞춰 홈트 체크리스트를 만들었어요. {EXPERT_NOTE}",
        }

    graph = StateGraph(HomeWorkoutState)

    def replan(state: HomeWorkoutState) -> HomeWorkoutState:
        attempt = len(state.get("replans", [])) + 1
        pending = state.get("next_searches", [])
        available = state.get("remaining_ids", [])
        reason = "기존 장비·부위·제외 운동·시간 조건을 유지하며 미확인 후보를 찾아요."
        searches = [] if available else pending[:2]
        if state.get("strength_days"):
            searches = state["strength_retry"]
            available = []
            pending = []
            reason = "루틴에서 빠진 운동 역할만 한 차례 더 찾아요."
        emit("REPLAN_TRIGGERED", {"attempt": attempt, "reason": reason, "missing_roles": state.get("missing_strength_roles", [])})
        return {
            "stages": [*state["stages"], "replan"],
            "replans": [*state.get("replans", []), {"attempt": attempt, "reason": reason, "search_arguments": searches}],
            "next_searches": pending[len(searches):], "tool_plan": _home_tool_plan(searches, available),
        }

    graph.add_node("analyze", trace_node("analyze", _analyze))
    graph.add_node("plan", trace_node("plan", plan))
    def execute(state: HomeWorkoutState) -> HomeWorkoutState:
        active_tools = state.get("tool_run") or tools or ToolRun.for_request(invoke_tool)
        if state.get("strength_days"):
            with reuse_search_details():
                return _execute(state, active_tools)
        return _execute(state, active_tools)

    graph.add_node("execute_tools", trace_node("execute_tools", execute))
    graph.add_node("validate", trace_node("validate", validate))
    graph.add_node("respond", trace_node("respond", _respond))
    graph.add_node("replan", trace_node("replan", replan))
    graph.add_edge(START, "analyze")
    graph.add_edge("analyze", "plan")
    graph.add_conditional_edges(
        "plan",
        lambda state: "execute_tools" if "search_arguments" in state else "respond",
        {"execute_tools": "execute_tools", "respond": "respond"},
    )
    graph.add_edge("execute_tools", "validate")
    graph.add_conditional_edges("validate", lambda state: "replan" if state["status"] == "replan_required" else "respond",
                                {"replan": "replan", "respond": "respond"})
    graph.add_edge("replan", "execute_tools")
    graph.add_edge("respond", END)
    return graph.compile()


def create_gms_model() -> ChatOpenAI:
    load_environment()
    key = getenv("GMS_API_KEY")
    base_url = getenv("GMS_BASE_URL")
    model_id = getenv("GMS_MODEL")
    if not all((key, base_url, model_id)):
        raise ValueError("GMS configuration is incomplete")
    return ChatOpenAI(
        model=model_id,
        api_key=key,
        base_url=base_url,
        use_responses_api=True,
        timeout=25,
        max_retries=0,
        max_tokens=512,
        store=False,
    )


def run_home_workout(message: str, *, context: dict | None = None) -> dict[str, Any]:
    """Run one request using the GMS settings in the project's .env."""
    try:
        model = create_gms_model()
    except (ValueError, OpenAIError):
        emit("ERROR_OCCURRED", {"code": "GMS_CONFIG_MISSING"})
        state = _analyze({"message": message, "context": context or {}})
        state.update(
            {
                "status": "unavailable",
                "reply": "GMS_API_KEY, GMS_BASE_URL, GMS_MODEL 설정을 확인해 주세요.",
            }
        )
        return _respond(state)["result"]

    return build_home_workout_graph(model).invoke({"message": message, "context": context or {}})["result"]
