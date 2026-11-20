from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.agent.chat import ChatService
from backend.agent.scheduling import ScheduleGroup, WeeklyExtraction
from backend.db import HomeFitDB
from backend.domain.schedule import parse_schedule


TODAY = date(2026, 11, 19)
COURSE = {
    "start": {"latitude": 35.85, "longitude": 128.63},
    "turnaround": {"latitude": 35.86, "longitude": 128.62},
    "outward": {"distance_m": 1000},
    "returning": {"distance_m": 1000},
}


class ScheduleParsingTests(unittest.TestCase):
    def test_extracts_start_deadline_preference_and_hard_limit(self):
        item, = parse_schedule(
            "다음 주 화요일 오후 6시에 40분 희망, 35분 안에 18시 30분까지 러닝 페이스 6:00",
            TODAY, kind="running",
        )
        self.assertEqual(item.date, date(2026, 11, 24))
        self.assertEqual(item.start_at.isoformat(), "2026-11-24T18:00:00+09:00")
        self.assertEqual(item.deadline_at.isoformat(), "2026-11-24T18:30:00+09:00")
        self.assertEqual((item.preferred_minutes, item.maximum_minutes, item.pace, item.limit_minutes()), (40, 35, "6:00", 30))

    def test_extracts_chosen_week_and_distinguishes_clock_minutes_from_duration(self):
        item, = parse_schedule(
            "선택한 주 월요일 오전 9시 30분에 25분 홈트", TODAY,
            kind="home", selected_week=date(2026, 11, 30),
        )
        self.assertEqual(item.start_at.isoformat(), "2026-11-30T09:30:00+09:00")
        self.assertEqual(item.preferred_minutes, 25)

    def test_ambiguous_clock_and_invalid_date_are_left_unset(self):
        clock, = parse_schedule("내일 9시 30분 러닝", TODAY, kind="running")
        invalid, = parse_schedule("2월 30일 오전 9시 러닝", TODAY, kind="running")
        self.assertEqual(clock.missing, ["시작 시각"])
        self.assertIsNone(clock.start_at)
        self.assertIn("운동 날짜", invalid.missing)

    def test_spoken_schedule_expressions_extract_clock_date_duration_and_pace(self):
        examples = [
            ("내일 아침 9시쯤 한 시간 반 러닝, 페이스는 6분 30초", "2026-11-20T09:00:00+09:00", 90, "6:30"),
            ("모레 저녁 일곱 시 반에 삼십 분 러닝, 킬로당 육 분", "2026-11-21T19:30:00+09:00", 30, "6:00"),
            ("글피 새벽 두 시에 반 시간 러닝, 6:05/km", "2026-11-22T02:00:00+09:00", 30, "6:05"),
            ("다다음 주 화요일 정오에 30분 러닝", "2026-12-01T12:00:00+09:00", 30, None),
            ("내일 자정부터 러닝", "2026-11-20T00:00:00+09:00", None, None),
            ("모레 밤 열 시에 삼십 분 뛰자, 페이스: 6분 반", "2026-11-21T22:00:00+09:00", 30, "6:30"),
        ]
        for message, start, duration, pace in examples:
            with self.subTest(message=message):
                item, = parse_schedule(message, TODAY, kind="running")
                self.assertEqual(item.missing, [])
                self.assertEqual(item.start_at.isoformat(), start)
                self.assertEqual((item.preferred_minutes, item.pace), (duration, pace))

    def test_spoken_deadline_and_ambiguous_midnight(self):
        item, = parse_schedule("내일 낮 한 시에 뛰어 저녁 여섯 시 전에 끝내고 사십 분 안으로", TODAY, kind="running")
        self.assertEqual(item.start_at.isoformat(), "2026-11-20T13:00:00+09:00")
        self.assertEqual(item.deadline_at.isoformat(), "2026-11-20T18:00:00+09:00")
        self.assertEqual(item.maximum_minutes, 40)
        ambiguous, = parse_schedule("내일 밤 12시로 잡아줘", TODAY, kind="running")
        self.assertEqual(ambiguous.missing, ["시작 시각"])


class ScheduleChatTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = HomeFitDB(Path(directory.name) / "schedule.sqlite3")
        self.db.initialize()
        self.db.save_course("local", "동네 코스", COURSE)

    @patch("backend.agent.chat.run_running_workout", return_value={"status": "weather_unknown", "message": "예보 확인 중"})
    def test_running_creates_a_draft_without_a_clock_and_accepts_a_spoken_followup(self, run):
        service = ChatService(self.db)
        first = service.run("local", "session", "다음 주 화요일 30분 러닝 페이스 6:00")
        self.assertEqual(first["status"], "running_draft")
        self.assertIsNone(first["proposal"]["start_at"])
        self.assertEqual(len(first["draft_plans"]), 1)
        run.assert_not_called()
        followup = service.run("local", "session", "오전 9시")
        self.assertEqual(followup["status"], "weather_unknown")
        self.assertEqual(run.call_args.args[0]["available_minutes"], 30)
        self.assertEqual(run.call_args.args[0]["pace"], "6:00")
        self.assertEqual(run.call_args.args[0]["start_at"], first["schedule_items"][0]["date"] + "T09:00:00+09:00")

    @patch("backend.agent.chat.run_running_workout", return_value={"status": "weather_unknown", "message": "예보 확인 중"})
    def test_running_only_asks_for_missing_date_and_preserves_both_clocks(self, run):
        service = ChatService(self.db)
        first = service.run("local", "session", "오전 9시에 오전 9시 25분 전까지 30분 러닝 페이스 6:00")
        self.assertEqual(first["schedule_items"][0]["missing"], ["운동 날짜"])
        run.assert_not_called()
        followup = service.run("local", "session", "내일")
        args = run.call_args.args[0]
        self.assertEqual(args["available_minutes"], 30)
        self.assertEqual(args["hard_limit_minutes"], 25)
        self.assertEqual(args["start_at"], followup["schedule_items"][0]["date"] + "T09:00:00+09:00")

    @patch("backend.agent.chat.run_running_workout", return_value={"status": "weather_unknown", "message": "예보 확인 중"})
    def test_spoken_start_then_pace_reuses_the_pending_weekday(self, run):
        service = ChatService(self.db)
        first = service.run("local", "session", "다음 주 화요일에 삼십 분 뛰자")
        day = first["schedule_items"][0]["date"]
        answer = service.run("local", "session", "러닝은 아침 9시로 잡아줘")
        self.assertEqual(answer["message"], "페이스를 알려 주세요.")
        self.assertEqual(answer["schedule_items"][0]["start_at"], day + "T09:00:00+09:00")
        run.assert_not_called()
        service.run("local", "session", "페이스는 6분 30초로")
        args = run.call_args.args[0]
        self.assertEqual((args["pace"], args["available_minutes"]), ("6:30", 30))
        self.assertEqual(args["start_at"], day + "T09:00:00+09:00")

    @patch("backend.agent.chat.run_running_workout", return_value={"status": "weather_unknown", "message": "예보 확인 중"})
    def test_natural_start_and_hard_deadline_reach_running_graph(self, run):
        service = ChatService(self.db)
        result = service.run(
            "local", "session", "다음 주 화요일 오후 6시에 18시 20분 전에 러닝 페이스 6:00",
            running_changes={"start_at": "2026-11-19T09:00:00+09:00", "available_minutes": 50},
        )
        args = run.call_args.args[0]
        self.assertEqual(args["start_at"], result["schedule_items"][0]["date"] + "T18:00:00+09:00")
        self.assertEqual(args["available_minutes"], 20)

    @patch("backend.agent.chat.run_home_workout", return_value={"status": "answered", "message": "운동 확인"})
    def test_home_keeps_the_original_workout_conditions_after_start_is_clarified(self, run):
        service = ChatService(self.db)
        request = "내일 9시 20분 홈트, 덤벨로 25분 하체 운동"
        first = service.run("local", "session", request)
        self.assertEqual(first["schedule_items"][0]["missing"], ["시작 시각"])
        run.assert_not_called()
        service.run("local", "session", "오전 9시 20분")
        self.assertEqual(run.call_args.args[0], request)
        self.assertEqual(run.call_args.kwargs["context"]["schedule_minutes"], 25)

    @patch("backend.agent.scheduling.create_gms_model")
    @patch("backend.agent.chat.run_running_workout")
    @patch("backend.agent.chat.run_home_workout", return_value={
        "status": "proposed", "message": "운동 초안을 만들었어요.", "model_calls": 1,
        "plan": {"total_seconds": 435, "warmup_seconds": 180, "cooldown_seconds": 120,
                 "checklist": [{"exercise_id": 7, "name": "맨몸 스쿼트"}]},
    })
    def test_weekly_request_shares_one_home_result_but_waits_for_tuesday_start(self, home, running, factory):
        self.db.update_profile("local", {"equipment_ids": [7]})
        parser = factory.return_value.with_structured_output.return_value
        parser.invoke.return_value = WeeklyExtraction(groups=[
            ScheduleGroup(original="다음 주 월·수·금은 근력", kind="home"),
            ScheduleGroup(original="화요일은 러닝", kind="running"),
        ])
        result = ChatService(self.db).run("local", "session", "다음 주 월·수·금은 근력, 화요일은 러닝으로 짜줘")
        self.assertEqual(result["status"], "weekly_proposed")
        self.assertEqual([item["kind"] for item in result["schedule_items"]], ["home", "running", "home", "home"])
        self.assertIn("페이스", result["weekly_items"][1]["message"])
        self.assertEqual([item["proposal"] is not None for item in result["weekly_items"]], [True, False, True, True])
        self.assertEqual(result["model_calls"], 2)
        home.assert_called_once()
        self.assertEqual(home.call_args.kwargs["context"]["available_minutes"], 20)
        self.assertEqual(home.call_args.kwargs["context"]["equipment_id"], 7)
        decisions = [event["data"] for event in self.db.get_logs("local", "session") if event["event_type"] == "DECISION_MADE"]
        grouping, dates = decisions
        self.assertEqual((grouping["by"], grouping["decision"]), ("llm", "weekly_schedule_grouping"))
        self.assertEqual(grouping["groups"], [{"kind": "home", "keyword": "근력"}, {"kind": "running", "keyword": "러닝"}])
        self.assertTrue(grouping["reason"])
        self.assertEqual(dates["by"], "rules")
        parser.invoke.assert_called_once()
        running.assert_not_called()
