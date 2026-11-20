import sqlite3
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.agent.events import emit
from backend.agent.mixed_intents import MixedIntents, PlanRevision, PlanRevisions
from backend.agent.scheduling import ScheduleGroup, WeeklyExtraction
from backend.config import SEOUL
from backend.db import HomeFitDB
from backend.domain.meals import PRIMARY_GROUPS
from backend.domain.plans import PlanDraft, PlanPatch
from backend.domain.recipes import RECIPES
from backend.main import create_app
from backend.tools.common import failure, success
from tests.test_home_agent import goblet_squat, workout_model
from tests.test_running import exercise_search, forecast, running_request


SESSION = "api-test"
START = {"name": "수성구청", "latitude": 35.85817, "longitude": 128.63064}
TURNAROUND = {"name": "범어역", "latitude": 35.85963, "longitude": 128.62640}


def home_reply(_message, *, context):
    emit("NODE_STARTED")
    emit("TOOL_CALLED", {"equipment_id": 3}, tool="search_exercises")
    emit("TOOL_RESULT", {"ok": True, "exercise_ids": [203]}, tool="search_exercises", elapsed_ms=16)
    emit("NODE_FINISHED", elapsed_ms=18)
    return {
        "status": "proposed",
        "message": "운동 체크리스트를 만들었어요.",
        "conditions": {"category_id": 9, "equipment_id": 3, "available_minutes": 20},
        "search_adjustments": ["확인된 덤벨을 기준으로 다시 조회했어요."],
        "plan": {
            "total_seconds": 435, "warmup_seconds": 180, "cooldown_seconds": 120,
            "checklist": [{"exercise_id": 203, "name": "Dumbbell Goblet Squat"}],
        },
    }


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("backend.agent.mixed_intents.create_gms_model", side_effect=ValueError))
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = HomeFitDB(Path(directory.name) / "api.sqlite3")
        self.client = self.enterContext(TestClient(create_app(self.db)))

    def test_home_page_assets_and_openapi_paths_are_served(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("HomeFit AI", page.text)
        script = self.client.get("/static/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertEqual(script.headers["content-type"].split(";")[0], "text/javascript")
        self.assertEqual(self.client.get("/static/styles.css").status_code, 200)
        self.assertEqual(self.client.get("/static/course-map.js").status_code, 200)
        paths = self.client.get("/openapi.json").json()["paths"]
        self.assertIn("post", paths["/api/chat"])
        self.assertIn("patch", paths["/api/plans/{plan_id}"])
        self.assertEqual(set(paths["/api/logs/{session_id}"]), {"get", "delete"})

    @patch("backend.agent.chat.run_home_workout")
    def test_weekly_request_with_changed_settings_reports_unsaved_result(self, home):
        def change_settings(message, *, context):
            self.db.update_profile("local", {"equipment_ids": [3, 13]})
            return home_reply(message, context=context)

        home.side_effect = change_settings
        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "2026-11-20과 2026-11-22에 20분 하체 홈트",
        })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "conflict")
        self.assertIn("저장하지 못했어요", result["message"])
        self.assertEqual(result["weekly_items"], [])
        self.assertEqual(self.client.get("/api/plans/drafts?week=2026-11-20").json(), [])

    @patch("backend.agent.chat.run_home_workout", side_effect=home_reply)
    def test_week_and_all_deletions_are_scoped_and_preserve_history(self, _home):
        def chat(message):
            response = self.client.post("/api/chat", json={"session_id": SESSION, "message": message})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        expired = None
        for day in ("2026-11-20", "2026-11-23"):
            chat(f"{day} 오후 6시에 20분 하체 홈트")
            draft = chat(f"{day} 20분 하체 홈트")
            chat(f"{day} 점심 식단 추천")
            if expired is None:
                expired = draft["execution_id"]

        log_count = len(self.client.get(f"/api/logs/{SESSION}").json())
        history = self.db.meal_history("local")
        self.assertEqual(self.client.delete("/api/plans/week").status_code, 422)
        result = self.client.delete("/api/plans/week?week=2026-11-20")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"workouts": 2, "meals": 1})
        for path in ("/api/plans", "/api/plans/drafts", "/api/plans/meals"):
            self.assertEqual(self.client.get(f"{path}?week=2026-11-20").json(), [])
            self.assertEqual(len(self.client.get(f"{path}?week=2026-11-23").json()), 1)
        retry = self.client.post("/api/plans", json={
            "session_id": SESSION, "execution_id": expired, "start_at": "2026-11-20T18:00:00+09:00",
        })
        self.assertEqual(retry.status_code, 404)

        result = self.client.delete("/api/plans/all")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"workouts": 2, "meals": 1})
        self.assertEqual(self.client.delete("/api/plans/all").json(), {"workouts": 0, "meals": 0})
        self.assertEqual(len(self.client.get(f"/api/logs/{SESSION}").json()), log_count)
        self.assertEqual(self.db.meal_history("local"), history)

    def test_legacy_saved_exercises_link_to_wger_description_page(self):
        plan = self.db.save_plan("local", PlanDraft(
            title="어깨 운동", kind="home", start_at="2026-11-20T18:00:00+09:00",
            duration_seconds=900, checklist=[
                {"exercise_id": 20, "name": "아놀드 숄더 프레스", "original_name": "Arnold Shoulder Press"},
                {"exercise_id": 203, "name": "덤벨 고블릿 스쿼트"},
            ],
        ))["plan"]
        with self.db.connect(write=True) as connection:
            for item in plan["checklist"]:
                connection.execute(
                    "UPDATE plan_exercises SET exercise = json_set(exercise, '$.source_url', ?) WHERE id = ?",
                    (f"https://wger.de/api/v2/exerciseinfo/{item['exercise_id']}/", item["id"]),
                )
        response = self.client.get(f"/api/plans/{plan['id']}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["source_url"] for item in response.json()["checklist"]], [
            "https://wger.de/ko/exercise/20/view/arnold-shoulder-press", "https://wger.de/ko/exercise/203/view",
        ])

    @patch("backend.agent.chat.run_home_workout", side_effect=home_reply)
    def test_chat_proposal_apply_weekly_plan_crud_and_session_logs(self, _home):
        response = self.client.post("/api/chat", json={"session_id": SESSION, "message": "20분 하체 운동"})
        self.assertEqual(response.status_code, 200, response.text)
        chat = response.json()
        self.assertEqual(chat["proposal"]["kind"], "home")
        self.assertEqual(chat["search_adjustments"], ["확인된 덤벨을 기준으로 다시 조회했어요."])
        self.assertEqual([event["sequence"] for event in chat["events"]], [1, 2, 3, 4])
        self.assertEqual(self.client.get("/api/plans?week=2026-11-18").json(), [])

        apply = {
            "session_id": SESSION,
            "execution_id": chat["execution_id"],
            "start_at": "2026-11-18T18:00:00+09:00",
        }
        saved_response = self.client.post("/api/plans", json=apply)
        self.assertEqual(saved_response.status_code, 200, saved_response.text)
        plan = saved_response.json()["plan"]
        self.assertEqual(plan["workout_date"], "2026-11-18")
        self.assertEqual(plan["duration_seconds"], 435)
        self.assertEqual(self.client.get("/api/plans?week=2026-11-16").json(), [plan])
        url = f"/api/plans/{plan['id']}"
        patched = self.client.patch(url, json={
            "title": "저녁 운동",
            "completed": {str(plan["checklist"][0]["id"]): True},
        })
        self.assertEqual(patched.status_code, 200, patched.text)
        detail = self.client.get(url).json()
        self.assertEqual(detail["title"], "저녁 운동")
        self.assertTrue(detail["checklist"][0]["completed"])

        sessions = self.client.get("/api/logs").json()
        self.assertEqual(sessions[0]["session_id"], SESSION)
        logs = self.client.get(f"/api/logs/{SESSION}").json()
        self.assertEqual(logs[2]["tool"], "search_exercises")
        self.assertEqual(logs[2]["elapsed_ms"], 16)
        self.assertEqual(self.client.delete(f"/api/logs/{SESSION}").json(), {"deleted_count": 4})
        self.assertEqual(self.client.get("/api/logs").json(), [])
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.get(url).status_code, 404)

    @patch("backend.agent.chat.run_home_workout", side_effect=home_reply)
    def test_chat_events_are_returned_if_log_storage_fails(self, _home):
        with patch.object(self.db, "append_logs", side_effect=sqlite3.OperationalError("write failed")):
            with self.assertLogs("backend.agent.logging_agent", level="WARNING"):
                response = self.client.post("/api/chat", json={"session_id": SESSION, "message": "20분 하체 운동"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["events"][2]["event_type"], "TOOL_RESULT")
        self.assertEqual(self.client.get("/api/logs").json(), [])

    @patch("backend.agent.scheduling.create_gms_model")
    @patch("backend.agent.chat.run_home_workout", side_effect=home_reply)
    @patch("backend.agent.chat.run_running_workout")
    def test_mixed_workouts_and_two_meals_keep_dates_types_and_the_shared_clock(self, running, home, model):
        message = (
            "오늘이랑 일요일은 근력운동 30분 루틴 짜주고 내일은 런닝 뛸거야 다 밤 10시로 잡아주고 "
            "근력운동 하는 날에는 고단백 식단으로 짜주고 런닝뛰는 날은 균형잡힌 식단으로 날마다 2끼씩 식단 짜줘"
        )
        self.db.save_course("local", "동네 코스", running_request()["course"])
        model.return_value.with_structured_output.return_value.invoke.return_value = WeeklyExtraction(groups=[
            ScheduleGroup(original="오늘이랑 일요일은 근력운동 30분 루틴 짜주고 내일은 런닝 뛸거야", kind="running"),
        ])

        def verify_running(request):
            home.assert_not_called()
            return {
                "status": "proposed", "message": "러닝 가능", "start_at": request["start_at"],
                "estimate": {"expected_moving_seconds": 1440},
            }

        running.side_effect = verify_running
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            response = self.client.post("/api/chat", json={
                "session_id": SESSION, "message": message, "running": {"pace": "8:00", "available_minutes": 30},
            })
        self.assertEqual(response.status_code, 200, response.text)
        chat = response.json()
        self.assertEqual([(item["date"], item["kind"]) for item in chat["schedule_items"]], [
            ("2026-11-20", "home"), ("2026-11-21", "running"), ("2026-11-22", "home"),
        ])
        self.assertEqual([item["start_time"] for item in chat["schedule_items"]], ["22:00:00"] * 3)
        self.assertEqual([item["preferred_minutes"] for item in chat["schedule_items"]], [30, None, 30])
        self.assertEqual([plan["kind"] for plan in chat["saved_plans"]], ["home", "running", "home"])
        self.assertEqual([(item["daily_meals"]["date"], [x["meal"]["meal_style"] for x in item["daily_meals"]["entries"]])
                          for item in chat["weekly_items"]], [
            ("2026-11-20", ["protein"] * 2), ("2026-11-21", ["balanced"] * 2), ("2026-11-22", ["protein"] * 2),
        ])
        ids = {meal["meal"]["menu_id"] for item in chat["weekly_items"] for meal in item["daily_meals"]["entries"]}
        self.assertEqual(len(ids), 6)
        self.assertEqual(len(chat["saved_meals"]), 6)
        day_meals = self.client.get("/api/plans/meals?week=2026-11-20").json()
        self.assertEqual([(plan["meal_date"], plan["start_at"][11:16]) for plan in day_meals], [
            (day, clock) for day in ("2026-11-20", "2026-11-21", "2026-11-22") for clock in ("12:00", "18:00")
        ])
        self.assertIsNone(chat["meal_notice"])
        home.assert_called_once()
        self.assertEqual(home.call_args.kwargs["context"]["schedule_minutes"], 30)
        running.assert_called_once()

    @patch("backend.agent.meal_schedule.create_gms_model", side_effect=ValueError)
    @patch("backend.agent.scheduling.create_gms_model", side_effect=ValueError)
    @patch("backend.agent.chat.run_home_workout", side_effect=home_reply)
    def test_mixed_meal_batch_allocates_ingredients_and_saves_six_unique_menus(self, _home, _schedule, _meal_model):
        message = (
            "오늘이랑 모레는 근력운동 내일은 런닝을 할거야 루틴 짜주고 식단은 하루에 2끼씩 짜줘 "
            "근력운동 한 날은 단백질이 좀 많았으면 좋겠고 하루는 생선을 먹고싶고 나머지 이틀은 육류를 먹고싶어"
        )
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            response = self.client.post("/api/chat", json={"session_id": SESSION, "message": message})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(len(data["saved_meals"]), 6)
        plans = self.client.get("/api/plans/meals?week=2026-11-20").json()
        self.assertEqual(len({plan["meal"]["menu_id"] for plan in plans}), 6)
        self.assertEqual(len({plan["meal"]["items"][0]["food"]["food_code"] for plan in plans}), 6)
        for day, plan_type, style in zip(("20", "21", "22"), ("육류", "생선", "육류"), ("protein", "balanced", "protein")):
            meals = [item["meal"] for item in plans if item["meal_date"] == f"2026-11-{day}"]
            self.assertEqual(len(meals), 2)
            for meal in meals:
                self.assertIn(f"주재료 요청 {plan_type}", meal["applied_conditions"])
                self.assertEqual(meal["meal_style"], style)
                recipe = next(recipe for recipe in RECIPES if recipe.key == meal["menu_id"])
                allowed = PRIMARY_GROUPS["fish" if plan_type == "생선" else "meat"][1]
                self.assertIn(recipe.primary_key, allowed)
                self.assertGreater(meal["totals"]["protein_g"], 0)

    @patch("backend.agent.meal_schedule.create_gms_model", side_effect=ValueError)
    @patch("backend.agent.scheduling.create_gms_model", side_effect=ValueError)
    @patch("backend.agent.chat.run_home_workout", side_effect=home_reply)
    def test_meal_batch_keeps_existing_slot_and_leaves_no_partial_history(self, _home, _schedule, _meal_model):
        existing = self.client.post("/api/chat", json={
            "session_id": "prior-meal", "message": "2026-11-21 점심 닭고기 식단 추천",
        }).json()["saved_meals"][0]
        before = self.db.meal_history("local")
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            response = self.client.post("/api/chat", json={
                "session_id": SESSION,
                "message": "오늘이랑 모레는 근력운동 내일은 런닝할거야 루틴 짜주고 식단은 하루 두 끼, 하루 생선 나머지 이틀은 육류로 짜줘",
            })
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["saved_meals"], [])
        self.assertEqual(len(data["draft_plans"]), 2)
        self.assertTrue(any("2026-11-21 12:00" in (item["meal_message"] or "") for item in data["weekly_items"]))
        self.assertEqual(self.db.meal_history("local"), before)
        self.assertEqual([row["id"] for row in self.client.get("/api/plans/meals?week=2026-11-20").json()], [existing["id"]])

    def test_two_meals_use_the_requested_slots_and_sums(self):
        response = self.client.post("/api/chat", json={"session_id": SESSION, "message": "내일 아침과 저녁 식단 두 끼 짜줘"})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "recommended")
        day = result["daily_meals"]
        self.assertEqual([entry["slot"] for entry in day["entries"]], ["breakfast", "dinner"])
        self.assertIsNone(day["estimated_maintenance_kcal"])
        self.assertAlmostEqual(day["totals"]["energy_kcal"],
                               sum(item["meal"]["totals"]["energy_kcal"] for item in day["entries"]), delta=0.02)

    def test_natural_meal_change_replaces_only_one_saved_cod_meal(self):
        initial = self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "2026-11-21 대구 식단 하루 두 끼 추천",
        })
        self.assertEqual(initial.status_code, 200, initial.text)
        original = self.client.get("/api/plans/meals?week=2026-11-21").json()
        lunch, dinner = original
        self.assertEqual([item["meal"]["primary_ingredient"] for item in original], ["대구", "대구"])

        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "week_start": "2026-11-16",
            "message": "토요일에 두 끼 연속 대구는 먹기 싫은데 하나는 고등어로 바꿔줘",
        })
        self.assertEqual(response.status_code, 200, response.text)
        outcome = response.json()
        self.assertEqual(outcome["status"], "meal_replaced")
        self.assertIsNone(outcome["daily_meals"])
        self.assertEqual([entry["id"] for entry in outcome["saved_meals"]], [dinner["id"]])
        first, second = self.client.get("/api/plans/meals?week=2026-11-21").json()
        self.assertEqual(first, lunch)
        self.assertEqual((second["id"], second["start_at"], second["created_at"]),
                         (dinner["id"], dinner["start_at"], dinner["created_at"]))
        self.assertEqual(second["meal"]["primary_ingredient"], "고등어")
        self.assertGreater(second["meal"]["totals"]["protein_g"], 0)

    def test_meal_change_asks_for_slot_and_rejects_unsupported_dish_without_saving(self):
        self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "2026-11-21 대구 식단 하루 두 끼 추천",
        }).raise_for_status()
        url = "/api/plans/meals?week=2026-11-21"
        original = self.client.get(url).json()
        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "target_meal_plan_id": original[1]["id"], "message": "장어구이로 바꿔줘",
        })
        self.assertEqual(response.json()["status"], "no_results")
        self.assertEqual(self.client.get(url).json(), original)

        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "week_start": "2026-11-16",
            "message": "토요일 식단을 고등어 조림으로 바꿔줘",
        })
        self.assertEqual(response.json()["status"], "needs_clarification")
        self.assertEqual(self.client.get(url).json(), original)
        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "week_start": "2026-11-16", "message": "점심으로",
        })
        self.assertEqual(response.json()["status"], "meal_replaced")
        first, second = self.client.get(url).json()
        self.assertEqual(first["id"], original[0]["id"])
        self.assertEqual(first["meal"]["menu_id"], "braised-mackerel-egg-plate")
        self.assertEqual(second, original[1])

    def test_meal_change_does_not_overwrite_a_slot_moved_during_recommendation(self):
        from backend.agent.nutrition import prepare_meal_batch

        self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "2026-11-21 대구 식단 하루 두 끼 추천",
        }).raise_for_status()
        before = self.db.meal_history("local")
        url = "/api/plans/meals?week=2026-11-21"
        lunch, dinner = self.client.get(url).json()

        def prepare_and_move(*args, **options):
            result = prepare_meal_batch(*args, **options)
            self.db.update_meal_plan("local", dinner["id"], datetime(2026, 11, 21, 19, tzinfo=SEOUL))
            return result

        with patch("backend.agent.meal_changes.prepare_meal_batch", side_effect=prepare_and_move):
            response = self.client.post("/api/chat", json={
                "session_id": SESSION, "target_meal_plan_id": dinner["id"], "message": "고등어로 바꿔줘",
            })
        self.assertEqual(response.json()["status"], "conflict")
        first, second = self.client.get(url).json()
        self.assertEqual(first, lunch)
        self.assertEqual(second["meal"], dinner["meal"])
        self.assertEqual(second["start_at"][11:16], "19:00")
        self.assertEqual(self.db.meal_history("local"), before)

    def test_meal_autosave_respects_requested_clock_and_keeps_an_occupied_slot(self):
        request = {"session_id": SESSION, "message": "2026-11-21 저녁은 오후 7시로 균형식 추천해줘"}
        first = self.client.post("/api/chat", json=request)
        self.assertEqual(first.status_code, 200, first.text)
        saved, = first.json()["saved_meals"]
        self.assertEqual(saved["start_at"], "2026-11-21T19:00:00+09:00")
        self.assertFalse(saved["occupied"])
        retry = self.client.post("/api/chat", json=request)
        occupied, = retry.json()["saved_meals"]
        self.assertTrue(occupied["occupied"])
        self.assertEqual(occupied["id"], saved["id"])
        rows = self.client.get("/api/plans/meals?week=2026-11-21").json()
        self.assertEqual([plan["id"] for plan in rows], [saved["id"]])
        self.assertEqual(rows[0]["meal"]["recommendation_id"], saved["recommendation_id"])
        recent = self.client.post("/api/chat", json={"session_id": SESSION, "message": "최근 식단 다시 보여줘"})
        self.assertEqual(recent.json()["saved_meals"], [])

    @patch("backend.agent.chat.run_running_workout")
    def test_natural_chat_request_replans_existing_running_time_without_a_target_field(self, running):
        self.db.save_course("local", "동네 코스", running_request()["course"])
        plan = self.db.save_plan("local", PlanDraft(
            title="동네 러닝", kind="running", start_at="2026-11-21T18:00:00+09:00",
            duration_seconds=1080, checklist=[{"name": "러닝"}],
            details={"conditions": {"pace": "6:00", "available_minutes": 30}},
        ))["plan"]
        running.side_effect = lambda request: {
            "status": "proposed", "message": "러닝 가능", "start_at": request["start_at"],
            "estimate": {"expected_moving_seconds": 1080},
        }
        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "2026-11-21 러닝 시작 시각을 밤 9시로 바꿔줘",
        })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["target_plan_id"], plan["id"])
        self.assertEqual(result["proposal"]["start_at"], "2026-11-21T21:00:00+09:00")
        self.assertEqual(self.db.get_plan("local", plan["id"])["start_at"], plan["start_at"])
        applied = self.client.post("/api/plans", json={"session_id": SESSION, "execution_id": result["execution_id"]})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["plan"]["id"], plan["id"])

    def test_saved_running_pace_defaults_new_chat_requests_and_can_be_overridden(self):
        self.db.save_course("local", "동네 코스", running_request()["course"])
        saved = self.client.put("/api/profile", json={"running_pace": "6:30", "available_minutes": 30})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.client.get("/api/profile").json()["running_pace"], "6:30")

        for day, phrase, expected in (
            ("2026-11-21", "러닝 추천해줘", "6:30"),
            ("2026-11-22", "러닝 페이스 7:00으로 추천해줘", "7:00"),
            ("2026-11-23", "러닝 추천해줘", "6:30"),
        ):
            with self.subTest(message=phrase, day=day):
                response = self.client.post("/api/chat", json={"session_id": SESSION, "message": f"{day} {phrase}"})
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                self.assertEqual(result["status"], "running_draft")
                self.assertEqual(result["conditions"]["pace"], expected)
                self.assertEqual(result["draft_plans"][0]["workout_date"], day)

        self.assertEqual(self.client.put("/api/profile", json={"running_pace": "0:00"}).status_code, 422)
        self.assertEqual(self.client.put("/api/profile", json={"running_pace": "6:65"}).status_code, 422)
        cleared = self.client.put("/api/profile", json={"running_pace": None})
        self.assertIsNone(cleared.json()["running_pace"])

    @patch("backend.agent.chat.run_running_workout")
    @patch("backend.agent.mixed_intents.create_gms_model")
    def test_implicit_running_and_dinner_create_a_goal_draft_without_a_course(self, model, running):
        self.db.update_profile("local", {"running_pace": "6:30", "available_minutes": 45, "equipment_ids": [7, 11]})
        message = (
            "요즘 배가 좀 나와서 운동 좀 해야겠는데 헬스장은 가기 싫고 집에 덤벨 있긴 하거든? "
            "근데 계속 집에만 있기도 답답해서 날씨 괜찮으면 밖에서 좀 뛰고 싶어. 한 30분 정도? "
            "아 그리고 저녁은 뭐 먹는 게 좋을지도 같이 알려줘."
        )
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            response = self.client.post("/api/chat", json={"session_id": SESSION, "message": message})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "running_draft")
        self.assertTrue(result["needs_running_course"])
        self.assertIsNone(result["estimate"])
        self.assertEqual(result["target_distance_m"], 4615)
        self.assertEqual(result["proposal"]["duration_seconds"], 1800)
        self.assertEqual(result["conditions"]["pace"], "6:30")
        self.assertTrue(result["conditions"]["allow_indoor"])
        self.assertEqual(result["conditions"]["indoor_equipment_id"], 3)
        self.assertEqual(result["saved_meals"][0]["start_at"], "2026-11-20T18:00:00+09:00")
        draft = result["draft_plans"][0]
        self.assertEqual(draft["workout_date"], "2026-11-20")
        self.assertIsNone(draft["start_at"])
        running.assert_not_called()
        model.assert_called_once()

        url = f"/api/plans/{draft['id']}/running-start"
        new_start = "2026-11-21T18:00:00+09:00"
        payload = {"session_id": SESSION, "start_at": new_start}
        blocked = self.client.post(url, json=payload).json()
        self.assertTrue(blocked["check"]["needs_running_course"])
        self.assertIsNone(blocked["confirmation"])
        running.assert_not_called()

        self.db.save_course("local", "동네 코스", running_request()["course"])
        running.side_effect = lambda request: {
            "status": "proposed", "message": "러닝 가능", "start_at": request["start_at"],
            "estimate": {"expected_moving_seconds": 1170},
        }
        moved = self.client.post(url, json=payload).json()
        self.assertEqual(moved["confirmation"]["plan"]["id"], draft["id"])
        self.assertEqual(moved["confirmation"]["plan"]["start_at"], new_start)
        self.assertEqual(running.call_args.args[0]["indoor_equipment_id"], 3)
        self.assertEqual(self.client.get("/api/plans/meals?week=2026-11-20").json()[0]["meal_date"], "2026-11-20")

    @patch("backend.agent.mixed_intents.create_gms_model")
    def test_mixed_intent_fallback_and_meal_independent_of_missing_running_pace(self, model):
        self.db.update_profile("local", {"available_minutes": 30})
        workout = "날씨가 좋으면 공원을 한 바퀴 달려보고 싶다."
        meal = "내일 저녁 추천도 해줘."
        model.return_value.with_structured_output.return_value.invoke.return_value = MixedIntents(workout=workout, meal=meal)
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            response = self.client.post("/api/chat", json={"session_id": SESSION, "message": f"{workout} {meal}"})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "needs_clarification")
        self.assertIn("페이스", result["message"])
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["saved_meals"][0]["start_at"], "2026-11-21T18:00:00+09:00")
        model.assert_called_once()

    @patch("backend.agent.running.invoke_tool")
    @patch("backend.agent.mixed_intents.create_gms_model")
    def test_model_routes_rain_contingency_as_new_run_and_separate_post_workout_meal(self, model, invoke):
        workout = (
            "내일 저녁에 좀 뛰어볼까 하는데 비 오려나? 비 안 오면 근처 공원 같은 데서 한 40분 뛰고, "
            "비 오면 그냥 집에서 할 만한 걸로 바꿔줘."
        )
        meal = "운동 끝나고 먹을 만한 것도 추천해 줘. 너무 기름진 건 빼고."
        message = f"{workout} 그리고 {meal}"
        parser = model.return_value.with_structured_output.return_value
        # A change verb in the rain clause cannot select an existing workout.
        parser.invoke.return_value = MixedIntents(
            workout=workout, meal=meal, workout_action="update", workout_kind="running",
            indoor_if_rain=True, meal_after_workout=True, prefer_lower_fat=True,
        )
        self.db.update_profile("local", {"equipment_ids": [7, 3], "running_pace": "6:30", "available_minutes": 30})
        self.db.save_course("local", "동네 코스", running_request()["course"])
        existing = self.db.save_plan("local", PlanDraft(
            title="이미 저장한 홈트", kind="home", start_at="2026-11-21T19:00:00+09:00",
            duration_seconds=900, checklist=[{"name": "스쿼트"}],
        ))["plan"]
        invoke.return_value = success({
            "coverage_complete": True,
            "hourly": [{"at": f"2026-11-21T{hour:02d}:00:00+09:00", "precipitation_probability_pct": rate}
                       for hour, rate in zip(range(18, 23), (95, 20, 45, 30, 15))],
        })
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            response = self.client.post("/api/chat", json={"session_id": SESSION, "message": message})
        self.assertEqual(response.status_code, 200, response.text)
        outcome = response.json()
        self.assertEqual(outcome["status"], "running_draft")
        self.assertIsNone(outcome["target_plan_id"])
        self.assertEqual(outcome["model_calls"], 1)
        self.assertEqual(parser.invoke.call_args.args[0][-1].content, message)
        self.assertEqual(outcome["conditions"]["available_minutes"], 40)
        self.assertTrue(outcome["conditions"]["indoor_if_rain"])
        self.assertEqual(outcome["conditions"]["indoor_equipment_id"], 7)
        self.assertEqual(outcome["draft_plans"][0]["workout_date"], "2026-11-21")
        self.assertIsNone(outcome["draft_plans"][0]["start_at"])
        self.assertIn("45%", outcome["weather_preview"])
        self.assertEqual(invoke.call_args.args[1]["start_at"], "2026-11-21T18:00:00+09:00")
        self.assertIn("지방 비율이 낮은 메뉴 우선", outcome["meal"]["applied_conditions"])
        self.assertIsNotNone(outcome["meal"]["totals"]["fat_g"])
        self.assertEqual(outcome["meal_day"], "2026-11-21")
        saved_meal, = outcome["saved_meals"]
        self.assertEqual(saved_meal["meal_date"], "2026-11-21")
        self.assertIsNone(saved_meal["start_at"])
        self.assertFalse(saved_meal["occupied"])
        planner_meal, = self.client.get("/api/plans/meals?week=2026-11-21").json()
        self.assertEqual(planner_meal["id"], saved_meal["id"])
        self.assertIsNone(planner_meal["start_at"])
        self.assertEqual(planner_meal["meal"]["recommendation_id"], outcome["meal"]["recommendation_id"])
        self.assertEqual(self.db.get_plan("local", existing["id"]), existing)

        meal_url = f"/api/plans/meals/{planner_meal['id']}"
        replacement = self.client.post("/api/chat", json={
            "session_id": SESSION, "target_meal_plan_id": planner_meal["id"], "message": "다른 메뉴로 바꿔줘",
        }).json()
        self.assertEqual(replacement["status"], "meal_replaced", replacement["message"])
        self.assertIsNone(replacement["saved_meals"][0]["start_at"])
        meal_time = "2026-11-21T20:00:00+09:00"
        confirmed = self.client.patch(meal_url, json={"start_at": meal_time})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["id"], planner_meal["id"])
        self.assertEqual(confirmed.json()["start_at"], meal_time)
        self.assertEqual(confirmed.json()["meal"]["recommendation_id"], replacement["meal"]["recommendation_id"])

    @patch("backend.agent.mixed_intents.create_gms_model")
    def test_followup_edits_only_the_requested_workouts_and_previous_meal(self, model):
        home = self.db.save_plan("local", PlanDraft(
            title="전신 홈트", kind="home", start_at="2026-11-21T15:00:00+09:00", duration_seconds=570,
            checklist=[{"name": "스쿼트", "sets": 3, "work_seconds": 30, "rest_seconds": 60}],
        ))["plan"]
        self.db.update_profile("local", {"running_pace": "6:30", "available_minutes": 30})
        workout = "내일 40분 러닝 뛸 거야."
        meal = "운동 끝나고 먹을 만한 것도 추천해 줘."
        parser = model.return_value.with_structured_output.return_value
        parser.invoke.return_value = MixedIntents(
            workout=workout, meal=meal, workout_action="create", workout_kind="running", meal_after_workout=True,
        )
        message = (
            "아까 짜준 거 있잖아. 그거 전체적으로는 괜찮은데 내일 하는 건 좀 덜 힘들게 바꿔주고, "
            "뛰는 건 모레로 미뤄줘. 아 그리고 저녁 추천했던 것도 다른 걸로 바꿔줘. 나머진 그대로 두고."
        )
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            unrelated = self.client.post("/api/chat", json={
                "session_id": SESSION, "message": "2026-11-20 저녁 식단 추천해줘",
            }).json()["saved_meals"][0]
            before = self.db.get_meal_plan("local", unrelated["id"])
            previous = self.client.post("/api/chat", json={
                "session_id": SESSION, "message": f"{workout} 그리고 {meal}",
            }).json()
            run, = previous["draft_plans"]
            dinner, = previous["saved_meals"]
            # Python can recover explicitly written operations omitted by the model.
            parser.invoke.return_value = PlanRevisions(edits=[
                PlanRevision(action="move_run", text="뛰는 건 모레로 미뤄줘"),
                PlanRevision(action="replace_meal", text="저녁 추천했던 것도 다른 걸로 바꿔줘"),
            ])
            response = self.client.post("/api/chat", json={"session_id": SESSION, "message": message})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "revised")
        self.assertEqual(len(result["revision_items"]), 3)
        self.assertEqual(parser.invoke.call_args.args[0][-1].content, message)
        updated_home = self.db.get_plan("local", home["id"])
        self.assertEqual(updated_home["start_at"], home["start_at"])
        self.assertEqual(updated_home["checklist"][0]["sets"], 2)
        self.assertEqual(updated_home["duration_seconds"], 480)
        moved = self.db.get_plan("local", run["id"])
        self.assertEqual(moved["workout_date"], "2026-11-22")
        self.assertIsNone(moved["start_at"])
        saved_meal, = result["saved_meals"]
        self.assertEqual(saved_meal["id"], dinner["id"])
        self.assertNotEqual(saved_meal["recommendation_id"], dinner["recommendation_id"])
        self.assertEqual(saved_meal["meal_date"], "2026-11-21")
        self.assertIsNone(saved_meal["start_at"])
        self.assertEqual(self.db.get_meal_plan("local", unrelated["id"]), before)
        self.assertEqual(len(self.client.get("/api/plans/meals?week=2026-11-21").json()), 2)

    def test_followup_without_matching_plans_does_not_create_todays_dinner(self):
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            response = self.client.post("/api/chat", json={
                "session_id": SESSION, "message": "아까 짜준 거 내일 하는 건 덜 힘들게 바꿔주고, "
                "뛰는 건 모레로 미뤄줘. 그리고 추천했던 저녁도 다른 걸로 바꿔줘.",
            })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "needs_clarification")
        self.assertEqual(len(result["revision_items"]), 3)
        self.assertEqual(self.client.get("/api/plans/meals?week=2026-11-21").json(), [])

    @patch("backend.agent.chat.run_running_workout")
    def test_followup_move_validates_weather_at_the_new_date_before_saving(self, running):
        self.db.save_course("local", "동네 코스", running_request()["course"])
        original = self.db.save_plan("local", PlanDraft(
            title="저녁 러닝", kind="running", start_at="2026-11-21T18:00:00+09:00",
            duration_seconds=1080, details={"conditions": {"pace": "6:00", "available_minutes": 30}},
            checklist=[{"name": "러닝"}],
        ))["plan"]
        payload = {"session_id": SESSION, "message": "내일 러닝을 모레로 미뤄줘."}
        new_start = "2026-11-22T18:00:00+09:00"
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            running.return_value = {"status": "unavailable", "message": "날씨 예보를 확인해 주세요."}
            blocked = self.client.post("/api/chat", json=payload).json()
            self.assertEqual(blocked["status"], "needs_clarification")
            self.assertEqual(running.call_args.args[0]["start_at"], new_start)
            self.assertEqual(self.db.get_plan("local", original["id"]), original)
            running.return_value = {
                "status": "proposed", "message": "러닝 가능", "start_at": new_start,
                "estimate": {"expected_moving_seconds": 1080},
            }
            moved = self.client.post("/api/chat", json=payload).json()
            self.assertEqual(moved["status"], "revised")
            self.assertEqual(moved["saved_plans"][0]["id"], original["id"])
            self.assertEqual(moved["saved_plans"][0]["start_at"], new_start)

    @patch("backend.agent.chat.run_running_workout")
    def test_moving_confirmed_running_plan_checks_weather_and_keeps_other_checklists(self, running):
        self.db.save_course("local", "동네 코스", running_request()["course"])
        old = self.db.save_plan("local", PlanDraft(
            title="저녁 러닝", kind="running", start_at="2026-11-20T18:00:00+09:00",
            duration_seconds=1080, checklist=[{"name": "러닝"}],
            details={"conditions": {"pace": "6:00", "available_minutes": 30}},
        ))["plan"]
        other = self.db.save_plan("local", PlanDraft(
            title="홈트", kind="home", start_at="2026-11-21T19:00:00+09:00",
            duration_seconds=900, checklist=[{"name": "스쿼트"}],
        ))["plan"]
        self.db.update_plan("local", other["id"], PlanPatch(completed={other["checklist"][0]["id"]: True}))
        url = f"/api/plans/{old['id']}"
        payload = {"session_id": SESSION, "start_at": "2026-11-21T17:00:00+09:00"}
        self.assertEqual(self.client.patch(url, json={"start_at": payload["start_at"]}).status_code, 409)
        running.side_effect = [
            {"status": "replan_required", "message": "강수로 재계획이 필요해요."},
            {"status": "proposed", "message": "러닝 가능", "start_at": payload["start_at"],
             "estimate": {"expected_moving_seconds": 1080}},
        ]
        self.assertIsNone(self.client.post(f"{url}/running-start", json=payload).json()["confirmation"])
        self.assertEqual(self.client.get(url).json()["start_at"], "2026-11-20T18:00:00+09:00")
        saved = self.client.post(f"{url}/running-start", json=payload).json()["confirmation"]["plan"]
        self.assertEqual((saved["id"], saved["title"], saved["start_at"]), (old["id"], "저녁 러닝", payload["start_at"]))
        self.assertTrue(self.db.get_plan("local", other["id"])["checklist"][0]["completed"])
        self.assertEqual(running.call_count, 2)

    def test_personalized_daily_meals_use_saved_profile_and_can_be_saved_individually(self):
        profile = self.client.put("/api/profile", json={
            "height_cm": 176, "weight_kg": 72, "age_years": 30, "nutrition_sex": "male",
            "activity_level": "low_active", "excluded_foods": ["새우"],
        })
        self.assertEqual(profile.status_code, 200, profile.text)
        self.assertEqual(profile.json()["estimated_maintenance_kcal"], 2793)
        self.assertEqual(self.client.get("/api/profile").json()["height_cm"], 176)
        request = {"session_id": SESSION, "message": "2026-11-21 하루 세 끼 식단 추천해줘"}
        response = self.client.post("/api/chat", json=request)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["model_calls"], 0)
        day = data["daily_meals"]
        self.assertEqual(day["date"], "2026-11-21")
        self.assertEqual(day["estimated_maintenance_kcal"], 2793)
        self.assertEqual([entry["slot"] for entry in day["entries"]], ["breakfast", "lunch", "dinner"])
        meals = [entry["meal"] for entry in day["entries"]]
        self.assertEqual(len({meal["menu_id"] for meal in meals}), 3)
        self.assertTrue(all("새우" not in meal["name"] for meal in meals))
        for unit in day["totals"]:
            self.assertAlmostEqual(day["totals"][unit], sum(meal["totals"][unit] for meal in meals), delta=0.03)
        saved = self.client.post("/api/plans/meals", json={
            "recommendation_id": meals[0]["recommendation_id"], "start_at": "2026-11-21T08:00:00+09:00",
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["meal"]["menu_id"], meals[0]["menu_id"])
        self.assertEqual(self.client.put("/api/profile", json={"height_cm": None}).json()["estimated_maintenance_kcal"], None)
        second = self.client.post("/api/chat", json={
            "session_id": SESSION, "nutrition": {"action": "daily"},
        }).json()["daily_meals"]
        self.assertIsNone(second["estimated_maintenance_kcal"])
        self.assertTrue({meal["menu_id"] for meal in meals}.isdisjoint(entry["meal"]["menu_id"] for entry in second["entries"]))

    @patch("backend.agent.scheduling.create_gms_model", side_effect=ValueError)
    @patch("backend.agent.chat.run_home_workout", side_effect=home_reply)
    @patch("backend.agent.chat.run_running_workout", return_value={"status": "weather_unknown", "message": "예보 확인 중"})
    def test_weekly_workouts_are_drafts_until_confirmed_and_running_keeps_its_date(self, run, home, _model):
        self.db.save_course("local", "동네 코스", running_request()["course"])
        response = self.client.post("/api/chat", json={
            "session_id": SESSION,
            "message": "다음 주 월·수·금은 근력, 화요일은 러닝으로 짜줘",
            "running": {"pace": "6:00", "available_minutes": 30},
        })
        self.assertEqual(response.status_code, 200, response.text)
        chat = response.json()
        monday, tuesday, wednesday, friday = chat["weekly_items"]
        self.assertEqual(tuesday["status"], "running_draft")
        self.assertIsNone(tuesday["proposal"]["start_at"])
        run.assert_not_called()
        home.assert_called_once()

        week_url = f"/api/plans?week={monday['schedule']['date']}"
        draft_week_url = f"/api/plans/drafts?week={monday['schedule']['date']}"
        self.assertEqual(self.client.get(week_url).json(), [])
        self.assertEqual(chat["saved_plans"], [])
        self.assertTrue(all(item["search_adjustments"] for item in (monday, wednesday, friday)))
        plans = self.client.get(draft_week_url).json()
        self.assertEqual([plan["workout_date"] for plan in plans],
                         [item["schedule"]["date"] for item in (monday, tuesday, wednesday, friday)])
        self.assertTrue(all(plan["start_at"] is None and plan["end_at"] is None for plan in plans))
        wednesday_plan = next(plan for plan in chat["draft_plans"] if plan["proposal_id"] == wednesday["proposal_id"])
        plan_id = wednesday_plan["id"]
        self.assertEqual(self.client.get(f"/api/plans/{plan_id}").status_code, 404)
        draft_url = f"/api/plans/drafts/{plan_id}"
        self.assertEqual(self.client.patch(draft_url, json={
            "start_at": monday["schedule"]["date"] + "T18:00:00+09:00",
        }).status_code, 409)
        start_at = wednesday["schedule"]["date"] + "T18:00:00+09:00"
        existing = self.db.save_plan("local", PlanDraft(
            title="기존 운동", kind="home", start_at=start_at, duration_seconds=1200, checklist=[{"name": "스쿼트"}],
        ))["plan"]
        saved = self.client.patch(draft_url, json={"start_at": start_at})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["plan"]["start_at"], start_at)
        self.assertIsNotNone(saved.json()["plan"]["end_at"])
        self.assertEqual(saved.json()["plan"]["schedule_status"], "confirmed")
        self.assertEqual(saved.json()["plan"]["created_at"], plans[2]["created_at"])
        self.assertEqual(saved.json()["plan"]["checklist"], plans[2]["checklist"])
        self.assertEqual([entry["id"] for entry in saved.json()["overlaps"]], [existing["id"]])
        self.assertEqual(self.client.patch(draft_url, json={"start_at": start_at}).json(), saved.json())
        self.assertEqual(self.client.get(draft_url).status_code, 404)
        apply = {"session_id": SESSION, "execution_id": chat["execution_id"], "proposal_id": wednesday["proposal_id"]}
        self.assertEqual(self.client.post("/api/plans", json=apply).json(), saved.json())
        self.assertEqual([plan["start_at"] for plan in self.client.get(week_url).json()], [start_at, start_at])
        self.assertEqual(self.client.get(draft_week_url).json(), [plans[0], plans[1], plans[3]])
        followup = self.client.post("/api/chat", json={"session_id": SESSION, "message": "러닝은 아침 9시로 잡아줘"})
        self.assertEqual(followup.status_code, 200, followup.text)
        self.assertEqual(followup.json()["status"], "weather_unknown", followup.text)
        run.assert_called_once()
        args = run.call_args.args[0]
        self.assertEqual(args["start_at"], tuesday["schedule"]["date"] + "T09:00:00+09:00")
        self.assertEqual((args["pace"], args["available_minutes"]), ("6:00", 30))
        home.assert_called_once()

    @patch("backend.agent.running.invoke_tool")
    def test_planner_running_time_validates_deadline_and_forecast_before_confirmation(self, invoke):
        self.db.save_course("local", "동네 코스", running_request()["course"])
        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "2026-11-21 오전 10시 전에 30분 러닝, 페이스 6:00",
        })
        self.assertEqual(response.status_code, 200, response.text)
        chat = response.json()
        draft, = chat["draft_plans"]
        plan_id = draft["id"]
        self.assertEqual(chat["estimate"]["expected_moving_seconds"], 1080)
        invoke.assert_not_called()
        url = f"/api/plans/drafts/{plan_id}"
        request = {"session_id": SESSION, "start_at": "2026-11-21T09:30:00+09:00"}
        self.assertEqual(self.client.patch(url, json={"start_at": request["start_at"]}).status_code, 409)
        self.assertEqual(self.client.post("/api/plans", json={
            **request, "execution_id": chat["execution_id"],
        }).status_code, 409)
        result = self.client.post(f"{url}/running-start", json={**request, "start_at": "2026-11-21T10:00:00+09:00"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["check"]["status"], "needs_clarification")
        self.assertIsNone(result.json()["confirmation"])
        invoke.assert_not_called()

        invoke.side_effect = [forecast(80), forecast(25)]
        blocked = self.client.post(f"{url}/running-start", json=request)
        self.assertEqual(blocked.status_code, 200, blocked.text)
        self.assertEqual(blocked.json()["check"]["status"], "replan_required")
        self.assertIsNone(blocked.json()["confirmation"])
        self.assertIsNone(self.client.get(url).json()["start_at"])

        cleared = self.client.post(f"{url}/running-start", json=request)
        self.assertEqual(cleared.status_code, 200, cleared.text)
        saved = cleared.json()["confirmation"]["plan"]
        self.assertEqual(saved["id"], plan_id)
        self.assertEqual(saved["start_at"], request["start_at"])
        self.assertEqual(saved["details"]["conditions"]["hard_limit_minutes"], 30)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(invoke.call_args.args[1]["end_at"], "2026-11-21T10:48:00+09:00")
        repeated = self.client.post(f"{url}/running-start", json=request)
        self.assertEqual(repeated.json()["confirmation"], cleared.json()["confirmation"])
        self.assertEqual(invoke.call_count, 2)

    @patch("backend.agent.running.invoke_tool")
    def test_running_draft_keeps_its_row_until_the_indoor_alternative_is_applied(self, invoke):
        self.db.save_course("local", "동네 코스", running_request()["course"])
        self.db.update_profile("local", {"allow_indoor": True, "equipment_ids": [3]})
        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "2026-11-21 러닝 30분, 페이스 6:00",
        })
        draft, = response.json()["draft_plans"]
        plan_id = draft["id"]
        invoke.side_effect = [forecast(80), exercise_search(203), success(goblet_squat())]
        checked = self.client.post(f"/api/plans/drafts/{plan_id}/running-start", json={
            "session_id": SESSION, "start_at": "2026-11-21T09:30:00+09:00",
        })
        self.assertEqual(checked.status_code, 200, checked.text)
        outcome = checked.json()
        self.assertEqual(outcome["check"]["status"], "replanned")
        self.assertIsNone(outcome["confirmation"])
        self.assertEqual(self.db.get_plan("local", plan_id, draft=True)["kind"], "running")

        applied = self.client.post("/api/plans", json={
            "session_id": SESSION, "execution_id": outcome["check"]["execution_id"],
        })
        self.assertEqual(applied.status_code, 200, applied.text)
        plan = applied.json()["plan"]
        self.assertEqual((plan["id"], plan["kind"]), (plan_id, "home"))
        self.assertEqual(plan["details"]["running_origin"]["conditions"]["pace"], "6:00")

    @patch("backend.agent.chat.run_home_workout", side_effect=home_reply)
    def test_undated_app_request_creates_draft_on_app_default_date(self, _home):
        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "20분 하체 운동", "default_date": "2026-11-19",
        })
        self.assertEqual(response.status_code, 200, response.text)
        saved, = response.json()["draft_plans"]
        plan = self.client.get(f"/api/plans/drafts/{saved['id']}").json()
        self.assertEqual(plan["schedule_status"], "draft")
        self.assertIsNone(plan["start_at"])
        self.assertEqual(plan["workout_date"], "2026-11-19")

    @patch("backend.agent.graph.create_gms_model", side_effect=workout_model)
    @patch("backend.agent.graph.invoke_tool")
    def test_fifteen_minute_full_body_cardio_knee_constraints_and_simple_dinner(self, invoke, _model):
        records = {
            "Side Lying Hip Abduction": (1202, 9, 7, "Begin by lying down on your side with your top leg straight. Lift your top leg."),
            "Dumbbell Floor Press": (1084, 11, 3, "Grab your dumbbells and lay flat on your back with your knees bent and feet flat on the ground (use a bench if you have one)."),
            "Seated Band Row": (2635, 12, 11, "Sit on the floor with your legs straight out in front of you. Pull the band toward your lower ribs."),
            "Hollow Hold": (297, 10, 4, "Get on a mat and lie on your back. Stretch your arms and legs."),
            "Jump Squat": (5000, 9, 7, "Jump from a squat and land on both feet."),
        }
        by_id = {record[0]: (name, *record) for name, record in records.items()}

        def wger(tool, arguments, **_):
            if tool.name == "search_exercises":
                name = arguments["query"]
                ids = [{"exercise_id": records[name][0], "name_en": name}]
                if name == "Side Lying Hip Abduction":
                    ids.append({"exercise_id": 5000, "name_en": "Jump Squat"})
                return success({"items": ids})
            name, key, category, gear, description = by_id[arguments["exercise_id"]]
            return success({"exercise_id": key, "name_en": name, "category": {"id": category}, "equipment": [{"id": gear}],
                            "description_en": description, "source_url": None})

        invoke.side_effect = wger
        message = (
            "오늘 운동 빡세게 하고 싶은데 솔직히 시간이 15분밖에 없어. 전신 다 하고 유산소도 좀 하고 싶거든? "
            "근데 뛰는 건 싫고 무릎에 부담 가는 것도 빼줘. 저녁은 운동한 김에 단백질 좀 챙겨 먹을까 싶은데 너무 거창한 건 말고."
        )
        self.db.update_profile("local", {"equipment_ids": [7, 3, 11, 4, 13], "level": "intermediate", "available_minutes": 30})
        with patch("backend.agent.chat.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 20, 9, tzinfo=SEOUL)
            response = self.client.post("/api/chat", json={"session_id": SESSION, "message": message})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["schedule_items"][0]["maximum_minutes"], 15)
        self.assertIsNone(result["schedule_items"][0]["preferred_minutes"])
        draft = self.client.get(f"/api/plans/drafts/{result['draft_plans'][0]['id']}").json()
        self.assertEqual(draft["duration_seconds"], 900)
        self.assertEqual([item["movement_role"] for item in draft["checklist"]], ["hip", "push", "pull", "core", "cardio"])
        self.assertEqual(draft["details"]["equipment_used"], [3, 4, 7, 11, 13])
        self.assertEqual(draft["details"]["strength_seconds"], 480)
        self.assertEqual(draft["details"]["cardio_seconds"], 180)
        cardio = draft["checklist"][-1]
        self.assertIsNone(cardio["exercise_id"])
        self.assertEqual(cardio["equipment_ids"], [13])
        rejected = next(item for item in result["decisions"] if item["exercise_id"] == 5000)
        self.assertEqual(rejected["status"], "excluded")
        self.assertEqual(result["meal"]["meal_style"], "protein")
        self.assertIn("간단한 조리", result["meal"]["applied_conditions"])
        self.assertLessEqual(len(result["meal"]["steps"]), 2)
        self.assertLessEqual(len(result["meal"]["items"]), 3)
        self.assertEqual(result["saved_meals"][0]["start_at"], "2026-11-20T18:00:00+09:00")

        self.db.update_profile("local", {"equipment_ids": [7, 3, 11, 4]})
        response = self.client.post("/api/chat", json={
            "session_id": "constrained-short",
            "default_date": "2026-11-21",
            "message": "전신 근력과 유산소를 20분 하고 싶은데 시간이 15분밖에 없어. 뛰는 게 싫고 무릎에 부담 가는 것도 빼줘.",
        })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        draft = result["proposal"]
        self.assertLessEqual(draft["duration_seconds"], 900)
        self.assertEqual(result["conditions"]["available_minutes"], 15)
        self.assertEqual(draft["details"]["cardio_seconds"], 0)
        self.assertNotIn("cardio", [item["movement_role"] for item in draft["checklist"]])
        self.assertIn("유산소 동작은 포함하지 못했어요", draft["details"]["rationale"])

    @patch("backend.agent.scheduling.create_gms_model", side_effect=ValueError)
    @patch("backend.agent.chat.run_home_workout")
    def test_weekly_home_reuses_verified_candidates_but_rotates_recent_and_booked_exercises(self, home, _model):
        self.db.update_profile("local", {"available_minutes": 30, "level": "intermediate"})
        today = datetime.now(SEOUL).date()
        completed = self.db.save_plan("local", PlanDraft(
            title="이전 홈트", kind="home", start_at=f"{today - timedelta(days=20)}T18:00:00+09:00",
            duration_seconds=1800, checklist=[{"name": "완료 동작", "exercise_id": 1}],
        ))["plan"]
        self.db.update_plan("local", completed["id"], PlanPatch(completed={completed["checklist"][0]["id"]: True}))
        self.db.delete_plan("local", completed["id"])
        self.assertEqual(self.db.home_exercise_penalties("local", today + timedelta(days=13), today), {1: 1})
        self.assertEqual(self.db.home_exercise_penalties("local", today + timedelta(days=14), today), {})
        reply = home_reply("", context={})
        reply["plan"]["available_minutes"] = 30
        reply["verified_candidates"] = [
            {"exercise_id": number, "name_en": f"검증된 동작 {number}", "equipment": [{"id": 7}], "source_url": None}
            for number in range(1, 11)
        ]
        home.return_value = reply
        response = self.client.post("/api/chat", json={
            "session_id": SESSION, "message": "다음 주 월·수·금은 근력, 화요일은 러닝으로 짜줘",
        })
        self.assertEqual(response.status_code, 200, response.text)
        chat = response.json()
        home.assert_called_once()
        self.assertEqual(home.call_args.kwargs["context"]["exercise_penalties"], {1: 14})
        self.assertEqual(home.call_args.kwargs["context"]["weekly_routine_count"], 3)
        used = []
        for item in chat["weekly_items"]:
            if proposal := item["proposal"]:
                self.assertEqual(proposal["duration_seconds"], 1800)
                used.extend(exercise["exercise_id"] for exercise in proposal["checklist"])
        self.assertEqual(len(used), 9)
        self.assertEqual(set(used), set(range(2, 11)))

    def test_profile_and_course_routes_preserve_named_coordinates(self):
        saved = self.client.put("/api/profile", json={"equipment_ids": [3], "max_rain_probability_pct": 0})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.get("/api/profile").json()["max_rain_probability_pct"], 0)
        self.assertIsNone(self.client.get("/api/running-course").json())
        start = {field: value for field, value in START.items() if field != "name"}
        turnaround = {field: value for field, value in TURNAROUND.items() if field != "name"}
        result = success({
            "start": start, "turnaround": turnaround,
            "outward": {"distance_m": 800}, "returning": {"distance_m": 950},
        })
        with patch("backend.api.profile.resolve_running_course", return_value=result) as route:
            response = self.client.put("/api/running-course", json={
                "name": "동네 운동", "start": START, "turnaround": TURNAROUND,
            })
        route.assert_called_once_with(start, turnaround)
        self.assertEqual(response.status_code, 200, response.text)
        course = self.client.get("/api/running-course").json()["course"]
        self.assertEqual(course["start_name"], START["name"])
        self.assertEqual(course["outward"]["distance_m"] + course["returning"]["distance_m"], 1750)

    def test_invalid_inputs_and_tool_errors_use_public_messages(self):
        invalid = self.client.post("/api/chat", json={"session_id": SESSION})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["code"], "INVALID_INPUT")
        with patch("backend.api.profile.invoke_tool", return_value=failure("AUTH_ERROR", "카카오 REST API 키를 설정해 주세요.")):
            response = self.client.get("/api/places", params={"query": "수성구청"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "AUTH_ERROR")

    def test_meal_recommendation_can_be_scheduled_moved_and_deleted(self):
        recommendation_id = "a" * 32
        meal = {
            "menu_id": "pork-stir-fry-plate", "recommendation_id": recommendation_id,
            "meal_style": "balanced", "name": "양파 제육볶음 한상", "primary_ingredient": "돼지고기",
            "items": [], "totals": {"energy_kcal": 645.3, "carbohydrate_g": 70, "protein_g": 30, "fat_g": 20},
            "reason": "최근 메뉴와 다릅니다.", "steps": ["돼지고기와 양파를 볶아요."],
        }
        self.db.save_meal("local", meal, "pork")
        self.assertEqual(self.client.get("/api/plans/meals?week=2026-11-19").json(), [])
        body = {"recommendation_id": recommendation_id, "start_at": "2026-11-19T19:00:00+09:00"}
        response = self.client.post("/api/plans/meals", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()
        self.assertEqual(saved["kind"], "meal")
        self.assertEqual(self.client.post("/api/plans/meals", json=body).json()["id"], saved["id"])
        self.assertEqual(self.client.get("/api/plans/meals?week=2026-11-19").json()[0]["title"], meal["name"])
        self.assertEqual(self.client.get("/api/plans?week=2026-11-19").json(), [])

        url = f"/api/plans/meals/{saved['id']}"
        moved = self.client.patch(url, json={"start_at": "2026-11-20T12:30:00+09:00"}).json()
        self.assertEqual(moved["meal_date"], "2026-11-20")
        self.assertEqual(self.client.get(url).json()["meal"]["steps"], meal["steps"])
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.get("/api/plans/meals?week=2026-11-19").json(), [])
        self.assertEqual(self.db.latest_meal("local")["recommendation_id"], recommendation_id)

    def test_saving_profile_replaces_stale_defaults_in_an_existing_conversation(self):
        self.db.update_profile("local", {"equipment_ids": [3], "available_minutes": 20})
        _context, revision = self.db.open_session("local", SESSION)
        self.db.save_turn(
            "local", SESSION, revision,
            {"home_conditions": {"equipment_id": 3, "available_minutes": 20, "owned": ["dumbbell"], "category_id": 9}},
            "stored-turn", None, None, False,
        )
        response = self.client.put("/api/profile", json={"equipment_ids": [7], "available_minutes": 30})
        self.assertEqual(response.status_code, 200)
        context, _revision = self.db.open_session("local", SESSION)
        self.assertEqual(context["home_conditions"], {"category_id": 9})
        with patch("backend.agent.chat.run_home_workout", side_effect=home_reply) as home:
            self.client.post("/api/chat", json={"session_id": SESSION, "message": "하체 운동 추천해 줘"})
        sent = home.call_args.kwargs["context"]
        self.assertEqual((sent["equipment_id"], sent["available_minutes"]), (7, 30))

    def test_map_config_serves_only_the_javascript_key(self):
        with patch.dict("os.environ", {
            "KAKAO_JAVASCRIPT_KEY": "browser-key",
            "KAKAO_REST_API_KEY": "server-key",
        }):
            result = self.client.get("/api/running-course/map-config")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"javascript_key": "browser-key"})
        self.assertEqual(result.headers["Cache-Control"], "no-store")

    @patch("backend.agent.nutrition.invoke_tool")
    def test_food_selection_requires_matching_unit_and_calculates_only_the_selected_code(self, invoke):
        rice = {
            "food_code": "RICE-G", "food_name": "쌀밥", "basis_amount": 100, "basis_unit": "g",
            "energy_kcal": 166, "carbohydrate_g": 37.33, "protein_g": None, "fat_g": 0,
            "source": "식약처", "source_url": "https://www.data.go.kr/data/15127578/openapi.do",
        }
        volume = {**rice, "food_code": "RICE-ML", "basis_unit": "mL"}
        invoke.side_effect = [
            success({"items": [rice, volume], "total_count": 2}),
            success({"items": [volume], "total_count": 2}),
            success({"items": [rice], "total_count": 2}),
        ]
        payload = {
            "session_id": SESSION,
            "nutrition": {"action": "lookup", "food_name": "쌀밥", "amount": 150, "unit": "g"},
        }
        found = self.client.post("/api/chat", json=payload).json()
        self.assertEqual(found["status"], "needs_selection")
        self.assertIsNone(found["food_lookup"]["calculation"])

        payload["nutrition"]["food_code"] = "RICE-ML"
        mismatch = self.client.post("/api/chat", json=payload).json()
        self.assertEqual(mismatch["status"], "needs_clarification")
        self.assertIsNone(mismatch["food_lookup"]["calculation"])

        payload["nutrition"]["food_code"] = "RICE-G"
        selected = self.client.post("/api/chat", json=payload).json()
        calculation = selected["food_lookup"]["calculation"]
        self.assertEqual(calculation["food_code"], "RICE-G")
        self.assertEqual(calculation["nutrients"]["energy_kcal"], 249)
        self.assertIsNone(calculation["nutrients"]["protein_g"])
        self.assertEqual(calculation["nutrients"]["fat_g"], 0)

    @patch("backend.agent.running.invoke_tool")
    def test_route_preview_uses_waypoint_and_saves_exact_result_without_another_lookup(self, invoke):
        waypoint = {"name": "산책길 경유지", "latitude": 35.8588, "longitude": 128.6284}
        coordinates = {key: value for key, value in waypoint.items() if key != "name"}
        outward = [[START["longitude"], START["latitude"]], [waypoint["longitude"], waypoint["latitude"]]]
        returning = [[TURNAROUND["longitude"], TURNAROUND["latitude"]], [waypoint["longitude"], waypoint["latitude"]]]
        invoke.side_effect = [
            success({"distance_m": 830, "path_points": outward}),
            success({"distance_m": 900, "path_points": returning}),
        ]

        result = self.client.post("/api/running-course/preview", json={
            "start": START, "turnaround": TURNAROUND, "waypoint": waypoint, "route_mode": "SHORTEST",
        })

        self.assertEqual(result.status_code, 200, result.text)
        preview = result.json()
        self.assertIsNone(self.client.get("/api/running-course").json())
        first, second = [call.args[1] for call in invoke.call_args_list]
        self.assertEqual(first["waypoint"], coordinates)
        self.assertEqual(second["waypoint"], coordinates)
        self.assertEqual(first["end"], second["start"])
        self.assertEqual(first["start"], second["end"])
        self.assertEqual([first["route_mode"], second["route_mode"]], ["SHORTEST", "SHORTEST"])

        saved = self.client.put("/api/running-course", json={
            "name": "산책길 왕복", "preview_id": preview["preview_id"],
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["course"], preview["course"])
        self.assertEqual(saved.json()["course"]["outward"]["path_points"], outward)
        self.assertEqual(saved.json()["course"]["waypoint_name"], waypoint["name"])
        self.assertEqual(invoke.call_count, 2)
