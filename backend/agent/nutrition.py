import re
from datetime import date, datetime, time
from itertools import combinations
from sqlite3 import Error as DatabaseError
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from ..config import SEOUL
from ..db import HomeFitDB
from ..domain.meals import (
    PRIMARY_GROUPS, PRIMARY_WORDS, MealDay, MealStyle, NutritionUnit, PreparedMeals, add_nutrition, display_amounts,
    estimated_maintenance_kcal, macro_range_distance, ranked_menus, scale_nutrition,
)
from ..domain.schedule import CLOCK, parse_schedule
from ..tools.common import invoke_tool
from ..tools.nutrition import NutritionSearchInput, food_key, recipe_reference, search_nutrition
from .events import emit, trace_node
from .tool_run import ToolRun


NOTE = "일반적인 식사 참고 정보이며 전문가의 개별 영양 상담을 대신하지 않아요."
MULTI_DAY_MEAL = re.compile(r"날짜별|며칠\s*치|(?:일주일|한\s*주)\s*(?:치|분량|(?:동안\s*)?(?:먹을\s*)?(?:식단|메뉴))")
MULTI_MEAL = re.compile(r"(?:두|세|네|다섯|여섯|(?<!\d)[2-9]|(?<!\d)[1-9][0-9]+)\s*끼")
ALL_MEALS = re.compile(r"아침\s*[,·와과]?\s*점심\s*[,·과와]?\s*저녁")
MEAL_SLOTS = {"아침": "breakfast", "점심": "lunch", "저녁": "dinner"}
MEAL_TIMES = {"breakfast": time(8), "lunch": time(12), "dinner": time(18)}
NAMED_MEAL = re.compile(r"(아침|점심|저녁)(?:은|는|에는|에)?\s*")
MEAL_SIGNAL = re.compile(
    r"식단|식사|메뉴|균형식|고단백식|한\s*끼"
    r"|(?:운동|러닝|런닝|달리기)\s*(?:끝나고|끝난\s*(?:후|뒤)|후에?|하고\s*나서)\s*먹을\s*만한"
    r"|(?:아침|점심|저녁)(?:을|를|은|는|에)?\s*(?:추천|(?:뭐|뭘)\s*먹|뭐가\s*좋|"
    r"먹을\s*(?:음식|요리|것|거)|어떤\s*(?:음식|요리)|"
    r"[^.!?\n]{0,36}?단백질(?:을|은|이|도)?\s*(?:좀\s*)?(?:챙겨\s*먹|먹|챙기))"
)
NUTRITION_SIGNAL = re.compile(r"영양\s*(?:성분|정보)|칼로리|열량")
PORTION = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(그램|밀리리터|mL|g)(?![a-z])", re.IGNORECASE)
PREPARATION = re.compile(r"^(삶은|구운|데친|찐)\s*(.+)$")
EXCLUSION = re.compile(
    r"((?:[가-힣A-Za-z]{1,30}\s*(?:[,·/]|(?:와|과|이랑|랑|하고)\s+)\s*)*[가-힣A-Za-z]{1,30}?)"
    r"(?:을|를|은|는)?\s*(?:빼고|제외)"
)
EXCLUSION_SEPARATOR = re.compile(r"\s*[,·/]\s*|(?:와|과|이랑|랑|하고)\s+")
MIN_MENU_KCAL = 550
SIMPLE_MEAL = re.compile(r"간단|거창.{0,12}(?:말고|싫|없)|복잡.{0,12}(?:말고|싫|없)|손\s*많이\s*안\s*가는")
LEAN_MEAL = re.compile(r"기름[지진].{0,12}(?:빼고|빼|제외|말고|싫|않)|기름기\s*(?:적|없|빼)|담백|저지방|튀김.{0,10}(?:말고|빼|제외)")
MEAT_FREE = re.compile(r"고기\s*(?:가\s*)?(?:없는|없이)|채식")
PRIMARY_PREFERENCES = tuple(
    (pattern + (r"|닭\s" if group == "chicken" else ""),
     "고기" if group == "meat" else PRIMARY_GROUPS[group][0], PRIMARY_GROUPS[group][1])
    for group, pattern in PRIMARY_WORDS.items()
)


class NutritionRequest(NutritionSearchInput):
    action: Literal["lookup", "recommend", "daily", "recent"] = "recommend"
    food_name: str | None = Field(default=None, min_length=1, max_length=100)
    amount: float | None = Field(default=None, gt=0, le=10000, allow_inf_nan=False)
    unit: NutritionUnit | None = None
    meal_style: MealStyle | None = None
    meal_count: Literal[2, 3] = 3
    excluded_foods: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=20)
    prefer_lower_fat: bool = False


def requested_meals(message: str) -> int | None:
    if count := MULTI_MEAL.search(message):
        token = count[0].removesuffix("끼").strip()
        return int(token) if token.isdecimal() else {"두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6}[token]
    if ALL_MEALS.search(message):
        return 3
    if MEAL_SIGNAL.search(message):
        slots = set(NAMED_MEAL.findall(message))
        if len(slots) >= 2:
            return len(slots)
    return None


def meal_style_from_message(message: str) -> MealStyle | None:
    if re.search(r"고\s*단백|단백질\s*(?:위주|중심|많|높)|단백질", message):
        return "protein"
    return "balanced" if "균형" in message else None


def meal_times_for_result(result: dict, message: str, today: date) -> list[tuple[str, datetime]]:
    daily_plans = [item["daily_meals"] for item in result.get("weekly_items", []) if item.get("daily_meals")]
    if day_plan := result.get("daily_meals"):
        daily_plans.append(day_plan)
    singles = [(item["meal"], item["schedule"]["date"], item.get("meal_slot"))
               for item in result.get("weekly_items", []) if item.get("meal")]
    if (meal := result.get("meal")) and result["status"] != "answered":
        singles.append((meal, result.get("meal_day"), None))
    if not daily_plans and not singles:
        return []

    parsed = parse_schedule(message, today, kind="home")[0]
    day = parsed.date or today
    explicit_times = {}
    for match in NAMED_MEAL.finditer(message):
        if clock := CLOCK.match(message, match.end()):
            slot = MEAL_SLOTS[match[1]]
            prefix = "오전 " if slot == "breakfast" else "오후 "
            label = clock[0] if clock["period"] or clock["named"] else prefix + clock[0]
            if value := parse_schedule(label, today, kind="home")[0].start_time:
                explicit_times[slot] = value

    match = NAMED_MEAL.search(message)
    slot = MEAL_SLOTS[match[1]] if match else "dinner"
    single_time = explicit_times.get(slot) or parsed.start_time or MEAL_TIMES[slot]
    plans = [(meal["recommendation_id"], datetime.combine(
        date.fromisoformat(meal_day) if meal_day else day,
        explicit_times.get(meal_slot, MEAL_TIMES[meal_slot]) if meal_slot else single_time, SEOUL,
    )) for meal, meal_day, meal_slot in singles]
    plans.extend(
        (entry["meal"]["recommendation_id"], datetime.combine(
            date.fromisoformat(day_plan["date"]) if day_plan["date"] else day,
            explicit_times.get(entry["slot"], MEAL_TIMES[entry["slot"]]), SEOUL,
        ))
        for day_plan in daily_plans for entry in day_plan["entries"]
    )
    return plans


def nutrition_from_message(message: str) -> NutritionRequest | None:
    meal_signal = MEAL_SIGNAL.search(message)
    count = requested_meals(message)
    if count in (2, 3) and not MULTI_DAY_MEAL.search(message):
        return NutritionRequest(action="daily", meal_style=meal_style_from_message(message), meal_count=count)
    if meal_signal and (meal_signal[0] != "식사" or not re.search(r"운동|루틴", message)):
        if re.search(r"최근|직전|마지막|이전|아까", message) and re.search(r"다시|보여", message):
            return NutritionRequest(action="recent")
        return NutritionRequest(
            action="recommend",
            meal_style=meal_style_from_message(message),
        )
    marker = NUTRITION_SIGNAL.search(message)
    portion = PORTION.search(message)
    if not marker or (marker[0] in {"칼로리", "열량"} and not portion):
        return None
    if re.search(r"러닝|달리기|소모|운동", message):
        return None
    name = PORTION.sub("", message[:marker.start()]).strip(" ,.!?")
    name = re.sub(r"^(?:음식|식품)\s+", "", name).strip()
    name = re.sub(r"(?:의|에\s*대한)$", "", name).strip()
    variant = None
    if prepared := PREPARATION.fullmatch(name):
        variant, name = prepared.groups()
    amount = float(portion[1]) if portion else None
    if not name or len(name) > 100 or (amount is not None and not 0 < amount <= 10000):
        return NutritionRequest(action="lookup")
    unit = None
    if portion:
        unit = "g" if portion[2].lower() in {"g", "그램"} else "mL"
    return NutritionRequest(action="lookup", food_name=name, variant=variant, amount=amount, unit=unit)


def _reply(status: str, message: str, **details) -> dict:
    return {"status": status, "message": f"{message} {NOTE}", **details}


def _lookup(request: NutritionRequest, tools: ToolRun) -> dict:
    if not request.food_name:
        return _reply("needs_clarification", "조회할 식품 이름을 입력해 주세요.")
    if request.amount is not None and request.unit is None:
        return _reply("needs_clarification", "섭취량의 단위를 g 또는 mL로 선택해 주세요.")

    arguments = {"food_name": request.food_name}
    if request.variant:
        arguments["variant"] = request.variant
    if request.food_code:
        arguments["food_code"] = request.food_code
    found = tools.call(search_nutrition, arguments)
    if not found["ok"]:
        return _reply("unavailable", found["error"]["message"])
    foods = found["data"]["items"]
    amount = {"amount": request.amount, "unit": request.unit} if request.amount is not None else None
    lookup = {
        "items": foods, "total_count": found["data"]["total_count"],
        "requested_amount": amount, "calculation": None,
    }
    if not foods:
        return _reply("no_results", "일치하는 식품을 찾지 못했어요. 식품 이름이나 조리 형태를 확인해 주세요.", food_lookup=lookup)
    if len(foods) > 1:
        return _reply("needs_selection", "영양성분이 다른 후보가 있어요. 식품과 기준 단위를 확인하고 선택해 주세요.", food_lookup=lookup)
    food = foods[0]
    if amount:
        try:
            totals = scale_nutrition(food, request.amount, request.unit)
        except ValueError:
            return _reply("needs_clarification", "선택한 식품의 기준량이 없거나 섭취량과 단위가 달라 환산할 수 없어요.", food_lookup=lookup)
        lookup["calculation"] = {
            "food_code": food["food_code"],
            **amount,
            "nutrients": display_amounts(totals),
        }
        return _reply("answered", "선택한 섭취량으로 영양성분을 계산했어요. 자료가 없는 항목은 확인 불가로 표시했어요.", food_lookup=lookup)
    return _reply("answered", "식약처 기준량의 영양성분을 찾았어요.", food_lookup=lookup)


def _verified_portions(recipe, tools: ToolRun, style: MealStyle, unavailable_codes: set[str]) -> tuple[list[dict], dict | None]:
    portions = []
    for index, (item, amount) in enumerate(recipe.parts):
        if style == "protein" and index == 0:
            amount += 30
        found = tools.call(search_nutrition, {
            "food_name": item.lookup_name, "food_code": item.food_code, "use_recipe_reference": True,
        })
        if not found["ok"]:
            unavailable_codes.add(item.food_code)
            return [], found["error"]
        food = next((row for row in found["data"]["items"] if row["food_code"] == item.food_code
                     and food_key(row["food_name"]) == food_key(item.lookup_name)), None)
        if food is None or not food["basis_amount"] or food["basis_unit"] != "g":
            unavailable_codes.add(item.food_code)
            return [], None
        amounts = scale_nutrition(food, amount, "g")
        if style == "protein" and amounts["protein_g"] is None:
            unavailable_codes.add(item.food_code)
            return [], None
        portions.append({"name": item.name, "amount": amount, "unit": "g", "nutrients": amounts, "food": food})
    return portions, None


def _recommend(
    request: NutritionRequest, message: str, tools: ToolRun, db: HomeFitDB, profile: dict, execution_id: str,
    day: date | None,
) -> dict:
    daily = request.action == "daily"
    simple = not daily and bool(SIMPLE_MEAL.search(message))
    lean = not daily and (request.prefer_lower_fat or bool(LEAN_MEAL.search(message)))
    exclusion_text = LEAN_MEAL.sub("", message) if lean else message
    profile_style = profile.get("meal_style")
    message_style = meal_style_from_message(message)
    style = request.meal_style or message_style or ("protein" if profile_style == "protein" else "balanced")
    exclusions = [
        *(profile.get("excluded_foods") or []), *request.excluded_foods,
        *(item for match in EXCLUSION.finditer(exclusion_text) for item in EXCLUSION_SEPARATOR.split(match[1])),
    ]
    if "알레르기" in message and not any(food_key(item) for item in exclusions):
        return _reply("needs_clarification", "피해야 하는 식품을 제외 식품에 입력해 주세요.")
    request_text = EXCLUSION.sub("", exclusion_text)
    preference_name = None
    allowed_primary = None
    if MEAT_FREE.search(request_text):
        preference_name, allowed_primary = "고기 없이", {"tofu", "egg"}
        exclusions.append("육류")
    else:
        preference_name, allowed_primary = next(
            ((label, keys) for pattern, label, keys in PRIMARY_PREFERENCES if re.search(pattern, request_text)),
            (None, None),
        )
    exclusions = list(dict.fromkeys(item.strip() for item in exclusions if item.strip()))
    recent_ids, recent_primary = db.meal_history(profile["id"])
    candidates = ranked_menus(
        exclusions, set() if daily else recent_ids, recent_primary, allowed_primary,
        recent_sides=db.recent_meal_sides(profile["id"]),
        prefer_soup=bool(re.search(r"국물|(?:^|\s)국(?:도|이랑|과|을|\s*포함|\s*곁들)", request_text)),
    )
    if simple:
        candidates = [recipe for recipe in candidates if len(recipe.parts) <= 3 and len(recipe.steps) <= 2]
    if lean:
        candidates = [recipe for recipe in candidates
                      if not re.search(r"튀김|프라이드", " ".join([recipe.title, *(item.name for item, _ in recipe.parts)]))]
    if not candidates:
        return _reply("no_results", "요청한 주재료, 제외 식품과 최근 14일 이력을 적용하니 추천할 새 메뉴가 없어요.")
    references = recipe_reference().get("foods", {})
    candidates.sort(key=lambda recipe: (
        any(food.food_code not in references for food, _grams in recipe.parts),
        daily and recipe.key in recent_ids,
    ))
    emit("DECISION_MADE", {
        "by": "rules", "reason": (
            "하루 안에서 메뉴를 중복하지 않고 최근 14일에 덜 겹치는 조합을 찾았어요." if daily
            else "최근 14일의 같은 요리를 제외하고 기준 자료를 확인한 메뉴 중 덜 쓰인 주재료를 우선해요."
        ),
        "candidate_count": len(candidates),
    })

    unavailable_codes: set[str] = set()
    attempted_menus: set[str] = set()
    verified = {}
    compared_menus = []
    menu_limit = 8 if daily or lean else 5 if simple else 3
    last_error = None
    for recipe in candidates:
        if not tools.time_remaining:
            break
        if recipe.key in verified or (len(attempted_menus) >= menu_limit and recipe.key not in attempted_menus):
            continue
        if any(item.food_code in unavailable_codes for item, _grams in recipe.parts):
            continue
        attempted_menus.add(recipe.key)
        portions, error = _verified_portions(recipe, tools, style, unavailable_codes)
        if error:
            last_error = error
            if error["code"] in {"AUTH_ERROR", "RATE_LIMITED"}:
                return _reply("unavailable", error["message"])
        if len(portions) != len(recipe.parts):
            continue
        totals = add_nutrition([entry["nutrients"] for entry in portions])
        if daily:
            if totals["energy_kcal"] and all(value is not None for value in totals.values()):
                verified[recipe.key] = recipe, portions, totals
            continue
        if totals["energy_kcal"] is None or totals["energy_kcal"] < MIN_MENU_KCAL:
            continue
        if lean and totals["fat_g"] is None:
            continue
        labels = [f"식사 유형 {'단백질 중심' if style == 'protein' else '균형식'}"]
        if simple:
            labels.append("간단한 조리")
        if lean:
            labels.append("지방 비율이 낮은 메뉴 우선")
        if preference_name:
            labels.append(f"주재료 요청 {preference_name}")
        if exclusions:
            labels.append(f"제외 {', '.join(exclusions)}")
        meal = {
            "recommendation_id": execution_id, "menu_id": recipe.key, "meal_style": style,
            "name": recipe.title, "primary_ingredient": recipe.primary_name,
            "steps": list(recipe.steps), "applied_conditions": labels,
            "items": [{**entry, "nutrients": display_amounts(entry["nutrients"])} for entry in portions],
            "totals": display_amounts(totals),
            "reason": ("간단히 조리할 수 있는 구성에서 확인된 단백질 함량을 비교했어요." if simple and style == "protein"
                       else "최근 14일의 같은 요리를 제외하고, 최근 3끼에 덜 쓰인 주재료와 곁들임을 우선했어요."),
        }
        if simple or lean:
            if lean:
                meal["reason"] = "영양성분을 확인한 후보에서 한 끼 열량 대비 지방 비율이 낮은 메뉴를 우선했어요."
            if not any(saved["menu_id"] == meal["menu_id"] for saved, _ in compared_menus):
                compared_menus.append((meal, recipe.primary_key))
            continue
        if not db.save_meal(profile["id"], meal, recipe.primary_key):
            continue
        emit("MEAL_RECOMMENDED", {"menu_id": recipe.key, "reason": meal["reason"]})
        message = f"{recipe.title}을 추천해요. 영양성분은 식약처에 등록된 음식과 표시된 분량을 바탕으로 계산한 추정치예요."
        if exclusions:
            message += " 제외 식품은 메뉴에 적힌 식품 기준으로 반영했어요. 알레르기가 있다면 제품 성분과 조리 중 교차 접촉 여부를 확인해 주세요."
        return _reply("recommended", message, meal=meal)
    if simple or lean:
        if lean:
            compared_menus.sort(key=lambda item: item[0]["totals"]["fat_g"] / item[0]["totals"]["energy_kcal"])
        elif style == "protein":
            compared_menus.sort(key=lambda item: -(item[0]["totals"]["protein_g"] or 0))
        for meal, primary in compared_menus:
            if db.save_meal(profile["id"], meal, primary):
                emit("MEAL_RECOMMENDED", {"menu_id": meal["menu_id"], "reason": meal["reason"]})
                description = "간단한 한 끼로 " if simple else ""
                return _reply("recommended", f"{description}{meal['name']}을 추천해요.", meal=meal)
    if daily:
        count = request.meal_count
        if len(verified) < count:
            return _reply("no_results", last_error["message"] if last_error else f"주재료와 제외 식품 조건을 적용하니 영양성분이 확인된 서로 다른 요리 {count}가지를 찾지 못했어요.")
        day = day or parse_schedule(message, datetime.now(SEOUL).date(), kind="home")[0].date
        slots = tuple(slot for label, slot in MEAL_SLOTS.items() if label in message)
        if len(slots) != count:
            slots = tuple(MEAL_SLOTS.values())[-count:]
        return _daily_result(list(verified.values()), recent_ids, style, exclusions, db, profile, day, slots)
    return _reply(
        "unavailable",
        last_error["message"] if last_error else "한 끼 분량으로 열량과 영양성분을 확인할 수 있는 새 메뉴가 부족해요.",
    )


def _daily_result(
    candidates, recent_ids: set[str], style: MealStyle, exclusions: list[str], db: HomeFitDB,
    profile: dict, day: date | None, slots: tuple[str, ...],
) -> dict:
    target = estimated_maintenance_kcal(profile) if len(slots) == 3 else None

    def score(group):
        totals = add_nutrition([nutrients for _, _, nutrients in group])
        recent = sum(recipe.key in recent_ids for recipe, _, _ in group)
        variety = len({recipe.primary_key for recipe, _, _ in group})
        energy = float(totals["energy_kcal"])
        remaining_gap = max(0, energy * 0.8 - target, target - energy * 1.25) if target else 0
        energy_gap = abs(energy - target) if target else 0
        protein_share = float(totals["protein_g"]) * 4 / energy
        protein_preference = -protein_share if style == "protein" else 0
        return recent, remaining_gap, macro_range_distance(totals), protein_preference, -variety, energy_gap

    group = min(combinations(candidates, len(slots)), key=score)
    by_size = sorted(group, key=lambda entry: entry[2]["energy_kcal"])
    result, to_save = _format_daily_result(by_size, recent_ids, style, exclusions, day, slots, target)
    if not db.save_daily_meals(profile["id"], to_save, recent_ids):
        return _reply("needs_clarification", "다른 요청에서 추천 이력이 바뀌었어요. 하루 식단을 다시 요청해 주세요.")
    emit("MEAL_RECOMMENDED", {"menu_ids": [meal["menu_id"] for meal, _ in to_save], "meal_count": len(slots)})
    return result


def _format_daily_result(group, recent_ids, style, exclusions, day, slots, target, *, primary=None):
    base_energy = float(sum(nutrients["energy_kcal"] for _, _, nutrients in group))
    # Keep the original proportions and keep changes within practical serving sizes.
    portion_factor = max(0.8, min(1.25, target / base_energy)) if target else 1
    entries = []
    all_totals = []
    to_save = []
    for slot, (recipe, portions, _) in zip(slots, group):
        adjusted = []
        for item in portions:
            amount = max(5, round(item["amount"] * portion_factor / 5) * 5) if target else item["amount"]
            adjusted.append({**item, "amount": amount, "nutrients": scale_nutrition(item["food"], amount, "g")})
        totals = add_nutrition([item["nutrients"] for item in adjusted])
        all_totals.append(totals)
        main = (primary or {}).get(slot)
        meal = {
            "recommendation_id": uuid4().hex, "menu_id": recipe.key, "meal_style": style,
            "name": recipe.title, "primary_ingredient": recipe.primary_name,
            "steps": list(recipe.steps),
            "applied_conditions": [
                f"식사 유형 {'단백질 중심' if style == 'protein' else '균형식'}",
                *([f"주재료 요청 {PRIMARY_GROUPS[main][0]}"] if main else []),
                *([f"제외 {', '.join(exclusions)}"] if exclusions else []),
            ],
            "items": [{**item, "nutrients": display_amounts(item["nutrients"])} for item in adjusted],
            "totals": display_amounts(totals),
            "reason": "끼니별 영양성분과 주재료 다양성을 함께 비교했어요.",
        }
        entries.append({"slot": slot, "meal": meal})
        to_save.append((meal, recipe.primary_key))
    labels = "·".join(label for label, slot in MEAL_SLOTS.items() if slot in slots)
    message = f"{labels} 식단을 구성했어요. 합계는 식약처 영양성분과 표시한 분량으로 계산했어요."
    if any(meal["menu_id"] in recent_ids for meal, _ in to_save):
        message += " 새 메뉴가 부족해 최근 추천한 요리를 일부 다시 사용했어요."
    totals = display_amounts(add_nutrition(all_totals))
    if target and abs(totals["energy_kcal"] - target) / target > 0.1:
        message += " 확인된 메뉴의 분량 조정 범위 안에서 구성해 하루 합계와 유지 열량 추정치에 차이가 있어요."
    main_labels = list(dict.fromkeys(PRIMARY_GROUPS[group][0] for group in (primary or {}).values()))
    return _reply("recommended", message, daily_meals={
        "entries": entries, "date": day.isoformat() if day else None,
        "estimated_maintenance_kcal": target, "totals": totals,
        **({"primary_condition": "·".join(main_labels)} if main_labels else {}),
    }), to_save


def _match_meal_slots(options: dict, slots: list, used: set[str]) -> dict:
    """Find a distinct recipe for as many remaining slots as possible."""
    owners = {}

    def reserve(slot, seen):
        for key in options[slot]:
            if key in seen or key in used:
                continue
            seen.add(key)
            if key not in owners or reserve(owners[key], seen):
                owners[key] = slot
                return True
        return False

    for slot in slots:
        reserve(slot, set())
    return {slot: key for key, slot in owners.items()}


def _prepare_meal_batch(
    days: list[MealDay], message: str, db: HomeFitDB, profile: dict, tools: ToolRun,
    omitted_menus: set[str] | None, desired_menu_ids: set[str] | None,
) -> tuple[dict, PreparedMeals | None, tuple[date, str] | None]:
    exclusions = list(dict.fromkeys([
        *(profile.get("excluded_foods") or []),
        *(item.strip() for match in EXCLUSION.finditer(message) for item in EXCLUSION_SEPARATOR.split(match[1])),
    ]))
    if "알레르기" in message and not any(food_key(item) for item in exclusions):
        return {}, None, (days[0].date, "피해야 하는 식품을 제외 식품에 입력해 주세요.")
    request_text = EXCLUSION.sub("", message)
    vegetarian = bool(MEAT_FREE.search(request_text))
    if vegetarian:
        exclusions.append("육류")
    recent_ids, recent_primary = db.meal_history(profile["id"])
    candidates = ranked_menus(
        exclusions, omitted_menus or set(), recent_primary, {"tofu", "egg"} if vegetarian else None,
        recent_sides=db.recent_meal_sides(profile["id"]),
        prefer_soup=bool(re.search(r"국물|(?:^|\s)국(?:도|이랑|과|을|\s*포함|\s*곁들)", request_text)),
    )
    if desired_menu_ids is not None:
        candidates = [recipe for recipe in candidates if recipe.key in desired_menu_ids]
    references = recipe_reference().get("foods", {})
    candidates.sort(key=lambda recipe: (
        any(food.food_code not in references for food, _grams in recipe.parts), recipe.key in recent_ids,
    ))
    available = {}
    for style in dict.fromkeys(day.style for day in days):
        unavailable_codes: set[str] = set()
        verified = {}
        relevant = [day for day in days if day.style == style]
        for recipe in candidates:
            if not tools.time_remaining:
                break
            if recipe.key in verified or any(food.food_code in unavailable_codes for food, _ in recipe.parts):
                continue
            if not any(day.allows(slot, recipe.primary_key) for day in relevant for slot in day.slots):
                continue
            portions, error = _verified_portions(recipe, tools, style, unavailable_codes)
            if error and error["code"] in {"AUTH_ERROR", "RATE_LIMITED"}:
                return {}, None, (relevant[0].date, error["message"])
            if portions:
                totals = add_nutrition([item["nutrients"] for item in portions])
                if totals["energy_kcal"] and all(value is not None for value in totals.values()):
                    verified[recipe.key] = recipe, portions, totals
        available[style] = verified

    options = {}
    for day in days:
        verified = available[day.style]
        for slot in day.slots:
            allowed = [key for key, (recipe, _, _) in verified.items() if day.allows(slot, recipe.primary_key)]
            options[(day.date, slot)] = sorted(allowed, key=lambda key: (
                key in recent_ids,
                -verified[key][2]["protein_g"] if day.style == "protein" else macro_range_distance(verified[key][2]),
                macro_range_distance(verified[key][2]),
            ))

    slots = sorted(options, key=lambda slot: (len(options[slot]), slot[0]))
    matching = _match_meal_slots(options, slots, set())
    if len(matching) != len(slots):
        missing_day, missing_slot = next(slot for slot in slots if slot not in matching)
        label = next(name for name, slot in MEAL_SLOTS.items() if slot == missing_slot)
        plan = next(day for day in days if day.date == missing_day)
        group = plan.primary.get(missing_slot)
        condition = f"새 {PRIMARY_GROUPS[group][0]} 메뉴" if group else "새 메뉴"
        return {}, None, (missing_day, f"{missing_day.isoformat()} {label}에 배정할 영양성분이 확인된 {condition}를 찾지 못했어요.")

    fresh = {slot: [key for key in keys if key not in recent_ids] for slot, keys in options.items()}
    if len(_match_meal_slots(fresh, slots, set())) == len(slots):
        options = fresh

    main_codes = {key: recipe.parts[0][0].food_code for menus in available.values() for key, (recipe, _, _) in menus.items()}
    menus_by_main = {slot: {} for slot in slots}
    for slot in slots:
        for key in options[slot]:
            menus_by_main[slot].setdefault(main_codes[key], key)
    main_options = {slot: list(menus) for slot, menus in menus_by_main.items()}
    distinct_main = len(_match_meal_slots(main_options, slots, set())) == len(slots)
    if distinct_main:
        options = main_options

    chosen = {}
    used = set()
    primary_by_day = {day.date: set() for day in days}
    style_by_day = {day.date: day.style for day in days}
    for index, slot in enumerate(slots):
        remaining = slots[index + 1:]
        day, _ = slot
        recipe_keys = menus_by_main[slot] if distinct_main else {key: key for key in options[slot]}
        def preference(key):
            menu = recipe_keys[key]
            primary = available[style_by_day[day]][menu][0].primary_key
            return menu in recent_ids, primary in primary_by_day[day]

        ordered = sorted(options[slot], key=preference)
        key = next(key for key in ordered if key not in used
                   and len(_match_meal_slots(options, remaining, used | {key})) == len(remaining))
        menu = recipe_keys[key]
        chosen[slot] = menu
        primary_by_day[day].add(available[style_by_day[day]][menu][0].primary_key)
        used.add(key)

    results = {}
    prepared = []
    for day in days:
        group = [available[day.style][chosen[(day.date, slot)]] for slot in day.slots]
        target = estimated_maintenance_kcal(profile) if len(day.slots) == 3 else None
        result, meals = _format_daily_result(
            group, recent_ids, day.style, exclusions, day.date, day.slots, target, primary=day.primary,
        )
        results[day.date] = result
        prepared.extend(meals)
    return results, PreparedMeals(prepared, recent_ids), None


def prepare_meal_batch(
    days: list[MealDay], message: str, db: HomeFitDB, profile: dict, *,
    omitted_menus: set[str] | None = None, desired_menu_ids: set[str] | None = None,
):
    tools = ToolRun.for_request(invoke_tool)

    def prepare(_state):
        try:
            return _prepare_meal_batch(days, message, db, profile, tools, omitted_menus, desired_menu_ids)
        except DatabaseError:
            emit("ERROR_OCCURRED", {"code": "MEAL_HISTORY_UNAVAILABLE"})
            return {}, None, (days[0].date, "식단 추천 이력을 읽을 수 없어요.")

    return trace_node("meal_recommend", prepare)({})


def run_nutrition(
    request: NutritionRequest, message: str, db: HomeFitDB, profile: dict, execution_id: str, *, day: date | None = None,
) -> dict:
    tools = ToolRun.for_request(invoke_tool)

    def execute(_state):
        if request.action == "lookup":
            return _lookup(request, tools)
        try:
            if request.action == "recent":
                meal = db.latest_meal(profile["id"])
                if meal is None:
                    return _reply("no_results", "아직 저장된 식단 추천이 없어요.")
                if not meal.get("steps"):
                    return _reply("answered", "이전에 저장한 추천이에요. 조리법이 있는 새 메뉴는 한 끼 추천에서 받을 수 있어요.", meal=meal)
                return _reply("answered", "가장 최근에 추천한 한 끼를 다시 보여드려요.", meal=meal)
            return _recommend(request, message, tools, db, profile, execution_id, day)
        except DatabaseError:
            emit("ERROR_OCCURRED", {"code": "MEAL_HISTORY_UNAVAILABLE"})
            return _reply("unavailable", "식단 추천 이력을 읽거나 저장할 수 없어요.")

    stage = {"lookup": "nutrition_lookup", "recommend": "meal_recommend", "daily": "meal_recommend", "recent": "meal_history"}[request.action]
    result = trace_node(stage, execute)({})
    return {**result, "tool_calls": tools.trace, "model_calls": 0}
