from os import getenv
from typing import Literal

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..config import load_environment
from .common import ToolResult, failure, get_json, success


KAKAO_TIMEOUT = (3.05, 5.0)
PLACES_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
WALK_ROUTE_URL = "https://dapi.kakao.com/v2/routing/walk"
WalkRouteMode = Literal["BROAD_FIRST", "SHORTEST", "ACCESSIBLE"]


class Coordinates(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latitude: float = Field(ge=-90, le=90, description="위도")
    longitude: float = Field(ge=-180, le=180, description="경도")


class SearchPlacesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str = Field(min_length=1, description="코스 기준으로 삼을 공개 장소명")
    region: str | None = Field(default=None, description="검색 지역")


class WalkingRouteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: Coordinates
    end: Coordinates
    waypoint: Coordinates | None = None
    route_mode: WalkRouteMode | None = None

    @model_validator(mode="after")
    def check_distinct_points(self) -> "WalkingRouteInput":
        if self.start == self.end:
            raise ValueError("출발점과 도착점은 서로 달라야 해요.")
        if self.waypoint in (self.start, self.end):
            raise ValueError("경유지는 출발점과 도착점 사이의 다른 지점으로 선택해 주세요.")
        return self


def _kakao_headers() -> dict[str, str] | None:
    load_environment()
    key = getenv("KAKAO_REST_API_KEY", "").strip()
    return {"Authorization": f"KakaoAK {key}"} if key else None


@tool(args_schema=SearchPlacesInput)
def search_places(query: str, region: str | None = None) -> ToolResult:
    """출발점이나 반환점으로 정한 공개 장소의 좌표가 필요할 때 검색한다."""
    headers = _kakao_headers()
    if headers is None:
        return failure("AUTH_ERROR", "카카오 REST API 키를 설정해 주세요.")

    search_query = f"{region} {query}" if region else query
    response = get_json(
        PLACES_URL, params={"query": search_query, "size": 5},
        headers=headers, timeout=KAKAO_TIMEOUT
    )
    if not response["ok"]:
        return response

    data = response["data"]
    documents = data.get("documents")
    meta = data.get("meta")
    total_count = meta.get("total_count") if isinstance(meta, dict) else None
    if not isinstance(documents, list) or type(total_count) is not int or total_count < 0:
        return failure("INVALID_RESPONSE", "카카오 장소 검색 결과를 읽을 수 없어요.")

    items = []
    for place in documents:
        if not isinstance(place, dict) or not place.get("id") or not place.get("place_name"):
            continue
        try:
            coordinates = Coordinates(latitude=place.get("y"), longitude=place.get("x"))
        except ValidationError:
            continue
        items.append(
            {
                "place_id": place["id"],
                "name": place["place_name"],
                "address": place.get("road_address_name") or place.get("address_name") or None,
                **coordinates.model_dump(),
                "map_url": place.get("place_url") or None,
            }
        )
    if documents and not items:
        return failure("INVALID_RESPONSE", "장소의 이름과 좌표를 확인할 수 없어요.")

    return success({"items": items, "total_count": total_count})


@tool(args_schema=WalkingRouteInput)
def get_walking_route(
    start: Coordinates, end: Coordinates, waypoint: Coordinates | None = None,
    route_mode: WalkRouteMode | None = None,
) -> ToolResult:
    """선택한 두 지점 사이의 한 방향 도보 거리와 구간 안내가 필요할 때 조회한다."""
    headers = _kakao_headers()
    if headers is None:
        return failure("AUTH_ERROR", "카카오 REST API 키를 설정해 주세요.")

    params: dict[str, str | float] = {
        "start_x": start.longitude,
        "start_y": start.latitude,
        "end_x": end.longitude,
        "end_y": end.latitude,
    }
    if waypoint is not None:
        params.update({"via_x": str(waypoint.longitude), "via_y": str(waypoint.latitude)})
    if route_mode is not None:
        params["route_mode"] = route_mode
    response = get_json(WALK_ROUTE_URL, params=params, headers=headers, timeout=KAKAO_TIMEOUT)
    if not response["ok"]:
        return response

    data = response["data"]
    status = data.get("status")
    if status in (
        "START_LINK_NOT_FOUND", "END_LINK_NOT_FOUND", "ROUTE_RESULT_NOT_FOUND",
        "TOO_MANY_SEARCH_LINK", "TOO_FAR_AWAY",
    ):
        return failure("NO_ROUTE", "선택한 두 지점 사이의 도보 경로를 찾지 못했어요.")
    if status == "SAME_POINT":
        return failure("INVALID_INPUT", "출발점과 도착지는 서로 달라야 해요.")

    route = data.get("route")
    properties = route.get("properties") if isinstance(route, dict) else None
    if status != "OK" or not isinstance(properties, dict):
        return failure("INVALID_RESPONSE", "카카오 도보 경로의 응답 형식을 확인할 수 없어요.")
    distance = properties.get("totalDistance")
    if type(distance) is int and distance == 0:
        return failure("NO_ROUTE", "선택한 지점과 탐색 옵션으로 도보 경로를 찾지 못했어요.")
    if type(distance) is not int or distance <= 0:
        return failure("INVALID_RESPONSE", "도보 경로의 거리를 확인할 수 없어요.")

    guidance = []
    path_points: list[tuple[float, float]] = []
    legs = route.get("legs")
    for leg in legs if isinstance(legs, list) else []:
        if not isinstance(leg, dict):
            continue
        steps = leg.get("steps")
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict):
                continue
            step_properties = step.get("properties")
            text = step_properties.get("guidance") if isinstance(step_properties, dict) else None
            if isinstance(text, str) and text.strip():
                guidance.append(text.strip())
            path = step.get("path")
            points = path.get("points") if isinstance(path, dict) else None
            if not isinstance(points, list):
                continue
            for point in points:
                if not isinstance(point, list) or len(point) != 2:
                    continue
                longitude, latitude = point
                if (
                    type(longitude) not in (int, float) or type(latitude) not in (int, float)
                    or not -180 <= longitude <= 180 or not -90 <= latitude <= 90
                ):
                    continue
                position = (longitude, latitude)
                if not path_points or path_points[-1] != position:
                    path_points.append(position)

    walking_time = properties.get("totalTime")
    landing_url = properties.get("landingUrl")
    return success(
        {
            "distance_m": distance,
            "walking_time_seconds": (
                walking_time if type(walking_time) is int and walking_time >= 0 else None
            ),
            "map_url": landing_url if isinstance(landing_url, str) and landing_url else None,
            "guidance": guidance,
            "path_points": path_points,
        }
    )
