import re


NATIVE_HOURS = {
    "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7,
    "여덟": 8, "아홉": 9, "열": 10, "열한": 11, "열두": 12,
}
SINO_DIGITS = {digit: value for value, digit in enumerate("영일이삼사오육칠팔구")}
NATIVE_HOUR_PATTERN = r"열\s*[한두]|다섯|여섯|일곱|여덟|아홉|[한두세네열]"
SINO_MINUTE_PATTERN = r"[일이삼사오육칠팔구]?\s*십(?:\s*[일이삼사오육칠팔구])?|[영일이삼사오육칠팔구]"
MINUTE_PATTERN = rf"(?:\d+|{SINO_MINUTE_PATTERN})"
HALF_PATTERN = r"반(?![복응대])"
DURATION = re.compile(
    rf"(?<![\d.])(?P<hours>\d+|(?<![가-힣])(?:{NATIVE_HOUR_PATTERN}))\s*시간"
    rf"(?:\s*(?:(?P<extra_minutes>{MINUTE_PATTERN})\s*분|(?P<half>{HALF_PATTERN})))?"
    rf"|(?<![가-힣\d])(?P<half_hour>반\s*시간)"
    rf"|(?<![\d.])(?P<minutes>\d+|(?<![가-힣])(?:{SINO_MINUTE_PATTERN}))\s*분(?!\s*/\s*km)",
    re.IGNORECASE,
)
LIMIT = re.compile(r"\s*(?:안에|안으로|이내|이하|넘지|넘기지|까지만|까지|밖에\s*(?:없|못|안\s*돼))")


def read_number(value: str) -> int:
    value = "".join(value.split())
    if value.isdecimal():
        return int(value)
    if value in NATIVE_HOURS:
        return NATIVE_HOURS[value]
    if "십" in value:
        tens, ones = value.split("십")
        return 10 * (SINO_DIGITS[tens] if tens else 1) + (SINO_DIGITS[ones] if ones else 0)
    return SINO_DIGITS[value]


def duration_minutes(match: re.Match[str]) -> int:
    if match["half_hour"]:
        return 30
    if match["hours"]:
        extra = 30 if match["half"] else read_number(match["extra_minutes"] or "0")
        return 60 * read_number(match["hours"]) + extra
    return read_number(match["minutes"])


def requested_minutes(message: str) -> int | None:
    if match := DURATION.search(message):
        return duration_minutes(match)
    return None


def duration_has_limit(message: str, match: re.Match[str]) -> bool:
    return bool(LIMIT.match(message[match.end():]) or re.search(r"최대\s*$", message[:match.start()]))


def requested_time_limit(message: str) -> int | None:
    limits = [duration_minutes(match) for match in DURATION.finditer(message) if duration_has_limit(message, match)]
    return min(limits, default=None)
