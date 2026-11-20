import re
from collections import Counter
from datetime import date, datetime, timedelta
from uuid import uuid4

from pydantic import ValidationError

from ..config import SEOUL
from ..db import HomeFitDB, MealBatchConflict, RecordConflict, RecordNotFound
from ..domain.home_preferences import NO_RUNNING
from ..domain.plans import PlanDraft, seoul_time
from ..domain.schedule import CLOCK, DATE, DAY, DAY_LIST, PACE, RELATIVE, RUNNING, WEEK, ScheduleItem, has_multiple_days, has_schedule_anchor, parse_schedule, weekday_numbers
from ..domain.time_words import DURATION, requested_minutes
from ..domain.workouts import BODYWEIGHT_ID, CHAIR_ID, EQUIPMENT_IDS, GEAR_NAMES, PLANNED_EXERCISE_PENALTY, declared_gear, home_checklist
from .events import EventStream, emit
from .graph import run_home_workout
from .logging_agent import LoggingAgent
from .meal_changes import change_saved_meal, is_meal_change, meal_slot
from .meal_schedule import allocate_meal_days, meal_styles
from .mixed_intents import WEATHER_BRANCH, WEATHER_QUESTION, PlanRevision, route_chat_request, route_plan_revisions, wants_plan_revisions
from .nutrition import (
    MEAL_SLOTS, MULTI_DAY_MEAL, NutritionRequest, meal_times_for_result, nutrition_from_message,
    prepare_meal_batch, requested_meals, run_nutrition,
)
from .running import RunningConditions, RunningPreferences, RunningRequest, evening_rain_preview, run_running_workout
from .scheduling import HOME_SIGNAL, STRENGTH_SIGNAL, analyze_weekly_schedule
from .tool_run import shared_tools


WEEKDAYS = "월화수목금토일"
TARGET_WEEKDAY = re.compile(r"([월화수목금토일])요일\s*만")
DURATION_ONLY = re.compile(
    rf"(?:[월화수목금토일]요일\s*만\s*)?(?:{DURATION.pattern})\s*(?:만|으로)?\s*"
    r"(?:(?:바꿔|줄여|늘려)\s*(?:줘|주세요)?)?[.!]?"
)
WEEKLY_HOME_MINUTES = 20
EXPLICIT_ONLY_GEAR = re.compile(
    r"(?:^|[.!。]\s*)(" + "|".join(GEAR_NAMES) + r")만\s*(?:있어요|있어|있습니다)(?=\s|[.!。]|$)"
)
MEAL_SCOPE_NOTICE = "식단은 하루 한 끼, 두 끼 또는 세 끼를 추천할 수 있어요. 원하는 끼니 수를 알려 주세요."
CHANGE_PLAN = re.compile(r"바꿔|바꾸|바꿀|변경|재계획|조정|수정|줄여|늘려|옮겨|다시\s*(?:짜|잡|검토|계획)")
INDOOR_PREFERENCE = re.compile(r"실내\s*(?:대안|운동|홈트)?\s*(?P<choice>허용\s*안|안\s*해|금지|없|말고|허용|가능|좋아)")
WEATHER_CONDITION = re.compile(r"날씨(?:가|는)?\s*(?:괜찮|좋)(?:다면|으면|아지면)|비(?:가|만)?\s*안\s*오면")


def _add_schedule_meals(
    result: dict, meal_text: str, profile: dict, db: HomeFitDB, *, day: date | None = None, kind: str = "home",
    prefer_lower_fat: bool = False,
) -> None:
    count = requested_meals(meal_text)
    entries = result.get("weekly_items") or ([{"schedule": {"date": day.isoformat(), "kind": kind}}] if day else [])
    weekly = bool(result.get("weekly_items"))
    dates = {}
    for entry in entries:
        schedule = entry["schedule"]
        if schedule["date"]:
            entry_day = date.fromisoformat(schedule["date"])
            if dates.get(entry_day) != "home":
                dates[entry_day] = schedule["kind"]
    if len(dates) > 1:
        plans, problem, model_calls = allocate_meal_days(meal_text, dates, count or 1, profile, datetime.now(SEOUL).date())
        result["model_calls"] = result.get("model_calls", 0) + model_calls
        if problem:
            next(entry for entry in entries if entry["schedule"]["date"])["meal_message"] = problem
            return
        with shared_tools():
            meals, batch, failure = prepare_meal_batch(plans, meal_text, db, profile)
        if failure:
            failed_day, problem = failure
            entry = next(entry for entry in entries if entry["schedule"]["date"] == failed_day.isoformat())
            entry["meal_message"] = f"{problem} 이번 식단 묶음의 저장을 보류했어요."
            return
        result["_prepared_meals"] = batch
        for entry in entries:
            if not entry["schedule"]["date"]:
                continue
            meal_day = date.fromisoformat(entry["schedule"]["date"])
            if (recommendation := meals.pop(meal_day, None)) is None:
                continue
            day_plan = recommendation["daily_meals"]
            entry["meal_message"] = recommendation["message"]
            if len(day_plan["entries"]) == 1:
                entry.update(meal=day_plan["entries"][0]["meal"], meal_slot=day_plan["entries"][0]["slot"])
            else:
                entry["daily_meals"] = day_plan
        return

    default_style, styles = meal_styles(meal_text, profile)
    seen = set()
    with shared_tools():
        for entry in entries:
            schedule = entry["schedule"]
            day = schedule["date"]
            if not day or day in seen:
                continue
            seen.add(day)
            request = NutritionRequest(action="daily" if count else "recommend", meal_count=count or 3,
                                       meal_style=styles.get(schedule["kind"], default_style),
                                       prefer_lower_fat=prefer_lower_fat)
            meal = run_nutrition(request, meal_text, db, profile, uuid4().hex, day=date.fromisoformat(day))
            destination = entry if weekly else result
            destination["daily_meals"] = meal.get("daily_meals")
            destination["meal"] = meal.get("meal")
            destination["meal_day"] = day
            destination["meal_message" if weekly else "meal_notice"] = meal["message"]


def _home_context(memory: dict, profile: dict, message: str, target: dict | None) -> dict:
    conditions = memory.get("home_conditions", {}).copy()
    if target:
        conditions = target["details"].get("conditions", {}).copy()
    equipment = profile.get("equipment_ids") or []
    if "equipment_id" not in conditions and len(equipment) == 1:
        conditions["equipment_id"] = equipment[0]
    if profile.get("available_minutes") and target is None:
        conditions["available_minutes"] = profile["available_minutes"]
    if conditions.get("query") and not (
        target or any(word in message for word in ("같은 운동", "그 운동", "시간만"))
        or (requested_minutes(message) is not None and re.search(r"분\s*(만|으로)", message))
    ):
        conditions.pop("query")
    if "전신" in message or "부위 상관없" in message:
        conditions.pop("category_id", None)
    if re.search(r"맨몸|(?:장비|" + "|".join(GEAR_NAMES) + r")(?:는|은|가|도)?\s*(?:없이|없)", message):
        conditions.pop("equipment_id", None)
        conditions.pop("owned", None)
    if conditions and DURATION_ONLY.fullmatch(message.strip()):
        conditions["duration_only"] = True
    if memory.get("last_intent") == "home" and memory.get("last_response"):
        conditions["previous_response"] = memory["last_response"]
    if not conditions.get("duration_only"):
        conditions.pop("strength_roles", None)
        if not target:
            conditions.pop("home_preferences", None)
    for name in ("goal", "level", "equipment_ids", "excluded_exercises"):
        if profile.get(name):
            conditions[name] = profile[name]
    return conditions


def _home_proposal(
    result: dict, conditions: dict, target: dict | None, schedule: ScheduleItem | None = None,
) -> PlanDraft | None:
    plan = result.get("plan")
    if plan is None:
        return None
    if roles := plan.get("planned_roles"):
        conditions = {**conditions, "strength_roles": roles}
    return PlanDraft(
        title="홈트레이닝",
        kind="home",
        start_at=schedule.start_at if schedule and schedule.start_at else target["start_at"] if target else None,
        duration_seconds=plan["total_seconds"],
        details={
            "conditions": conditions,
            "warmup_seconds": plan["warmup_seconds"],
            "cooldown_seconds": plan["cooldown_seconds"],
            "equipment_used": sorted({gear for item in plan["checklist"] for gear in item.get("equipment_ids", [])}),
            **{key: plan[key] for key in ("strength_seconds", "cardio_seconds") if key in plan},
            **({"rationale": plan["rationale"]} if plan.get("rationale") else {}),
            **({"schedule_date": schedule.date.isoformat()} if schedule and schedule.date else {}),
            **{key: target["details"][key] for key in ("running_origin", "replan_reason") if target and key in target["details"]},
        },
        checklist=plan["checklist"],
    )


def _home_turn(
    memory: dict, profile: dict, message: str, target: dict | None, schedule: ScheduleItem | None,
    *, exercise_penalties: dict[int, int], weekly_count: int = 0, weekly_dates: list[str] | None = None,
) -> tuple[dict, dict, int | None]:
    context = _home_context(memory, profile, message, target)
    context["exercise_penalties"] = exercise_penalties
    weekly = weekly_count > 0
    if weekly:
        context["weekly_routine_count"] = weekly_count
        context["weekly_dates"] = weekly_dates or []
    explicit_equipment_id = None
    if schedule:
        context["schedule_minutes"] = schedule.limit_minutes()
    if gear := EXPLICIT_ONLY_GEAR.search(message):
        declared, _, _ = declared_gear(message)
        if declared == [GEAR_NAMES[gear[1]]] and declared[0] != CHAIR_ID:
            explicit_equipment_id = declared[0]
    default_time = weekly and context.get("schedule_minutes") is None and not context.get("available_minutes")
    if default_time:
        context["available_minutes"] = WEEKLY_HOME_MINUTES
    prompt = f"{message}\n해당 날짜의 홈트레이닝 체크리스트를 만들어 줘." if weekly else message
    result = run_home_workout(prompt, context=context)
    if default_time and result.get("plan"):
        result["message"] += f" 운동 시간이 정해지지 않아 {WEEKLY_HOME_MINUTES}분 한도를 사용했어요."
    fields = ("available_minutes", "category_id", "equipment_id", "query", "owned")
    conditions = {key: context[key] for key in fields if key in context}
    conditions.update({
        key: value for key, value in result.get("conditions", {}).items()
        if value is not None and (key != "owned" or result["conditions"].get("equipment_id") is not None)
    })
    if result.get("missing_equipment"):
        conditions.pop("equipment_id", None)
        conditions.pop("owned", None)
    return result, conditions, explicit_equipment_id


def _explicit_running(message: str) -> bool:
    return bool(RUNNING.search(message)) and not NO_RUNNING.search(message) and not re.search(
        r"(?:러닝|런닝|달리기|조깅)(?:은|는|을|를)?\s*(?:말고|대신)", message,
    )


def _select_pending_weekly(message: str, memory: dict, today: date, week_start: date | None) -> tuple[str, str | None]:
    entries = memory.get("pending_weekly", [])
    gear_reply = bool(declared_gear(message)[0])
    if not entries or not (has_schedule_anchor(message) or PACE.search(message) or requested_minutes(message) or gear_reply):
        return message, None
    options = [(entry, ScheduleItem.model_validate(entry["schedule"])) for entry in entries]
    specific_date = DATE.search(message) or RELATIVE.search(message) or WEEK.search(message)
    days = weekday_numbers(message)
    if specific_date:
        day = parse_schedule(message, today, kind="home", selected_week=week_start)[0].date
        options = [(entry, item) for entry, item in options if item.date == day]
    elif days:
        options = [(entry, item) for entry, item in options if item.date and item.date.weekday() in days]
    elif memory.get("pending_schedule"):
        options = [(entry, item) for entry, item in options if entry["key"] == memory.get("active_weekly")] or options
    if _explicit_running(message):
        options = [(entry, item) for entry, item in options if item.kind == "running"]
    elif HOME_SIGNAL.search(message) or gear_reply:
        options = [(entry, item) for entry, item in options if item.kind == "home"]
    if not options:
        return message, None
    if len(options) > 1:
        if CLOCK.search(PACE.sub("", message)) or PACE.search(message) or requested_minutes(message) or gear_reply:
            memory["weekly_reply"] = message
        dates = ", ".join(dict.fromkeys(item.date.isoformat() for _, item in options if item.date))
        return message, f"어느 날짜의 운동인가요? 확인을 기다리는 일정은 {dates}입니다."
    selected, schedule = options[0]
    memory["active_weekly"] = selected["key"]
    memory["pending_workout_request"] = selected["request"]
    earlier = memory.pop("weekly_reply", "")
    if earlier:
        details = parse_schedule(earlier, today, kind=schedule.kind, remembered_date=schedule.date)[0]
        for field in ("start_time", "deadline_time", "preferred_minutes", "maximum_minutes", "pace"):
            if (value := getattr(details, field)) is not None:
                setattr(schedule, field, value)
        if schedule.kind == "home" and declared_gear(earlier)[0]:
            message = f"{message}\n{earlier}"
    memory["pending_schedule"] = schedule.model_dump(mode="json")
    return message, None


def _update_pending_weekly(memory: dict, schedule: ScheduleItem, *, complete: bool) -> None:
    key = memory.get("active_weekly")
    if not key:
        return
    entries = memory.get("pending_weekly", [])
    if complete:
        memory["pending_weekly"] = [entry for entry in entries if entry["key"] != key]
        memory.pop("active_weekly", None)
    else:
        for entry in entries:
            if entry["key"] == key:
                entry["schedule"] = schedule.model_dump(mode="json")
                break


def _single_schedule(
    message: str, running_changes: dict | None, memory: dict, today: date, week_start: date | None,
    *, workout_kind: str | None = None,
) -> ScheduleItem | None:
    pending_data = memory.get("pending_schedule")
    pending = ScheduleItem.model_validate(pending_data) if pending_data else None
    explicit_run = _explicit_running(message)
    running = running_changes is not None or explicit_run or (
        pending is not None and pending.kind == "running" and not HOME_SIGNAL.search(message)
    )
    kind = workout_kind or ("running" if running else "home")
    relevant = bool(workout_kind or running_changes is not None or explicit_run or HOME_SIGNAL.search(message) or pending)
    if not message or not relevant or not (
        has_schedule_anchor(message)
        or workout_kind == "running"
        or (explicit_run and not re.search(r"사용법|뜻|뭐야|무엇", message))
        or ((running_changes is not None or (pending and pending.kind == kind)) and (
            PACE.search(message) or requested_minutes(message) or (kind == "home" and declared_gear(message)[0])
        ))
    ):
        return None

    form_start = (running_changes or {}).get("start_at")
    if form_start:
        try:
            form_start = seoul_time(datetime.fromisoformat(form_start) if isinstance(form_start, str) else form_start)
        except (ValueError, TypeError):
            form_start = None
    anchor = pending.date if pending and pending.kind == kind else None
    if form_start and anchor is None:
        anchor = form_start.date()
    item = parse_schedule(message, today, kind=kind, selected_week=week_start, remembered_date=anchor)[0]
    has_clock = bool(CLOCK.search(PACE.sub("", message)))
    if pending and pending.kind == kind and (pending.date is None or item.date == pending.date):
        for field in ("preferred_minutes", "maximum_minutes", "pace"):
            if getattr(item, field) is None:
                setattr(item, field, getattr(pending, field))
        if item.start_time is None and not has_clock:
            item.start_time = pending.start_time or (pending.start_at.time() if pending.start_at else None)
        if item.deadline_time is None and "마감 시각" not in item.missing:
            item.deadline_time = pending.deadline_time or (pending.deadline_at.time() if pending.deadline_at else None)
    if item.start_time is None and form_start and item.date == form_start.date() and not has_clock:
        item.start_time = form_start.time()
    if item.date and item.start_time:
        item.start_at = datetime.combine(item.date, item.start_time, SEOUL)
    if item.date and item.deadline_time:
        item.deadline_at = datetime.combine(item.date, item.deadline_time, SEOUL)
    if item.start_time is not None and "시작 시각" in item.missing:
        item.missing.remove("시작 시각")
    if item.start_at and item.deadline_at and item.limit_minutes() is not None and item.limit_minutes() < 1:
        if "시작 이후의 마감 시각" not in item.missing:
            item.missing.append("시작 이후의 마감 시각")
    return item


def _running_proposal(
    result: dict, conditions: dict, course: dict | None, schedule: ScheduleItem | None = None,
) -> PlanDraft | None:
    if result["status"] == "replanned":
        indoor = result["alternative"]
        return PlanDraft(
            title="러닝 대체 홈트레이닝",
            kind="home",
            start_at=indoor["start_at"],
            duration_seconds=indoor["total_seconds"],
            details={
                "conditions": {"available_minutes": indoor["available_minutes"],
                               "equipment_id": conditions.get("indoor_equipment_id")},
                "warmup_seconds": indoor["warmup_seconds"],
                "cooldown_seconds": indoor["cooldown_seconds"],
                "replan_reason": result["reason"],
                "running_origin": {"conditions": conditions, "course": course},
            },
            checklist=indoor["checklist"],
        )
    if result["status"] not in {"proposed", "running_draft"}:
        return None
    estimate = result.get("estimate")
    minutes = min(conditions["available_minutes"], conditions["hard_limit_minutes"] or conditions["available_minutes"])
    return PlanDraft(
        title="동네 러닝",
        kind="running",
        start_at=result.get("start_at"),
        duration_seconds=estimate["expected_moving_seconds"] if estimate else minutes * 60,
        details={
            "conditions": conditions, "course": course,
            **({"estimate": estimate} if estimate else {"target_distance_m": result["target_distance_m"]}),
            **({"preferred_start_at": result["preferred_start_at"]} if result.get("preferred_start_at") else {}),
            **({"schedule_date": schedule.date.isoformat()} if schedule and schedule.date else {}),
            **({"deadline_at": schedule.deadline_at.isoformat()} if schedule and schedule.deadline_at else {}),
            **({"rain_summary": result["rain_summary"]} if result.get("rain_summary") else {}),
            **({"weather_reason": result["reason"]} if result.get("reason") else {}),
            **({"weather_preview": result["weather_preview"]} if result.get("weather_preview") else {}),
        },
        checklist=[{"name": "러닝"}],
    )


def _lighter_home(target: dict) -> PlanDraft | None:
    checklist = []
    reduced_seconds = 0
    for saved_item in target["checklist"]:
        item = {key: value for key, value in saved_item.items() if key != "id"}
        sets, work = item.get("sets"), item.get("work_seconds")
        if sets and work:
            rest = item.get("rest_seconds") or 0
            if sets > 1:
                item["sets"] = sets - 1
                reduced_seconds += work + rest
            elif work > 1:
                item["work_seconds"] = max(1, work * 3 // 4)
                reduced_seconds += work - item["work_seconds"]
        checklist.append(item)
    if not 0 < reduced_seconds < target["duration_seconds"]:
        return None
    details = {
        **target["details"], "schedule_date": target["workout_date"],
        "rationale": "기존 동작을 유지하면서 세트 수나 운동 시간을 줄였어요. 휴식은 그대로예요.",
    }
    if strength_seconds := details.get("strength_seconds"):
        details["strength_seconds"] = max(0, strength_seconds - reduced_seconds)
    return PlanDraft(
        title=target["title"], kind="home", start_at=target["start_at"], details=details,
        duration_seconds=target["duration_seconds"] - reduced_seconds, checklist=checklist,
    )


class ChatService:
    def __init__(self, db: HomeFitDB, *, logging_enabled: bool = True):
        self.db = db
        self.logging_enabled = logging_enabled

    def _target(
        self, profile_id: str, message: str, plan_id: int | None, week_start: date | None, *, update: bool = False,
    ) -> tuple[dict | None, str | None]:
        if plan_id is not None:
            return self.db.get_plan(profile_id, plan_id), None
        exact_weekday = TARGET_WEEKDAY.search(message)
        is_change = update or bool(CHANGE_PLAN.search(message) and (has_schedule_anchor(message) or HOME_SIGNAL.search(message)
                                                                  or RUNNING.search(message) or "일정" in message))
        if not exact_weekday and not is_change:
            return None, None
        if has_multiple_days(message):
            return None, "어느 날짜의 운동 일정을 바꿀지 하나씩 알려 주세요."
        today = datetime.now(SEOUL).date()
        plain_weekday = DAY.search(message) if not any(pattern.search(message) for pattern in (DATE, RELATIVE, WEEK)) else None
        if exact_weekday or (week_start and plain_weekday):
            digit = WEEKDAYS.index((exact_weekday or plain_weekday)[1])
            anchor = week_start or today
            day = anchor + timedelta(days=digit - anchor.weekday())
        else:
            day = parse_schedule(message, today, kind="home", selected_week=week_start)[0].date
        if not day:
            return None, "어느 날짜의 운동 일정을 바꾸고 싶은지 알려 주세요."
        plans = self.db.list_plans(profile_id, day, day) + self.db.list_plans(profile_id, day, day, draft=True)
        if len(plans) > 1 and is_change:
            sports = [(match.start(), kind) for signal, kind in ((RUNNING, "running"), (STRENGTH_SIGNAL, "home"))
                      if (match := signal.search(message))]
            if sports:
                kind = min(sports)[1]
                plans = [plan for plan in plans if plan["kind"] == kind]
        if len(plans) == 1:
            return plans[0], None
        return None, (
            f"{day.isoformat()}에 일정이 여러 개 있어요. 바꿀 일정을 선택해 주세요."
            if plans else f"{day.isoformat()}에 저장된 운동 일정이 없어요."
        )

    def _edit_turn(
        self, profile: dict, memory: dict, edits: list[PlanRevision], today: date, week_start: date | None,
    ) -> dict:
        profile_id = profile["id"]
        recent = memory.get("last_planner_entries", [])
        legacy_draft = memory.get("last_draft", {})
        legacy_day = legacy_draft.get("details", {}).get("schedule_date") or (legacy_draft.get("start_at") or "")[:10]
        dates = [
            [item.date for item in parse_schedule(edit.text, today, kind="home", selected_week=week_start)
             if item.date is not None]
            for edit in edits
        ]
        # The date in a move-only clause is the destination. Other clauses can identify the previous batch.
        hints = {days[0] for edit, days in zip(edits, dates) if days and (edit.action != "move_run" or len(days) > 1)}
        if legacy_day:
            hints.add(date.fromisoformat(legacy_day))

        def candidates(kind, source):
            if source:
                days = {source}
            else:
                ids = [entry["id"] for entry in recent if entry["kind"] == kind]
                if ids:
                    getter = self.db.get_meal_plan if kind == "meal" else self.db.get_plan
                    matches = []
                    for plan_id in ids:
                        try:
                            plan = getter(profile_id, plan_id)
                        except RecordNotFound:
                            continue
                        if plan["kind"] == kind:
                            matches.append(plan)
                    return matches
                days = hints
            matches = []
            for day in sorted(days):
                if kind == "meal":
                    matches.extend(self.db.list_meal_plans(profile_id, day, day))
                else:
                    matches.extend(plan for is_draft in (False, True)
                                   for plan in self.db.list_plans(profile_id, day, day, draft=is_draft)
                                   if plan["kind"] == kind)
            return matches

        result = {"status": "needs_clarification", "message": "변경할 운동이나 식단을 확인해 주세요."}
        messages = []
        workout_edits = []
        for edit, days in zip(edits, dates):
            moving = edit.action == "move_run"
            if len(days) > (2 if moving else 1) or (moving and not days):
                messages.append("변경할 일정과 날짜를 하나씩 알려 주세요.")
                continue
            source = days[0] if days and (not moving or len(days) == 2) else None
            kind = {"ease_home": "home", "move_run": "running", "replace_meal": "meal"}[edit.action]
            plans = candidates(kind, source)
            label = {"home": "홈트", "running": "러닝", "meal": "식단"}[kind]
            if kind == "meal":
                if named := next((slot for name, slot in MEAL_SLOTS.items() if name in edit.text), None):
                    if timed_matches := [plan for plan in plans if meal_slot(plan["start_at"]) == named]:
                        plans = timed_matches
                    else:
                        plans = [plan for plan in plans if plan["start_at"] is None]
            if len(plans) != 1:
                prefix = f"{source:%Y-%m-%d} " if source else ""
                messages.append(f"{prefix}바꿀 {label} 일정을 플래너에서 선택해 주세요."
                                if plans else f"{prefix}바꿀 {label} 일정을 찾지 못했어요.")
                continue
            target, = plans
            if kind == "meal":
                if result.get("_meal_replacement"):
                    messages.append("추가로 바꿀 식단을 하나씩 선택해 주세요.")
                    continue
                replacement = change_saved_meal(edit.text, self.db, profile, today, target_id=target["id"],
                                                week_start=week_start, default_date=None)
                messages.append(replacement["message"])
                if "_meal_replacement" in replacement:
                    result.update({key: replacement[key] for key in ("meal", "meal_day", "_meal_replacement")})
                continue
            source_day = date.fromisoformat(target["workout_date"])
            if any(original["id"] == target["id"] for original, _ in workout_edits):
                continue
            if not moving:
                draft = _lighter_home(target)
                if draft is None:
                    messages.append(f"{source_day:%Y-%m-%d} 홈트의 세트나 운동 시간을 확인해 주세요.")
                    continue
                messages.append(f"{source_day:%Y-%m-%d} 홈트의 세트나 운동 시간을 줄였어요.")
            else:
                destination = days[-1]
                if destination == source_day:
                    messages.append(f"러닝은 이미 {destination:%Y-%m-%d}에 있어요.")
                    continue
                if target["start_at"]:
                    prior_start = datetime.fromisoformat(target["start_at"])
                    schedule = parse_schedule(edit.text, today, kind="running", selected_week=week_start)[-1]
                    start = datetime.combine(destination, schedule.start_time or prior_start.time(), SEOUL)
                    outcome, _, draft = self._running_turn(
                        profile, {}, {"start_at": start.isoformat()}, edit.text, target, schedule,
                    )
                    result["model_calls"] = result.get("model_calls", 0) + outcome.get("model_calls", 0)
                    if outcome["status"] != "proposed" or draft is None:
                        messages.append(f"{destination:%Y-%m-%d} 러닝을 확정할 수 없어요. {outcome['message']}")
                        continue
                    draft.title = target["title"]
                else:
                    details = {**target["details"], "schedule_date": destination.isoformat()}
                    for key in ("weather_preview", "rain_summary", "weather_reason"):
                        details.pop(key, None)
                    for key in ("preferred_start_at", "deadline_at"):
                        if value := details.get(key):
                            previous_time = datetime.fromisoformat(value).time()
                            details[key] = datetime.combine(destination, previous_time, SEOUL).isoformat()
                    draft = PlanDraft(
                        title=target["title"], kind="running", duration_seconds=target["duration_seconds"],
                        details=details, checklist=[{key: value for key, value in item.items() if key != "id"}
                                                   for item in target["checklist"]],
                    )
                messages.append(f"러닝을 {source_day:%Y-%m-%d}에서 {destination:%Y-%m-%d}(으)로 옮겼어요.")
            workout_edits.append((target, draft))
            emit("REPLAN_TRIGGERED", {"plan_id": target["id"], "reason": edit.action})
        if workout_edits or result.get("_meal_replacement"):
            result.update(status="revised", message="확인한 일정의 변경을 플래너에 반영했어요.")
        return {**result, "_workout_edits": workout_edits, "revision_items": messages}

    def _running_turn(
        self, profile: dict, memory: dict, changes: dict, message: str, target: dict | None,
        schedule: ScheduleItem | None = None, *, indoor_if_rain: bool = False,
    ) -> tuple[dict, dict, PlanDraft | None]:
        previous = memory.get("running_conditions", {})
        origin = target["details"].get("running_origin", {}) if target else {}
        if target:
            if target["kind"] == "running":
                previous = target["details"].get("conditions", {})
            else:
                legacy_match = previous if previous.get("start_at") == target.get("start_at") else {}
                previous = origin.get("conditions", {
                    **legacy_match,
                    "available_minutes": target["details"].get("conditions", {}).get("available_minutes", profile.get("available_minutes")),
                })
            if memory.get("running_replan_target") == target["id"]:
                previous = {**previous, **memory.get("running_conditions", {})}
        conditions = {
            key: profile[key]
            for key in ("available_minutes", "weight_kg", "allow_indoor")
            if key in profile
        }
        equipment = profile.get("equipment_ids") or []
        if len(equipment) == 1 and equipment[0] != CHAIR_ID:
            conditions["indoor_equipment_id"] = equipment[0]
        conditions.update(previous)
        if (pace := profile.get("running_pace")) and (target is None or not conditions.get("pace")):
            conditions["pace"] = pace
        if target and target["kind"] == "home":
            conditions["allow_indoor"] = False
        if schedule is None and (minutes := requested_minutes(message)) is not None:
            conditions["available_minutes"] = minutes
        if preference := INDOOR_PREFERENCE.search(message):
            choice = preference["choice"]
            conditions["allow_indoor"] = choice in {"허용", "가능", "좋아"}
        elif indoor_if_rain or re.search(r"(?:비\s*(?:가\s*)?(?:오면|오거나|오면은)|날씨가\s*안\s*좋으면)[^.!?\n]{0,16}실내", message):
            conditions["allow_indoor"] = True
            if indoor_if_rain:
                conditions["indoor_if_rain"] = True
        elif WEATHER_CONDITION.search(message) and declared_gear(message)[0]:
            conditions["allow_indoor"] = True
        if ("실내" in message or indoor_if_rain or WEATHER_CONDITION.search(message)) and conditions.get("allow_indoor"):
            declared, excluded, restricted = declared_gear(message)
            valid_gears = set(EQUIPMENT_IDS) | {BODYWEIGHT_ID}
            indoor_gear = [gear for gear in [*declared, *([] if restricted else equipment)]
                           if gear in valid_gears and gear not in excluded]
            if indoor_gear:
                prior_gear = conditions.get("indoor_equipment_id")
                if declared:
                    conditions["indoor_equipment_id"] = indoor_gear[0]
                elif prior_gear not in indoor_gear and indoor_if_rain:
                    conditions["indoor_equipment_id"] = BODYWEIGHT_ID if BODYWEIGHT_ID in indoor_gear else indoor_gear[0]
        conditions.update(changes)
        if target and (start := changes.get("start_at")):
            start = seoul_time(datetime.fromisoformat(start) if isinstance(start, str) else start)
            schedule = (schedule or ScheduleItem(kind="running")).model_copy(update={
                "date": start.date(), "start_time": start.time(), "start_at": start,
            })
        if schedule is not None:
            if not target:
                conditions.pop("hard_limit_minutes", None)
                if schedule.start_at is None:
                    conditions.pop("start_at", None)
            if schedule.start_at is not None:
                conditions["start_at"] = schedule.start_at.isoformat()
            if schedule.pace is not None:
                conditions["pace"] = schedule.pace
            reference = seoul_time(datetime.fromisoformat(target["start_at"])) if target and target.get("start_at") else None
            hard_limit = schedule.hard_limit_minutes(reference)
            if hard_limit is not None and hard_limit < 1:
                return {"status": "needs_clarification", "message": "시작 이후의 마감 시각을 알려 주세요."}, conditions, None
            if hard_limit is not None:
                conditions["hard_limit_minutes"] = hard_limit
            if preferred := schedule.preferred_minutes or hard_limit:
                conditions["available_minutes"] = preferred
        if target:
            if target["start_at"] and not (changes.get("start_at") or (schedule and schedule.start_at)):
                conditions["start_at"] = target["start_at"]
            elif not (changes.get("start_at") or (schedule and schedule.start_at)):
                conditions.pop("start_at", None)
            if conditions.get("start_at") and target["details"].get("deadline_at") and not (schedule and schedule.deadline_at):
                value = conditions["start_at"]
                start = seoul_time(datetime.fromisoformat(value) if isinstance(value, str) else value)
                deadline_time = datetime.fromisoformat(target["details"]["deadline_at"]).time()
                deadline = datetime.combine(start.date(), deadline_time, SEOUL)
                minutes = int((deadline - start).total_seconds() // 60)
                if minutes < 1:
                    return {"status": "needs_clarification", "message": "마감 시각보다 먼저 시작하도록 시각을 골라 주세요."}, conditions, None
                conditions["hard_limit_minutes"] = min(minutes, conditions.get("hard_limit_minutes") or minutes)
                schedule = (schedule or ScheduleItem(kind="running", date=start.date())).model_copy(
                    update={"deadline_at": deadline},
                )
        missing = [
            label for key, label in (
                ("available_minutes", "가용 시간"), ("pace", "페이스"),
            ) if not conditions.get(key)
        ]
        if missing:
            particle = "를" if missing[-1] == "페이스" else "을"
            return {"status": "needs_clarification", "message": f"{', '.join(missing)}{particle} 알려 주세요."}, conditions, None
        course = (origin.get("course") or target["details"].get("course")) if target else None
        if course is None:
            saved = self.db.get_course(profile["id"])
            course = saved["course"] if saved else None
        start_at = conditions.pop("start_at", None)
        try:
            if course is None:
                inputs = RunningPreferences.model_validate(conditions)
            elif start_at:
                inputs = RunningRequest.model_validate({**conditions, "course": course, "start_at": start_at})
            else:
                inputs = RunningConditions.model_validate({**conditions, "course": course})
        except ValidationError:
            return {
                "status": "needs_clarification",
                "message": "러닝 시작 시각, 가용 시간과 페이스를 확인해 주세요.",
            }, previous, None
        conditions = inputs.model_dump(mode="json", exclude={"course"})
        if isinstance(inputs, RunningRequest):
            result = run_running_workout(inputs.model_dump(mode="json"))
        else:
            if start_at:
                start_at = seoul_time(datetime.fromisoformat(start_at) if isinstance(start_at, str) else start_at).isoformat()
            if schedule is None:
                day = datetime.fromisoformat(start_at).date() if start_at else datetime.now(SEOUL).date()
                schedule = ScheduleItem(kind="running", date=day)
            if course is None:
                if target and start_at:
                    return {
                        "status": "needs_clarification", "needs_running_course": True,
                        "message": "코스를 저장한 뒤 시작 시각의 날씨를 확인할 수 있어요.",
                    }, conditions, None
                if start_at and schedule.date is None:
                    schedule = schedule.model_copy(update={"date": datetime.fromisoformat(start_at).date()})
                result = {
                    "status": "running_draft", "needs_running_course": True,
                    "target_distance_m": inputs.target_distance_m(),
                    "preferred_start_at": start_at,
                    "message": "목표 거리로 러닝 초안을 만들었어요. 코스와 시작 시각을 정하면 날씨를 확인해요.",
                }
            else:
                result = {
                    "status": "running_draft", "estimate": inputs.estimate(),
                    "message": "러닝 초안을 만들었어요. 주간 플래너에서 시작 시각을 정하면 날씨와 시간 조건을 확인해요.",
                }
                if schedule.date and "저녁" in message and (WEATHER_BRANCH.search(message) or WEATHER_QUESTION.search(message)):
                    result.update(evening_rain_preview(inputs.course, schedule.date))
            emit("DECISION_MADE", {"by": "rules", "decision": "running_draft",
                                   "reason": "시작 시각을 선택하면 날씨와 시간 조건을 확인해요."})
        result["conditions"] = {
            key: conditions[key]
            for key in ("available_minutes", "hard_limit_minutes", "pace", "allow_indoor", "indoor_if_rain", "indoor_equipment_id")
        }
        return result, conditions, _running_proposal(result, conditions, course, schedule)

    def _weekly_turn(
        self, message: str, profile: dict, memory: dict, week_start: date | None, running_changes: dict | None,
    ) -> tuple[dict, dict[str, PlanDraft]]:
        today = datetime.now(SEOUL).date()
        tasks, model_calls = analyze_weekly_schedule(message, today, week_start)
        weekly_items, pending = [], []
        proposals = {}
        home_results = {}
        home_indices: Counter = Counter()
        saved_penalties = {}
        batch_penalties: Counter[int] = Counter()
        group_dates: dict[tuple, list[str]] = {}
        for schedule, request in tasks:
            if schedule.kind == "home" and not schedule.missing:
                group_dates.setdefault((request, schedule.limit_minutes()), []).append((schedule.date or today).isoformat())
        run_settings = {key: value for key, value in (running_changes or {}).items() if key != "start_at"}
        # Check weather for running first so that home exercise searches cannot use its entire budget.
        running_results = {
            index: self._running_turn(profile, memory, run_settings, request, None, schedule)
            for index, (schedule, request) in enumerate(tasks)
            if schedule.kind == "running" and not schedule.missing
        }
        for index, (schedule, request) in enumerate(tasks):
            draft = None
            if schedule.missing:
                outcome = {"status": "needs_clarification", "message": f"{', '.join(schedule.missing)}을 알려 주세요."}
            elif schedule.kind == "running":
                outcome, _, draft = running_results[index]
                model_calls += outcome.get("model_calls", 0)
            else:
                key = (request, schedule.limit_minutes())
                day = schedule.date or today
                monday = day - timedelta(days=day.weekday())
                if monday not in saved_penalties:
                    saved_penalties[monday] = Counter(self.db.home_exercise_penalties(profile["id"], today, day))
                penalties = saved_penalties[monday] + batch_penalties
                if key not in home_results:
                    outcome, conditions, _ = _home_turn(
                        memory, profile, request, None, schedule, exercise_penalties=penalties,
                        weekly_count=len(group_dates[key]), weekly_dates=group_dates[key],
                    )
                    home_results[key] = outcome, conditions
                    model_calls += outcome.get("model_calls", 0)
                outcome, conditions = home_results[key]
                if "strength_plans" in outcome:
                    plan = outcome["strength_plans"][home_indices[key]]
                    home_indices[key] += 1
                    outcome = {**outcome, "plan": plan}
                    if plan is None and outcome["status"] == "proposed":
                        outcome.update(status="unavailable", message="이날의 운동 역할에 맞고 장비가 확인된 후보를 찾지 못했어요.")
                elif candidates := outcome.get("verified_candidates"):
                    plan = home_checklist(
                        candidates, outcome["plan"]["available_minutes"], level=profile.get("level", "beginner"),
                        weekly=True, penalties=penalties, goal=profile.get("goal", ""),
                        full_body=conditions.get("full_body", False),
                    )
                    outcome = {**outcome, "plan": plan}
                draft = _home_proposal(outcome, conditions, None, schedule)
                if draft:
                    for item in draft.checklist:
                        if item.exercise_id is not None:
                            batch_penalties[item.exercise_id] += PLANNED_EXERCISE_PENALTY
            if outcome["status"] in {"needs_clarification", "running_draft"}:
                pending.append((schedule, request))
            chair_retry_message = None
            if schedule.date and not draft and any(item.get("chair_confirmation") for item in outcome.get("decisions", [])):
                description = request
                for pattern in (WEEK, DATE, RELATIVE, DAY_LIST, DAY):
                    description = pattern.sub("", description)
                chair_retry_message = f"{schedule.date.isoformat()} 홈트. {description.strip()}"
            proposal_id = uuid4().hex if draft else None
            if draft:
                proposals[proposal_id] = draft
            weekly_items.append({
                "schedule": schedule.model_dump(mode="json"), "status": outcome["status"],
                "message": outcome["message"], "proposal_id": proposal_id,
                "proposal": draft.model_dump(mode="json") if draft else None,
                "decisions": outcome.get("decisions", []),
                "chair_retry_message": chair_retry_message,
                "rain_summary": outcome.get("rain_summary"),
                "weather_error": outcome.get("weather_error"),
                "weather_preview": outcome.get("weather_preview"),
                "search_adjustments": outcome.get("search_adjustments", []),
            })

        for key in ("pending_schedule", "pending_workout_request", "pending_home_equipment", "active_weekly", "weekly_reply"):
            memory.pop(key, None)
        memory["pending_weekly"] = []
        for schedule, request in pending:
            if schedule.kind == "running":
                schedule = schedule.model_copy(update={
                    "pace": schedule.pace or run_settings.get("pace"),
                    "preferred_minutes": schedule.preferred_minutes or run_settings.get("available_minutes"),
                })
            memory["pending_weekly"].append({"key": uuid4().hex, "schedule": schedule.model_dump(mode="json"), "request": request})
        if proposals:
            summary = f"운동 일정 {len(proposals)}개를 만들었어요. 시작 시각은 주간 플래너에서 설정할 수 있어요."
        elif weekly_items:
            summary = "아래에서 날짜별 운동을 준비하는 데 필요한 조건을 확인해 주세요."
        else:
            summary = "요일과 그날 할 운동을 함께 적어 주세요."
        return {
            "status": "weekly_proposed" if proposals else "needs_clarification" if pending or not tasks else "unavailable",
            "message": summary,
            "schedule_items": [entry["schedule"] for entry in weekly_items],
            "weekly_items": weekly_items,
            "model_calls": model_calls,
        }, proposals

    def run(
        self, profile_id: str, session_id: str, message: str = "", *,
        running_changes: dict | None = None, target_plan_id: int | None = None,
        week_start: date | None = None, nutrition: NutritionRequest | None = None,
        default_date: date | None = None, target_meal_plan_id: int | None = None, running_title: str | None = None,
    ) -> dict:
        memory, revision = self.db.open_session(profile_id, session_id)
        profile = self.db.get_profile(profile_id)
        execution_id = uuid4().hex
        stream = EventStream(session_id, execution_id)
        events: list[dict] = []
        stream.subscribe(events.append)
        logging_agent = LoggingAgent(self.db) if self.logging_enabled else None
        if logging_agent is not None:
            stream.subscribe(logging_agent.receive)

        try:
            with stream.activate(), shared_tools():
                submitted_message = message
                if (nutrition is None and running_changes is None and target_plan_id is None
                        and target_meal_plan_id is None and wants_plan_revisions(message)):
                    edits, model_calls = route_plan_revisions(message)
                    emit("DECISION_MADE", {"decision": "revise_saved_plans", "actions": [edit.action for edit in edits]})
                    result = self._edit_turn(profile, memory, edits, datetime.now(SEOUL).date(), week_start)
                    result["model_calls"] = result.get("model_calls", 0) + model_calls
                    response = self._finish(profile_id, session_id, revision, execution_id, submitted_message, memory,
                                            result, None, {}, None, None, None)
                    return {**response, "events": events}
                pending_meal_change = memory.pop("pending_meal_change", None)
                meal_slot_hint = None
                if pending_meal_change and (slot := re.fullmatch(r"(아침|점심|저녁)(?:을|은|만|으로|로)?[.! ]*", message)):
                    message = pending_meal_change
                    meal_slot_hint = MEAL_SLOTS[slot[1]]
                route, route_model_calls, route_source = None, 0, "rules"
                if (nutrition is None and target_plan_id is None
                        and target_meal_plan_id is None and not meal_slot_hint):
                    route, route_model_calls, route_source = route_chat_request(message)
                if (nutrition is None and running_changes is None and target_plan_id is None
                        and (target_meal_plan_id is not None or (not (route and route.workout) and is_meal_change(message)))):
                    result = change_saved_meal(
                        message, self.db, profile, datetime.now(SEOUL).date(),
                        target_id=target_meal_plan_id, week_start=week_start, default_date=default_date, slot_hint=meal_slot_hint,
                    )
                    if result.pop("_meal_change_pending", False):
                        memory["pending_meal_change"] = message
                    response = self._finish(
                        profile_id, session_id, revision, execution_id, submitted_message, memory,
                        result, None, {}, None, None, None, default_date=default_date,
                    )
                    return {**response, "events": events}
                meal_request = nutrition
                meal_notice = None
                mixed_meal_text = None
                if route:
                    emit("DECISION_MADE", {
                        "decision": "chat_intent", "by": route_source, "workout_action": route.workout_action,
                        "workout_kind": route.workout_kind, "meal_requested": bool(route.meal),
                        "indoor_if_rain": route.indoor_if_rain,
                    })
                    if route.workout:
                        message, mixed_meal_text = route.workout, route.meal
                        if mixed_meal_text:
                            meal_notice = MEAL_SCOPE_NOTICE
                    elif route.meal:
                        message = route.meal
                        meal_request = nutrition_from_message(message) or NutritionRequest(
                            action="recommend", prefer_lower_fat=route.prefer_lower_fat,
                        )
                if meal_request is None and running_changes is None and target_plan_id is None and not (route and route.workout):
                    meal_request = nutrition_from_message(message)

                def include_meal(outcome, schedule=None, kind="home"):
                    if not mixed_meal_text or requested_meals(mixed_meal_text) not in (None, 2, 3):
                        return meal_notice
                    if route and route.workout_action == "update" and is_meal_change(mixed_meal_text):
                        outcome["meal_notice"] = "바꿀 식단을 플래너에서 선택하거나 날짜와 끼니를 알려 주세요."
                        return outcome["meal_notice"]
                    today = datetime.now(SEOUL).date()
                    parsed_food = parse_schedule(mixed_meal_text, today, kind="home", selected_week=week_start)[0]
                    meal_day = parsed_food.date or (schedule and schedule.date) or default_date or today
                    _add_schedule_meals(outcome, mixed_meal_text, profile, self.db, day=meal_day, kind=kind,
                                        prefer_lower_fat=bool(route and route.prefer_lower_fat))
                    if (route and route.meal_after_workout and outcome.get("meal")
                            and not parsed_food.start_time):
                        outcome["_meal_after_workout"] = True
                    return outcome.get("meal_notice")

                if meal_request is not None:
                    multiple_meal_days = MULTI_DAY_MEAL.search(message) or has_multiple_days(message)
                    count = requested_meals(message)
                    if meal_request.action in {"recommend", "daily"} and count in (2, 3):
                        meal_request = meal_request.model_copy(update={"action": "daily", "meal_count": count})
                    if meal_request.action in {"recommend", "daily"} and multiple_meal_days:
                        result = {"status": "needs_clarification", "message": "식단만 요청할 때는 날짜를 하나씩 지정해 주세요."}
                    elif meal_request.action in {"recommend", "daily"} and count and count > 3:
                        result = {"status": "needs_clarification", "message": MEAL_SCOPE_NOTICE}
                    else:
                        result = run_nutrition(meal_request, message, self.db, profile, execution_id)
                    if route_model_calls:
                        result["model_calls"] = result.get("model_calls", 0) + route_model_calls
                    response = self._finish(
                        profile_id, session_id, revision, execution_id, submitted_message, memory, result,
                        "nutrition", meal_request.model_dump(mode="json", exclude_none=True), None, None, None,
                        default_date=default_date,
                    )
                    return {**response, "events": events}

                creating = bool(route and route.workout_action == "create")
                if creating:
                    target, target_problem = None, None
                else:
                    target, target_problem = self._target(
                        profile_id, message, target_plan_id, week_start, update=bool(route and route.workout_action == "update"),
                    )
                if target_problem:
                    emit("DECISION_MADE", {"by": "rules", "decision": "needs_clarification", "reason": target_problem})
                    result = {"status": "needs_clarification", "message": target_problem, "model_calls": route_model_calls}
                    meal_notice = include_meal(result)
                    response = self._finish(
                        profile_id, session_id, revision, execution_id, submitted_message, memory,
                        result, None, {}, None, None, None,
                        default_date=default_date, meal_text=mixed_meal_text,
                    )
                    return {**response, "events": events, "meal_notice": response.get("meal_notice", meal_notice)}

                schedule = None
                used_default_run_date = False
                workout_message = message
                if target is None and (RUNNING.search(message) or HOME_SIGNAL.search(message)) and has_multiple_days(message):
                    result, proposals = self._weekly_turn(message, profile, memory, week_start, running_changes)
                    result["model_calls"] += route_model_calls
                    if mixed_meal_text and requested_meals(mixed_meal_text) in (None, 2, 3):
                        _add_schedule_meals(result, mixed_meal_text, profile, self.db)
                        meal_notice = None
                    response = self._finish(
                        profile_id, session_id, revision, execution_id, submitted_message, memory,
                        result, "schedule", {}, None, None, None, weekly_proposals=proposals,
                        default_date=default_date, meal_text=mixed_meal_text,
                    )
                    return {**response, "events": events, "meal_notice": response.get("meal_notice", meal_notice)}
                if target is None:
                    today = datetime.now(SEOUL).date()
                    schedule_memory = {} if mixed_meal_text or creating else memory
                    schedule_message, clarify_week = _select_pending_weekly(message, schedule_memory, today, week_start)
                    if clarify_week:
                        response = self._finish(
                            profile_id, session_id, revision, execution_id, submitted_message, memory,
                            {"status": "needs_clarification", "message": clarify_week}, None, {}, None, None, None,
                        )
                        return {**response, "events": events, "meal_notice": meal_notice}
                    workout_kind = route.workout_kind if route and route.workout_kind in ("home", "running") else None
                    schedule = _single_schedule(schedule_message, running_changes, schedule_memory, today, week_start,
                                                workout_kind=workout_kind)
                    if (schedule and schedule.kind == "running" and schedule.date is None
                            and (mixed_meal_text or not (schedule.start_time or schedule.deadline_time))
                            and not any(pattern.search(schedule_message) for pattern in (DATE, DAY, DAY_LIST, RELATIVE, WEEK))):
                        day = default_date or today
                        schedule.date = day
                        schedule.missing = [item for item in schedule.missing if item != "운동 날짜"]
                        if schedule.start_time is not None:
                            schedule.start_at = datetime.combine(day, schedule.start_time, SEOUL)
                        if schedule.deadline_time is not None:
                            schedule.deadline_at = datetime.combine(day, schedule.deadline_time, SEOUL)
                        used_default_run_date = True
                    elif schedule is None and running_changes is not None and not running_changes.get("start_at"):
                        schedule = ScheduleItem(kind="running", date=default_date or today)
                        used_default_run_date = True
                    if schedule and schedule.kind == "running":
                        schedule.missing = [item for item in schedule.missing if item != "시작 시각"]
                    if schedule:
                        emit("DECISION_MADE", {
                            "by": "rules", "reason": "요청의 날짜와 시각을 서울 시간으로 해석했어요.",
                            "has_date": schedule.date is not None, "has_start": schedule.start_at is not None,
                        })
                        pending = memory.get("pending_schedule", {})
                        if (
                            schedule.kind == pending.get("kind") == "home"
                            and memory.get("pending_workout_request")
                        ):
                            if declared_gear(schedule_message)[0]:
                                workout_message = f'{memory["pending_workout_request"]}\n{schedule_message}'
                            elif not HOME_SIGNAL.search(message):
                                workout_message = memory["pending_workout_request"]
                if schedule and schedule.missing:
                    memory["pending_schedule"] = schedule.model_dump(mode="json")
                    memory["pending_workout_request"] = workout_message[:1000]
                    _update_pending_weekly(memory, schedule, complete=False)
                    result = {
                        "status": "needs_clarification",
                        "message": f"{', '.join(schedule.missing)}을 알려 주세요.",
                        "schedule_items": [schedule.model_dump(mode="json")],
                    }
                    if route_model_calls:
                        result["model_calls"] = route_model_calls
                    meal_notice = include_meal(result, schedule, schedule.kind)
                    response = self._finish(
                        profile_id, session_id, revision, execution_id, submitted_message, memory, result,
                        f"{schedule.kind}_schedule", {}, None, None, None, default_date=default_date, meal_text=mixed_meal_text,
                    )
                    return {**response, "events": events, "meal_notice": response.get("meal_notice", meal_notice)}

                if target is None and not creating and schedule and schedule.kind == "running" and schedule.start_at:
                    pending = memory.get("pending_schedule", {})
                    if pending.get("kind") == "running" and pending.get("date") == schedule.date.isoformat():
                        drafts = self.db.list_plans(profile_id, schedule.date, schedule.date, draft=True)
                        running_drafts = [draft for draft in drafts if draft["kind"] == "running"]
                        if len(running_drafts) == 1:
                            target = running_drafts[0]

                if target is not None and (target["start_at"] is not None or target["kind"] != "running"):
                    emit("REPLAN_TRIGGERED", {
                        "plan_id": target["id"],
                        "reason": "사용자가 지정한 일정의 조건을 다시 검증해요.",
                    })
                explicit_equipment_id = None
                target_running = bool(target and (target["kind"] == "running" or _explicit_running(message)
                                                  or memory.get("running_replan_target") == target["id"]))
                if target and schedule is None:
                    day = date.fromisoformat(target["workout_date"])
                    parsed = parse_schedule(
                        message, day, kind="running" if target_running else "home", remembered_date=day,
                    )[0]
                    if parsed.date == day and (parsed.start_at or target_running):
                        schedule = parsed
                if running_changes is not None or target_running or (schedule and schedule.kind == "running"):
                    intent = "running"
                    result, conditions, proposal = self._running_turn(
                        profile, {} if creating else memory, running_changes or {}, message, target, schedule,
                        indoor_if_rain=bool(route and route.indoor_if_rain),
                    )
                    if used_default_run_date and result["status"] == "running_draft":
                        result["message"] = f"날짜는 {schedule.date.isoformat()}로 잡았어요. {result['message']}"
                    if proposal and target and target["kind"] == "running" and running_changes and running_changes.get("start_at"):
                        if proposal.kind == "running":
                            proposal.title = running_title or target["title"]
                        proposal.details["running_start_update"] = True
                        result["_running_start_update"] = True
                    if target and result["status"] == "needs_clarification":
                        memory["running_replan_target"] = target["id"]
                    else:
                        memory.pop("running_replan_target", None)
                else:
                    intent = "home"
                    today = datetime.now(SEOUL).date()
                    pending_gear = memory.get("pending_home_equipment")
                    if (not schedule and pending_gear and pending_gear.get("target_id") == target_plan_id
                            and declared_gear(message)[0] and not re.search(r"추천|루틴|체크리스트", message)):
                        workout_message = f'{pending_gear["request"]}\n{message}'
                        if pending_gear.get("date"):
                            default_date = date.fromisoformat(pending_gear["date"])
                    day = date.fromisoformat(target["workout_date"]) if target else (schedule and schedule.date) or default_date or today
                    penalties = self.db.home_exercise_penalties(
                        profile_id, today, day, exclude_plan_id=target["id"] if target else None,
                    )
                    result, conditions, explicit_equipment_id = _home_turn(
                        memory, profile, workout_message, target, schedule, exercise_penalties=penalties,
                    )
                    proposal = _home_proposal(result, conditions, target, schedule)
                    if result.get("missing_equipment") and (not schedule or target):
                        memory["pending_home_equipment"] = {
                            "request": workout_message[:1000], "date": day.isoformat(), "target_id": target_plan_id,
                        }
                    elif result["status"] != "answered":
                        memory.pop("pending_home_equipment", None)
                    if result["status"] == "answered":
                        intent = None
                if schedule and target is None:
                    result["schedule_items"] = [schedule.model_dump(mode="json")]
                    if result["status"] in {"needs_clarification", "running_draft"}:
                        memory["pending_schedule"] = schedule.model_dump(mode="json")
                        memory["pending_workout_request"] = workout_message[:1000]
                        _update_pending_weekly(memory, schedule, complete=False)
                    else:
                        memory.pop("pending_schedule", None)
                        memory.pop("pending_workout_request", None)
                        _update_pending_weekly(memory, schedule, complete=True)
                if route_model_calls:
                    result["model_calls"] = result.get("model_calls", 0) + route_model_calls
                meal_notice = include_meal(result, schedule, intent or "home")
                response = self._finish(
                    profile_id, session_id, revision, execution_id, submitted_message, memory, result,
                    intent, conditions, proposal, target, explicit_equipment_id, default_date=default_date,
                    meal_text=mixed_meal_text,
                )
                return {**response, "events": events, "meal_notice": response.get("meal_notice", meal_notice)}
        finally:
            if logging_agent is not None:
                logging_agent.flush()

    def _finish(
        self, profile_id: str, session_id: str, revision: int, execution_id: str, message: str,
        memory: dict, result: dict, intent: str | None, conditions: dict,
        proposal: PlanDraft | None, target: dict | None, explicit_equipment_id: int | None,
        *, weekly_proposals: dict[str, PlanDraft] | None = None, default_date: date | None = None,
        meal_text: str | None = None,
    ) -> dict:
        changed = {}
        if intent:
            key = f"{intent}_conditions"
            previous = target["details"].get("conditions", {}) if target else memory.get(key, {})
            changed = {
                field: conditions.get(field)
                for field in previous.keys() | conditions.keys()
                if previous.get(field) != conditions.get(field)
            }
            memory[key] = conditions
        summary = result["message"][:400]
        if meal := result.get("meal"):
            summary = f"{summary} 메뉴: {meal['name']}"[:400]
        if day := result.get("daily_meals"):
            names = ", ".join(entry["meal"]["name"] for entry in day["entries"])
            summary = f"{summary} 메뉴: {names}"[:400]
        if proposal:
            if target is None and proposal.start_at is None and default_date is not None:
                proposal.details.setdefault("schedule_date", default_date.isoformat())
            names = ", ".join(item.name for item in proposal.checklist)
            summary = f"{summary} 운동: {names}"[:400]
            memory["last_draft"] = proposal.model_dump(mode="json")
        memory.update({
            "last_request": message[:1000], "last_response": summary,
            "last_intent": intent, "changed_conditions": changed,
        })
        prepared_meals = result.pop("_prepared_meals", None)
        replacement = result.pop("_meal_replacement", None)
        workout_edits = result.pop("_workout_edits", [])
        running_start_update = result.pop("_running_start_update", False)
        meal_after_workout = result.pop("_meal_after_workout", False)
        meal_times = [] if replacement else meal_times_for_result(
            result, meal_text or message, default_date or datetime.now(SEOUL).date(),
        )
        meal_draft = None
        if meal_after_workout and result.get("meal"):
            recommendation_id = result["meal"]["recommendation_id"]
            if proposal and proposal.start_at and target is None and result["status"] == "proposed":
                meal_times = [(recommendation_id, proposal.start_at + timedelta(seconds=proposal.duration_seconds))]
            else:
                meal_times = []
                meal_draft = (recommendation_id, date.fromisoformat(result["meal_day"]))

        def save(meal_times, prepared_meals):
            return self.db.save_turn(
                profile_id, session_id, revision, memory, execution_id, proposal, target,
                replan=(
                    bool(not running_start_update and target and (target["start_at"] or target["kind"] != "running"))
                    or (target is None and result["status"] == "replanned")
                ),
                explicit_equipment_id=explicit_equipment_id,
                weekly_proposals=weekly_proposals,
                meal_times=meal_times, meal_draft=meal_draft, prepared_meals=prepared_meals,
                meal_replacement=replacement, workout_edits=workout_edits,
            )
        try:
            try:
                planner_entries, saved_meals = save(meal_times, prepared_meals)
            except MealBatchConflict as error:
                emit("ERROR_OCCURRED", {"code": "MEAL_BATCH_CONFLICT"})
                entries = [entry for entry in result.get("weekly_items", []) if entry.get("meal") or entry.get("daily_meals")]
                for entry in entries:
                    for key in ("meal", "daily_meals", "meal_slot", "meal_message"):
                        entry.pop(key, None)
                if entries:
                    entries[0]["meal_message"] = f"{error} 이번 식단 묶음의 저장을 보류했어요."
                planner_entries, saved_meals = save([], None)
            else:
                if prepared_meals:
                    emit("MEAL_RECOMMENDED", {"menu_ids": [meal["menu_id"] for meal, _ in prepared_meals.recommendations],
                                             "meal_count": len(prepared_meals.recommendations)})
                if replacement:
                    emit("MEAL_RECOMMENDED", {"menu_id": result["meal"]["menu_id"],
                                             "replaced_plan_id": replacement.target["id"]})
        except RecordConflict as error:
            emit("ERROR_OCCURRED", {"code": "SESSION_CONFLICT"})
            return {
                "status": "conflict",
                "message": str(error) if replacement or workout_edits else "요청 처리 중 대화나 설정이 바뀌어 이번 일정을 저장하지 못했어요. 다시 보내 주세요.",
                "session_id": session_id, "execution_id": execution_id,
                "memory_warning": str(error),
            }
        return {
            **result, "session_id": session_id, "execution_id": execution_id,
            "proposal": proposal.model_dump(mode="json") if proposal else None,
            "changed_conditions": changed,
            "target_plan_id": target["id"] if target else None,
            "saved_meals": saved_meals,
            "saved_plans": [plan for plan in planner_entries if plan["schedule_status"] == "confirmed"],
            "draft_plans": [plan for plan in planner_entries if plan["schedule_status"] == "draft"],
        }
