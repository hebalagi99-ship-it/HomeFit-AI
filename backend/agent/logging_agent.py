from logging import getLogger

from ..db import HomeFitDB


logger = getLogger(__name__)


class LoggingAgent:
    """Collect published events for one execution and commit them in order."""

    def __init__(self, db: HomeFitDB):
        self.db = db
        self.events: list[dict] = []

    def receive(self, event: dict) -> None:
        self.events.append(event)

    def flush(self) -> None:
        if not self.events:
            return
        try:
            self.db.append_logs(self.events)
        except Exception:
            logger.warning("Agent execution logs could not be saved")
        finally:
            self.events.clear()
