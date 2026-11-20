from datetime import timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv


SEOUL = timezone(timedelta(hours=9), "Asia/Seoul")


def load_environment() -> None:
    """Load environment variables from the project root."""
    project_root = Path(__file__).resolve().parents[1]
    load_dotenv(project_root / ".env", override=False)
