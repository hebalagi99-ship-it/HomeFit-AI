import re
from datetime import date, datetime, time, timedelta
from datetime import date as CalendarDate
from typing import Literal

from pydantic import BaseModel, Field

from ..config import SEOUL
from .time_words import DURATION, HALF_PATTERN, MINUTE_PATTERN, NATIVE_HOUR_PATTERN, duration_has_limit, duration_minutes, read_number


WEEKDAYS = "월화수목금토일"
RUNNING = re.compile(r"러닝|런닝|조깅|달리[기고자]|달려|달릴|뛰[고어자]|뛸")
WEEK_OFFSETS = {"이번": 0, "다음": 7, "다다음": 14, "선택한": 0}
WEEK = re.compile(r"(이번|다다음|다음|선택한)\s*주")
RELATIVE_OFFSETS = {"내일모레": 2, "오늘": 0, "내일": 1, "모레": 2, "글피": 3}
RELATIVE = re.compile("|".join(RELATIVE_OFFSETS))
DAY = re.compile(r"([월화수목금토일])요일")
DAY_LIST = re.compile(r"(?<![가-힣\d])([월화수목금토일](?:\s*[·ㆍ,/、]\s*[월화수목금토일])+)(?:요일)?")
DATE = re.compile(r"(?<!\d)(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일|(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
CLOCK_PERIODS = {
    "오전": range(0, 12), "오후": range(12, 24), "새벽": range(0, 7), "아침": range(5, 12),
    "낮": range(11, 18), "저녁": range(17, 24), "밤": range(19, 24),
}
CLOCK = re.compile(
    rf"(?<![\d:.])(?:(?P<named>정오|자정)(?=$|[\s.,!?;]|에|쯤|경|로|부터|까지|전|이후|입니다)"
    rf"|(?:(?P<period>{'|'.join(CLOCK_PERIODS)})\s*)?(?P<hour>\d{{1,2}}|{NATIVE_HOUR_PATTERN})"
    rf"(?::(?P<colon_minute>\d{{2}})(?!\d)|\s*시(?![간각적])"
    rf"(?:\s*(?:(?P<minute>{MINUTE_PATTERN})\s*분|(?P<half>{HALF_PATTERN})))?))"
)
PACE_PREFIX = r"(?:페이스(?:는|를)?|(?:킬로(?:미터)?|km)\s*당)\s*[:=]?\s*"
PACE_COLON = r"\d{1,3}:\d{2}(?!\d)"
PACE_WORDS = rf"{MINUTE_PATTERN}\s*분(?:\s*(?:{MINUTE_PATTERN}\s*초|{HALF_PATTERN}))?"
PACE = re.compile(
    rf"(?<![\d:.])(?:{PACE_PREFIX}|(?=(?:{PACE_COLON}|{PACE_WORDS})\s*/\s*km))"
    rf"(?P<pace>(?:{PACE_COLON}|{PACE_WORDS}))(?:\s*/\s*km)?", re.I,
)
PACE_COMPONENTS = re.compile(
    rf"(?P<minute>{MINUTE_PATTERN})\s*분(?:\s*(?:(?P<second>{MINUTE_PATTERN})\s*초|(?P<half>{HALF_PATTERN})))?"
)
BEFORE = re.compile(r"\s*(?:전에|이전|까지|전까지|전(?![가-힣]))")


class ScheduleItem(BaseModel):
    kind: Literal["home", "running"]
    date: CalendarDate | None = None
    start_time: time | None = None
    deadline_time: time | None = None
    start_at: datetime | None = None
    deadline_at: datetime | None = None
    preferred_minutes: int | None = None
    maximum_minutes: int | None = None
    pace: str | None = None
    missing: list[str] = Field(default_factory=list)

    def limit_minutes(self, start_at: datetime | None = None) -> int | None:
        limits = [value for value in (self.preferred_minutes, self.hard_limit_minutes(start_at)) if value is not None]
        return min(limits) if limits else None

    def hard_limit_minutes(self, start_at: datetime | None = None) -> int | None:
        limits = [self.maximum_minutes] if self.maximum_minutes is not None else []
        start_at = start_at or self.start_at
        if start_at is not None and self.deadline_at is not None:
            limits.append(int((self.deadline_at - start_at).total_seconds() // 60))
        return min(limits) if limits else None


def weekday_numbers(text: str) -> list[int]:
    numbers = []
    for match in DAY_LIST.finditer(text):
        numbers.extend(WEEKDAYS.index(letter) for letter in match[1] if letter in WEEKDAYS)
    numbers.extend(WEEKDAYS.index(match[1]) for match in DAY.finditer(text))
    return list(dict.fromkeys(numbers))


def has_schedule_anchor(text: str) -> bool:
    return bool(WEEK.search(text) or RELATIVE.search(text) or DAY.search(text) or DATE.search(text) or CLOCK.search(PACE.sub("", text)))


def has_multiple_days(text: str) -> bool:
    return len(weekday_numbers(text)) + sum(len(set(pattern.findall(text))) for pattern in (DATE, RELATIVE)) > 1


def _days(text: str, today: date, selected_week: date | None, week_hint: str | None) -> list[date]:
    dates = []
    for value in DATE.finditer(text):
        try:
            if value[4]:
                dates.append(date(int(value[4]), int(value[5]), int(value[6])))
            else:
                dates.append(date(int(value[1] or today.year), int(value[2]), int(value[3])))
        except ValueError:
            continue
    dates.extend(today + timedelta(days=RELATIVE_OFFSETS[expression]) for expression in RELATIVE.findall(text))
    week = WEEK.search(text)
    hint = week[1] if week else week_hint
    numbers = weekday_numbers(text)
    if hint in WEEK_OFFSETS:
        anchor = selected_week if hint == "선택한" else today
        if anchor is not None:
            monday = anchor + timedelta(days=WEEK_OFFSETS[hint] - anchor.weekday())
            dates.extend(monday + timedelta(days=weekday) for weekday in numbers)
    else:
        dates.extend(today + timedelta(days=(weekday - today.weekday()) % 7) for weekday in numbers)
    return list(dict.fromkeys(dates))


def _clock(match: re.Match[str]) -> time | None:
    if match["named"]:
        return time(12 if match["named"] == "정오" else 0)
    hour = read_number(match["hour"])
    minute = read_number(match["colon_minute"] or match["minute"] or ("30" if match["half"] else "0"))
    if period := match["period"]:
        possible = (hour % 12, hour % 12 + 12) if 1 <= hour <= 12 else (hour,)
        matching = [value for value in possible if value in CLOCK_PERIODS[period]]
        if len(matching) != 1:
            return None
        hour = matching[0]
    elif match["colon_minute"] is None and 1 <= hour <= 12:
        return None
    try:
        return time(hour, minute)
    except ValueError:
        return None


def parse_schedule(
    text: str, today: date, *, kind: Literal["home", "running"],
    selected_week: date | None = None, week_hint: str | None = None, remembered_date: date | None = None,
) -> list[ScheduleItem]:
    """Extract only stated values, preserving the distinction between a duration and a hard limit."""
    pace = None
    if speed := PACE.search(text):
        value = speed["pace"]
        if spoken := PACE_COMPONENTS.fullmatch(value):
            minutes = read_number(spoken["minute"])
            seconds = 30 if spoken["half"] else read_number(spoken["second"] or "0")
        else:
            minutes, seconds = map(int, value.split(":"))
        if seconds < 60 and (minutes or seconds):
            pace = f"{minutes}:{seconds:02}"
    rest = PACE.sub("", text)
    start, deadline = None, None
    starts, deadlines = [], []
    for match in CLOCK.finditer(rest):
        if BEFORE.match(rest[match.end():]):
            deadlines.append(_clock(match))
        else:
            starts.append(_clock(match))
    if len(starts) == 1:
        start = starts[0]
    if len(deadlines) == 1:
        deadline = deadlines[0]
    duration_text = CLOCK.sub("", rest)
    preferred, maximum = None, None
    for match in DURATION.finditer(duration_text):
        minutes = duration_minutes(match)
        if not 0 < minutes <= 1440:
            continue
        if duration_has_limit(duration_text, match):
            maximum = minutes if maximum is None else min(maximum, minutes)
        elif preferred is None:
            preferred = minutes
    days = _days(text, today, selected_week, week_hint)
    if remembered_date and not (WEEK.search(text) or RELATIVE.search(text) or DATE.search(text)):
        weekdays = weekday_numbers(text)
        if not weekdays or weekdays == [remembered_date.weekday()]:
            days = [remembered_date]

    items = []
    for day in days or [None]:
        start_at = datetime.combine(day, start, SEOUL) if day is not None and start is not None else None
        deadline_at = datetime.combine(day, deadline, SEOUL) if day is not None and deadline is not None else None
        missing = []
        if day is None:
            missing.append("운동 날짜")
        if (starts or (kind == "home" and deadlines)) and start is None:
            missing.append("시작 시각")
        if deadlines and deadline is None:
            missing.append("마감 시각")
        if start_at and deadline_at and (deadline_at - start_at) < timedelta(minutes=1):
            missing.append("시작 이후의 마감 시각")
        items.append(ScheduleItem(
            kind=kind, date=day, start_time=start, deadline_time=deadline,
            start_at=start_at, deadline_at=deadline_at,
            preferred_minutes=preferred, maximum_minutes=maximum, pace=pace, missing=missing,
        ))
    return items
