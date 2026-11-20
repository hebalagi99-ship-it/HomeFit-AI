import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from backend.agent.chat import ChatService
from backend.agent.events import EventStream
from backend.agent.graph import build_home_workout_graph
from backend.agent.running import run_running_workout
from backend.agent.tool_run import ToolRun, shared_tools
from backend.db import HomeFitDB
from backend.domain.meals import ranked_menus
from backend.domain.plans import PlanDraft
from backend.domain.recipes import BROCCOLI, SOUP_CODES
from backend.domain.workouts import home_checklist
from backend.main import create_app
from backend.tools.common import success
from backend.tools.wger import get_exercise_details, search_exercises
from test_home_agent import goblet_squat, workout_model


START = "2026-11-24T18:00:00+09:00"
COURSE = {
    "start": {"latitude": 35.85, "longitude": 128.63}, "turnaround": {"latitude": 35.86, "longitude": 128.62},
    "outward": {"distance_m": 1946}, "returning": {"distance_m": 1946},
}


def rain_hour(hour, probability, amount):
    return {
        "precipitation_start_at": f"2026-11-24T{hour - 1:02}:00:00+09:00",
        "at": f"2026-11-24T{hour:02}:00:00+09:00",
        "precipitation_probability_pct": probability, "precipitation_mm": amount,
    }


class HomePlanRegressions(unittest.TestCase):
    def test_weekly_graphs_share_spent_tool_time_and_cache_across_model_waits(self):
        now = 0.0

        def external_call(tool, _arguments, *, deadline):
            nonlocal now
            if tool.name == "get_exercise_details":
                self.assertEqual(deadline, 20.0)
                now += 2
                return success(goblet_squat())
            self.assertEqual(deadline, 50.0)
            now += 18
            return success({"items": []})

        invoke = Mock(side_effect=external_call)
        with patch("backend.agent.tool_run.monotonic", side_effect=lambda: now), shared_tools():
            first = ToolRun.for_request(invoke)
            second = ToolRun.for_request(invoke)
            first.call(get_exercise_details, {"exercise_id": 203})
            now += 30
            second.call(get_exercise_details, {"exercise_id": 203})
            invoke.assert_called_once()
            self.assertTrue(first.time_remaining)
            self.assertTrue(second.call(search_exercises, {"equipment_id": 3})["ok"])
            second.call(search_exercises, {"equipment_id": 3, "limit": 5, "offset": 0, "query": None})
            self.assertEqual(first.call(search_exercises, {"equipment_id": 11})["error"]["code"], "TOOL_BUDGET_EXHAUSTED")
            self.assertEqual(invoke.call_count, 2)

    @patch("backend.agent.graph.invoke_tool")
    def test_tool_plan_precedes_execution_and_replan_skips_examined_ids(self, invoke):
        invoke.side_effect = [
            success({"items": [{"exercise_id": 203}], "next_offset": 5}),
            success({**goblet_squat(), "category": {"id": 11}}),
            success({"items": [{"exercise_id": 203}, {"exercise_id": 204}], "next_offset": None}),
            success({**goblet_squat(), "exercise_id": 204}),
        ]
        stream = EventStream("test", "execution")
        events = []
        stream.subscribe(events.append)
        with stream.activate():
            response = build_home_workout_graph(workout_model()).invoke({"message": "덤벨만 있어. 하체 운동 20분"})["result"]
        self.assertEqual(response["plan"]["checklist"][0]["exercise_id"], 204)
        self.assertEqual(len(response["replans"]), 1)
        events_of_interest = [event["event_type"] for event in events if event["event_type"] in ("TOOL_PLAN_READY", "TOOL_CALLED")]
        self.assertEqual(events_of_interest, ["TOOL_PLAN_READY", "TOOL_CALLED", "TOOL_CALLED"] * 2)
        self.assertEqual([call.args[1]["exercise_id"] for call in invoke.call_args_list if call.args[0].name == "get_exercise_details"], [203, 204])

    @patch("backend.agent.graph.invoke_tool")
    def test_home_replans_at_most_three_times(self, invoke):
        invoke.side_effect = lambda _tool, args, **_: success({"items": [], "next_offset": args["offset"] + 5})
        response = build_home_workout_graph(workout_model()).invoke({"message": "덤벨만 있어. 하체 운동 20분"})["result"]
        self.assertEqual(response["status"], "unavailable")
        self.assertEqual([call.args[1]["offset"] for call in invoke.call_args_list], [0, 5, 10, 15])

    def test_home_timing_mentions_missing_regions_and_adapts_to_goal(self):
        missing = home_checklist([goblet_squat()], 25, penalties={}, full_body=True)
        strength = home_checklist([goblet_squat()], 25, penalties={}, goal="근력 향상")
        fat_loss = home_checklist([goblet_squat()], 25, penalties={}, goal="체지방 감소")
        self.assertEqual(missing["missing_regions"], ["상체", "코어"])
        self.assertGreater(strength["checklist"][0]["rest_seconds"], fat_loss["checklist"][0]["rest_seconds"])
        self.assertIn("근력 향상", strength["rationale"])

    @patch("backend.agent.graph.invoke_tool")
    def test_chair_requires_confirmation_and_safe_seating_description(self, invoke):
        item = {**goblet_squat(), "equipment": [{"id": 3}, {"id": 8}], "description_en": "Sit on a bench and curl a dumbbell."}
        invoke.side_effect = lambda tool, _args, **_: (
            success({"items": [{"exercise_id": 203}]}) if tool.name == "search_exercises" else success(item)
        )
        options = {"message": "덤벨로 하체 운동 20분", "context": {"equipment_ids": [3]}}
        first = build_home_workout_graph(workout_model()).invoke(options)["result"]
        self.assertTrue(first["decisions"][0]["chair_confirmation"])
        self.assertIsNone(first["plan"])
        options["context"]["equipment_ids"] = [3, 13]
        confirmed = build_home_workout_graph(workout_model()).invoke(options)["result"]
        self.assertIn("의자", confirmed["plan"]["checklist"][0]["instruction"])
        item["description_en"] = "Sit on a bench with back support and curl a dumbbell."
        unsafe = build_home_workout_graph(workout_model()).invoke(options)["result"]
        self.assertIsNone(unsafe["plan"])


class RunningRegressions(unittest.TestCase):
    @patch("backend.agent.running.invoke_tool")
    def test_hope_allows_thirty_percent_but_hard_limit_does_not(self, invoke):
        invoke.return_value = success({"coverage_complete": True, "hourly": [rain_hour(18, 5, 0), rain_hour(19, 5, 0)]})
        request = {"course": COURSE, "pace": "8:00", "available_minutes": 30, "start_at": START}
        response = run_running_workout(request)
        self.assertEqual(response["status"], "proposed")
        self.assertEqual(response["estimate"]["expected_moving_seconds"], 1869)
        self.assertEqual(response["estimate"]["allowed_seconds"], 39 * 60)
        self.assertEqual(invoke.call_args.args[1]["end_at"], "2026-11-24T19:31:09+09:00")
        invoke.reset_mock()
        blocked = run_running_workout({**request, "hard_limit_minutes": 30})
        self.assertEqual(blocked["status"], "replan_required")
        invoke.assert_not_called()

    @patch("backend.agent.running.invoke_tool")
    def test_post_run_rain_is_reported_but_prior_accumulation_affects_suitability(self, invoke):
        request = {"course": COURSE, "pace": "8:00", "available_minutes": 30, "start_at": START}
        hours = [rain_hour(18, 10, 0), rain_hour(19, 10, 0), rain_hour(20, 80, 3)]
        invoke.return_value = success({"coverage_complete": True, "hourly": hours})
        after_only = run_running_workout(request)
        self.assertEqual(after_only["status"], "proposed")
        self.assertTrue(after_only["rain_summary"]["after_only_risk"])
        invoke.return_value = success({"coverage_complete": False, "hourly": [rain_hour(6, 95, 11.5), *hours]})
        wet = run_running_workout(request)
        self.assertEqual(wet["status"], "replan_required")
        self.assertEqual(wet["rain_summary"]["prior_rain_mm"], 11.5)
        self.assertTrue(wet["rain_summary"]["wet_ground_risk"])


class SettingsAndFollowupRegressions(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = HomeFitDB(Path(directory.name) / "issues.sqlite3")
        self.db.initialize()

    def test_user_can_select_and_remove_exercise_and_save_chair(self):
        with TestClient(create_app(self.db)) as client:
            self.assertEqual(client.put("/api/profile", json={"equipment_ids": [3, 13], "goal": "근력 향상"}).status_code, 200)
            excluded = client.put("/api/profile/excluded-exercises/203", json={"name": "고블릿 스쿼트"}).json()
            self.assertEqual(excluded["excluded_exercise_names"], {"203": "고블릿 스쿼트"})
            self.assertEqual(excluded["excluded_exercises"], ["203"])
            self.assertEqual(client.delete("/api/profile/excluded-exercises?value=203").json()["excluded_exercises"], [])

    @patch("backend.agent.chat.run_running_workout")
    def test_restore_runs_with_original_course_and_same_time(self, run):
        existing = self.db.save_plan("local", PlanDraft(
            title="러닝 대체 홈트레이닝", kind="home", start_at=START, duration_seconds=900, checklist=[{"name": "플랭크"}],
            details={"running_origin": {"course": COURSE, "conditions": {"pace": "8:00", "available_minutes": 30}}},
        ))["plan"]
        run.return_value = {"status": "proposed", "message": "러닝 가능", "start_at": START, "estimate": {"expected_moving_seconds": 1869}}
        result = ChatService(self.db).run("local", "switch", "러닝하고싶어 이날은", target_plan_id=existing["id"])
        self.assertEqual(run.call_args.args[0]["course"]["start"], COURSE["start"])
        self.assertEqual(run.call_args.args[0]["start_at"], START)
        self.assertEqual(result["proposal"]["kind"], "running")
        self.assertEqual(self.db.get_plan("local", existing["id"])["kind"], "home")
        applied = self.db.apply_proposal("local", "switch", result["execution_id"])["plan"]
        self.assertEqual((applied["id"], applied["kind"]), (existing["id"], "running"))

    @patch("backend.agent.chat.run_running_workout")
    def test_legacy_indoor_plan_asks_for_pace_and_reuses_the_saved_time(self, run):
        self.db.save_course("local", "동네 코스", COURSE)
        existing = self.db.save_plan("local", PlanDraft(
            title="러닝 대체 홈트레이닝", kind="home", start_at=START, duration_seconds=900, checklist=[{"name": "플랭크"}],
            details={"replan_reason": "강수 예보", "conditions": {"available_minutes": 30}},
        ))["plan"]
        service = ChatService(self.db)
        first = service.run("local", "legacy", "이날은 러닝으로 돌아가고 싶어", target_plan_id=existing["id"])
        self.assertEqual(first["message"], "페이스를 알려 주세요.")
        run.assert_not_called()
        run.return_value = {"status": "proposed", "message": "러닝 가능", "start_at": START, "estimate": {"expected_moving_seconds": 1869}}
        second = service.run("local", "legacy", "킬로당 8분", target_plan_id=existing["id"])
        self.assertEqual(second["proposal"]["kind"], "running")
        self.assertEqual(run.call_args.args[0]["pace"], "8:00")
        self.assertEqual(run.call_args.args[0]["start_at"], START)

    @patch("backend.agent.scheduling.create_gms_model", side_effect=ValueError)
    @patch("backend.agent.chat.run_running_workout", return_value={"status": "weather_unknown", "message": "예보 확인 중"})
    def test_multiple_followups_keep_each_pending_day(self, run, _model):
        self.db.save_course("local", "동네 코스", COURSE)
        self.db.update_profile("local", {"available_minutes": 30})
        service = ChatService(self.db)
        service.run("local", "week", "선택한 주 화요일은 러닝, 목요일은 러닝", week_start=date(2026, 11, 23),
                    running_changes={"pace": "8:00"})
        ambiguous = service.run("local", "week", "아침 9시")
        self.assertIn("2026-11-24, 2026-11-26", ambiguous["message"])
        run.assert_not_called()
        service.run("local", "week", "화요일 페이스는 7분")
        self.assertEqual(run.call_args.args[0]["start_at"], "2026-11-24T09:00:00+09:00")
        self.assertEqual(run.call_args.args[0]["pace"], "7:00")
        service.run("local", "week", "목요일은 저녁 7시")
        self.assertEqual(run.call_args.args[0]["start_at"], "2026-11-26T19:00:00+09:00")

    def test_menu_variants_rotate_sides_and_respect_exclusions(self):
        default = ranked_menus([], set(), [], {"pork"})[0]
        prefer_other_side = ranked_menus([], set(), [], {"pork"}, recent_sides=[BROCCOLI.food_code])[0]
        soup = ranked_menus([], set(), [], {"pork"}, prefer_soup=True)[0]
        self.assertNotEqual(default.parts, prefer_other_side.parts)
        self.assertTrue(any(food.food_code in SOUP_CODES for food, _ in soup.parts))
        self.assertGreaterEqual(len(soup.parts), 4)
        excluded = ranked_menus(["닭고기"], set(), [], {"pork"}, prefer_soup=True)
        self.assertTrue(all(all("닭고기" not in food.aliases for food, _ in menu.parts) for menu in excluded))
