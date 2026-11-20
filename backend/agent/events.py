from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
from logging import getLogger
from time import monotonic


logger = getLogger(__name__)
current_execution = ContextVar("current_execution", default=None)
current_stage = ContextVar("current_stage", default=None)


class EventStream:
    def __init__(self, session_id: str, execution_id: str):
        self.session_id = session_id
        self.execution_id = execution_id
        self.sequence = 0
        self.subscribers: list[Callable[[dict], None]] = []

    def subscribe(self, subscriber: Callable[[dict], None]) -> None:
        self.subscribers.append(subscriber)

    @contextmanager
    def activate(self) -> Iterator[None]:
        token = current_execution.set(self)
        try:
            yield
        finally:
            current_execution.reset(token)

    def publish(self, event_type: str, data: dict, tool: str | None, elapsed_ms: int | None) -> None:
        self.sequence += 1
        event = {
            "session_id": self.session_id,
            "execution_id": self.execution_id,
            "sequence": self.sequence,
            "event_type": event_type,
            "stage": current_stage.get(),
            "tool": tool,
            "data": data,
            "elapsed_ms": elapsed_ms,
            "occurred_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        }
        for subscriber in self.subscribers:
            try:
                subscriber(event)
            except Exception:
                logger.warning("Agent event subscriber failed")


def emit(event_type: str, data: dict | None = None, *, tool: str | None = None, elapsed_ms: int | None = None):
    execution = current_execution.get()
    if execution is not None:
        execution.publish(event_type, data or {}, tool, elapsed_ms)


def trace_node(name: str, node):
    @wraps(node)
    def traced(state):
        token = current_stage.set(name)
        started = monotonic()
        emit("NODE_STARTED")
        try:
            return node(state)
        except Exception:
            emit("ERROR_OCCURRED", {"code": "NODE_FAILED"})
            raise
        finally:
            emit("NODE_FINISHED", elapsed_ms=round((monotonic() - started) * 1000))
            current_stage.reset(token)

    return traced
