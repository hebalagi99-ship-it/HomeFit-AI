import re
from datetime import date

from langchain_core.messages import HumanMessage, SystemMessage
from openai import OpenAIError
from pydantic import BaseModel, Field

from ..domain.meals import PRIMARY_GROUPS, PRIMARY_WORDS, MealDay, MealSlot, PrimaryGroup
from ..domain.schedule import DATE, DAY, RELATIVE, RUNNING, WEEK, parse_schedule, weekday_numbers
from .events import emit
from .graph import create_gms_model
from .nutrition import EXCLUSION, MEAL_SLOTS, MEAT_FREE, NAMED_MEAL, meal_style_from_message


MEAL_WORKOUT_DAY = re.compile(
    r"(?P<kind>홈트(?:레이닝)?|근력\s*운동|운동|러닝|런닝|달리기|조깅)"
    r"\s*(?:하는|한|뛰는|뛴|달리는)?\s*날(?:에는|은|에)?(?=\s)"
)
GROUP_WORD = "|".join(PRIMARY_WORDS.values())
DAY_COUNT = {"하루": 1, "이틀": 2, "사흘": 3, "나흘": 4, "닷새": 5, "엿새": 6, "이레": 7}
COUNT_WORD = r"(?<!\d)(?:하루|이틀|사흘|나흘|닷새|엿새|이레|[1-7]\s*일)"
GROUP_QUOTA = re.compile(
    rf"(?P<count>{COUNT_WORD})\s*(?:동안|간|만)?\s*(?:은|는|에|만)?\s*(?P<food>{GROUP_WORD})"
    rf"|(?P<first_food>{GROUP_WORD})(?:은|는|을|를)?\s+(?P<last_count>{COUNT_WORD})"
)
REMAINDER = re.compile(rf"(?:나머지|남은\s*날|그\s*외)(?:에는|은|는|에)?\s*(?P<food>{GROUP_WORD})")
ANCHOR = re.compile(rf"{DATE.pattern}|(?:{WEEK.pattern}\s*)?{DAY.pattern}|{RELATIVE.pattern}")
PIN = re.compile(
    rf"(?P<anchor>{ANCHOR.pattern})\s*(?:에는|은|는|에)?\s*"
    rf"(?:(?P<slot>아침|점심|저녁)(?:에는|은|는|에|으로)?\s*)?(?P<food>{GROUP_WORD})"
)
ALLOCATION_PROMPT = """여러 날짜의 식단 주재료 조건을 추출한다. 날짜 배정과 메뉴 추천은 하지 않는다.
- '하루는 생선, 이틀은 육류'는 quotas의 fish 1, meat 2다. '나머지는 육류'는 meat days null이다.
- '일요일 저녁에는 생선'처럼 날짜가 명시되면 pins에 넣는다. anchor는 원문에 나온 날짜 표현 그대로,
  slot은 breakfast/lunch/dinner 또는 날짜 전체면 null이다.
- evidence는 조건을 포함한 원문 구절을 그대로 복사한다. 전 날짜에 적용할 일반 선호나 식품 제외는 추출하지 않는다.
- fish는 생선, cod는 대구, mackerel은 고등어, salmon은 연어, spanish_mackerel은 삼치, hairtail은 갈치다.
  meat는 육류, pork는 돼지, beef는 소, chicken은 닭, shrimp는 새우, squid는 오징어, egg는 달걀, tofu는 두부다."""


class MealQuota(BaseModel):
    group: PrimaryGroup
    days: int | None = Field(default=None, ge=1, le=7)
    evidence: str


class MealPin(BaseModel):
    group: PrimaryGroup
    anchor: str
    slot: MealSlot | None = None
    evidence: str


class MealAllocation(BaseModel):
    quotas: list[MealQuota] = Field(default_factory=list, max_length=7)
    pins: list[MealPin] = Field(default_factory=list, max_length=21)


def meal_styles(message: str, profile: dict) -> tuple[str, dict]:
    clauses = list(MEAL_WORKOUT_DAY.finditer(message))
    default = meal_style_from_message(message[:clauses[0].start()] if clauses else message)
    styles = {}
    for index, clause in enumerate(clauses):
        end = clauses[index + 1].start() if index + 1 < len(clauses) else len(message)
        if style := meal_style_from_message(message[clause.end():end]):
            styles["running" if RUNNING.search(clause["kind"]) else "home"] = style
    return default or profile.get("meal_style") or "balanced", styles


def _groups(text: str) -> set[PrimaryGroup]:
    return {_group(match[0]) for match in re.finditer(GROUP_WORD, text)}


def _group(word: str) -> PrimaryGroup:
    return next(group for group, pattern in PRIMARY_WORDS.items() if re.fullmatch(pattern, word))


def _day_count(word: str) -> int:
    return DAY_COUNT[word] if word in DAY_COUNT else int(word[:-1].strip())


def _extract_allocation(message: str) -> tuple[MealAllocation, int]:
    # Mask calendar dates so "12월 1일" does not count as a one-day quota.
    quotas = []
    for match in GROUP_QUOTA.finditer(DATE.sub(" ", message)):
        quotas.append(MealQuota(group=_group(match["food"] or match["first_food"]),
                                days=_day_count(match["count"] or match["last_count"]), evidence=match[0]))
    for match in REMAINDER.finditer(message):
        quotas.append(MealQuota(group=_group(match["food"]), evidence=match[0]))
    pins = [MealPin(group=_group(match["food"]), anchor=match["anchor"], slot=MEAL_SLOTS.get(match["slot"]),
                    evidence=match[0]) for match in PIN.finditer(message)]
    complex_request = bool(quotas or pins or len(_groups(message)) > 1 or (ANCHOR.search(message) and _groups(message)))
    if not complex_request:
        return MealAllocation(), 0

    try:
        parser = create_gms_model().with_structured_output(MealAllocation, method="function_calling")
    except (ValueError, OpenAIError):
        return MealAllocation(quotas=quotas, pins=pins), 0
    try:
        extracted = parser.invoke([SystemMessage(content=ALLOCATION_PROMPT), HumanMessage(content=message)])
    except (ValueError, OpenAIError):
        emit("ERROR_OCCURRED", {"code": "MEAL_ALLOCATION_MODEL_UNAVAILABLE"})
        extracted = None
    if isinstance(extracted, MealAllocation):
        known_groups = {quota.group for quota in quotas}
        quotas.extend(quota for quota in extracted.quotas if quota.group not in known_groups and quota.evidence in message
                      and quota.group in _groups(quota.evidence)
                      and (any(_day_count(word[0]) == quota.days for word in re.finditer(COUNT_WORD, DATE.sub(" ", quota.evidence)))
                           if quota.days else re.search(r"나머지|남은|그\s*외", quota.evidence)))
        pins.extend(pin for pin in extracted.pins
                    if pin.evidence in message and pin.anchor in pin.evidence and ANCHOR.search(pin.anchor)
                    and pin.group in _groups(pin.evidence)
                    and (pin.slot in {MEAL_SLOTS[name] for name in NAMED_MEAL.findall(pin.evidence)}
                         if pin.slot else not NAMED_MEAL.search(pin.evidence)))
    return MealAllocation(quotas=quotas[:7], pins=pins[:21]), 1


def allocate_meal_days(
    message: str, days: dict[date, str], count: int, profile: dict, today: date,
) -> tuple[list[MealDay], str | None, int]:
    text = MEAT_FREE.sub("", EXCLUSION.sub("", message))
    constraints, model_calls = _extract_allocation(text)
    groups = _groups(text)
    default, styles = meal_styles(message, profile)

    def fail(detail):
        return [], detail, model_calls

    if len(groups) > 1 and not (constraints.quotas or constraints.pins):
        return fail("주재료를 먹을 날짜나 각각 며칠씩 원하는지 알려 주세요.")
    if groups and ANCHOR.search(text) and not (constraints.quotas or constraints.pins):
        return fail("어느 날짜의 어느 끼니에 주재료를 배정할지 알려 주세요.")
    quota = {rule.group: rule.days for rule in constraints.quotas}
    if any(quota[rule.group] != rule.days for rule in constraints.quotas):
        return fail("같은 주재료에 서로 다른 일수가 지정됐어요. 원하는 일수를 알려 주세요.")
    remaining_groups = [group for group, quantity in quota.items() if quantity is None]
    spare_days = len(days) - sum(quantity or 0 for quantity in quota.values())
    if spare_days < 0 or len(remaining_groups) > 1 or (remaining_groups and spare_days == 0):
        return fail(f"주재료별 일수가 식단을 요청한 {len(days)}일과 맞지 않아요.")
    if remaining_groups:
        quota[remaining_groups[0]] = spare_days
    reserved = frozenset().union(*(PRIMARY_GROUPS[group][1] for group in quota))
    if sum(len(PRIMARY_GROUPS[group][1]) for group in quota) != len(reserved):
        return fail("육류처럼 범위가 겹치는 주재료 조건은 날짜를 지정해 주세요.")

    def quota_group(group):
        return next((key for key in quota if PRIMARY_GROUPS[group][1] <= PRIMARY_GROUPS[key][1]), None)

    day_groups = {}
    pinned = {day: {} for day in days}
    for pin in constraints.pins:
        weekdays = weekday_numbers(pin.anchor)
        parsed = {item.date for item in parse_schedule(pin.anchor, today, kind="home")}
        matches = [day for day in days if day in parsed] if any(p.search(pin.anchor) for p in (DATE, RELATIVE, WEEK)) else [
            day for day in days if day.weekday() in weekdays
        ]
        if len(matches) != 1:
            return fail(f"'{pin.anchor}'에 배정할 식단 날짜를 확인해 주세요.")
        day = matches[0]
        assignments = pinned[day] if pin.slot else day_groups
        key = pin.slot or day
        if key in assignments and assignments[key] != pin.group:
            return fail(f"{day.isoformat()}에 서로 다른 주재료가 지정됐어요.")
        assignments[key] = pin.group

    for day, slots in pinned.items():
        reserved_groups = {group for primary in slots.values() if (group := quota_group(primary))}
        if (len(reserved_groups) > 1
                or (reserved_groups and day in day_groups and quota_group(day_groups[day]) not in reserved_groups)):
            return fail(f"{day.isoformat()}의 끼니별 주재료와 일수 조건이 겹쳐요.")
        if reserved_groups:
            day_groups.setdefault(day, reserved_groups.pop())

    for group in sorted(quota, key=lambda group: group != "fish"):
        quantity = quota[group]
        needed = quantity - sum(quota_group(assigned) == group for assigned in day_groups.values())
        candidates = [day for day, kind in sorted(days.items(), key=lambda item: (group == "fish" and item[1] != "running", item[0]))
                      if day not in day_groups and not pinned[day]]
        if needed < 0 or len(candidates) < needed:
            return fail(f"{PRIMARY_GROUPS[group][0]} {quantity}일 조건이 지정한 날짜와 맞지 않아요.")
        day_groups.update(dict.fromkeys(candidates[:needed], group))

    generic = next(iter(groups)) if len(groups) == 1 and not (constraints.quotas or constraints.pins) else None
    slots_text = text
    for pin in constraints.pins:
        slots_text = slots_text.replace(pin.evidence, "")
    requested = tuple(slot for name, slot in MEAL_SLOTS.items() if name in slots_text)
    defaults = requested if len(requested) == count else tuple(MEAL_SLOTS.values())[-count:]
    plans = []
    for day, kind in sorted(days.items()):
        order = [*pinned[day], *reversed(defaults)]
        if len(pinned[day]) > count:
            return fail(f"{day.isoformat()}에 지정한 끼니가 하루 {count}끼를 초과해요.")
        selected = set(list(dict.fromkeys(order))[:count])
        slots = tuple(slot for slot in MEAL_SLOTS.values() if slot in selected)
        group = day_groups.get(day, generic)
        primary = {slot: group for slot in slots} if group else {}
        primary.update(pinned[day])
        plans.append(MealDay(day, styles.get(kind, default), slots, primary, reserved))
    emit("DECISION_MADE", {"decision": "meal_day_conditions", "by": "rules",
                           "days": [{"date": plan.date.isoformat(), "style": plan.style, "primary": plan.primary}
                                    for plan in plans]})
    return plans, None, model_calls
