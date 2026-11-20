from contextvars import ContextVar
from time import monotonic
from typing import Any, Literal, TypedDict

import requests
from langchain_core.tools import BaseTool
from pydantic import ValidationError


class ToolError(TypedDict):
    code: str
    message: str


class ToolSuccess(TypedDict):
    ok: Literal[True]
    data: dict[str, Any]


class ToolFailure(TypedDict):
    ok: Literal[False]
    error: ToolError


ToolResult = ToolSuccess | ToolFailure
_request_deadline: ContextVar[float | None] = ContextVar(
    "tool_request_deadline", default=None
)


def success(data: dict[str, Any]) -> ToolSuccess:
    return {"ok": True, "data": data}


def failure(code: str, message: str) -> ToolFailure:
    return {"ok": False, "error": {"code": code, "message": message}}


def invoke_tool(
    tool: BaseTool, arguments: dict[str, Any], *, deadline: float | None = None
) -> ToolResult:
    """Run a tool and report input validation errors in the common format."""
    deadline_token = _request_deadline.set(deadline)
    try:
        return tool.invoke(arguments)
    except ValidationError:
        return failure("INVALID_INPUT", "조회에 필요한 입력값을 확인해 주세요.")
    finally:
        _request_deadline.reset(deadline_token)


def get_json(
    url: str,
    *,
    timeout: tuple[float, float],
    params: dict[str, str | int | float] | None = None,
    headers: dict[str, str] | None = None,
) -> ToolResult:
    """Fetch a JSON object and convert transport errors into tool errors."""
    deadline = _request_deadline.get()
    if deadline is not None:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return failure("TIMEOUT", "외부 API 조회 시간이 초과됐어요.")
        connect_timeout = min(timeout[0], remaining / 2)
        timeout = (connect_timeout, min(timeout[1], remaining - connect_timeout))

    try:
        response = requests.get(url, params=params, headers=headers, timeout=timeout)
    except requests.Timeout:
        return failure("TIMEOUT", "외부 서비스 응답이 지연됐어요.")
    except requests.RequestException:
        return failure("UPSTREAM_ERROR", "외부 서비스에 연결할 수 없어요.")

    status = response.status_code
    if status == 400:
        try:
            error_data = response.json()
        except ValueError:
            error_data = None
        if isinstance(error_data, dict) and error_data.get("code") == -10:
            return failure("RATE_LIMITED", "외부 서비스의 호출 한도에 도달했어요.")
        return failure("INVALID_INPUT", "외부 서비스의 조회 조건을 확인해 주세요.")
    if status in (401, 403):
        return failure("AUTH_ERROR", "외부 서비스 인증 설정을 확인해 주세요.")
    if status == 404:
        return failure("NOT_FOUND", "요청한 정보를 찾지 못했어요.")
    if status == 429:
        return failure("RATE_LIMITED", "외부 서비스의 호출 한도에 도달했어요.")
    if not 200 <= status < 300:
        return failure("UPSTREAM_ERROR", "외부 서비스가 일시적으로 응답하지 않아요.")

    try:
        data = response.json()
    except ValueError:
        return failure("INVALID_RESPONSE", "외부 서비스 응답을 읽을 수 없어요.")

    if not isinstance(data, dict):
        return failure("INVALID_RESPONSE", "외부 서비스 응답 형식이 올바르지 않아요.")

    return success(data)
