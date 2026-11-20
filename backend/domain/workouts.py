import re
from math import ceil
from typing import Any


BODYWEIGHT_ID = 7
CHAIR_ID = 13
PLANNED_EXERCISE_PENALTY = 15
GOAL_TRAINING = {"체지방 감소": (5, -15), "체중 감소": (5, -5), "근력 향상": (-5, 20), "체력 유지": (0, 0)}
GOAL_MOVEMENTS = {
    "체지방 감소": re.compile(r"crawl|lunge|step|squat|row", re.I),
    "체중 감소": re.compile(r"march|walk|step|crawl", re.I),
    "근력 향상": re.compile(r"squat|row|press|hinge|pull[- ]?up", re.I),
}
BODY_REGIONS = {8: "상체", 11: "상체", 12: "상체", 13: "상체", 9: "하체", 14: "하체", 10: "코어"}
FULL_BODY_REGIONS = ("상체", "하체", "코어")
EQUIPMENT_IDS = {
    1: "barbell",
    2: "sz_bar",
    3: "dumbbell",
    4: "mat",
    5: "swiss_ball",
    6: "pull_up_bar",
    8: "bench",
    9: "incline_bench",
    10: "kettlebell",
    11: "resistance_band",
    12: "cable_machine",
}

EQUIPMENT_LABELS = dict(zip(
    EQUIPMENT_IDS.values(), ("바벨", "이지 바", "덤벨", "매트", "짐볼", "철봉", "벤치", "인클라인 벤치", "케틀벨", "밴드", "케이블 머신"),
))
EQUIPMENT_LABELS["chair"] = "의자"
GEAR_NAMES = {EQUIPMENT_LABELS[name]: gear for gear, name in EQUIPMENT_IDS.items()}
GEAR_NAMES.update({"저항 밴드": 11, "요가 매트": 4, "EZ 바": 2, "의자": CHAIR_ID})
GEAR_WORD = "(?:" + "|".join(sorted(GEAR_NAMES, key=len, reverse=True)) + ")"
GEAR_LIST = re.compile(
    rf"(?P<names>{GEAR_WORD}(?:\s*(?:,|·|과|와|랑|하고|및|그리고)\s*{GEAR_WORD})*)"
    r"(?:\s*\d+\s*개)?(?P<only>\s*만)?\s*(?:[은는이가을를도]\s*)?"
    r"(?P<action>사용할 수 있|보유|가지고 있|사용|써서|쓸게|있|으로|로|없이|없|빼고|제외)"
)
BODYWEIGHT_EXCLUSION = re.compile(r"맨몸\s*(?:[은는이가을를]\s*)?(?:빼|제외|싫|말고|없이|원하지\s*않)")
BODYWEIGHT_REQUEST = re.compile(r"맨몸|(?:운동\s*)?장비\s*(?:[은는이가]\s*)?(?:없이|없)|기구\s*없이")
EXERCISE_NAMES = {
    "bear walk": "베어 워크", "bear crawl": "베어 크롤", "body-ups": "바디업", "body ups": "바디업",
    "dumbbell goblet squat": "덤벨 고블릿 스쿼트", "dumbbell lunges standing": "덤벨 제자리 런지",
    "dumbbell lunges walking": "덤벨 워킹 런지", "high knees": "제자리 무릎 높이 들기", "axe hold": "액스 홀드",
    "push-ups": "팔굽혀펴기", "push up": "팔굽혀펴기", "plank": "플랭크", "squat": "스쿼트",
    "front squats": "프런트 스쿼트", "barbell hack squats": "바벨 핵 스쿼트", "barbell lunges standing": "바벨 제자리 런지",
    "dumbbell romanian deadlift": "덤벨 루마니안 데드리프트", "dumbbell floor press": "덤벨 플로어 프레스",
    "bent over dumbbell rows (two arms)": "양손 덤벨 로우", "seated band row": "앉아서 밴드 로우",
    "push-up": "팔굽혀펴기", "wide push-up": "넓게 팔굽혀펴기", "front plank": "플랭크", "side plank": "사이드 플랭크",
    "knee push-ups": "무릎 대고 팔굽혀펴기",
    "side lying hip abduction": "옆으로 누워 다리 들기", "hollow hold": "할로우 홀드",
}
HANGUL = re.compile(r"[가-힣]")


def korean_exercise_name(name: str, exercise_id: int | None = None) -> str:
    if HANGUL.search(name):
        return name
    key = re.sub(r"\s+\d+$", "", name.casefold().strip())
    return EXERCISE_NAMES.get(key, f"운동 동작 {exercise_id}" if exercise_id else "운동 동작")

DESCRIPTION_EQUIPMENT = {
    "barbell": re.compile(r"\bbarbells?\b", re.I),
    "dumbbell": re.compile(r"\bdumbbells?\b", re.I),
    "bench": re.compile(r"\bbench(?:es)?\b", re.I),
    "chair": re.compile(r"\bchairs?\b", re.I),
    "kettlebell": re.compile(r"\bkettlebells?\b", re.I),
    "pull_up_bar": re.compile(r"\b(?:pull[- ]up|chin[- ]up) bars?\b", re.I),
    "dip_bars": re.compile(r"\b(?:parallel|dip) bars?\b", re.I),
    "resistance_band": re.compile(r"\b(?:elastic|resistance) bands?\b", re.I),
    "cable_machine": re.compile(r"\b(?:cable|pulley|machine)s?\b", re.I),
    "stationary_bike": re.compile(r"\b(?:bicycles?|cycling|bikes?)\b", re.I),
    "swiss_ball": re.compile(r"\b(?:gym|swiss|exercise|stability)[ -]?balls?\b", re.I),
    "step": re.compile(r"\b(?:stairs?|step platform)\b", re.I),
    "wall": re.compile(r"\bwalls?\b", re.I),
    "mat": re.compile(r"\b(?:exercise |gym |yoga )?mats?\b", re.I),
}


def declared_gear(message: str) -> tuple[list[int], set[int], bool]:
    """Read affirmative equipment statements and exclusions from the request."""
    available: list[int] = []
    excluded: set[int] = set()
    restricted = False
    if BODYWEIGHT_EXCLUSION.search(message):
        excluded.add(BODYWEIGHT_ID)
    elif BODYWEIGHT_REQUEST.search(message):
        available.append(BODYWEIGHT_ID)
        restricted = True
    for match in GEAR_LIST.finditer(message):
        names = [GEAR_NAMES[name] for name in re.findall(GEAR_WORD, match["names"])]
        action = match["action"]
        tail = message[match.end():]
        if action in {"없이", "없", "빼고", "제외"} or re.match(r"\s*(?:하지\s*않|하지\s*말|못|안\s*(?:하|할|해))", tail):
            excluded.update(names)
        elif not re.match(r"(?:나요|냐|을까|는지|\s*\?)", tail):
            available.extend(names)
            restricted |= bool(match["only"]) or (action in {"으로", "로"} and tail.startswith("만"))
    return list(dict.fromkeys(gear for gear in available if gear not in excluded)), excluded, restricted


def equipment_label(gear: int | None) -> str:
    if gear == BODYWEIGHT_ID:
        return "맨몸"
    if gear == CHAIR_ID:
        return "의자"
    return EQUIPMENT_LABELS.get(EQUIPMENT_IDS.get(gear, ""), "미확인 장비")


def chair_for_seating(candidate: dict, owned: set[str], *, evidence: str | None = None) -> bool:
    description = candidate.get("description_en") or ""
    required = {item["id"] for item in candidate.get("equipment") or []}
    seating = r"\b(?:sit(?:ting)?|seated)\s+on\s+(?:an?\s+|the\s+)?(?:flat\s+)?bench\b"
    if evidence is not None:
        seating = r"\b(?:sit\w*|seated|seat yourself|take a seat)\b[^.!?]{0,80}\bbench\b"
    return (
        (8 in required or evidence is not None) and "bench" not in owned
        and required <= {8, BODYWEIGHT_ID, *(key for key, gear in EQUIPMENT_IDS.items() if gear in owned)}
        and bool(re.search(seating, evidence if evidence is not None else description, re.I))
        and not re.search(
            r"\b(?:support\w*|backrest|pad\w*|lie|lying|lean\w*|incline\w*|decline\w*|against|brace\w*|"
            r"step\w*|jump\w*|dip\w*|kneel\w*|balanc\w*|"
            r"(?:press|rest|put|place|grip|stand|hold)\w*[^.!?]{0,45}\bbench)\b",
            description, re.I,
        )
        and not (set(gear for gear, pattern in DESCRIPTION_EQUIPMENT.items() if pattern.search(description)) - owned - {"bench", "chair"})
    )


def check_equipment(
    candidate: dict[str, Any], owned: set[str]
) -> tuple[str, str]:
    """Check listed gear and flag descriptions that need interpretation."""
    equipment = candidate.get("equipment")
    description = candidate.get("description_en")
    if not equipment or not description:
        return "review", "장비 목록이나 수행 설명의 근거가 부족해요."

    required = set()
    for item in equipment:
        equipment_id = item["id"]
        if equipment_id == BODYWEIGHT_ID:
            continue
        name = EQUIPMENT_IDS.get(equipment_id)
        if name is None:
            return "review", "보유 장비와 대조할 수 없는 장비가 있어요."
        required.add(name)

    if required - owned:
        return "review", "목록에 보유하지 않은 장비가 있어 대체 조건을 확인해야 해요."

    mentioned = {
        gear for gear, pattern in DESCRIPTION_EQUIPMENT.items()
        if pattern.search(description)
    }
    if mentioned - owned:
        return "review", "수행 설명에 보유 장비 외의 항목이 나와 문맥 확인이 필요해요."

    return "eligible", "장비 목록과 수행 설명에서 보유 장비 조건을 확인했어요."


def equipment_excerpt(description: str, owned: set[str]) -> str:
    """Keep the sentence containing the equipment in question and its neighbors."""
    sentences = re.split(r"(?<=[.!?])\s+|[\r\n]+", description)
    for index, sentence in enumerate(sentences):
        if any(
            gear not in owned and pattern.search(sentence)
            for gear, pattern in DESCRIPTION_EQUIPMENT.items()
        ):
            return " ".join(sentences[max(0, index - 1) : index + 2])[:600]
    return description[:600]


def timed_checklist(
    candidates: list[dict[str, Any]], available_minutes: int, *, level: str = "beginner", rotate: bool = False,
    goal: str = "",
) -> dict[str, Any] | None:
    """Allocate proposed set and rest times within the user's limit."""
    limit = available_minutes * 60
    warmup = min(180, limit // 5)
    cooldown = min(120, limit // 5)
    available = limit - warmup - cooldown
    max_sets, work_seconds, rest_seconds = {
        "beginner": (3, 30, 60), "intermediate": (4, 40, 75), "advanced": (4, 45, 90),
    }.get(level, (3, 30, 60))
    work_adjustment, rest_adjustment = GOAL_TRAINING.get(goal, (0, 0))
    work_seconds += work_adjustment
    rest_seconds += rest_adjustment
    if available < work_seconds + rest_seconds:
        work_seconds, rest_seconds = 25, 5
    set_seconds = work_seconds + rest_seconds
    capacity = available // set_seconds
    exercise_limit = 6
    if rotate:
        seconds_per_exercise = max_sets * (set_seconds + 15)
        exercise_limit = min(exercise_limit, max(3, ceil(available / seconds_per_exercise)))
    selected = candidates[:min(exercise_limit, max(1, capacity // 2), capacity)]
    if not selected:
        return None

    count = min(capacity, max_sets * len(selected))
    sets, extra_sets = divmod(count, len(selected))
    if count:
        rest_seconds += min(15, (available - count * set_seconds) // count)
    checklist = [checklist_entry(item, sets + (index < extra_sets), work_seconds, rest_seconds)
                 for index, item in enumerate(selected)]
    total = warmup + count * (work_seconds + rest_seconds) + cooldown
    return {
        "available_minutes": available_minutes,
        "warmup_seconds": warmup,
        "cooldown_seconds": cooldown,
        "total_seconds": total,
        "remaining_seconds": limit - total,
        "checklist": checklist,
    }


def checklist_entry(item: dict, sets: int, work: int, rest: int) -> dict:
    equipment = item.get("used_equipment_ids")
    if equipment is None:
        equipment = [part["id"] for part in item.get("equipment") or []
                     if part["id"] in EQUIPMENT_IDS or part["id"] == BODYWEIGHT_ID]
        if item.get("chair_substitution") or (item.get("instruction") and 8 in equipment):
            equipment = [gear for gear in equipment if gear != 8] + [CHAIR_ID]
    return {
        "exercise_id": item.get("exercise_id"),
        "name": item.get("name_ko") or korean_exercise_name(item["name_en"], item.get("exercise_id")),
        "original_name": item["name_en"],
        "sets": sets, "work_seconds": work, "rest_seconds": rest,
        "completed": False,
        "source_url": item.get("source_url"),
        "equipment_ids": list(dict.fromkeys(equipment)),
        **({"instruction": item["instruction"]} if item.get("instruction") else {}),
        **({"movement_role": item["movement_role"]} if item.get("movement_role") else {}),
    }


def training_goal(goal: str) -> str:
    if goal in GOAL_TRAINING:
        return goal
    return next((name for term, name in (("체지방", "체지방 감소"), ("체중", "체중 감소"), ("근력", "근력 향상"))
                 if term in goal), goal)


def home_checklist(
    candidates: list[dict[str, Any]], available_minutes: int, *, level: str = "beginner",
    penalties: dict[int, int], weekly: bool = False, goal: str = "", full_body: bool = False,
) -> dict[str, Any] | None:
    goal = training_goal(goal)
    preferred = GOAL_MOVEMENTS.get(goal)
    ranked = sorted(candidates, key=lambda item: (
        penalties.get(item["exercise_id"], 0),
        item.get("suitability_rank", len(candidates)),
        bool(preferred and not preferred.search(item["name_en"])),
    ))
    affected = any(penalties.get(item["exercise_id"], 0) for item in ranked)
    if full_body:
        leaders = {}
        for item in ranked:
            region = BODY_REGIONS.get((item.get("category") or {}).get("id"))
            if region is not None:
                leaders.setdefault(region, item)
        first = list(leaders.values())
        ranked = first + [item for item in ranked if item not in first]
    proposal = timed_checklist(ranked, available_minutes, level=level, rotate=weekly or affected, goal=goal)
    if proposal is None:
        return None

    chosen = {item["exercise_id"] for item in proposal["checklist"]}
    gear = {equipment_label(gear) for item in proposal["checklist"] for gear in item["equipment_ids"]
            if gear != BODYWEIGHT_ID}
    level_label = {"beginner": "초급", "intermediate": "중급", "advanced": "고급"}.get(level, "초급")
    used = f"보유 장비({', '.join(sorted(gear))})로 가능한" if gear else "맨몸으로 할 수 있는"
    proposal["rationale"] = (
        f"wger의 운동 부위와 수행 설명을 대조해 {used} 동작 {len(chosen)}개를 골랐어요. "
        f"{level_label} 기준으로 준비·휴식·정리 시간을 포함해 {available_minutes}분 안에 배치했어요."
    )
    if goal in GOAL_TRAINING:
        proposal["rationale"] += f" 목표인 {goal}에 맞춰 운동과 휴식 시간을 조정했어요."
    if full_body:
        covered = {BODY_REGIONS.get((item.get("category") or {}).get("id")) for item in ranked if item["exercise_id"] in chosen}
        missing = [region for region in FULL_BODY_REGIONS if region not in covered]
        proposal["missing_regions"] = missing
        if missing:
            proposal["rationale"] += f" 시간·장비 조건 안에서 {'·'.join(missing)} 운동은 포함하지 못했어요."
        else:
            proposal["rationale"] += " 상체·하체·코어를 모두 포함했어요."
    if affected:
        proposal["rationale"] += " 최근 완료했거나 같은 주에 배정한 동작은 후순위로 뒀어요."
    if proposal["remaining_seconds"] >= 120:
        proposal["rationale"] += " 확인된 동작 수와 동작별 세트 상한 때문에 일부 시간이 남았어요."
    return proposal
