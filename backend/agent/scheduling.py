import re
from datetime import date, datetime
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from openai import OpenAIError
from pydantic import BaseModel, Field

from ..config import SEOUL
from ..domain.schedule import BEFORE, CLOCK, DATE, RELATIVE, RUNNING, WEEK, ScheduleItem, parse_schedule, weekday_numbers
from .events import emit
from .graph import create_gms_model


HOME_SIGNAL = re.compile(r"홈트|근력|맨몸|웨이트|스트레칭|유산소|운동|덤벨|상체|하체|전신")
STRENGTH_SIGNAL = re.compile(r"홈트|근력|웨이트")
GROUP_SPLIT = re.compile(
    r"[;\n]|(?<!\d)\.(?=\s)|(?:[,，]|그리고\s+|(?<=고)\s+)"
    r"(?=\s*(?:[월화수목금토일]요일|오늘|내일|모레|글피|(?:이번|다다음|다음|선택한)\s*주|\d{1,4}(?:\s*[월년]|-)))"
    r"|(?<=\S)\s+(?=(?:[월화수목금토일]요일|오늘|내일|내일모레|모레|글피)(?:은|는|에)?\s*"
    r"(?:근력|홈트|웨이트|러닝|런닝|달리기|조깅))"
)
SHARED_START = re.compile(r"(?:^|[\s,])(?:다|모두|전부|공통(?:으로)?)\s*")
WEEKLY_PROMPT = """한국어 운동 일정 요청을 운동 유형별 일정 묶음으로 나눈다.
- original에는 각 묶음의 요일·날짜, 시각, 운동 유형, 소요 시간과 상한이 드러나는 원문 구절을 그대로 복사한다.
- 같은 조건을 공유하는 요일은 한 구절로 남겨도 된다. 다른 시간이나 유형이면 별개 구절로 나눈다.
- kind는 홈트레이닝/근력 운동이면 home, 러닝/조깅이면 running.
- 날짜를 계산하거나 적혀 있지 않은 시각·운동을 추측하지 않는다."""


class ScheduleGroup(BaseModel):
    original: str = Field(min_length=1, max_length=1000)
    kind: Literal["home", "running"]


class WeeklyExtraction(BaseModel):
    groups: list[ScheduleGroup] = Field(max_length=7)


def _rules_groups(message: str) -> list[ScheduleGroup]:
    groups = []
    pending = []
    for fragment in GROUP_SPLIT.split(message):
        pending.append(fragment)
        fragment = " ".join(pending).strip()
        if RUNNING.search(fragment):
            kind = "running"
        elif HOME_SIGNAL.search(fragment):
            kind = "home"
        else:
            continue
        if not (DATE.search(fragment) or RELATIVE.search(fragment) or weekday_numbers(fragment)):
            continue
        groups.append(ScheduleGroup(original=fragment.strip(), kind=kind))
        pending.clear()
    return groups[:7]


def analyze_weekly_schedule(
    message: str, today: date, week_start: date | None,
) -> tuple[list[tuple[ScheduleItem, str]], int]:
    shared_start_text = None
    for marker in SHARED_START.finditer(message):
        clock = CLOCK.match(message, marker.end())
        if clock and not BEFORE.match(message[clock.end():]):
            shared_start_text = clock[0]
            message = f"{message[:marker.start()]} {message[clock.end():]}"
            break
    shared_start = (
        parse_schedule(shared_start_text, today, kind="home")[0].start_time if shared_start_text else None
    )
    week = WEEK.search(message)

    def parse_group(group: ScheduleGroup) -> list[ScheduleItem]:
        return parse_schedule(
            group.original, today, kind=group.kind, selected_week=week_start, week_hint=week[1] if week else None,
        )

    groups: list[ScheduleGroup] = []
    model_calls = 0
    try:
        parser = create_gms_model().with_structured_output(WeeklyExtraction, method="function_calling")
        model_calls = 1
        detected = parser.invoke([SystemMessage(content=WEEKLY_PROMPT), HumanMessage(content=message)])
        if isinstance(detected, WeeklyExtraction):
            groups = [
                group for group in detected.groups
                if group.original in message and (
                    bool(RUNNING.search(group.original)) and not STRENGTH_SIGNAL.search(group.original)
                    if group.kind == "running"
                    else bool(HOME_SIGNAL.search(group.original)) and not RUNNING.search(group.original)
                )
            ]
    except (OpenAIError, ValueError):
        emit("ERROR_OCCURRED", {"code": "SCHEDULE_MODEL_UNAVAILABLE"})

    original_weekdays = set(weekday_numbers(message))
    parsed_weekdays = {day for group in groups for day in weekday_numbers(group.original)}
    dates_covered = all(
        set(pattern.findall(message)) <= {value for group in groups for value in pattern.findall(group.original)}
        for pattern in (DATE, RELATIVE)
    )
    rules_groups = _rules_groups(message)
    rule_types = {group.kind for group in rules_groups}

    def explicit_conditions(candidates: list[ScheduleGroup]) -> set[tuple]:
        return {
            (item.date, item.kind, item.start_time, item.deadline_time, item.preferred_minutes,
             item.maximum_minutes, item.pace)
            for group in candidates for item in parse_group(group)
        }

    conditions_match = len(rule_types) < 2 or explicit_conditions(groups) == explicit_conditions(rules_groups)
    if (not groups or not dates_covered or not original_weekdays <= parsed_weekdays
            or len(groups) < len(rules_groups) or not conditions_match):
        groups = rules_groups
    else:
        evidence = [
            {"kind": group.kind, "keyword": (RUNNING if group.kind == "running" else HOME_SIGNAL)
             .search(group.original).group()}
            for group in groups
        ]
        emit("DECISION_MADE", {
            "by": "llm", "decision": "weekly_schedule_grouping",
            "reason": "원문에 명시된 운동 유형을 기준으로 조건을 공유하는 일정을 묶었어요.",
            "groups": evidence,
        })

    items = {}
    for group in groups:
        for item in parse_group(group):
            if shared_start_text and item.date and not item.start_time and "시작 시각" not in item.missing:
                if shared_start is None:
                    item.missing.append("시작 시각")
                else:
                    item.start_time = shared_start
                    item.start_at = datetime.combine(item.date, shared_start, SEOUL)
                    if item.deadline_at and (item.hard_limit_minutes() or 0) < 1:
                        item.missing.append("시작 이후의 마감 시각")
            key = (item.date, item.start_at, item.kind)
            items[key] = item, group.original
    ordered = sorted(items.values(), key=lambda entry: (entry[0].date or date.max, str(entry[0].start_time or "")))
    emit("DECISION_MADE", {
        "by": "rules", "reason": "원문의 날짜 표현을 서울 시간으로 검증했어요.", "date_count": len(ordered),
    })
    return ordered[:7], model_calls
