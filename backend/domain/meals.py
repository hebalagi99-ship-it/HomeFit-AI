from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
from math import isfinite
from typing import Literal

from ..tools.nutrition import NUTRIENTS, food_key
from .recipes import RECIPES, SIDE_OPTIONS, SOUP_CODES, Recipe


MealStyle = Literal["balanced", "protein"]
MealSlot = Literal["breakfast", "lunch", "dinner"]
PrimaryGroup = Literal[
    "fish", "cod", "mackerel", "salmon", "spanish_mackerel", "hairtail",
    "meat", "pork", "beef", "chicken", "shrimp", "squid", "egg", "tofu",
]
NutritionUnit = Literal["g", "mL"]
NutritionSex = Literal["male", "female"]
ActivityLevel = Literal["inactive", "low_active", "active", "very_active"]

PRIMARY_GROUPS = {
    "fish": ("생선", frozenset({"cod", "mackerel", "salmon", "spanish_mackerel", "hairtail"})),
    "cod": ("대구", frozenset({"cod"})),
    "mackerel": ("고등어", frozenset({"mackerel"})),
    "salmon": ("연어", frozenset({"salmon"})),
    "spanish_mackerel": ("삼치", frozenset({"spanish_mackerel"})),
    "hairtail": ("갈치", frozenset({"hairtail"})),
    "meat": ("육류", frozenset({"pork", "beef", "chicken"})),
    "pork": ("돼지고기", frozenset({"pork"})),
    "beef": ("소고기", frozenset({"beef"})),
    "chicken": ("닭고기", frozenset({"chicken"})),
    "shrimp": ("새우", frozenset({"shrimp"})),
    "squid": ("오징어", frozenset({"squid"})),
    "egg": ("달걀", frozenset({"egg"})),
    "tofu": ("두부", frozenset({"tofu"})),
}
PRIMARY_WORDS = {
    "pork": r"돼지고기|제육|돼지",
    "beef": r"소고기|쇠고기|소불고기|소고기무국",
    "chicken": r"닭고기|닭가슴살|닭갈비|닭볶음탕|닭곰탕|치킨",
    "shrimp": r"새우",
    "squid": r"오징어",
    "mackerel": r"고등어",
    "salmon": r"연어",
    "spanish_mackerel": r"삼치",
    "hairtail": r"갈치",
    "cod": r"대구",
    "fish": r"생선|물고기",
    "tofu": r"두부",
    "egg": r"달걀|계란",
    "meat": r"육류|고기",
}


@dataclass(frozen=True)
class MealDay:
    date: date
    style: MealStyle
    slots: tuple[MealSlot, ...]
    primary: dict[MealSlot, PrimaryGroup]
    reserved_primary: frozenset[str] = frozenset()

    def allows(self, slot: MealSlot, primary_key: str) -> bool:
        group = self.primary.get(slot)
        return primary_key in PRIMARY_GROUPS[group][1] if group else primary_key not in self.reserved_primary


@dataclass(frozen=True)
class PreparedMeals:
    recommendations: list[tuple[dict, str]]
    recent_ids: set[str]


@dataclass(frozen=True)
class MealReplacement:
    target: dict
    prepared: PreparedMeals

# Health Canada DRI energy equations for adults aged 19+, using cm and kg.
# https://www.canada.ca/en/health-canada/services/food-nutrition/healthy-eating/dietary-reference-intakes/tables/equations-estimate-energy-requirement.html
ENERGY_COEFFICIENTS = {
    "male": {
        "inactive": (753.07, -10.83, 6.50, 14.10),
        "low_active": (581.47, -10.83, 8.30, 14.94),
        "active": (1004.82, -10.83, 6.52, 15.91),
        "very_active": (-517.88, -10.83, 15.61, 19.11),
    },
    "female": {
        "inactive": (584.90, -7.01, 5.72, 11.71),
        "low_active": (575.77, -7.01, 6.60, 12.14),
        "active": (710.25, -7.01, 6.54, 12.34),
        "very_active": (511.83, -7.01, 9.07, 12.56),
    },
}

# Adult AMDR. Compare the share of energy represented by the measured macros.
MACRO_RANGES = (
    ("carbohydrate_g", 4, 0.45, 0.65),
    ("protein_g", 4, 0.10, 0.35),
    ("fat_g", 9, 0.20, 0.35),
)


def estimated_maintenance_kcal(profile: dict) -> int | None:
    age = profile.get("age_years")
    height = profile.get("height_cm")
    weight = profile.get("weight_kg")
    coefficients = ENERGY_COEFFICIENTS.get(profile.get("nutrition_sex"), {}).get(profile.get("activity_level"))
    if coefficients is None or not (age and age >= 19 and height and weight):
        return None
    base, by_age, by_height, by_weight = coefficients
    estimate = base + by_age * age + by_height * height + by_weight * weight
    return round(estimate) if isfinite(estimate) and estimate > 0 else None


def macro_range_distance(nutrients: dict[str, Decimal | None]) -> float:
    energies = [float(nutrients[name] or 0) * factor for name, factor, _, _ in MACRO_RANGES]
    total = sum(energies)
    if not total:
        return 1.0
    return sum(max(low - energy / total, energy / total - high, 0)
               for energy, (_, _, low, high) in zip(energies, MACRO_RANGES))


def scale_nutrition(food: dict, amount: float, unit: NutritionUnit) -> dict[str, Decimal | None]:
    basis = food["basis_amount"]
    if basis is None or basis <= 0 or food["basis_unit"] != unit:
        raise ValueError("섭취량과 식약처 기준량의 단위를 맞춰 주세요.")
    ratio = Decimal(str(amount)) / Decimal(str(basis))
    amounts = {}
    for nutrient in NUTRIENTS:
        value = food[nutrient]
        amounts[nutrient] = Decimal(str(value)) * ratio if value is not None else None
    return amounts


def add_nutrition(portions: list[dict[str, Decimal | None]]) -> dict[str, Decimal | None]:
    totals = {}
    for nutrient in NUTRIENTS:
        values = [portion[nutrient] for portion in portions]
        totals[nutrient] = None if any(value is None for value in values) else sum(values, Decimal(0))
    return totals


def display_amounts(nutrients: dict[str, Decimal | None]) -> dict[str, float | None]:
    amounts = {}
    for name, value in nutrients.items():
        if value is None:
            amounts[name] = None
            continue
        with localcontext() as context:
            context.prec = max(context.prec, value.adjusted() + 4)
            rounded = float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        amounts[name] = rounded if isfinite(rounded) else None
    return amounts


def ranked_menus(
    excluded_foods: list[str], recent_menu_ids: set[str], recent_primary: list[str],
    requested_primary: set[str] | None = None,
    *, recent_sides: list[str] | None = None, prefer_soup: bool = False,
) -> list[Recipe]:
    excluded = {key for name in excluded_foods if (key := food_key(name))}
    frequency = Counter(recent_primary)
    side_use = Counter(recent_sides or [])
    menus = []
    for recipe in RECIPES:
        if requested_primary is not None and recipe.primary_key not in requested_primary:
            continue
        if recipe.key in recent_menu_ids:
            continue
        variants = [(recipe, 0)]
        if options := SIDE_OPTIONS.get(recipe.key):
            variants = []
            for sides in options:
                steps = recipe.steps + ((f"{', '.join(food.name for food, _ in sides)}을 곁들여요.",) if sides else ())
                variants.append((replace(recipe, parts=recipe.parts[:-1] + sides, steps=steps),
                                 sum(side_use[food.food_code] for food, _ in sides)))
        for variant, side_score in variants:
            if any(excluded.intersection(food_key(name) for name in (item.name, *item.aliases)) for item, _ in variant.parts):
                continue
            has_soup = any(item.food_code in SOUP_CODES for item, _ in variant.parts)
            menus.append((variant, prefer_soup and not has_soup, frequency[variant.primary_key], side_score))
    ordered = sorted(menus, key=lambda entry: entry[1:])
    return [variant for variant, *_ in ordered]
