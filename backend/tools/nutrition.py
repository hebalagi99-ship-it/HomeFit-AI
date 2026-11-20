import json
import re
from math import isfinite
from os import getenv
from pathlib import Path
from unicodedata import normalize
from urllib.parse import unquote

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from ..config import load_environment
from .common import ToolResult, failure, get_json, success


NUTRITION_URL = "https://apis.data.go.kr/1471000/FoodNtrCpntDbInfo03/getFoodNtrCpntDbInq03"
SOURCE_URL = "https://www.data.go.kr/data/15127578/openapi.do"
SOURCE_NAME = "식품의약품안전처 식품영양성분 DB"
RECIPE_REFERENCE = Path(__file__).resolve().parents[1] / "data" / "meal_reference.json"
NUTRIENTS = {
    "energy_kcal": "AMT_NUM1",
    "carbohydrate_g": "AMT_NUM6",
    "protein_g": "AMT_NUM3",
    "fat_g": "AMT_NUM4",
}
BASIS_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(g|ml|그램|밀리리터)", re.IGNORECASE)


class NutritionSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    food_name: str = Field(min_length=1, max_length=100, description="조회할 식품의 한글 이름")
    variant: str | None = Field(default=None, max_length=80, description="조리 형태나 제품명을 좁힐 때 사용")
    food_code: str | None = Field(
        default=None, max_length=40, pattern=r"^[A-Za-z0-9_-]+$",
        description="검색 결과에서 사용자가 선택한 식품 코드",
    )
    use_recipe_reference: bool = Field(default=False, description="고정 요리의 검증된 식약처 기준 자료 사용")


def food_key(text: str) -> str:
    return "".join(char for char in normalize("NFKC", text).casefold() if char.isalnum())


def read_number(value: object) -> float | None:
    if type(value) not in (str, int, float):
        return None
    try:
        number = float(str(value).strip().replace(",", ""))
    except (OverflowError, ValueError):
        return None
    return number if isfinite(number) and number >= 0 else None


def normalize_food(row: dict) -> dict | None:
    name, code = row.get("FOOD_NM_KR"), row.get("FOOD_CD")
    if not isinstance(name, str) or not name.strip() or not isinstance(code, str) or not code.strip():
        return None
    basis = normalize("NFKC", str(row.get("SERVING_SIZE") or "")).strip().replace(",", "")
    match = BASIS_PATTERN.fullmatch(basis)
    amount = read_number(match[1]) if match else None
    unit = ("g" if match[2].lower() in {"g", "그램"} else "mL") if match and amount else None
    source = row.get("SRC_NM")
    return {
        "food_code": code.strip(),
        "food_name": name.strip(),
        "basis_amount": amount or None,
        "basis_unit": unit,
        **{field: read_number(row.get(external)) for field, external in NUTRIENTS.items()},
        "source": source.strip() if isinstance(source, str) and source.strip() else SOURCE_NAME,
        "source_url": SOURCE_URL,
    }


def recipe_reference() -> dict:
    try:
        data = json.loads(RECIPE_REFERENCE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@tool(args_schema=NutritionSearchInput)
def search_nutrition(
    food_name: str, variant: str | None = None, food_code: str | None = None, use_recipe_reference: bool = False,
) -> ToolResult:
    """영양성분 조회와 식단 계산에 필요한 기준량·영양소를 식약처에서 확인한다."""
    if use_recipe_reference and food_code:
        reference = recipe_reference()
        row = reference.get("foods", {}).get(food_code)
        checked_on = (row or {}).get("checked_on") or reference.get("checked_on")
        if row and checked_on and food_key(row["food_name"]) == food_key(food_name):
            food = {**row, "source": f"{row['source']} · {checked_on} 확인"}
            return success({"items": [food], "total_count": 1, "reference_date": checked_on})

    load_environment()
    key = getenv("MFDS_SERVICE_KEY", "").strip()
    if not key:
        return failure("AUTH_ERROR", "서버의 MFDS_SERVICE_KEY를 설정해 주세요.")
    response = get_json(
        NUTRITION_URL,
        params={
            "serviceKey": unquote(key),
            "type": "json",
            "pageNo": 1,
            "numOfRows": 60,
            "FOOD_NM_KR": food_name,
        },
        timeout=(3.05, 8.0),
    )
    if not response["ok"]:
        return response

    envelope = response["data"].get("response", response["data"])
    if not isinstance(envelope, dict):
        return failure("INVALID_RESPONSE", "식약처 영양성분 응답을 읽을 수 없어요.")
    header = envelope.get("header")
    code = str(header.get("resultCode", "")).zfill(2) if isinstance(header, dict) else ""
    if code in {"03", "3"}:
        return success({"items": [], "total_count": 0})
    if code in {"20", "30", "31", "32"}:
        return failure("AUTH_ERROR", "식약처 API 키와 활용 신청 상태를 확인해 주세요.")
    if code == "22":
        return failure("RATE_LIMITED", "식약처 API 호출 한도에 도달했어요.")
    if code in {"01", "02", "04", "05", "99"}:
        return failure("UPSTREAM_ERROR", "식약처 서비스가 일시적으로 응답하지 않아요.")
    if code != "00":
        return failure("INVALID_RESPONSE", "식약처 응답에서 정상 처리 여부를 확인할 수 없어요.")

    body = envelope.get("body")
    count = body.get("totalCount") if isinstance(body, dict) else None
    if isinstance(count, str) and count.isascii() and count.isdecimal():
        count = int(count)
    if type(count) is not int or count < 0:
        return failure("INVALID_RESPONSE", "식약처 검색 결과 건수를 확인할 수 없어요.")
    if count == 0:
        return success({"items": [], "total_count": 0})
    rows = body.get("items")
    if isinstance(rows, dict):
        rows = rows.get("item")
        if isinstance(rows, dict):
            rows = [rows]
    if not isinstance(rows, list):
        return failure("INVALID_RESPONSE", "식약처 검색 결과 목록을 읽을 수 없어요.")

    items = {}
    for row in rows:
        food = normalize_food(row) if isinstance(row, dict) else None
        if food is None or (food_code and food["food_code"] != food_code):
            continue
        if variant and not food_code and food_key(variant) not in food_key(food["food_name"]):
            continue
        items.setdefault(food["food_code"], food)
    ordered = sorted(items.values(), key=lambda item: food_key(item["food_name"]) != food_key(food_name))
    return success({"items": ordered[:12], "total_count": count})
