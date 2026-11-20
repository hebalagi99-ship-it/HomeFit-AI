import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from backend.agent.running import resolve_running_course, run_running_workout
from backend.tools.common import invoke_tool, success
from backend.tools.kakao import get_walking_route, search_places
from backend.tools.weather import SEOUL


START = {"latitude": 35.85817, "longitude": 128.63064}
TURNAROUND = {"latitude": 35.85963, "longitude": 128.62640}
START_AT = "2026-11-21T09:30:00+09:00"


def running_request(**overrides):
    return {
        "course": {
            "start": START,
            "turnaround": TURNAROUND,
            "outward": {"distance_m": 1400},
            "returning": {"distance_m": 1600},
        },
        "pace": "6:00",
        "start_at": START_AT,
        "available_minutes": 20,
        "weight_kg": 70,
        "max_rain_probability_pct": 50,
        "allow_indoor": True,
        "indoor_equipment_id": 3,
        **overrides,
    }


def forecast(probability):
    return success(
        {
            "coverage_complete": True,
            "hourly": [
                {
                    "at": "2026-11-21T09:00:00+09:00",
                    "precipitation_start_at": "2026-11-21T08:00:00+09:00",
                    "precipitation_probability_pct": 99,
                },
                {
                    "at": "2026-11-21T10:00:00+09:00",
                    "precipitation_start_at": "2026-11-21T09:00:00+09:00",
                    "precipitation_probability_pct": probability,
                },
            ],
        }
    )


def exercise_search(*exercise_ids, next_offset=None):
    return success(
        {
            "items": [{"exercise_id": exercise_id} for exercise_id in exercise_ids],
            "next_offset": next_offset,
        }
    )


class RunningGraphTests(unittest.TestCase):
    @patch("backend.agent.running.invoke_tool")
    def test_course_fetches_both_directions(self, invoke):
        invoke.side_effect = [success({"distance_m": 1400}), success({"distance_m": 1600})]

        course = resolve_running_course(START, TURNAROUND)["data"]

        self.assertEqual(course["outward"]["distance_m"], 1400)
        self.assertEqual(course["returning"]["distance_m"], 1600)
        self.assertEqual(
            [call.args[1] for call in invoke.call_args_list],
            [{"start": START, "end": TURNAROUND}, {"start": TURNAROUND, "end": START}],
        )

    @patch("backend.agent.running.invoke_tool")
    def test_existing_course_and_weather_inside_limit_produce_estimate(self, invoke):
        invoke.return_value = forecast(50)

        result = run_running_workout(running_request())

        self.assertEqual(result["status"], "proposed")
        self.assertEqual(result["weather_condition"], "met")
        self.assertEqual(result["estimate"]["distance_m"], 3000)
        self.assertEqual(result["estimate"]["expected_moving_seconds"], 1080)
        self.assertEqual(result["estimate"]["estimated_active_kcal"], 174.3)
        self.assertEqual(result["model_calls"], 0)
        invoke.assert_called_once()
        tool, inputs = invoke.call_args.args
        self.assertEqual(tool.name, "get_weather")
        self.assertEqual(inputs, {**START, "start_at": "2026-11-21T00:00:00+09:00", "end_at": "2026-11-21T10:48:00+09:00"})

    @patch("backend.agent.running.invoke_tool")
    def test_high_rain_replans_for_the_same_start_and_time_budget(self, invoke):
        invoke.side_effect = [
            forecast(80),
            exercise_search(203),
            success(
                {
                    "exercise_id": 203,
                    "name_en": "Dumbbell Goblet Squat",
                    "equipment": [{"id": 3, "name": "Dumbbell"}],
                    "description_en": "Hold a dumbbell and perform a squat.",
                    "source_url": "https://wger.de/api/v2/exerciseinfo/203/",
                }
            ),
        ]

        result = run_running_workout(running_request())

        self.assertEqual(result["status"], "replanned")
        self.assertEqual(result["weather_condition"], "exceeded")
        self.assertEqual(result["alternative"]["start_at"], START_AT)
        self.assertEqual(result["alternative"]["available_minutes"], 20)
        self.assertLessEqual(result["alternative"]["total_seconds"], 20 * 60)
        self.assertEqual(
            [call["name"] for call in result["tool_calls"]],
            ["get_weather", "search_exercises", "get_exercise_details"],
        )

    @patch("backend.agent.running.invoke_tool")
    def test_replanning_stops_after_three_attempts_and_reuses_decisions(self, invoke):
        unverified_exercise = success({"equipment": None})
        invoke.side_effect = [
            forecast(80),
            exercise_search(1, 1),
            unverified_exercise,
            exercise_search(1, 2, next_offset=5),
            unverified_exercise,
            exercise_search(1, 2, 3, next_offset=10),
            unverified_exercise,
        ]

        result = run_running_workout(running_request())

        self.assertEqual(result["status"], "unavailable")
        self.assertEqual([entry["exercise_ids"] for entry in result["replans"]], [[1], [2], [3]])
        self.assertEqual(result["replans"][-1]["search_arguments"]["offset"], 5)
        self.assertNotIn("category_id", result["replans"][1]["search_arguments"])
        self.assertTrue(any("부위 제한" in notice for notice in result["search_adjustments"]))
        self.assertEqual(sum(call["name"] == "get_weather" for call in result["tool_calls"]), 1)
        self.assertEqual(invoke.call_count, 7)

    @patch("backend.agent.running.invoke_tool")
    def test_missing_rain_data_does_not_trigger_replanning(self, invoke):
        invoke.return_value = forecast(None)

        result = run_running_workout(running_request())

        self.assertEqual(result["status"], "weather_unknown")
        self.assertEqual(result["replans"], [])
        invoke.assert_called_once()

    @patch("backend.agent.running.invoke_tool")
    def test_time_overrun_requires_replanning_even_without_weather(self, invoke):
        result = run_running_workout(
            running_request(available_minutes=15, hard_limit_minutes=15, allow_indoor=False, weight_kg=None)
        )

        self.assertEqual(result["status"], "replan_required")
        self.assertEqual(result["estimate"]["over_limit_seconds"], 180)
        self.assertIsNone(result["estimate"]["estimated_active_kcal"])
        invoke.assert_not_called()

    @patch("backend.agent.running.invoke_tool")
    def test_rain_only_indoor_alternative_does_not_run_after_time_overrun(self, invoke):
        result = run_running_workout(running_request(
            available_minutes=15, hard_limit_minutes=15, allow_indoor=True, indoor_if_rain=True,
        ))
        self.assertEqual(result["status"], "replan_required")
        self.assertIsNone(result["alternative"])
        invoke.assert_not_called()


@patch("backend.tools.kakao._kakao_headers", return_value={"Authorization": "KakaoAK mocked"})
class KakaoToolsTests(unittest.TestCase):
    @patch("backend.tools.kakao.get_json")
    def test_place_search_maps_coordinates_and_address(self, get_json, _headers):
        get_json.return_value = success(
            {
                "meta": {"total_count": 1},
                "documents": [
                    {
                        "id": "1",
                        "place_name": "수성구청",
                        "address_name": "대구 수성구",
                        "road_address_name": "",
                        "x": str(START["longitude"]),
                        "y": str(START["latitude"]),
                    }
                ],
            }
        )

        result = invoke_tool(search_places, {"query": "수성구청", "region": "대구"})

        self.assertTrue(result["ok"], result)
        place = result["data"]["items"][0]
        self.assertEqual((place["latitude"], place["longitude"]), tuple(START.values()))
        self.assertEqual(place["address"], "대구 수성구")
        self.assertEqual(get_json.call_args.kwargs["params"]["query"], "대구 수성구청")

    @patch("backend.tools.kakao.get_json")
    def test_route_uses_longitude_for_x_and_handles_no_route(self, get_json, _headers):
        get_json.side_effect = [
            success(
                {
                    "status": "OK",
                    "route": {
                        "properties": {"totalDistance": 1400, "totalTime": 1000},
                        "legs": [{"steps": [{"properties": {"guidance": "직진"}}]}],
                    },
                }
            ),
            success({"status": "ROUTE_RESULT_NOT_FOUND"}),
        ]
        arguments = {"start": START, "end": TURNAROUND}

        result = invoke_tool(get_walking_route, arguments)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["distance_m"], 1400)
        self.assertEqual(result["data"]["guidance"], ["직진"])
        self.assertEqual(
            get_json.call_args.kwargs["params"],
            {
                "start_x": START["longitude"],
                "start_y": START["latitude"],
                "end_x": TURNAROUND["longitude"],
                "end_y": TURNAROUND["latitude"],
            },
        )
        self.assertEqual(invoke_tool(get_walking_route, arguments)["error"]["code"], "NO_ROUTE")

    @patch("backend.tools.kakao.get_json")
    def test_route_passes_search_options_and_keeps_provider_geometry(self, get_json, _headers):
        waypoint = {"latitude": 35.8588, "longitude": 128.6284}
        start_xy = [START["longitude"], START["latitude"]]
        via_xy = [waypoint["longitude"], waypoint["latitude"]]
        end_xy = [TURNAROUND["longitude"], TURNAROUND["latitude"]]
        get_json.side_effect = [
            success({
                "status": "OK",
                "route": {
                    "properties": {"totalDistance": 1400},
                    "legs": [{"steps": [
                        {"path": {"points": [start_xy, via_xy]}},
                        {"path": {"points": [via_xy, [181, 0], end_xy]}},
                    ]}],
                },
            }),
            success({"status": "OK", "route": {"properties": {"totalDistance": 0}}}),
        ]
        arguments = {"start": START, "end": TURNAROUND, "waypoint": waypoint, "route_mode": "SHORTEST"}

        result = invoke_tool(get_walking_route, arguments)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["path_points"], [tuple(start_xy), tuple(via_xy), tuple(end_xy)])
        params = get_json.call_args.kwargs["params"]
        self.assertEqual(params["via_x"], str(waypoint["longitude"]))
        self.assertEqual(params["via_y"], str(waypoint["latitude"]))
        self.assertEqual(params["route_mode"], "SHORTEST")
        self.assertEqual(invoke_tool(get_walking_route, arguments)["error"]["code"], "NO_ROUTE")


@unittest.skipUnless(os.environ.get("HOMEFIT_LIVE_RUNNING") == "1", "실제 러닝 API 검증은 선택 실행")
class LiveRunningTests(unittest.TestCase):
    def test_kakao_round_trip_and_open_meteo_forecast(self):
        points = []
        for query, name in (("수성구청", "수성구청"), ("범어역", "범어역 대구2호선")):
            result = invoke_tool(search_places, {"query": query, "region": "대구"})
            self.assertTrue(result["ok"], result)
            matches = [place for place in result["data"]["items"] if place["name"] == name]
            self.assertTrue(matches, result["data"]["items"])
            points.append({key: matches[0][key] for key in ("latitude", "longitude")})
        course = resolve_running_course(*points)
        self.assertTrue(course["ok"], course)
        tomorrow = (datetime.now(SEOUL) + timedelta(days=1)).replace(
            hour=9, minute=30, second=0, microsecond=0
        )

        result = run_running_workout(
            running_request(
                course=course["data"],
                start_at=tomorrow.isoformat(),
                available_minutes=60,
                max_rain_probability_pct=100,
            )
        )

        self.assertEqual(result["status"], "proposed", result)
        self.assertGreater(result["estimate"]["distance_m"], 0)
        self.assertEqual([call["name"] for call in result["tool_calls"]], ["get_weather"])
