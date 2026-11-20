import re
from datetime import date, datetime

from ..db import HomeFitDB, RecordNotFound
from ..domain.meals import PRIMARY_GROUPS, PRIMARY_WORDS, MealDay, MealReplacement, MealSlot
from ..domain.recipes import RECIPES
from ..domain.schedule import RUNNING, WEEK, parse_schedule, weekday_numbers
from .events import emit
from .nutrition import MEAL_SLOTS, MULTI_MEAL, NAMED_MEAL, meal_style_from_message, prepare_meal_batch


CHANGE_MEAL = re.compile(r"바꿔|바꾸|바꿀|변경|교체|대체|수정")
ONE_MEAL = re.compile(r"하나|한\s*(?:끼|개)|1\s*(?:끼|개)|둘\s*중")
MEAL_TOPIC = re.compile(r"식단|메뉴|요리|반찬|주재료")
WORKOUT_TOPIC = re.compile(r"근력|홈트|운동|웨이트")
CHANGE_MEAL_TIME = re.compile(r"(?:시각|시간|날짜)(?:을|를|만|은)?\s*(?:좀\s*)?(?:바꿔|변경|수정|옮겨)")
TO_MENU = re.compile(r"(?:으)?로\s*(?:좀|한번|한\s*번|만)?\s*$")
GENERIC_MENU = re.compile(r"(?:다른|새로운|새|비슷한)\s*(?:메뉴|요리|식단|것|걸)|(?:고단백|단백질\s*(?:중심|위주)|균형식)")
SLOT_LABELS = {slot: label for label, slot in MEAL_SLOTS.items()}
RECIPES_BY_ID = {recipe.key: recipe for recipe in RECIPES}


def _menu_suffix(name: str) -> re.Pattern:
    return re.compile(r"\s*".join(re.escape(char) for char in name if not char.isspace()) + "$")


def is_meal_change(message: str) -> bool:
    if not CHANGE_MEAL.search(message):
        return False
    if MEAL_TOPIC.search(message) or any(re.search(pattern, message) for pattern in PRIMARY_WORDS.values()):
        return True
    return bool((NAMED_MEAL.search(message) or ONE_MEAL.search(message) or MULTI_MEAL.search(message))
                and not (RUNNING.search(message) or WORKOUT_TOPIC.search(message)))


def meal_slot(start_at: str | None) -> MealSlot | None:
    if start_at is None:
        return None
    hour = datetime.fromisoformat(start_at).hour
    return "breakfast" if hour < 11 else "lunch" if hour < 16 else "dinner"


def _replacement_preference(message: str, *, selected: bool):
    change = CHANGE_MEAL.search(message)
    before = message[:change.start()].rstrip() if change else message.rstrip()
    after = re.sub(r"^(?:\s*(?:해\s*)?(?:주세요|줘|줄래))?[, .!]*", "", message[change.end():]).strip(" .!?") if change else ""
    if (to := TO_MENU.search(before)):
        phrase = before[:to.start()].rstrip()
        source = phrase
    elif after:
        phrase = TO_MENU.sub("", after).rstrip()
        source = before
    elif selected and not change:
        phrase, source = before, ""
    else:
        return before, None, None, None

    for recipe in sorted(RECIPES, key=lambda item: len(item.title), reverse=True):
        if match := _menu_suffix(recipe.title).search(phrase):
            return source[:match.start()] if source == phrase else source, None, {recipe.key}, None
    by_main = {}
    for recipe in RECIPES:
        main = recipe.parts[0][0].name
        if _menu_suffix(main).search(phrase):
            by_main.setdefault(main, set()).add(recipe.key)
    if by_main:
        name = max(by_main, key=len)
        start = _menu_suffix(name).search(phrase).start()
        return source[:start] if source == phrase else source, None, by_main[name], None
    matches = [(match.start(), group)
               for group, pattern in PRIMARY_WORDS.items()
               if (match := re.search(rf"(?:{pattern})(?:\s*(?:요리|메뉴|식단|한상))?$", phrase))]
    if matches:
        start, group = min(matches)
        return source[:start].rstrip() if source == phrase else source, group, None, None
    if GENERIC_MENU.search(phrase):
        return source, None, None, None
    return source, None, None, "요청한 재료나 요리로 교체할 수 있는 확인된 메뉴를 찾지 못했어요."


def change_saved_meal(
    message: str, db: HomeFitDB, profile: dict, today: date, *,
    target_id: int | None, week_start: date | None, default_date: date | None, slot_hint: MealSlot | None = None,
) -> dict:
    def ask(text, *, pending=False):
        return {"status": "needs_clarification", "message": text, "_meal_change_pending": pending}

    if CHANGE_MEAL_TIME.search(message):
        return ask("식사 시각을 바꾸려면 플래너에서 해당 식단의 ‘식사 시각 수정’을 이용해 주세요.")
    source, requested_group, desired_menus, problem = _replacement_preference(message, selected=target_id is not None)
    if problem:
        return {"status": "no_results", "message": problem}
    profile_id = profile["id"]
    slots = {slot_hint} if slot_hint else {MEAL_SLOTS[label] for label in NAMED_MEAL.findall(source)}
    if len(slots) > 1:
        return ask("바꿀 끼니 하나를 골라 주세요. 아침, 점심, 저녁 중 하나를 알려 주세요.", pending=True)
    slot = next(iter(slots), None)
    parsed = parse_schedule(
        source, today, kind="home", selected_week=week_start,
        week_hint="선택한" if week_start and weekday_numbers(source) and not WEEK.search(source) else None,
    )
    stated_days = {item.date for item in parsed if item.date}
    if len(stated_days) > 1:
        return ask("식단을 바꿀 날짜 한 개와 원하는 메뉴를 알려 주세요.")
    stated_day = next(iter(stated_days), None)
    clock = parsed[0].start_time
    if target_id is not None:
        try:
            target = db.get_meal_plan(profile_id, target_id)
        except RecordNotFound:
            return ask("선택한 식단 일정을 찾을 수 없어요. 플래너에서 다시 선택해 주세요.")
        day = date.fromisoformat(target["meal_date"])
        start = datetime.fromisoformat(target["start_at"]) if target["start_at"] else None
        if ((stated_day and stated_day != day) or (slot and start and slot != meal_slot(target["start_at"]))
                or (clock and (not start or clock != start.time()))):
            return ask("채팅에서 지정한 날짜나 끼니가 선택한 식단과 달라요. 바꿀 식단을 다시 선택해 주세요.")
        plans = db.list_meal_plans(profile_id, day, day)
    else:
        day = stated_day or default_date or today
        plans = db.list_meal_plans(profile_id, day, day)
        candidates = [item for item in plans if slot is None or meal_slot(item["start_at"]) == slot]
        if clock:
            candidates = [item for item in candidates
                          if item["start_at"] and datetime.fromisoformat(item["start_at"]).time() == clock]
        named_menus = [item for item in candidates if item["title"] in source]
        if named_menus:
            candidates = named_menus
        else:
            mentioned = {key for group, pattern in PRIMARY_WORDS.items() if re.search(pattern, source)
                         for key in PRIMARY_GROUPS[group][1]}
            if mentioned and not slot:
                candidates = [item for item in candidates
                              if (recipe := RECIPES_BY_ID.get(item["meal"]["menu_id"])) and recipe.primary_key in mentioned]
        if not candidates:
            detail = f" {SLOT_LABELS[slot]}" if slot else ""
            return ask(f"{day.isoformat()}{detail}에 바꿀 식단을 찾을 수 없어요. 플래너에서 식단을 선택해 주세요.")
        if len(candidates) > 1 and (slot or len(candidates) != 2 or not ONE_MEAL.search(source)):
            return ask(f"{day.isoformat()}에 바꿀 식단이 여러 개예요. 어느 끼니를 바꿀지 알려 주세요.", pending=True)
        target = candidates[-1]

    saved_slot = meal_slot(target["start_at"])
    selected_slot = saved_slot or slot or "dinner"
    style = meal_style_from_message(message) or target["meal"]["meal_style"]
    plan = MealDay(day, style, (selected_slot,), {selected_slot: requested_group} if requested_group else {})
    omitted = {item["meal"]["menu_id"] for item in plans}
    emit("DECISION_MADE", {"decision": "replace_meal_plan", "plan_id": target["id"],
                           "date": day.isoformat(), "slot": selected_slot})
    # Only use recipe constraints. The text about the old meal cannot choose the new ingredient.
    results, prepared, failure = prepare_meal_batch(
        [plan], message, db, profile, omitted_menus=omitted, desired_menu_ids=desired_menus,
    )
    if failure:
        return {"status": "no_results", "message": failure[1]}
    replacement = results[day]["daily_meals"]["entries"][0]["meal"]
    label = SLOT_LABELS[saved_slot] if saved_slot else "식단"
    return {
        "status": "meal_replaced", "meal": replacement, "meal_day": day.isoformat(),
        "message": f"{day.isoformat()} {label}을 ‘{replacement['name']}’으로 바꿨어요.",
        "_meal_replacement": MealReplacement(target, prepared),
    }
