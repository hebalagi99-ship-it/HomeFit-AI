import json
import sqlite3
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage

from backend.agent.chat import ChatService
from backend.agent.graph import build_home_workout_graph
from backend.db import HomeFitDB, RecordConflict, RecordNotFound
from backend.domain.plans import PlanDraft, PlanPatch
from backend.tools.common import success


WEDNESDAY = "2026-11-18"
THURSDAY = "2026-11-19"
WEEK_START = date(2026, 11, 16)
EQUIPMENT = {"category_id": 9, "equipment_id": 3, "owned": ["dumbbell"], "declared_equipment_ids": [3]}


def draft(day=WEDNESDAY, start="18:00:00", *, duration=1800):
    return PlanDraft(
        title="덤벨 하체 운동",
        kind="home",
        start_at=f"{day}T{start}+09:00",
        duration_seconds=duration,
        details={"conditions": {"available_minutes": 30, **EQUIPMENT}},
        checklist=[{"name": "Dumbbell Goblet Squat"}],
    )


class StorageTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = HomeFitDB(Path(directory.name) / "test.sqlite3")
        self.db.initialize()

    def completed_plan(self, proposal):
        saved = self.db.save_plan("local", proposal)["plan"]
        item_id = saved["checklist"][0]["id"]
        return self.db.update_plan("local", saved["id"], PlanPatch(completed={item_id: True}))["plan"]

    def fake_home(self, arguments):
        model = Mock()
        model.bind_tools.return_value.invoke.return_value = AIMessage(
            content="",
            tool_calls=[{"name": "search_exercises", "args": arguments, "id": "search"}],
        )
        graph = build_home_workout_graph(model)

        def call_home(message, *, context):
            return graph.invoke({"message": message, "context": context})["result"]

        def call_tool(tool, arguments, **_):
            if tool.name == "search_exercises":
                return success({"items": [{"exercise_id": 203}], "total_count": 1})
            return success(
                {
                    "exercise_id": 203,
                    "name_en": "Dumbbell Goblet Squat",
                    "category": {"id": 9},
                    "equipment": [{"id": 3}],
                    "description_en": "Hold a dumbbell and squat.",
                    "source_url": "https://wger.de/api/v2/exerciseinfo/203/",
                }
            )

        home_patch = patch("backend.agent.chat.run_home_workout", side_effect=call_home)
        tool_patch = patch("backend.agent.graph.invoke_tool", side_effect=call_tool)
        self.addCleanup(home_patch.stop)
        self.addCleanup(tool_patch.stop)
        home_patch.start()
        return tool_patch.start()

    def test_plan_crud_reports_overlaps_and_keeps_creation_time(self):
        first = self.db.save_plan("local", draft())["plan"]
        second = self.db.save_plan("local", draft(start="18:25:00"))
        self.assertEqual([row["id"] for row in second["overlaps"]], [first["id"]])
        moved = self.db.update_plan(
            "local", second["plan"]["id"], PlanPatch(title="저녁 운동", start_at=f"{WEDNESDAY}T18:30")
        )
        self.assertEqual(moved["overlaps"], [])
        self.assertEqual(moved["plan"]["created_at"], second["plan"]["created_at"])
        self.assertEqual(moved["plan"]["title"], "저녁 운동")
        self.db.delete_plan("local", first["id"])
        self.assertEqual(len(self.db.list_plans("local", WEEK_START, date.fromisoformat(THURSDAY))), 1)
        with self.assertRaises(RecordNotFound):
            self.db.get_plan("local", first["id"])

    def test_wednesday_replan_changes_only_duration_until_applied_and_resets_one_day(self):
        target = self.completed_plan(draft())
        other_day = self.completed_plan(draft(day=THURSDAY))
        tools = self.fake_home({"category_id": 11, "equipment_id": 1})
        chat = ChatService(self.db)

        response = chat.run("local", "training", "수요일만 15분으로 바꿔줘", week_start=WEEK_START)

        self.assertEqual(response["status"], "proposed")
        self.assertEqual(response["changed_conditions"], {"available_minutes": 15})
        self.assertEqual(response["model_calls"], 0)
        self.assertEqual(tools.call_args_list[0].args[1]["category_id"], 9)
        self.assertEqual(tools.call_args_list[0].args[1]["equipment_id"], 3)
        self.assertEqual(self.db.get_plan("local", target["id"]), target)
        same_day = self.completed_plan(draft(start="20:00:00"))

        applied = self.db.apply_proposal("local", "training", response["execution_id"])["plan"]
        self.assertEqual(applied["id"], target["id"])
        self.assertEqual(applied["start_at"], target["start_at"])
        self.assertLessEqual(applied["duration_seconds"], 15 * 60)
        self.assertFalse(applied["checklist"][0]["completed"])
        self.assertFalse(self.db.get_plan("local", same_day["id"])["checklist"][0]["completed"])
        self.assertEqual(self.db.get_plan("local", other_day["id"]), other_day)

        self.db.update_plan("local", applied["id"], PlanPatch(completed={applied["checklist"][0]["id"]: True}))
        retry = self.db.apply_proposal("local", "training", response["execution_id"])
        self.assertTrue(retry["plan"]["checklist"][0]["completed"])

    def test_stale_replan_does_not_replace_plan_or_reset_checks(self):
        target = self.completed_plan(draft())
        self.fake_home({"category_id": 9, "equipment_id": 3})
        response = ChatService(self.db).run("local", "stale", "15분으로 줄여줘", target_plan_id=target["id"])
        updated = self.db.update_plan("local", target["id"], PlanPatch(title="수정한 일정"))["plan"]
        with self.assertRaises(RecordConflict):
            self.db.apply_proposal("local", "stale", response["execution_id"])
        self.assertEqual(self.db.get_plan("local", target["id"]), updated)

    def test_memory_and_profile_persist_when_logs_are_deleted(self):
        tools = self.fake_home({"category_id": 9})
        chat = ChatService(self.db)
        first = chat.run("local", "training", "덤벨만 있어. 20분 하체 운동을 추천해 줘.")
        self.assertEqual(first["status"], "proposed")
        self.assertEqual(self.db.get_profile("local")["equipment_ids"], [3])
        self.assertEqual(self.db.list_plans("local", WEEK_START, date.fromisoformat(THURSDAY)), [])

        logs = self.db.get_logs("local", "training")
        self.assertEqual(self.db.list_log_sessions("local")[0]["event_count"], len(logs))
        self.assertEqual([row["sequence"] for row in logs], list(range(1, len(logs) + 1)))
        self.assertEqual(logs[0]["event_type"], "NODE_STARTED")
        self.assertEqual(logs[-1]["event_type"], "NODE_FINISHED")
        decision = next(row for row in logs if row["event_type"] == "DECISION_MADE")
        self.assertEqual(decision["data"]["by"], "llm")
        self.assertTrue(decision["data"]["reason"])
        results = [row for row in logs if row["event_type"] == "TOOL_RESULT"]
        self.assertEqual([row["tool"] for row in results], ["search_exercises", "get_exercise_details"])
        self.assertTrue(all(row["elapsed_ms"] >= 0 for row in results))
        self.assertNotIn("Hold a dumbbell", json.dumps(logs))

        self.db.delete_logs("local", "training")
        self.assertEqual(self.db.get_logs("local", "training"), [])
        reopened = HomeFitDB(self.db.path)
        second = ChatService(reopened, logging_enabled=False).run("local", "training", "15분으로 줄여줘")
        self.assertEqual(second["changed_conditions"], {"available_minutes": 15})
        self.assertEqual(second["conditions"]["equipment_id"], 3)
        self.assertEqual(tools.call_args_list[-2].args[1]["category_id"], 9)
        context, _ = reopened.open_session("local", "training")
        self.assertEqual(context["last_request"], "15분으로 줄여줘")
        self.assertIn("덤벨 고블릿 스쿼트", context["last_response"])
        self.assertEqual(reopened.list_log_sessions("local"), [])

    def test_log_database_failure_does_not_block_chat_or_proposal(self):
        self.db.update_profile("local", {"equipment_ids": [3]})
        self.fake_home({"category_id": 9, "equipment_id": 3})
        with patch.object(self.db, "append_logs", side_effect=sqlite3.OperationalError("write failed")):
            with self.assertLogs("backend.agent.logging_agent", level="WARNING"):
                response = ChatService(self.db).run("local", "training", "20분 하체 운동")
        self.assertEqual(response["status"], "proposed")
        self.assertEqual(self.db.get_logs("local", "training"), [])
        applied = self.db.apply_proposal(
            "local", "training", response["execution_id"], start_at=draft().start_at
        )
        self.assertEqual(applied["plan"]["kind"], "home")

    def test_model_cannot_supply_missing_equipment_and_followup_keeps_request(self):
        tools = self.fake_home({"category_id": 9, "equipment_id": 3})
        chat = ChatService(self.db)
        first = chat.run("local", "training", "20분 하체 운동을 추천해줘", default_date=date.fromisoformat(WEDNESDAY))
        self.assertEqual(first["status"], "needs_clarification")
        self.assertIn("보유 장비", first["message"])
        tools.assert_not_called()
        self.assertNotIn("equipment_ids", self.db.get_profile("local"))
        second = chat.run("local", "training", "덤벨 있어")
        self.assertEqual(second["status"], "proposed")
        self.assertEqual(second["conditions"]["available_minutes"], 20)
        self.assertEqual(second["conditions"]["equipment_id"], 3)
        saved, = second["draft_plans"]
        self.assertEqual(saved["workout_date"], WEDNESDAY)

    @patch("backend.agent.running.invoke_tool")
    def test_weather_replan_is_logged_and_can_replace_saved_run(self, invoke):
        self.db.save_course(
            "local", "동네 왕복",
            {
                "start": {"latitude": 35.85, "longitude": 128.63},
                "turnaround": {"latitude": 35.86, "longitude": 128.62},
                "outward": {"distance_m": 1500},
                "returning": {"distance_m": 1500},
            },
        )
        conditions = {
            "pace": "6:00",
            "available_minutes": 20,
            "max_rain_probability_pct": 50,
            "allow_indoor": True,
            "indoor_equipment_id": 3,
            "weight_kg": 70,
        }
        target = self.completed_plan(
            PlanDraft(
                title="동네 러닝", kind="running", start_at=f"{WEDNESDAY}T18:00+09:00",
                duration_seconds=1080, details={"conditions": conditions}, checklist=[{"name": "러닝"}],
            )
        )
        invoke.side_effect = [
            success(
                {"coverage_complete": True, "hourly": [{
                    "at": f"{WEDNESDAY}T19:00:00+09:00",
                    "precipitation_start_at": f"{WEDNESDAY}T18:00:00+09:00",
                    "precipitation_probability_pct": 80,
                }]}
            ),
            success({"items": [{"exercise_id": 203}]}),
            success(
                {
                    "exercise_id": 203, "name_en": "Dumbbell Goblet Squat",
                    "equipment": [{"id": 3}], "description_en": "Hold a dumbbell and squat.",
                    "source_url": "https://wger.de/api/v2/exerciseinfo/203/",
                }
            ),
        ]

        response = ChatService(self.db).run("local", "running", "이 일정 다시 확인해 줘", target_plan_id=target["id"])

        self.assertEqual(response["status"], "replanned")
        self.assertEqual(self.db.get_plan("local", target["id"])["kind"], "running")
        logs = self.db.get_logs("local", "running")
        self.assertTrue(any(row["event_type"] == "REPLAN_TRIGGERED" and row["stage"] == "replan" for row in logs))
        self.assertNotIn("weight_kg", json.dumps(logs))
        result = self.db.apply_proposal("local", "running", response["execution_id"])
        self.assertEqual(result["plan"]["id"], target["id"])
        self.assertEqual(result["plan"]["kind"], "home")
        self.assertEqual(result["plan"]["start_at"], target["start_at"])
        self.assertFalse(result["plan"]["checklist"][0]["completed"])
