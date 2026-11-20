import re
from collections import Counter
from typing import Literal

from pydantic import BaseModel, Field

from .home_preferences import HomePreferences
from .workouts import BODYWEIGHT_ID, CHAIR_ID, PLANNED_EXERCISE_PENALTY, checklist_entry, timed_checklist, training_goal


Role = Literal["squat", "hinge", "lunge", "hip", "push", "pull", "core", "cardio"]
LOWER_ROLES = ("squat", "hinge", "lunge")
ROLE_LABELS = {
    "squat": "하체 · 스쿼트", "hinge": "하체 · 엉덩이와 허벅지 뒤", "lunge": "하체 · 런지",
    "hip": "하체 · 엉덩이 옆", "push": "상체 · 밀기", "pull": "상체 · 당기기", "core": "코어", "cardio": "유산소",
}
ROLE_CATEGORIES = {
    "squat": (9,), "hinge": (9, 12), "lunge": (9,), "hip": (9,), "push": (11, 13), "pull": (12, 13), "core": (10,),
}
# Names are wger search hints. Every result still needs its own equipment and movement checks.
SEARCH_HINTS = {
    "squat": ((3, "Dumbbell Goblet Squat"), (7, "Bodyweight Squat HD"), (3, "Dumbbell Front Squat"),
              (7, "Prisoner Squat"), (7, "Sumo Squats")),
    "hinge": ((3, "Dumbbell Romanian Deadlift"), (7, "Good Morning"), (3, "Dumbbell Deadlift")),
    "lunge": ((3, "Dumbbell Lunges Standing"), (7, "Reverse lunges"), (3, "Dumbbell Rear Lunge"), (7, "Lunges")),
    "push": ((7, "Push-Up"), (7, "Wide Push-Up"), (3, "Dumbbell Floor Press"), (7, "knee push-ups"),
             (3, "Single-arm dumbbell shoulder press")),
    "pull": ((3, "Bent Over Dumbbell Rows (Two Arms)"), (11, "Seated Band Row"), (6, "Pull-ups"),
             (3, "Bent Over Row")),
    "core": ((7, "Front Plank"), (7, "Side Plank"), (4, "Hollow Hold"), (4, "Crunches")),
}
MOVEMENT_PATTERNS = {
    "squat": re.compile(r"\bsquats?\b", re.I),
    "hinge": re.compile(r"deadlift|good morning|\brdl\b", re.I),
    "lunge": re.compile(r"lunges?|split squats?", re.I),
    "push": re.compile(r"(?:push|press)[ -]?ups?|floor press|shoulder press|bench\s*press", re.I),
    "pull": re.compile(r"\brows?\b|pull[ -]?ups?|chin[ -]?ups?", re.I),
    "core": re.compile(r"planks?|hollow hold|crunch|dead bug|bird dog|sit[ -]?ups?", re.I),
}
NON_STRENGTH_ROLES = re.compile(r"stretch|mobilit|rehab|dorsiflex|plantarflex|calf|rotator cuff|burpee", re.I)
UNSUPPORTED_EQUIPMENT = re.compile(r"\b(?:TRX|gymnastic rings?|suspension trainer)\b", re.I)
IMPACT = re.compile(r"\b(?:run(?:ning|s)?|jog\w*|jump\w*|hop\w*|sprint\w*|skip\w*|burpees?|plyometric\w*)\b", re.I)
KNEE_LOADING = re.compile(r"\b(?:squats?|lunges?|kneel\w*|step[ -]?ups?)\b", re.I)
# Only include variants with descriptions that establish the supported setup and movement.
KNEE_VARIANTS = {
    1202: ("hip", 9, 7, "Side Lying Hip Abduction", r"lying down on your side.*top leg straight.*lift your top leg"),
    1084: ("push", 11, 3, "Dumbbell Floor Press", r"flat on your back.*feet flat on the ground"),
    2635: ("pull", 12, 11, "Seated Band Row", r"sit on the floor.*legs straight out.*pull the band"),
    297: ("core", 10, 4, "Hollow Hold", r"lie on your back.*stretch your arms and legs"),
}


class StrengthDay(BaseModel):
    day_index: int = Field(ge=0, le=6)
    roles: list[Role] = Field(min_length=1, max_length=4)


class StrengthProgram(BaseModel):
    """Plan the movement roles for each date of a strength workout request."""

    days: list[StrengthDay] = Field(min_length=1, max_length=7)
    anchor_role: Role | None = None


class StrengthSelection(BaseModel):
    day_index: int = Field(ge=0, le=6)
    exercise_ids: list[int] = Field(max_length=4)


def strength_focus(message: str) -> str | None:
    if not re.search(r"근력|웨이트|전신|온몸|(?:상체|하체)\s*(?:홈트|루틴)", message):
        return None
    if re.search(r"한\s*(?:동작|종목)|1\s*(?:동작|종목)|스트레칭|재활", message):
        return None
    if re.search(r"전신|온몸|상체.{0,8}하체|하체.{0,8}상체", message):
        return "full"
    if "하체" in message:
        return "lower"
    if "상체" in message:
        return "upper"
    if re.search(r"가슴|어깨|팔뚝|이두|삼두|코어|복부|복근|둔근|엉덩이|허벅지|종아리|무릎|발목|등\s*운동", message):
        return None
    return "full"


def day_roles(
    focus: str, count: int, program: StrengthProgram | None, preferences: HomePreferences,
) -> tuple[list[list[Role]], Role | None]:
    if preferences.cardio_only and preferences.cardio:
        return [["cardio"] for _ in range(count)], None
    choices = {day.day_index: day.roles for day in program.days} if program else {}
    anchor = program.anchor_role if program else ("pull" if focus == "full" else None)
    days = []
    previous_lower = None
    for index in range(count):
        lower = [LOWER_ROLES[(index + shift) % len(LOWER_ROLES)] for shift in range(len(LOWER_ROLES))]
        fallback = {"full": [lower[0], "push", "pull", "core"], "lower": lower, "upper": ["push", "pull"]}[focus]
        proposed = list(dict.fromkeys(choices.get(index, [])))
        valid = bool(proposed) and (
            set(proposed) == set(fallback) if focus != "full"
            else len(proposed) == 4 and {"push", "pull", "core"} <= set(proposed)
            and any(role in LOWER_ROLES for role in proposed)
        )
        selected = proposed if valid else fallback
        if focus == "full":
            primary = next(role for role in selected if role in LOWER_ROLES)
            if primary == previous_lower and primary != anchor:
                alternative = lower[0] if lower[0] != primary else lower[1]
                selected = [alternative if role == primary else role for role in selected]
                primary = alternative
            previous_lower = primary
        if preferences.avoid_knee_load:
            selected = list(dict.fromkeys("hip" if role in LOWER_ROLES else role for role in selected))
        if preferences.cardio:
            selected = [*selected, "cardio"]
        days.append(selected)
    common = set.intersection(*(set(roles) for roles in days))
    return days, anchor if count > 1 and anchor in common and anchor != "cardio" else None


def knee_movement_role(candidate: dict) -> Role | None:
    variant = KNEE_VARIANTS.get(candidate["exercise_id"])
    if variant:
        role, category, _, name, evidence = variant
        if (candidate["name_en"].casefold() == name.casefold()
                and (candidate.get("category") or {}).get("id") == category
                and re.search(evidence, candidate.get("description_en") or "", re.I | re.S)
                and not KNEE_LOADING.search(candidate.get("description_en") or "")):
            return role
    return None


def movement_role(candidate: dict, *, avoid_knee_load: bool = False) -> Role | None:
    if avoid_knee_load:
        return knee_movement_role(candidate)
    name = candidate["name_en"]
    category = (candidate.get("category") or {}).get("id")
    if NON_STRENGTH_ROLES.search(name) or UNSUPPORTED_EQUIPMENT.search(f"{name} {candidate.get('description_en') or ''}"):
        return None
    # Split squats serve the same role as lunges.
    for role in ("lunge", "squat", "hinge", "push", "pull", "core"):
        if category in ROLE_CATEGORIES[role] and MOVEMENT_PATTERNS[role].search(name):
            return role
    return None


def strength_searches(
    days: list[list[Role]], gears: list[int], anchor: Role | None, *, attempted: list[dict] | None = None,
    missing: list[Role] | None = None, avoid_knee_load: bool = False,
) -> list[dict]:
    roles = list(dict.fromkeys(role for day in days for role in day)) if missing is None else missing
    searched = {(args.get("query"), args.get("category_id"), args.get("equipment_id")) for args in attempted or []}

    def options(role):
        if role == "cardio":
            return []
        if avoid_knee_load:
            return [(name, category, gear) for kind, category, gear, name, _ in KNEE_VARIANTS.values()
                    if kind == role and gear in gears and (name, category, gear) not in searched]
        names = [(name, 13 if "shoulder press" in name.lower() else ROLE_CATEGORIES[role][0], gear)
                 for gear, name in SEARCH_HINTS[role] if gear in gears]
        categories = [(None, category, gear) for category in ROLE_CATEGORIES[role] for gear in gears]
        return [option for option in [*names, *categories] if option not in searched]

    selections = [matches[0] for role in roles if (matches := options(role))]
    if attempted is None and len(days) > 1:
        for role in ("push", "core", "pull"):
            matches = options(role) if role in roles and role != anchor else []
            if len(matches) > 1:
                selections.append(matches[1])
    return [
        {"query": query, "category_id": category, "equipment_id": gear, "limit": 5, "offset": 0}
        for query, category, gear in dict.fromkeys(selections)
    ][:8]


def strength_checklists(
    candidates: list[dict], days: list[list[Role]], selections: list[StrengthSelection],
    anchor: Role | None, minutes: int, *, level: str, goal: str, penalties: dict[int, int],
    preferences: HomePreferences, cardio: dict | None = None,
) -> list[dict | None]:
    by_role = {role: [item for item in candidates if item.get("movement_role") == role] for role in ROLE_LABELS}
    proposed = {item.day_index: item.exercise_ids for item in selections}
    history = Counter(penalties)
    anchor_id = None
    plans = []
    goal = training_goal(goal)
    for day_index, roles in enumerate(days):
        order = {exercise_id: idx for idx, exercise_id in enumerate(proposed.get(day_index, []))}
        chosen = []
        for role in roles:
            if matches := by_role[role]:
                chosen.append(min(matches, key=lambda item: (
                    role == anchor and anchor_id is not None and item["exercise_id"] != anchor_id,
                    history[item["exercise_id"]],
                    order.get(item["exercise_id"], len(order)),
                    item.get("suitability_rank", len(candidates)),
                )))
        plan = (
            allocate_constrained_checklist(chosen, cardio if "cardio" in roles else None, minutes, level, preferences)
            if preferences.constrained else timed_checklist(chosen, minutes, level=level, goal=goal)
        )
        plans.append(plan)
        if plan is None:
            continue
        actual = {item["movement_role"]: item for item in plan["checklist"]}
        role_names = ", ".join(ROLE_LABELS[role].replace(" · ", " ") for role in roles if role in actual)
        rationale = f"{role_names} 동작을 배치했어요. 준비·휴식·정리를 포함해 {minutes}분 한도를 적용했어요."
        if cardio_time := plan.get("cardio_seconds"):
            shown_time = f"{cardio_time // 60}분" if cardio_time % 60 == 0 else f"{cardio_time}초"
            rationale += f" 유산소 {shown_time}을 먼저 확보했어요."
            if chosen:
                rationale += " 근력은 시간을 허용하는 범위에서 역할마다 한 세트씩 먼저 배정했어요."
        if preferences.avoid_knee_load:
            rationale += " 무릎 연속 굽힘이나 착지가 있는 동작을 빼고, 수행 자세를 확인할 수 있는 동작을 사용했어요."
        if preferences.high_effort and preferences.avoid_knee_load:
            rationale += " 강도를 높이라는 선호보다 무릎 부담 조건을 우선했어요."
        missing = [role for role in roles if role not in actual]
        if missing:
            missing_names = ", ".join(ROLE_LABELS[role].replace(" · ", " ") for role in missing)
            rationale += f" 시간과 확인된 후보 범위에서 {missing_names} 동작은 포함하지 못했어요."
        if plan["remaining_seconds"] >= 120:
            rationale += " 이번 구성의 실제 예상 시간은 표시된 소요 시간을 참고해 주세요."
        if anchor in actual:
            if anchor_id is not None:
                rationale += f" 수행 기록을 비교할 수 있도록 {actual[anchor]['name']} 동작을 앞선 일정과 같게 유지했어요."
            anchor_id = actual[anchor]["exercise_id"]
        plan.update(rationale=rationale, planned_roles=roles, missing_roles=missing)
        for item in plan["checklist"]:
            if item["exercise_id"] is not None:
                history[item["exercise_id"]] += PLANNED_EXERCISE_PENALTY
    return plans


def cardio_option(preferences: HomePreferences, chair_confirmed: bool, bodyweight_allowed: bool) -> dict | None:
    if not preferences.cardio:
        return None
    if chair_confirmed:
        return {
            "name_en": "Seated Alternating Arm Reaches", "name_ko": "앉아서 팔 번갈아 뻗기",
            "movement_role": "cardio", "used_equipment_ids": [CHAIR_ID],
            "instruction": "안정적인 의자에 앉아 두 발을 바닥에 두세요. 편한 범위에서 팔을 번갈아 앞으로 뻗고 돌아와요.",
        }
    if bodyweight_allowed and not preferences.avoid_knee_load:
        return {
            "name_en": "Walking in Place", "name_ko": "제자리 걷기",
            "movement_role": "cardio", "used_equipment_ids": [BODYWEIGHT_ID],
            "instruction": "제자리에서 한쪽 발씩 번갈아 디디고 팔을 편하게 움직여요.",
        }
    return None


def allocate_constrained_checklist(
    candidates: list[dict], cardio: dict | None, minutes: int, level: str, preferences: HomePreferences,
) -> dict | None:
    limit = minutes * 60
    warmup = cooldown = min(120, limit // 5)
    main = limit - warmup - cooldown
    cardio_budget = (main if not candidates else min(180, main // 3)) if cardio else 0
    strength_budget = main - cardio_budget
    checklist = []
    work = 30 if level == "beginner" else 35
    if preferences.high_effort and not preferences.avoid_knee_load:
        work += 5
    rest = 45 if preferences.avoid_knee_load else 35
    if strength_budget < work + rest:
        work, rest = 20, 10
    capacity = strength_budget // (work + rest)
    selected = candidates[:capacity]
    if selected:
        max_sets = 3 if level == "beginner" else 4
        count = min(capacity, len(selected) * max_sets)
        rounds, extra = divmod(count, len(selected))
        checklist.extend(checklist_entry(item, rounds + (index < extra), work, rest) for index, item in enumerate(selected))
    strength_seconds = sum(row["sets"] * (row["work_seconds"] + row["rest_seconds"]) for row in checklist)
    cardio_seconds = 0
    if cardio and cardio_budget:
        rounds = max(1, cardio_budget // 60)
        interval = cardio_budget // rounds
        active = max(1, interval * 2 // 3)
        checklist.append(checklist_entry(cardio, rounds, active, interval - active))
        cardio_seconds = rounds * interval
    if not checklist:
        return None
    total = warmup + strength_seconds + cardio_seconds + cooldown
    return {
        "available_minutes": minutes, "total_seconds": total, "remaining_seconds": limit - total,
        "warmup_seconds": warmup, "cooldown_seconds": cooldown, "checklist": checklist,
        "cardio_seconds": cardio_seconds, "strength_seconds": strength_seconds,
    }
