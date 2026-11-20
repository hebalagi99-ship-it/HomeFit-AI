import re

from pydantic import BaseModel, ConfigDict


NO_RUNNING = re.compile(
    r"(?:달리기|러닝|런닝|조깅|뛰(?:기|는\s*것|는\s*건|는\s*거|는\s*게|고\s*싶지)|점프)"
    r"\s*(?:은|는|을|를|도)?\s*(?:싫|빼|제외|금지|말고|않|없이|안\s*(?:해|하|할))"
)
NO_KNEE_LOAD = re.compile(
    r"무릎(?:에|은|이|을)?\s*[^.!?\n]{0,32}?(?:부담|무리|충격)"
    r"(?:\s*[^.!?\n]{0,24}?)?(?:빼|제외|피하|싫|없|적(?:은|게|었)|덜|줄(?:이|여)|안\s*가)"
)
CARDIO = re.compile(r"유산소|심폐")
NO_CARDIO = re.compile(r"(?:유산소|심폐)(?:은|는|를|도)?\s*(?:빼|제외|없이|말고|싫)")


class HomePreferences(BaseModel):
    model_config = ConfigDict(frozen=True)

    cardio: bool = False
    cardio_only: bool = False
    avoid_running: bool = False
    avoid_knee_load: bool = False
    high_effort: bool = False

    @property
    def constrained(self) -> bool:
        return self.cardio or self.avoid_running or self.avoid_knee_load


def home_preferences(message: str, previous: dict | None = None) -> HomePreferences:
    saved = HomePreferences.model_validate(previous or {})
    return HomePreferences(
        cardio=not NO_CARDIO.search(message) and bool(saved.cardio or CARDIO.search(message)),
        cardio_only=bool(saved.cardio_only or re.search(r"유산소(?:\s*운동)?\s*만", message)),
        avoid_running=bool(saved.avoid_running or NO_RUNNING.search(message)),
        avoid_knee_load=bool(saved.avoid_knee_load or NO_KNEE_LOAD.search(message)),
        high_effort=bool(saved.high_effort or re.search(r"빡세|강도\s*(?:높|있)|고강도|강하게", message)),
    )
