from typing import Annotated, Any

from pydantic import AfterValidator, Field


MET_BY_SPEED = (
    (2.6, 3.7, 3.3),
    (4.0, 4.2, 6.5),
    (4.3, 4.8, 7.8),
    (5.0, 5.2, 8.5),
    (5.5, 5.8, 9.0),
    (6.0, 6.3, 9.3),
    (6.7, 6.7, 10.5),
    (7.0, 7.0, 11.0),
    (7.5, 7.5, 11.8),
    (8.0, 8.0, 12.0),
    (8.6, 8.6, 12.5),
    (9.0, 9.0, 13.0),
    (9.3, 9.6, 14.8),
    (10.0, 10.0, 14.8),
    (11.0, 11.0, 16.8),
    (12.0, 12.0, 18.5),
    (13.0, 13.0, 19.8),
    (14.0, 14.0, 23.0),
)
MET_SOURCE = "https://pacompendium.com/running/"


def pace_in_seconds(pace: str) -> int:
    minutes, seconds = pace.split(":")
    return int(minutes) * 60 + int(seconds)


def positive_pace(pace: str) -> str:
    if pace_in_seconds(pace) == 0:
        raise ValueError("페이스는 0보다 커야 해요.")
    return pace


RunningPace = Annotated[str, Field(pattern=r"^[0-9]{1,3}:[0-5][0-9]$"), AfterValidator(positive_pace)]


def running_estimate(
    distance_m: int, pace_seconds: int, available_minutes: int, weight_kg: float | None,
    *, hard_limit_minutes: int | None = None,
) -> dict[str, Any]:
    """거리·시간을 비교하고, 체중과 근거 MET가 있으면 활동 소모량을 추정한다."""
    distance_times_pace = distance_m * pace_seconds
    moving_seconds = (distance_times_pace + 999) // 1000
    time_left = available_minutes * 60 - moving_seconds
    allowed_seconds = available_minutes * 78
    if hard_limit_minutes is not None:
        allowed_seconds = min(allowed_seconds, hard_limit_minutes * 60)
    speed_mph = round(3600 / pace_seconds / 1.609344, 1)
    met = next(
        (value for lower, upper, value in MET_BY_SPEED if lower <= speed_mph <= upper),
        None,
    )
    active_kcal = None
    if weight_kg is not None and met is not None:
        moving_hours = distance_times_pace / 3_600_000
        active_kcal = round((met - 1) * weight_kg * moving_hours, 1)

    return {
        "distance_m": distance_m,
        "pace_seconds_per_km": pace_seconds,
        "expected_moving_seconds": moving_seconds,
        "fits_time_limit": moving_seconds <= allowed_seconds,
        "allowed_seconds": allowed_seconds,
        "remaining_seconds": max(0, time_left),
        "over_limit_seconds": max(0, -time_left),
        "estimated_active_kcal": active_kcal,
        "met": met if active_kcal is not None else None,
        "calorie_source_url": MET_SOURCE if active_kcal is not None else None,
    }
