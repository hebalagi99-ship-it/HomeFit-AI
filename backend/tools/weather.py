from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..config import SEOUL
from .common import ToolResult, failure, get_json, success


FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
HOUR = timedelta(hours=1)
FORECAST_DAYS = 16
WEATHER_TIMEOUT = (3.05, 8.0)

HOURLY_FIELDS = {
    "precipitation_probability_pct": "precipitation_probability",
    "precipitation_mm": "precipitation",
    "temperature_c": "temperature_2m",
    "apparent_temperature_c": "apparent_temperature",
    "wind_speed_kmh": "wind_speed_10m",
    "weather_code": "weather_code",
}


class WeatherInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latitude: float = Field(ge=-90, le=90, strict=True, description="운동 출발점의 위도")
    longitude: float = Field(
        ge=-180, le=180, strict=True, description="운동 출발점의 경도"
    )
    start_at: datetime = Field(description="운동 시작 시각. ISO 8601 형식")
    end_at: datetime = Field(description="운동 종료 시각. ISO 8601 형식")

    @field_validator("start_at", "end_at")
    @classmethod
    def use_seoul_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=SEOUL)
        try:
            return value.astimezone(SEOUL)
        except OverflowError as error:
            raise ValueError("한국 시간으로 변환할 수 있는 시각을 입력하세요.") from error

    @model_validator(mode="after")
    def check_time_order(self) -> "WeatherInput":
        if self.end_at <= self.start_at:
            raise ValueError("종료 시각은 시작 시각보다 늦어야 해요.")
        return self


def _hour_label(value: datetime) -> str:
    return value.replace(tzinfo=None).isoformat(timespec="minutes")


def _reading(column: object, index: int) -> int | float | None:
    if not isinstance(column, list) or index >= len(column):
        return None
    value = column[index]
    if type(value) is int or (isinstance(value, float) and isfinite(value)):
        return value
    return None


@tool(args_schema=WeatherInput)
def get_weather(
    latitude: float,
    longitude: float,
    start_at: datetime,
    end_at: datetime,
) -> ToolResult:
    """야외 운동 예정 시간의 강수·기온·풍속을 확인할 때 시간별 예보를 조회한다."""
    today = datetime.now(SEOUL).replace(hour=0, minute=0, second=0, microsecond=0)
    last_forecast_hour = today + timedelta(days=FORECAST_DAYS) - HOUR
    forecast_start = max(start_at, today)
    forecast_end = min(end_at, last_forecast_hour)
    if forecast_start >= forecast_end:
        return success({"timezone": "Asia/Seoul", "hourly": [], "coverage_complete": False})

    first_hour = forecast_start.replace(minute=0, second=0, microsecond=0)
    last_hour = forecast_end.replace(minute=0, second=0, microsecond=0)
    if last_hour < forecast_end:
        # The row at each hour contains precipitation from the preceding hour.
        last_hour += HOUR

    response = get_json(
        FORECAST_URL,
        timeout=WEATHER_TIMEOUT,
        params={
            "latitude": latitude,
            "longitude": longitude,
            "timezone": "Asia/Seoul",
            "hourly": ",".join(HOURLY_FIELDS.values()),
            "start_hour": _hour_label(first_hour),
            "end_hour": _hour_label(last_hour),
        },
    )
    if not response["ok"]:
        return response

    hourly = response["data"].get("hourly")
    if not isinstance(hourly, dict) or not isinstance(hourly.get("time"), list):
        return failure("INVALID_RESPONSE", "날씨 예보의 시간별 데이터 형식이 올바르지 않아요.")

    indexes = {
        label: index
        for index, label in enumerate(hourly["time"])
        if isinstance(label, str)
    }
    hour_count = (last_hour - first_hour) // HOUR + 1
    rows: list[dict[str, Any]] = []
    for hour_offset in range(hour_count):
        at = first_hour + hour_offset * HOUR
        index = indexes.get(_hour_label(at))
        if index is None:
            continue
        row: dict[str, Any] = {
            "at": at.isoformat(timespec="minutes"),
            "precipitation_start_at": (at - HOUR).isoformat(timespec="minutes"),
        }
        for field, source_key in HOURLY_FIELDS.items():
            row[field] = _reading(hourly.get(source_key), index)
        rows.append(row)

    return success(
        {
            "timezone": "Asia/Seoul",
            "hourly": rows,
            "coverage_complete": (
                forecast_start == start_at
                and forecast_end == end_at
                and len(rows) == hour_count
            ),
        }
    )
