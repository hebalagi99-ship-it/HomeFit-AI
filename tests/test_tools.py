import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from requests import Response, Timeout

from backend.tools.common import invoke_tool
from backend.tools.weather import SEOUL, get_weather
from backend.tools.wger import get_exercise_details, reuse_search_details, search_exercises


def api_response(data: dict, status: int = 200) -> Mock:
    response = Mock(spec=Response)
    response.status_code = status
    response.json.return_value = data
    return response


def forecast_arguments(hour: int = 9) -> dict:
    tomorrow = datetime.now(SEOUL) + timedelta(days=1)
    start = tomorrow.replace(hour=hour, minute=20, second=0, microsecond=0)
    end = start + timedelta(minutes=25)
    return {
        "latitude": 35.86,
        "longitude": 128.63,
        "start_at": start.isoformat(timespec="minutes"),
        "end_at": end.isoformat(timespec="minutes"),
    }


class ToolTests(unittest.TestCase):
    def test_registered_names_descriptions_and_inputs(self):
        tools = (
            (search_exercises, "search_exercises", {"query", "category_id", "equipment_id", "limit", "offset"}),
            (get_exercise_details, "get_exercise_details", {"exercise_id"}),
            (get_weather, "get_weather", {"latitude", "longitude", "start_at", "end_at"}),
        )
        for tool, expected_name, fields in tools:
            with self.subTest(tool=expected_name):
                self.assertEqual(tool.name, expected_name)
                self.assertTrue(tool.description)
                schema = tool.get_input_schema().model_json_schema()
                self.assertEqual(set(schema["properties"]), fields)

    @patch("backend.tools.common.requests.get")
    def test_search_id_is_used_for_details(self, get):
        candidate = {
            "id": 203,
            "translations": [
                {"language": 1, "name": "Kniebeuge"},
                {"language": 2, "name": "Dumbbell Goblet Squat"},
            ],
        }
        detail = {
            **candidate,
            "category": {"id": 9, "name": "Legs"},
            "equipment": [{"id": 3, "name": "Dumbbell"}],
        }
        get.side_effect = [
            api_response({"count": 22, "results": [candidate], "next": "next-page"}),
            api_response(detail),
        ]

        result = invoke_tool(search_exercises, {"category_id": 9, "equipment_id": 3})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["items"], [{"exercise_id": 203, "name_en": "Dumbbell Goblet Squat"}])
        self.assertEqual(result["data"]["next_offset"], 5)
        self.assertEqual(get.call_args.kwargs["params"]["language__code"], "en")

        exercise_id = result["data"]["items"][0]["exercise_id"]
        result = invoke_tool(get_exercise_details, {"exercise_id": exercise_id})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["equipment"], [{"id": 3, "name": "Dumbbell"}])
        self.assertEqual(get.call_args.args[0], "https://wger.de/api/v2/exerciseinfo/203/")
        self.assertEqual(result["data"]["source_url"], "https://wger.de/ko/exercise/203/view/dumbbell-goblet-squat")

    @patch("backend.tools.common.requests.get")
    def test_full_search_snapshot_reuses_details_only_within_the_pass(self, get):
        record = {
            "id": 203, "category": {"id": 9, "name": "Legs"}, "equipment": [{"id": 3, "name": "Dumbbell"}],
            "translations": [{"language": 2, "name": "Dumbbell Goblet Squat", "description_source": "Hold a dumbbell."}],
        }
        get.side_effect = [api_response({"count": 1, "results": [record]}), api_response(record)]
        with reuse_search_details():
            result = invoke_tool(search_exercises, {"query": "Dumbbell Goblet Squat"})
            self.assertEqual(result["data"]["items"], [{"exercise_id": 203, "name_en": "Dumbbell Goblet Squat"}])
            detail = invoke_tool(get_exercise_details, {"exercise_id": 203})
            self.assertEqual(detail["data"]["description_en"], "Hold a dumbbell.")
            self.assertEqual(get.call_count, 1)
        self.assertTrue(invoke_tool(get_exercise_details, {"exercise_id": 203})["ok"])
        self.assertEqual(get.call_count, 2)

    @patch("backend.tools.common.requests.get")
    def test_empty_search_and_unknown_equipment_have_different_results(self, get):
        get.side_effect = [
            api_response({"count": 0, "results": [], "next": None}),
            api_response(
                {
                    "id": 12,
                    "equipment": [],
                    "translations": [{"language": 2, "name": "Seated Hip Adduction"}],
                }
            ),
        ]
        empty = invoke_tool(search_exercises, {"query": "no matches"})
        self.assertEqual(
            empty,
            {"ok": True, "data": {"items": [], "total_count": 0, "next_offset": None}},
        )
        detail = invoke_tool(get_exercise_details, {"exercise_id": 12})
        self.assertTrue(detail["ok"], detail)
        self.assertIsNone(detail["data"]["equipment"])

    @patch("backend.tools.common.requests.get")
    def test_invalid_inputs_fail_before_api_call(self, get):
        invalid_calls = (
            (search_exercises, {"limit": 6}),
            (get_exercise_details, {"exercise_id": -1}),
            (get_weather, {**forecast_arguments(), "latitude": 91}),
        )
        for tool, arguments in invalid_calls:
            with self.subTest(tool=tool.name):
                result = invoke_tool(tool, arguments)
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["error"]["code"], "INVALID_INPUT")
        get.assert_not_called()

    @patch("backend.tools.common.requests.get")
    def test_timeout_and_missing_exercise_have_distinct_errors(self, get):
        get.side_effect = [
            Timeout("network details"),
            api_response({}, status=404),
        ]
        timed_out = invoke_tool(get_weather, forecast_arguments())
        self.assertEqual(timed_out["error"]["code"], "TIMEOUT")
        missing = invoke_tool(get_exercise_details, {"exercise_id": 999_999_999})
        self.assertEqual(missing["error"]["code"], "NOT_FOUND")

    @patch("backend.tools.common.requests.get")
    def test_forecast_at_midnight_covers_preceding_hour(self, get):
        args = forecast_arguments(hour=23)
        start = datetime.fromisoformat(args["start_at"])
        first_hour = start.replace(minute=0)
        midnight = first_hour + timedelta(hours=1)
        args["start_at"] = start.astimezone(timezone.utc).isoformat()
        get.return_value = api_response(
            {
                "hourly": {
                    "time": [
                        first_hour.replace(tzinfo=None).isoformat(timespec="minutes"),
                        midnight.replace(tzinfo=None).isoformat(timespec="minutes"),
                    ],
                    "precipitation_probability": [12, 0],
                    "precipitation": [0.2, 0.0],
                    "temperature_2m": [3.0, None],
                }
            }
        )

        result = invoke_tool(get_weather, args)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["data"]["coverage_complete"])
        row = result["data"]["hourly"][-1]
        self.assertEqual(row["precipitation_start_at"], first_hour.isoformat(timespec="minutes"))
        self.assertEqual(row["at"], midnight.isoformat(timespec="minutes"))
        self.assertEqual(row["precipitation_probability_pct"], 0)
        self.assertIsNone(row["temperature_c"])
        self.assertEqual(
            get.call_args.kwargs["params"]["end_hour"],
            midnight.replace(tzinfo=None).isoformat(timespec="minutes"),
        )

    @patch("backend.tools.common.requests.get")
    def test_empty_forecast_is_success_without_coverage(self, get):
        get.return_value = api_response({"hourly": {"time": []}})
        result = invoke_tool(get_weather, forecast_arguments())
        self.assertEqual(
            result,
            {"ok": True, "data": {"timezone": "Asia/Seoul", "hourly": [], "coverage_complete": False}},
        )


@unittest.skipUnless(os.environ.get("HOMEFIT_LIVE_TOOLS") == "1", "실제 API 검증은 선택 실행")
class LiveToolTests(unittest.TestCase):
    def test_wger_candidate_and_details(self):
        search = invoke_tool(
            search_exercises,
            {"query": "Dumbbell Goblet Squat", "category_id": 9, "equipment_id": 3},
        )
        self.assertTrue(search["ok"], search)
        self.assertTrue(search["data"]["items"], search)
        exercise_id = search["data"]["items"][0]["exercise_id"]

        detail = invoke_tool(get_exercise_details, {"exercise_id": exercise_id})
        self.assertTrue(detail["ok"], detail)
        self.assertEqual(detail["data"]["exercise_id"], exercise_id)
        self.assertIn({"id": 3, "name": "Dumbbell"}, detail["data"]["equipment"] or [])

    def test_open_meteo_forecast(self):
        weather = invoke_tool(get_weather, forecast_arguments())
        self.assertTrue(weather["ok"], weather)
        self.assertTrue(weather["data"]["coverage_complete"], weather)
        self.assertTrue(weather["data"]["hourly"])
