import unittest
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage

from backend.agent.graph import EquipmentReviews, ExerciseNames, build_home_workout_graph
from backend.tools.common import failure, success


def workout_model() -> Mock:
    model = Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "search_exercises",
                "args": {"category_id": 9, "equipment_id": 3},
                "id": "search_workout",
            }
        ],
        usage_metadata={"input_tokens": 30, "output_tokens": 15, "total_tokens": 45},
    )
    return model


def goblet_squat() -> dict:
    return {
        "exercise_id": 203,
        "name_en": "Dumbbell Goblet Squat",
        "category": {"id": 9, "name": "Legs"},
        "equipment": [{"id": 3, "name": "Dumbbell"}],
        "description_en": "Hold a dumbbell in front of your chest and perform a squat.",
        "source_url": "https://wger.de/api/v2/exerciseinfo/203/",
    }


class HomeWorkoutGraphTests(unittest.TestCase):
    @patch("backend.agent.graph.invoke_tool")
    def test_search_detail_and_time_limits(self, invoke):
        model = workout_model()
        candidate = goblet_squat()
        invoke.side_effect = [
            success({"items": [{"exercise_id": 203}], "total_count": 1, "next_offset": None}),
            success(candidate),
        ]
        result = build_home_workout_graph(model).invoke(
            {"message": "덤벨만 있어. 20분 하체 운동을 추천해 줘."}
        )["result"]

        self.assertEqual(result["status"], "proposed")
        self.assertEqual(
            result["stages"], ["analyze", "plan", "execute_tools", "validate", "respond"]
        )
        self.assertEqual(
            [call["name"] for call in result["tool_calls"]],
            ["search_exercises", "get_exercise_details"],
        )
        self.assertEqual(result["tool_calls"][1]["arguments"], {"exercise_id": 203})
        self.assertEqual(result["conditions"]["available_minutes"], 20)
        plan = result["plan"]
        item = plan["checklist"][0]
        self.assertEqual(item["exercise_id"], 203)
        calculated = (
            plan["warmup_seconds"]
            + item["sets"] * (item["work_seconds"] + item["rest_seconds"])
            + plan["cooldown_seconds"]
        )
        self.assertEqual(plan["total_seconds"], calculated)
        self.assertLessEqual(plan["total_seconds"], 20 * 60)
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["token_usage"]["total_tokens"], 45)

    @patch("backend.agent.graph.invoke_tool")
    def test_uses_saved_gear_and_builds_a_thirty_minute_routine_with_korean_names(self, invoke):
        model = workout_model()
        model.with_structured_output.return_value.invoke.return_value = {"parsed": ExerciseNames(names=[
            {"exercise_id": 304, "name": "매트 브리지"}, {"exercise_id": 311, "name": "밴드 스쿼트"},
        ])}
        candidates = {
            203: goblet_squat(),
            304: {**goblet_squat(), "exercise_id": 304, "name_en": "Mat Bridge", "equipment": [{"id": 4}], "description_en": "Lie on a mat and lift your hips."},
            307: {**goblet_squat(), "exercise_id": 307, "name_en": "Barbell Squat", "equipment": [{"id": 1}], "description_en": "Use a barbell."},
            311: {**goblet_squat(), "exercise_id": 311, "name_en": "Band Squat", "equipment": [{"id": 11}], "description_en": "Stand on a resistance band."},
        }
        ids = {3: 203, 4: 304, 7: 307, 11: 311}
        invoke.side_effect = lambda tool, args, **kwargs: (
            success({"items": [{"exercise_id": ids[args["equipment_id"]]}]}) if tool.name == "search_exercises"
            else success(candidates[args["exercise_id"]])
        )
        result = build_home_workout_graph(model).invoke({
            "message": "하체 운동으로 짜줘",
            "context": {"equipment_ids": [3, 4, 7, 11], "available_minutes": 30, "level": "intermediate"},
        })["result"]
        plan = result["plan"]
        self.assertEqual([item["name"] for item in plan["checklist"]], ["덤벨 고블릿 스쿼트", "매트 브리지", "밴드 스쿼트"])
        self.assertEqual(plan["total_seconds"], 30 * 60)
        self.assertIn("덤벨", plan["rationale"])
        self.assertIn("밴드", plan["rationale"])
        self.assertNotIn("바벨", plan["rationale"])

    @patch("backend.agent.graph.invoke_tool")
    def test_weekly_batch_collects_more_unique_candidates_from_subsequent_pages(self, invoke):
        def exercise_tool(tool, arguments, *, deadline):
            if tool.name == "search_exercises":
                offset = arguments["offset"]
                return success({
                    "items": [{"exercise_id": number} for number in range(offset + 1, offset + 6)],
                    "next_offset": offset + 5,
                })
            return success({**goblet_squat(), "exercise_id": arguments["exercise_id"]})

        invoke.side_effect = exercise_tool
        result = build_home_workout_graph(workout_model()).invoke({
            "message": "다음 주 월·수·금 하체 운동",
            "context": {"weekly_routine_count": 3, "available_minutes": 30, "equipment_ids": [3]},
        })["result"]
        pages = [call["arguments"]["offset"] for call in result["tool_calls"] if call["name"] == "search_exercises"]
        self.assertEqual(pages, [0, 5, 10])
        self.assertEqual(len({item["exercise_id"] for item in result["verified_candidates"]}), 12)

    @patch("backend.agent.graph.invoke_tool")
    def test_missing_duration_asks_before_external_tool_call(self, invoke):
        result = build_home_workout_graph(workout_model()).invoke(
            {"message": "덤벨만 있어. 하체 운동을 추천해 줘."}
        )["result"]
        self.assertEqual(result["status"], "needs_clarification")
        self.assertIn("운동할 수 있는 시간", result["message"])
        self.assertIsNone(result["plan"])
        invoke.assert_not_called()

    @patch("backend.agent.graph.invoke_tool")
    def test_greeting_takes_no_tool_path(self, invoke):
        model = workout_model()
        model.bind_tools.return_value.invoke.return_value = AIMessage(content="안녕하세요!")
        result = build_home_workout_graph(model).invoke({"message": "안녕"})["result"]
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["stages"], ["analyze", "plan", "respond"])
        self.assertEqual(result["tool_calls"], [])
        invoke.assert_not_called()

    @patch("backend.agent.graph.invoke_tool")
    def test_gear_filter_cannot_include_excluded_profile_gear(self, invoke):
        invoke.return_value = success({"items": []})
        result = build_home_workout_graph(workout_model()).invoke({
            "message": "덤벨은 빼고 20분 하체 운동으로 짜줘",
            "context": {"equipment_ids": [3, 11]},
        })["result"]
        self.assertEqual(result["conditions"]["equipment_id"], 11)
        self.assertEqual(result["conditions"]["owned"], ["resistance_band"])
        self.assertEqual(result["tool_calls"][0]["arguments"]["equipment_id"], 11)
        self.assertTrue(any("덤벨에서 밴드로" in notice for notice in result["search_adjustments"]))

    @patch("backend.agent.graph.invoke_tool")
    def test_gear_substitution_stays_conditional(self, invoke):
        model = workout_model()
        candidate = goblet_squat()
        candidate["description_en"] = "Sit on a bench with back support. Hold a dumbbell."
        invoke.side_effect = [
            success({"items": [{"exercise_id": 203}], "total_count": 1, "next_offset": None}),
            success(candidate),
        ]
        reviews = EquipmentReviews.model_validate(
            {
                "reviews": [
                    {
                        "exercise_id": 203,
                        "status": "conditional",
                        "required_equipment": ["dumbbell", "chair"],
                        "evidence": "Sit on a bench with back support.",
                        "reason": "등을 지지할 수 있는 의자인지 확인해야 해요.",
                    }
                ]
            }
        )
        model.with_structured_output.return_value.invoke.return_value = {"parsed": reviews}
        result = build_home_workout_graph(model).invoke(
            {"message": "덤벨과 의자가 있어. 20분 하체 운동을 추천해 줘."}
        )["result"]

        self.assertEqual(result["model_calls"], 2)
        self.assertEqual(result["decisions"][0]["status"], "conditional")
        self.assertIsNone(result["plan"])

    @patch("backend.agent.graph.invoke_tool")
    def test_stored_chair_searches_bench_only_if_verified_candidates_are_missing(self, invoke):
        request = {"message": "20분 하체 운동", "context": {"equipment_ids": [3, 13]}}
        invoke.side_effect = [success({"items": [{"exercise_id": 203}]}), success(goblet_squat())]
        result = build_home_workout_graph(workout_model()).invoke(request)["result"]
        self.assertEqual(result["status"], "proposed")
        self.assertEqual([call["arguments"]["equipment_id"] for call in result["tool_calls"]
                          if call["name"] == "search_exercises"], [3])

        seated = {**goblet_squat(), "description_en": "Take a seat at one end of the bench. Lift a dumbbell."}
        unsupported = {**seated, "exercise_id": 204, "description_en": seated["description_en"] + " Use the backrest."}
        invoke.side_effect = [
            success({"items": []}),
            success({"items": [{"exercise_id": 203}, {"exercise_id": 204}]}),
            success(seated),
            success(unsupported),
        ]
        model = workout_model()
        model.with_structured_output.return_value.invoke.return_value = {
            "parsed": EquipmentReviews.model_validate({"reviews": [{
                "exercise_id": exercise_id, "status": "confirmed", "required_equipment": ["dumbbell", "chair"],
                "evidence": "Take a seat at one end of the bench.",
                "reason": "벤치는 앉는 데만 쓰여요.", "bench_use": "seat_only",
            } for exercise_id in (203, 204)]}),
        }
        result = build_home_workout_graph(model).invoke(request)["result"]
        self.assertEqual(result["status"], "proposed")
        self.assertEqual(result["replans"][0]["search_arguments"][0]["equipment_id"], 8)
        item, = result["plan"]["checklist"]
        self.assertEqual(item["exercise_id"], 203)
        self.assertIn("의자", item["instruction"])
        self.assertEqual(result["decisions"][1]["status"], "excluded")

    @patch("backend.agent.graph.invoke_tool")
    def test_model_orders_verified_exercises_within_time_and_history_rules(self, invoke):
        squat = goblet_squat()
        stretch = {**squat, "exercise_id": 204, "name_en": "Seated Leg Stretch"}
        model = workout_model()
        model.with_structured_output.return_value.invoke.return_value = {
            "parsed": ExerciseNames(names=[{"exercise_id": 204, "name": "하체 스트레칭"}],
                                    preferred_ids=[9999, 203, 204]),
        }
        request = {"message": "하체 근력 운동 8분", "context": {"equipment_ids": [3]}}
        for penalties, chosen in (({}, 203), ({203: 15}, 204)):
            with self.subTest(penalties=penalties):
                request["context"]["exercise_penalties"] = penalties
                invoke.side_effect = [success({"items": [{"exercise_id": 204}, {"exercise_id": 203}]}),
                                      success(stretch), success(squat)]
                result = build_home_workout_graph(model).invoke(request)["result"]
                self.assertEqual([item["exercise_id"] for item in result["plan"]["checklist"]], [chosen])
                self.assertLessEqual(result["plan"]["total_seconds"], 480)

    @patch("backend.agent.graph.invoke_tool")
    def test_weekly_strength_assembles_roles_and_only_retries_missing_pull(self, invoke):
        model = workout_model()
        model.bind_tools.return_value.invoke.return_value = AIMessage(content="", tool_calls=[{
            "name": "StrengthProgram", "id": "program",
            "args": {"days": [
                {"day_index": 0, "roles": ["squat", "push", "pull", "core"]},
                {"day_index": 1, "roles": ["hinge", "push", "pull", "core"]},
            ], "anchor_role": "pull"},
        }])
        model.with_structured_output.return_value.invoke.return_value = {
            "parsed": ExerciseNames(names=[], days=[
                {"day_index": 0, "exercise_ids": [999, 203, 5, 8]},
                {"day_index": 1, "exercise_ids": [204, 998, 8, 4]},
            ]),
        }
        records = [
            goblet_squat(),
            {"exercise_id": 204, "name_en": "Dumbbell Romanian Deadlift", "category": {"id": 9},
             "equipment": [{"id": 3}], "description_en": "Hold a dumbbell and bend at the hips."},
            {"exercise_id": 5, "name_en": "Push-Up", "category": {"id": 11},
             "equipment": [{"id": 7}], "description_en": "Bend your arms and lower your chest to the floor."},
            {"exercise_id": 6, "name_en": "Wide Push-Up", "category": {"id": 11},
             "equipment": [{"id": 7}], "description_en": "Bend your arms and lower your chest to the floor."},
            {"exercise_id": 4, "name_en": "Front Plank", "category": {"id": 10},
             "equipment": [{"id": 7}], "description_en": "Hold the position on your forearms."},
            {"exercise_id": 7, "name_en": "Side Plank", "category": {"id": 10},
             "equipment": [{"id": 7}], "description_en": "Hold the position on one forearm."},
            {"exercise_id": 8, "name_en": "Seated Band Row", "category": {"id": 12},
             "equipment": [{"id": 11}], "description_en": "Pull a resistance band while seated on the floor."},
            {"exercise_id": 999, "name_en": "Exercise Band Dorsiflexion", "category": {"id": 9},
             "equipment": [{"id": 11}], "description_en": "Use a resistance band to move your ankle."},
            {"exercise_id": 998, "name_en": "No push-up burpees", "category": {"id": 11},
             "equipment": [{"id": 7}], "description_en": "Jump back into a high plank. Jump your feet forward."},
        ]
        known = {item["name_en"]: item["exercise_id"] for item in records}
        by_id = {item["exercise_id"]: {**item, "source_url": None} for item in records}

        def serve(tool, args, **_):
            if tool.name == "get_exercise_details":
                return success(by_id[args["exercise_id"]])
            if args["query"] == "Bent Over Dumbbell Rows (Two Arms)":
                return success({"items": [{"exercise_id": 999}]})
            if args["query"] == "Push-Up":
                return success({"items": [{"exercise_id": 998, "name_en": "No push-up burpees"},
                                           {"exercise_id": 5, "name_en": "Push-Up"}]})
            return success({"items": [{"exercise_id": known[args["query"]]}]})

        invoke.side_effect = serve
        result = build_home_workout_graph(model).invoke({
            "message": "오늘과 일요일은 근력운동 30분",
            "context": {"equipment_ids": [7, 3, 11, 13], "weekly_routine_count": 2,
                        "weekly_dates": ["2026-11-20", "2026-11-22"], "level": "intermediate"},
        })["result"]
        self.assertEqual(result["model_calls"], 2)
        retry, = result["replans"]
        self.assertEqual([item["query"] for item in retry["search_arguments"]], ["Seated Band Row"])
        first, second = result["strength_plans"]
        self.assertEqual([item["exercise_id"] for item in first["checklist"]], [203, 5, 8, 4])
        self.assertEqual([item["exercise_id"] for item in second["checklist"]], [204, 6, 8, 7])
        self.assertIn("앉아서 밴드 로우", second["rationale"])
        self.assertTrue(all(plan["total_seconds"] <= 1800 and not plan["missing_roles"] for plan in (first, second)))

        def no_pull(tool, args, **options):
            if tool.name == "search_exercises" and args.get("query") == "Seated Band Row":
                return success({"items": []})
            return serve(tool, args, **options)

        invoke.side_effect = no_pull
        partial = build_home_workout_graph(model).invoke({
            "message": "오늘과 일요일은 근력운동 30분",
            "context": {"equipment_ids": [7, 3, 11, 13], "weekly_routine_count": 2},
        })["result"]
        self.assertEqual(len(partial["replans"]), 1)
        self.assertEqual([plan["missing_roles"] for plan in partial["strength_plans"]], [["pull"], ["pull"]])
        self.assertTrue(all("당기기" in plan["rationale"] for plan in partial["strength_plans"]))

    @patch("backend.agent.graph.invoke_tool")
    def test_tool_timeout_retries_only_once(self, invoke):
        invoke.return_value = failure("TIMEOUT", "외부 서비스 응답이 지연됐어요.")
        result = build_home_workout_graph(workout_model()).invoke(
            {"message": "덤벨만 있어. 20분 하체 운동을 추천해 줘."}
        )["result"]
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(invoke.call_count, 2)
        self.assertEqual(
            [call["error_code"] for call in result["tool_calls"]],
            ["TIMEOUT", "TIMEOUT"],
        )
