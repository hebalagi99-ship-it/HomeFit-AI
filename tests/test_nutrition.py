import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.agent.chat import ChatService
from backend.agent.meal_schedule import allocate_meal_days
from backend.agent.nutrition import NutritionRequest, nutrition_from_message, prepare_meal_batch
from backend.db import HomeFitDB
from backend.domain.meals import add_nutrition, display_amounts, ranked_menus, scale_nutrition
from backend.domain.recipes import RECIPES
from backend.tools.common import invoke_tool, success
from backend.tools.nutrition import normalize_food, search_nutrition


def sample_food(name="달걀, 삶은것", code="R110-003000046-0000", basis="100g"):
    return {
        "FOOD_NM_KR": name, "FOOD_CD": code, "SERVING_SIZE": basis,
        "AMT_NUM1": "145", "AMT_NUM6": "1.37", "AMT_NUM3": "", "AMT_NUM4": "0",
    }


class NutritionToolTests(unittest.TestCase):
    @patch.dict("os.environ", {"MFDS_SERVICE_KEY": "dummy-key"})
    @patch("backend.tools.nutrition.get_json")
    def test_lookup_filters_selected_code_and_preserves_zero_and_missing(self, get_json):
        get_json.return_value = success({
            "header": {"resultCode": "00"},
            "body": {"totalCount": 2, "items": [sample_food(), sample_food(code="ALT-1", basis="100mL")]},
        })

        response = invoke_tool(search_nutrition, {"food_name": "달걀, 삶은것", "food_code": "ALT-1"})

        self.assertTrue(response["ok"], response)
        self.assertEqual(response["data"]["total_count"], 2)
        food, = response["data"]["items"]
        self.assertEqual(food["basis_unit"], "mL")
        self.assertIsNone(food["protein_g"])
        self.assertEqual(food["fat_g"], 0)
        self.assertEqual(get_json.call_args.kwargs["params"]["FOOD_NM_KR"], "달걀, 삶은것")

    @patch.dict("os.environ", {"MFDS_SERVICE_KEY": "dummy-key"})
    @patch("backend.tools.nutrition.get_json")
    def test_successful_empty_response_does_not_require_items(self, get_json):
        get_json.return_value = success({"header": {"resultCode": "00"}, "body": {"totalCount": 0}})
        result = invoke_tool(search_nutrition, {"food_name": "없는식품"})
        self.assertEqual(result, success({"items": [], "total_count": 0}))

    def test_amount_calculation_keeps_missing_totals_and_rejects_different_units(self):
        food = normalize_food(sample_food())
        portion = scale_nutrition(food, 150, "g")
        self.assertEqual(portion["energy_kcal"], 217.5)
        self.assertEqual(portion["fat_g"], 0)
        self.assertIsNone(portion["protein_g"])
        self.assertIsNone(add_nutrition([portion, portion])["protein_g"])
        self.assertEqual(display_amounts(portion)["carbohydrate_g"], 2.06)
        with self.assertRaises(ValueError):
            scale_nutrition(food, 150, "mL")
        self.assertIsNone(normalize_food(sample_food(basis="1회"))["basis_unit"])

    def test_natural_language_routes_food_and_preserves_workout_intent(self):
        request = nutrition_from_message("삶은 달걀 150g 영양성분 알려줘")
        self.assertEqual((request.food_name, request.variant, request.amount, request.unit), ("달걀", "삶은", 150, "g"))
        self.assertEqual(nutrition_from_message("어제랑 다른 단백질 중심 저녁을 추천해 줘").meal_style, "protein")
        self.assertIsNone(nutrition_from_message("식사 후 20분 동안 하체 운동 추천"))
        self.assertIsNone(nutrition_from_message("러닝 칼로리 알려줘"))


class MealHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = HomeFitDB(Path(directory.name) / "nutrition.sqlite3")
        self.db.initialize()

    @staticmethod
    def food_tool(_tool, arguments, **_):
        ingredient = next(
            item for recipe in RECIPES for item, _grams in recipe.parts
            if item.food_code == arguments["food_code"]
        )
        row = sample_food(name=ingredient.lookup_name, code=ingredient.food_code)
        row["AMT_NUM3"] = "10"
        row["AMT_NUM1"] = "180"
        return success({"items": [normalize_food(row)], "total_count": 1})

    @patch("backend.agent.nutrition.invoke_tool", side_effect=food_tool.__func__)
    def test_recommendations_vary_after_logs_are_deleted_and_recent_view_does_not_add_history(self, invoke):
        request = NutritionRequest(action="recommend")
        first = ChatService(self.db).run("local", "meal-session", nutrition=request)
        self.assertEqual(first["status"], "recommended")
        self.assertEqual(first["meal"]["totals"]["protein_g"], 43)
        self.assertEqual(first["model_calls"], 0)
        self.assertTrue(any(event["event_type"] == "MEAL_RECOMMENDED" for event in first["events"]))
        self.db.delete_logs("local", "meal-session")

        service = ChatService(self.db, logging_enabled=False)
        second = service.run("local", "meal-session", nutrition=request)
        self.assertNotEqual(first["meal"]["menu_id"], second["meal"]["menu_id"])
        self.assertNotEqual(first["meal"]["primary_ingredient"], second["meal"]["primary_ingredient"])
        recent = service.run("local", "meal-session", nutrition=NutritionRequest(action="recent"))
        self.assertEqual(recent["meal"]["menu_id"], second["meal"]["menu_id"])
        self.assertEqual(recent["tool_calls"], [])
        self.assertEqual(len(self.db.meal_history("local")[0]), 2)
        self.assertEqual(self.db.get_logs("local", "meal-session"), [])
        self.assertEqual(invoke.call_count, 6)

    def test_same_menu_cannot_be_saved_again_inside_fourteen_days(self):
        meal = {"recommendation_id": "1", "menu_id": "egg+rice+cucumber"}
        self.assertTrue(self.db.save_meal("local", meal, "egg"))
        self.assertFalse(self.db.save_meal("local", {**meal, "recommendation_id": "2"}, "egg"))
        with self.db.connect(write=True) as connection:
            earlier = datetime.now(timezone.utc) - timedelta(days=15)
            connection.execute("UPDATE meal_recommendation_history SET recommended_at = ?", (earlier.isoformat(),))
        self.assertNotIn(meal["menu_id"], self.db.meal_history("local")[0])
        self.assertTrue(self.db.save_meal("local", {**meal, "recommendation_id": "3"}, "egg"))

    @patch("backend.agent.meal_schedule.create_gms_model", side_effect=ValueError)
    def test_pinned_meal_wins_and_unavailable_primary_blocks_the_batch(self, _model):
        friday, saturday, sunday = (date(2026, 11, day) for day in (20, 21, 22))
        days = {friday: "home", saturday: "running", sunday: "home"}
        message = "하루 두 끼. 일요일 아침에는 생선, 나머지 이틀은 육류"
        self.db.update_profile("local", {"excluded_foods": ["생선"]})
        profile = self.db.get_profile("local")
        plan, problem, _ = allocate_meal_days(message, days, 2, profile, friday)
        self.assertIsNone(problem)
        self.assertEqual([day.primary for day in plan], [
            {"lunch": "meat", "dinner": "meat"}, {"lunch": "meat", "dinner": "meat"}, {"breakfast": "fish"},
        ])
        self.assertEqual(plan[-1].slots, ("breakfast", "dinner"))
        recipes, batch, error = prepare_meal_batch(plan, message, self.db, profile)
        self.assertEqual((recipes, batch), ({}, None))
        self.assertEqual(error[0], sunday)
        self.assertIn("아침", error[1])
        self.assertEqual(self.db.meal_history("local")[0], set())

    def test_exclusions_match_main_ingredient_aliases_and_history_filters_recipe_keys(self):
        previous = "pork-stir-fry-plate"
        menus = ranked_menus(["가금류"], {previous}, [], {"pork", "beef", "chicken"})
        self.assertNotIn(previous, {recipe.key for recipe in menus})
        self.assertEqual({recipe.primary_key for recipe in menus}, {"beef", "pork"})

    @patch("backend.agent.nutrition.invoke_tool", side_effect=food_tool.__func__)
    def test_meat_request_applies_profile_exclusion_and_returns_full_recipe(self, _invoke):
        self.db.update_profile("local", {"meal_style": "protein", "excluded_foods": ["돼지고기"]})
        result = ChatService(self.db).run(
            "local", "meal-session", "오늘 고기를 먹고싶은데 균형잡힌 식단으로 추천해줘",
            nutrition=NutritionRequest(action="recommend"),
        )
        self.assertEqual(result["status"], "recommended")
        meal = result["meal"]
        self.assertEqual(meal["meal_style"], "balanced")
        self.assertEqual(meal["primary_ingredient"], "닭고기")
        self.assertGreaterEqual(meal["totals"]["energy_kcal"], 550)
        self.assertGreaterEqual(len(meal["steps"]), 2)
        self.assertIn("제외 돼지고기", meal["applied_conditions"])
