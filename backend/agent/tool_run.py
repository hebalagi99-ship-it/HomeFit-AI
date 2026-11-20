import json
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from typing import Any

from langchain_core.tools import BaseTool
from pydantic import BaseModel, ValidationError

from ..tools.common import ToolResult, failure, invoke_tool
from .events import emit


current_tools = ContextVar("current_tools", default=None)
TOOL_TIME_BUDGET_SECONDS = 20.0


@contextmanager
def shared_tools():
    token = current_tools.set(ToolRun())
    try:
        yield
    finally:
        current_tools.reset(token)


def tool_step(tool: str, arguments: dict, *, after: list[str] | None = None, when: str) -> dict:
    return {"tool": tool, "arguments": arguments, "after": after or [], "when": when}


def record_tool_plan(steps: list[dict]) -> list[dict]:
    emit("TOOL_PLAN_READY", {"steps": [
        {**step, "arguments": {key: value for key, value in step["arguments"].items() if key not in {"latitude", "longitude"}}}
        for step in steps
    ]})
    return steps


def request_summary(name: str, arguments: dict) -> dict:
    numeric_fields = ("exercise_id", "category_id", "equipment_id", "limit", "offset")
    summary = {key: arguments[key] for key in numeric_fields if type(arguments.get(key)) is int}
    if name == "get_weather":
        summary.update({key: arguments[key] for key in ("start_at", "end_at") if key in arguments})
    if name in {"search_exercises", "search_places"}:
        summary["has_keyword"] = bool(arguments.get("query"))
    if name == "search_nutrition":
        summary["has_food_name"] = bool(arguments.get("food_name"))
        if arguments.get("food_code"):
            summary["food_code"] = arguments["food_code"]
    return summary


def response_summary(name: str, result: ToolResult) -> dict:
    if not result["ok"]:
        return {"ok": False, "error_code": result["error"]["code"]}
    data = result["data"]
    summary = {"ok": True}
    if name == "search_exercises":
        summary["exercise_ids"] = [item["exercise_id"] for item in data["items"]]
    elif name == "search_nutrition":
        summary["food_codes"] = [item["food_code"] for item in data["items"]]
        if data.get("reference_date"):
            summary["reference_date"] = data["reference_date"]
    elif name == "get_weather":
        summary["coverage_complete"] = data["coverage_complete"]
        summary["rain_probability_pct"] = [
            row.get("precipitation_probability_pct") for row in data["hourly"]
        ]
    for field in ("exercise_id", "total_count", "distance_m"):
        if type(data.get(field)) is int:
            summary[field] = data[field]
    return summary


class ToolRun:
    """Share the external-call budget and results within one agent request."""

    def __init__(self, invoke=invoke_tool, *, shared=None):
        self._budget = shared or self
        self._remaining_seconds = TOOL_TIME_BUDGET_SECONDS
        self.trace: list[dict[str, Any]] = []
        self._results: dict[str, ToolResult] = {}
        self._retry_used = False
        self._invoke = invoke

    @classmethod
    def for_request(cls, invoke=invoke_tool):
        return cls(invoke, shared=current_tools.get())

    @property
    def time_remaining(self) -> bool:
        return self._budget._remaining_seconds > 0

    def call(self, tool: BaseTool, arguments: dict[str, Any]) -> ToolResult:
        canonical = arguments
        schema = tool.args_schema
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            try:
                canonical = schema.model_validate(arguments).model_dump(mode="json")
            except ValidationError:
                pass
        cache_key = json.dumps([tool.name, canonical], sort_keys=True, default=str)
        cached = self._budget._results.get(cache_key)
        if cached is not None:
            return cached
        if not self.time_remaining:
            emit("ERROR_OCCURRED", {"code": "TOOL_BUDGET_EXHAUSTED"}, tool=tool.name)
            return failure("TOOL_BUDGET_EXHAUSTED", "이 요청의 외부 API 조회 시간이 모두 사용돼 조회를 실행하지 못했어요.")

        while True:
            emit("TOOL_CALLED", request_summary(tool.name, arguments), tool=tool.name)
            started = monotonic()
            result = self._invoke(tool, arguments, deadline=started + self._budget._remaining_seconds)
            elapsed = monotonic() - started
            self._budget._remaining_seconds = max(0.0, self._budget._remaining_seconds - elapsed)
            elapsed_ms = round(elapsed * 1000)
            emit("TOOL_RESULT", response_summary(tool.name, result), tool=tool.name, elapsed_ms=elapsed_ms)
            entry = {
                "name": tool.name,
                "arguments": arguments,
                "ok": result["ok"],
                "elapsed_ms": elapsed_ms,
            }
            if not result["ok"]:
                entry["error_code"] = result["error"]["code"]
                emit("ERROR_OCCURRED", {"code": entry["error_code"]}, tool=tool.name)
            self.trace.append(entry)
            if (
                result["ok"]
                or result["error"]["code"] not in {"TIMEOUT", "UPSTREAM_ERROR"}
                or self._budget._retry_used
                or not self.time_remaining
            ):
                self._budget._results[cache_key] = result
                return result
            self._budget._retry_used = True
