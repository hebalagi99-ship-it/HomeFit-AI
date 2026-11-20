import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import SEOUL
from .domain.meals import MealReplacement, PreparedMeals
from .domain.plans import PlanDraft, PlanPatch, seoul_time
from .domain.workouts import PLANNED_EXERCISE_PENALTY


DEFAULT_DB = Path(__file__).resolve().parents[1] / "homefit.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    id TEXT PRIMARY KEY,
    settings TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS running_courses (
    profile_id TEXT PRIMARY KEY REFERENCES profiles(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    course TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workout_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('home', 'running')),
    workout_date TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds > 0),
    details TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS plans_by_date ON workout_plans(profile_id, workout_date, start_at);
CREATE TABLE IF NOT EXISTS plan_exercises (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL REFERENCES workout_plans(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    exercise TEXT NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0 CHECK (completed IN (0, 1)),
    UNIQUE (plan_id, position)
);
CREATE TABLE IF NOT EXISTS workout_completions (
    plan_exercise_id INTEGER PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    exercise_id INTEGER NOT NULL,
    completed_on TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS completions_by_day ON workout_completions(profile_id, completed_on);
CREATE TABLE IF NOT EXISTS agent_sessions (
    id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    context TEXT NOT NULL DEFAULT '{}',
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_proposals (
    execution_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
    draft TEXT NOT NULL,
    target_id INTEGER,
    target_updated_at TEXT,
    replan INTEGER NOT NULL CHECK (replan IN (0, 1)),
    applied_plan_id INTEGER
);
CREATE TABLE IF NOT EXISTS agent_logs (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
    execution_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    stage TEXT,
    tool TEXT,
    data TEXT NOT NULL,
    elapsed_ms INTEGER,
    occurred_at TEXT NOT NULL,
    UNIQUE (session_id, execution_id, sequence)
);
CREATE INDEX IF NOT EXISTS logs_by_session ON agent_logs(session_id, id);
CREATE TABLE IF NOT EXISTS meal_recommendation_history (
    recommendation_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    menu_id TEXT NOT NULL,
    primary_ingredient TEXT NOT NULL,
    recommended_at TEXT NOT NULL,
    meal TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS meal_history_by_time
    ON meal_recommendation_history(profile_id, recommended_at DESC);
CREATE TABLE IF NOT EXISTS meal_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    recommendation_id TEXT NOT NULL REFERENCES meal_recommendation_history(recommendation_id),
    meal_date TEXT NOT NULL,
    start_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (profile_id, recommendation_id, start_at)
);
CREATE INDEX IF NOT EXISTS meal_plans_by_date ON meal_plans(profile_id, meal_date, start_at);
"""

MEAL_REPEAT_DAYS = 14


class RecordNotFound(LookupError):
    pass


class RecordConflict(ValueError):
    pass


class MealBatchConflict(RecordConflict):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def interval(start: datetime, duration: int) -> tuple[str, str, str]:
    local = seoul_time(start)
    try:
        end = local + timedelta(seconds=duration)
    except OverflowError as error:
        raise ValueError("운동 종료 시각의 범위를 확인해 주세요.") from error
    return local.date().isoformat(), local.isoformat(timespec="microseconds"), end.isoformat(timespec="microseconds")


class HomeFitDB:
    def __init__(self, path: str | Path = DEFAULT_DB):
        self.path = path

    @contextmanager
    def connect(self, *, write: bool = False, timeout: float = 5.0):
        connection = sqlite3.connect(self.path, timeout=timeout)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect(write=True) as connection:
            connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            connection.execute("INSERT OR IGNORE INTO profiles(id) VALUES ('local')")
            connection.execute("""INSERT OR IGNORE INTO workout_completions
                (plan_exercise_id, profile_id, exercise_id, completed_on)
                SELECT item.id, plan.profile_id, json_extract(item.exercise, '$.exercise_id'), plan.workout_date
                FROM plan_exercises AS item JOIN workout_plans AS plan ON plan.id = item.plan_id
                WHERE item.completed = 1 AND plan.kind = 'home'
                    AND json_type(item.exercise, '$.exercise_id') = 'integer'""")

    def create_profile(self, profile_id: str) -> None:
        with self.connect(write=True) as connection:
            connection.execute("INSERT OR IGNORE INTO profiles(id) VALUES (?)", (profile_id,))

    def _profile(self, connection, profile_id: str) -> dict:
        row = connection.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if row is None:
            raise RecordNotFound("사용자 프로필을 찾을 수 없어요.")
        return {"id": row["id"], **json.loads(row["settings"])}

    def get_profile(self, profile_id: str) -> dict:
        with self.connect() as connection:
            return self._profile(connection, profile_id)

    def update_profile(self, profile_id: str, changes: dict) -> dict:
        with self.connect(write=True) as connection:
            settings = self._profile(connection, profile_id)
            changed = {key for key, value in changes.items() if settings.get(key) != value}
            settings.update(changes)
            settings.pop("id")
            connection.execute("UPDATE profiles SET settings = ? WHERE id = ?", (encode(settings), profile_id))
            self._refresh_session_defaults(connection, profile_id, changed)
            return {"id": profile_id, **settings}

    def set_exercise_exclusion(self, profile_id: str, exercise: int | str, *, name: str | None = None) -> dict:
        if name is not None and (type(exercise) is not int or exercise <= 0):
            raise ValueError("제외할 운동을 확인해 주세요.")
        value = str(exercise)
        with self.connect(write=True) as connection:
            settings = self._profile(connection, profile_id)
            settings.pop("id")
            excluded = [item for item in settings.get("excluded_exercises", []) if item != value]
            names = settings.get("excluded_exercise_names", {})
            if name is None:
                names.pop(value, None)
            else:
                if len(excluded) >= 20:
                    raise ValueError("제외 운동은 최대 20개까지 등록할 수 있어요.")
                excluded.append(value)
                names[value] = name
            settings.update(excluded_exercises=excluded, excluded_exercise_names=names)
            connection.execute("UPDATE profiles SET settings = ? WHERE id = ?", (encode(settings), profile_id))
        return {"id": profile_id, **settings}

    def _refresh_session_defaults(self, connection, profile_id: str, changed: set[str]) -> None:
        home = changed & {"available_minutes"}
        running = changed & {"available_minutes", "max_rain_probability_pct", "allow_indoor", "weight_kg"}
        if "equipment_ids" in changed:
            home.update({"equipment_id", "owned", "query"})
            running.add("indoor_equipment_id")
        if not home and not running:
            return
        sessions = connection.execute(
            "SELECT id, context FROM agent_sessions WHERE profile_id = ?", (profile_id,)
        ).fetchall()
        for session in sessions:
            context = json.loads(session["context"])
            for key, fields in (("home_conditions", home), ("running_conditions", running)):
                for field in fields:
                    context.get(key, {}).pop(field, None)
            connection.execute(
                "UPDATE agent_sessions SET context = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
                (encode(context), utc_now(), session["id"]),
            )

    def save_course(self, profile_id: str, name: str, course: dict) -> dict:
        updated_at = utc_now()
        with self.connect(write=True) as connection:
            self._profile(connection, profile_id)
            connection.execute(
                """INSERT INTO running_courses VALUES (?, ?, ?, ?)
                   ON CONFLICT(profile_id) DO UPDATE SET
                       name = excluded.name, course = excluded.course, updated_at = excluded.updated_at""",
                (profile_id, name, encode(course), updated_at),
            )
        return {"name": name, "course": course, "updated_at": updated_at}

    def get_course(self, profile_id: str) -> dict | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM running_courses WHERE profile_id = ?", (profile_id,)
            ).fetchone()
            if row is None:
                return None
            return {"name": row["name"], "course": json.loads(row["course"]), "updated_at": row["updated_at"]}

    def meal_history(self, profile_id: str) -> tuple[set[str], list[str]]:
        cutoff = datetime.fromisoformat(utc_now()) - timedelta(days=MEAL_REPEAT_DAYS)
        with self.connect() as connection:
            recent_menus = connection.execute(
                """SELECT menu_id FROM meal_recommendation_history
                   WHERE profile_id = ? AND recommended_at >= ?""",
                (profile_id, cutoff.isoformat(timespec="microseconds")),
            ).fetchall()
            recent_primary = connection.execute(
                """SELECT primary_ingredient FROM meal_recommendation_history
                   WHERE profile_id = ? ORDER BY recommended_at DESC, rowid DESC LIMIT 3""",
                (profile_id,),
            ).fetchall()
        return {row["menu_id"] for row in recent_menus}, [row["primary_ingredient"] for row in recent_primary]

    def latest_meal(self, profile_id: str) -> dict | None:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT meal, recommended_at FROM meal_recommendation_history
                   WHERE profile_id = ? ORDER BY recommended_at DESC, rowid DESC LIMIT 1""",
                (profile_id,),
            ).fetchone()
            return {**json.loads(row["meal"]), "recommended_at": row["recommended_at"]} if row else None

    def recent_meal_sides(self, profile_id: str) -> list[str]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT meal FROM meal_recommendation_history WHERE profile_id = ?
                   ORDER BY recommended_at DESC, rowid DESC LIMIT 3""", (profile_id,),
            ).fetchall()
        return [item["food"]["food_code"] for row in rows for item in json.loads(row["meal"]).get("items", [])[1:]
                if item.get("food", {}).get("food_code")]

    def save_meal(self, profile_id: str, meal: dict, primary_ingredient: str) -> bool:
        with self.connect(write=True) as connection:
            now = utc_now()
            cutoff = datetime.fromisoformat(now) - timedelta(days=MEAL_REPEAT_DAYS)
            repeated = connection.execute(
                """SELECT 1 FROM meal_recommendation_history
                   WHERE profile_id = ? AND menu_id = ? AND recommended_at >= ?""",
                (profile_id, meal["menu_id"], cutoff.isoformat(timespec="microseconds")),
            ).fetchone()
            if repeated:
                return False
            self._insert_meal(connection, profile_id, meal, primary_ingredient, now)
            return True

    def _insert_meal(self, connection, profile_id: str, meal: dict, primary_ingredient: str, now: str) -> None:
        connection.execute(
            """INSERT INTO meal_recommendation_history
               (recommendation_id, profile_id, menu_id, primary_ingredient, recommended_at, meal)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (meal["recommendation_id"], profile_id, meal["menu_id"], primary_ingredient, now, encode(meal)),
        )

    def save_daily_meals(self, profile_id: str, meals: list[tuple[dict, str]], previous_menus: set[str]) -> bool:
        with self.connect(write=True) as connection:
            return self._store_recommendations(connection, profile_id, meals, previous_menus)

    def _store_recommendations(self, connection, profile_id: str, meals: list[tuple[dict, str]], previous_menus: set[str]) -> bool:
        now = utc_now()
        cutoff = datetime.fromisoformat(now) - timedelta(days=MEAL_REPEAT_DAYS)
        recent = connection.execute(
            """SELECT menu_id FROM meal_recommendation_history
               WHERE profile_id = ? AND recommended_at >= ?""",
            (profile_id, cutoff.isoformat(timespec="microseconds")),
        )
        newly_recommended = {row["menu_id"] for row in recent} - previous_menus
        if any(meal["menu_id"] in newly_recommended for meal, _ in meals):
            return False
        for meal, primary_ingredient in meals:
            self._insert_meal(connection, profile_id, meal, primary_ingredient, now)
        return True

    def _store_meal_batch(self, connection, profile_id: str, prepared: PreparedMeals, meal_times: list[tuple[str, datetime]]):
        meals = prepared.recommendations
        if ({meal["recommendation_id"] for meal, _ in meals} != {key for key, _ in meal_times}
                or len(meals) != len(meal_times) or len({meal["menu_id"] for meal, _ in meals}) != len(meals)
                or len({start for _, start in meal_times}) != len(meals)):
            raise MealBatchConflict("끼니 수, 식사 시각 또는 메뉴 중복 조건을 확인해 주세요.")
        for _, start in meal_times:
            local = seoul_time(start)
            occupied = connection.execute(
                "SELECT 1 FROM meal_plans WHERE profile_id = ? AND start_at = ?",
                (profile_id, local.isoformat(timespec="microseconds")),
            ).fetchone()
            if occupied:
                raise MealBatchConflict(f"{local:%Y-%m-%d %H:%M}에 이미 식단이 있어요. 해당 식사 시간을 바꿔 주세요.")
        if not self._store_recommendations(connection, profile_id, meals, prepared.recent_ids):
            raise MealBatchConflict("추천을 만드는 동안 식단 이력이 바뀌었어요. 식단을 다시 요청해 주세요.")

    def _meal_plan(self, connection, profile_id: str, plan_id: int) -> dict:
        row = connection.execute(
            """SELECT plans.*, history.meal FROM meal_plans AS plans
               JOIN meal_recommendation_history AS history USING (recommendation_id)
               WHERE plans.profile_id = ? AND plans.id = ?""",
            (profile_id, plan_id),
        ).fetchone()
        if row is None:
            raise RecordNotFound("식단 일정을 찾을 수 없어요.")
        return self._meal_plan_data(row)

    def _meal_plan_data(self, row) -> dict:
        meal = json.loads(row["meal"])
        return {**dict(row), "start_at": row["start_at"] or None, "meal": meal, "title": meal["name"], "kind": "meal"}

    def list_meal_plans(self, profile_id: str, first_day: date, last_day: date) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT plans.*, history.meal FROM meal_plans AS plans
                   JOIN meal_recommendation_history AS history USING (recommendation_id)
                   WHERE plans.profile_id = ? AND meal_date BETWEEN ? AND ?
                   ORDER BY meal_date, start_at = '', start_at, id""",
                (profile_id, first_day.isoformat(), last_day.isoformat()),
            ).fetchall()
        return [self._meal_plan_data(row) for row in rows]

    def get_meal_plan(self, profile_id: str, plan_id: int) -> dict:
        with self.connect() as connection:
            return self._meal_plan(connection, profile_id, plan_id)

    def _replace_saved_meal(self, connection, profile_id: str, replacement: MealReplacement) -> dict:
        target = replacement.target
        try:
            current = self._meal_plan(connection, profile_id, target["id"])
        except RecordNotFound as error:
            raise RecordConflict("바꾸려던 식단 일정이 삭제됐어요.") from error
        if any(current[key] != target[key] for key in ("start_at", "recommendation_id")):
            raise RecordConflict("바꾸려던 식단이 갱신됐어요. 플래너에서 다시 확인해 주세요.")
        prepared = replacement.prepared
        (meal, _), = prepared.recommendations
        repeated = connection.execute(
            """SELECT 1 FROM meal_plans AS plan
               JOIN meal_recommendation_history AS history USING (recommendation_id)
               WHERE plan.profile_id = ? AND plan.meal_date = ? AND plan.id != ? AND history.menu_id = ?""",
            (profile_id, current["meal_date"], current["id"], meal["menu_id"]),
        ).fetchone()
        if repeated or not self._store_recommendations(connection, profile_id, prepared.recommendations, prepared.recent_ids):
            raise RecordConflict("식단 이력이 바뀌었어요. 바꿀 끼니를 다시 확인해 주세요.")
        connection.execute("UPDATE meal_plans SET recommendation_id = ? WHERE id = ?",
                           (meal["recommendation_id"], current["id"]))
        return {
            "id": current["id"], "kind": "meal", "recommendation_id": meal["recommendation_id"],
            "occupied": False, "meal_date": current["meal_date"], "start_at": current["start_at"],
        }

    def save_meal_plan(self, profile_id: str, recommendation_id: str, start_at: datetime) -> dict:
        with self.connect(write=True) as connection:
            plan_id = self._insert_meal_plan(connection, profile_id, recommendation_id, start_at)
            return self._meal_plan(connection, profile_id, plan_id)

    def _insert_meal_plan(self, connection, profile_id: str, recommendation_id: str, when: datetime | date) -> int:
        start = seoul_time(when) if isinstance(when, datetime) else None
        meal_day = start.date() if start else when
        normalized = start.isoformat(timespec="microseconds") if start else ""
        recommendation = connection.execute(
            """SELECT 1 FROM meal_recommendation_history WHERE recommendation_id = ? AND profile_id = ?""",
            (recommendation_id, profile_id),
        ).fetchone()
        if recommendation is None:
            raise RecordNotFound("저장할 식단 추천을 찾을 수 없어요.")
        connection.execute(
            """INSERT INTO meal_plans(profile_id, recommendation_id, meal_date, start_at, created_at)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT(profile_id, recommendation_id, start_at) DO NOTHING""",
            (profile_id, recommendation_id, meal_day.isoformat(), normalized, utc_now()),
        )
        saved = connection.execute(
            "SELECT id FROM meal_plans WHERE profile_id = ? AND recommendation_id = ? AND start_at = ?",
            (profile_id, recommendation_id, normalized),
        ).fetchone()
        return saved["id"]

    def _schedule_recommended_meal(self, connection, profile_id: str, recommendation_id: str, start_at: datetime) -> dict:
        normalized = seoul_time(start_at).isoformat(timespec="microseconds")
        existing = connection.execute(
            """SELECT id, recommendation_id FROM meal_plans
               WHERE profile_id = ? AND start_at = ? ORDER BY recommendation_id = ? DESC, id LIMIT 1""",
            (profile_id, normalized, recommendation_id),
        ).fetchone()
        occupied = existing is not None and existing["recommendation_id"] != recommendation_id
        plan_id = existing["id"] if existing else self._insert_meal_plan(connection, profile_id, recommendation_id, start_at)
        return {
            "id": plan_id, "kind": "meal", "recommendation_id": recommendation_id, "occupied": occupied,
            "meal_date": seoul_time(start_at).date().isoformat(), "start_at": normalized,
        }

    def update_meal_plan(self, profile_id: str, plan_id: int, start_at: datetime) -> dict:
        start = seoul_time(start_at)
        normalized = start.isoformat(timespec="microseconds")
        with self.connect(write=True) as connection:
            plan = self._meal_plan(connection, profile_id, plan_id)
            overlap = connection.execute(
                """SELECT 1 FROM meal_plans
                   WHERE profile_id = ? AND recommendation_id = ? AND start_at = ? AND id != ?""",
                (profile_id, plan["recommendation_id"], normalized, plan_id),
            ).fetchone()
            if overlap:
                raise RecordConflict("같은 식단을 같은 시각에 이미 저장했어요.")
            connection.execute(
                "UPDATE meal_plans SET meal_date = ?, start_at = ? WHERE id = ?",
                (start.date().isoformat(), normalized, plan_id),
            )
            return self._meal_plan(connection, profile_id, plan_id)

    def delete_meal_plan(self, profile_id: str, plan_id: int) -> None:
        with self.connect(write=True) as connection:
            if connection.execute(
                "DELETE FROM meal_plans WHERE profile_id = ? AND id = ?", (profile_id, plan_id)
            ).rowcount != 1:
                raise RecordNotFound("식단 일정을 찾을 수 없어요.")

    def _plan_row(self, connection, profile_id: str, plan_id: int, *, draft: bool | None = None):
        row = connection.execute(
            "SELECT * FROM workout_plans WHERE id = ? AND profile_id = ?", (plan_id, profile_id)
        ).fetchone()
        if row is None or (draft is not None and draft != (row["start_at"] == "")):
            raise RecordNotFound("운동 일정을 찾을 수 없어요.")
        return row

    def _plan_detail(self, connection, row) -> dict:
        items = connection.execute(
            "SELECT * FROM plan_exercises WHERE plan_id = ? ORDER BY position", (row["id"],)
        ).fetchall()
        return {
            **dict(row),
            "schedule_status": "confirmed" if row["start_at"] else "draft",
            "start_at": row["start_at"] or None,
            "end_at": row["end_at"] or None,
            "details": json.loads(row["details"]),
            "checklist": [
                {"id": item["id"], **json.loads(item["exercise"]), "completed": bool(item["completed"])}
                for item in items
            ],
        }

    def get_plan(self, profile_id: str, plan_id: int, *, draft: bool | None = None) -> dict:
        with self.connect() as connection:
            return self._plan_detail(connection, self._plan_row(connection, profile_id, plan_id, draft=draft))

    def list_plans(self, profile_id: str, first_day: date, last_day: date, *, draft: bool = False) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT * FROM workout_plans WHERE profile_id = ? AND workout_date BETWEEN ? AND ?
                   AND (start_at = '') = ? ORDER BY workout_date, start_at, id""",
                (profile_id, first_day.isoformat(), last_day.isoformat(), draft),
            )
            return [self._plan_detail(connection, row) for row in rows]

    def home_exercise_penalties(
        self, profile_id: str, today: date, plan_day: date, *, exclude_plan_id: int | None = None,
    ) -> dict[int, int]:
        recent_days = 14
        monday = plan_day - timedelta(days=plan_day.weekday())
        with self.connect() as connection:
            completed = connection.execute(
                """SELECT exercise_id, completed_on FROM workout_completions
                   WHERE profile_id = ? AND completed_on BETWEEN ? AND ?""",
                (profile_id, (today - timedelta(days=recent_days - 1)).isoformat(), today.isoformat()),
            ).fetchall()
            planned = connection.execute(
                """SELECT json_extract(item.exercise, '$.exercise_id') AS exercise_id
                   FROM plan_exercises AS item JOIN workout_plans AS plan ON plan.id = item.plan_id
                   WHERE plan.profile_id = ? AND plan.kind = 'home' AND plan.id <> ?
                     AND plan.workout_date BETWEEN ? AND ?
                     AND item.completed = 0 AND json_type(item.exercise, '$.exercise_id') = 'integer'""",
                (profile_id, exclude_plan_id or 0, monday.isoformat(), (monday + timedelta(days=6)).isoformat()),
            ).fetchall()
        penalties: dict[int, int] = {}
        for row in completed:
            exercise_id = row["exercise_id"]
            age = (today - date.fromisoformat(row["completed_on"])).days
            penalties[exercise_id] = penalties.get(exercise_id, 0) + recent_days - age
        for row in planned:
            exercise_id = row["exercise_id"]
            penalties[exercise_id] = penalties.get(exercise_id, 0) + PLANNED_EXERCISE_PENALTY
        return penalties

    def _save_result(self, connection, profile_id: str, plan_id: int) -> dict:
        plan = self._plan_detail(connection, self._plan_row(connection, profile_id, plan_id))
        if plan["start_at"] is None:
            return {"plan": plan, "overlaps": []}
        overlaps = connection.execute(
            """SELECT id, title, start_at, end_at FROM workout_plans
               WHERE profile_id = ? AND id <> ? AND start_at <> '' AND start_at < ? AND end_at > ?
               ORDER BY start_at, id""",
            (profile_id, plan_id, plan["end_at"], plan["start_at"]),
        )
        return {"plan": plan, "overlaps": [dict(row) for row in overlaps]}

    def _save_draft(
        self, connection, profile_id: str, draft: PlanDraft, start_at: datetime | None,
        *, target_id: int | None = None, reset_day: bool = False, allow_date_change: bool = False,
    ) -> dict:
        if start_at is not None:
            day, start, end = interval(start_at, draft.duration_seconds)
        else:
            day = date.fromisoformat(draft.details["schedule_date"]).isoformat()
            # Keep date-only entries compatible with the existing NOT NULL time columns.
            start = end = ""
        now = utc_now()
        values = (draft.title, draft.kind, day, start, end, draft.duration_seconds, encode(draft.details))
        if target_id is None:
            cursor = connection.execute(
                """INSERT INTO workout_plans
                   (profile_id, title, kind, workout_date, start_at, end_at, duration_seconds,
                    details, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (profile_id, *values, now, now),
            )
            plan_id = cursor.lastrowid
        else:
            old_plan = self._plan_row(connection, profile_id, target_id)
            if old_plan["workout_date"] != day and not allow_date_change:
                raise RecordConflict("재계획은 기존 일정과 같은 날짜에 적용해 주세요.")
            plan_id = target_id
            connection.execute(
                """UPDATE workout_plans SET title = ?, kind = ?, workout_date = ?, start_at = ?,
                   end_at = ?, duration_seconds = ?, details = ?, updated_at = ? WHERE id = ?""",
                (*values, now, plan_id),
            )
            connection.execute("DELETE FROM plan_exercises WHERE plan_id = ?", (plan_id,))
        connection.executemany(
            "INSERT INTO plan_exercises(plan_id, position, exercise) VALUES (?, ?, ?)",
            (
                (plan_id, position, encode(item.model_dump(mode="json", exclude={"completed"})))
                for position, item in enumerate(draft.checklist)
            ),
        )
        if reset_day:
            connection.execute(
                """UPDATE plan_exercises SET completed = 0 WHERE completed = 1 AND plan_id IN
                   (SELECT id FROM workout_plans WHERE profile_id = ? AND workout_date = ?)""",
                (profile_id, day),
            )
        return self._save_result(connection, profile_id, plan_id)

    def save_plan(self, profile_id: str, draft: PlanDraft) -> dict:
        if draft.start_at is None:
            raise ValueError("운동 시작 시각을 입력해 주세요.")
        with self.connect(write=True) as connection:
            self._profile(connection, profile_id)
            return self._save_draft(connection, profile_id, draft, draft.start_at)

    def _confirm_draft(self, connection, profile_id: str, row, start_at: datetime) -> dict:
        day, start, end = interval(start_at, row["duration_seconds"])
        if row["start_at"]:
            if row["start_at"] != start:
                raise RecordConflict("이미 확정된 일정이에요. 플래너에서 시작 시각을 수정해 주세요.")
        elif day != row["workout_date"]:
            raise RecordConflict("초안에 지정된 날짜의 시작 시각을 선택해 주세요.")
        elif row["kind"] == "running":
            raise RecordConflict("러닝은 시작 시각의 날씨와 운동 조건을 확인하고 확정해 주세요.")
        else:
            connection.execute(
                "UPDATE workout_plans SET start_at = ?, end_at = ?, updated_at = ? WHERE id = ?",
                (start, end, utc_now(), row["id"]),
            )
        return self._save_result(connection, profile_id, row["id"])

    def confirm_draft(self, profile_id: str, plan_id: int, start_at: datetime) -> dict:
        with self.connect(write=True) as connection:
            row = self._plan_row(connection, profile_id, plan_id)
            return self._confirm_draft(connection, profile_id, row, start_at)

    def update_plan(self, profile_id: str, plan_id: int, patch: PlanPatch) -> dict:
        with self.connect(write=True) as connection:
            row = self._plan_row(connection, profile_id, plan_id, draft=False)
            if (row["kind"] == "running" and patch.start_at is not None
                    and patch.start_at != datetime.fromisoformat(row["start_at"])):
                raise RecordConflict("러닝 날짜나 시작 시각을 바꾸려면 해당 시간대의 날씨를 확인해 주세요.")
            if patch.title is not None or patch.start_at is not None or patch.duration_seconds is not None:
                duration = patch.duration_seconds or row["duration_seconds"]
                start_at = patch.start_at or datetime.fromisoformat(row["start_at"])
                day, start, end = interval(start_at, duration)
                connection.execute(
                    """UPDATE workout_plans SET title = ?, workout_date = ?, start_at = ?, end_at = ?,
                       duration_seconds = ?, updated_at = ? WHERE id = ?""",
                    (patch.title or row["title"], day, start, end, duration, utc_now(), plan_id),
                )
            for item_id, completed in patch.completed.items():
                item = connection.execute(
                    "UPDATE plan_exercises SET completed = ? WHERE plan_id = ? AND id = ?",
                    (completed, plan_id, item_id),
                )
                if item.rowcount != 1:
                    raise RecordNotFound("일정의 운동 항목을 찾을 수 없어요.")
                if row["kind"] != "home":
                    continue
                if completed:
                    connection.execute(
                        """INSERT OR IGNORE INTO workout_completions (plan_exercise_id, profile_id, exercise_id, completed_on)
                           SELECT id, ?, json_extract(exercise, '$.exercise_id'), ? FROM plan_exercises
                           WHERE id = ? AND json_type(exercise, '$.exercise_id') = 'integer'""",
                        (profile_id, datetime.now(SEOUL).date().isoformat(), item_id),
                    )
                else:
                    connection.execute("DELETE FROM workout_completions WHERE plan_exercise_id = ?", (item_id,))
            return self._save_result(connection, profile_id, plan_id)

    def delete_plan(self, profile_id: str, plan_id: int, *, draft: bool = False) -> None:
        with self.connect(write=True) as connection:
            self._plan_row(connection, profile_id, plan_id, draft=draft)
            connection.execute("DELETE FROM workout_plans WHERE id = ?", (plan_id,))

    def delete_schedule(self, profile_id: str, *, week: tuple[date, date] | None = None) -> dict[str, int]:
        first, last = (day.isoformat() for day in (week or (date.min, date.max)))
        with self.connect(write=True) as connection:
            self._profile(connection, profile_id)
            connection.execute(
                """WITH scoped_plans AS (
                       SELECT id FROM workout_plans WHERE profile_id = ? AND workout_date BETWEEN ? AND ?
                   )
                   DELETE FROM plan_proposals
                   WHERE session_id IN (SELECT id FROM agent_sessions WHERE profile_id = ?)
                     AND (? OR applied_plan_id IN (SELECT id FROM scoped_plans)
                            OR target_id IN (SELECT id FROM scoped_plans)
                            OR coalesce(json_extract(draft, '$.details.schedule_date'),
                                        substr(json_extract(draft, '$.start_at'), 1, 10)) BETWEEN ? AND ?)""",
                (profile_id, first, last, profile_id, week is None, first, last),
            )
            workouts = connection.execute(
                """DELETE FROM workout_plans WHERE profile_id = ? AND workout_date BETWEEN ? AND ?
                   RETURNING id""",
                (profile_id, first, last),
            ).fetchall()
            meals = connection.execute(
                "DELETE FROM meal_plans WHERE profile_id = ? AND meal_date BETWEEN ? AND ?",
                (profile_id, first, last),
            ).rowcount
            self._forget_deleted_schedule(connection, profile_id, first, last, week is None,
                                          {row["id"] for row in workouts})
        return {"workouts": len(workouts), "meals": meals}

    def _forget_deleted_schedule(
        self, connection, profile_id: str, first: str, last: str, all_weeks: bool, plan_ids: set[int],
    ) -> None:
        def deleted(day: str | None) -> bool:
            return all_weeks or (day is not None and first <= day <= last)

        sessions = connection.execute("SELECT id, context FROM agent_sessions WHERE profile_id = ?", (profile_id,))
        for row in sessions.fetchall():
            context = json.loads(row["context"])
            pending = context.get("pending_weekly", [])
            kept = [entry for entry in pending if not deleted(entry["schedule"].get("date"))]
            if len(kept) != len(pending):
                context["pending_weekly"] = kept
                context.pop("weekly_reply", None)
            if deleted(context.get("pending_schedule", {}).get("date")):
                for field in ("pending_schedule", "pending_workout_request", "active_weekly", "weekly_reply"):
                    context.pop(field, None)
            if deleted(context.get("pending_home_equipment", {}).get("date")):
                context.pop("pending_home_equipment", None)
            if all_weeks or context.get("running_replan_target") in plan_ids:
                context.pop("running_replan_target", None)
            draft = context.get("last_draft", {})
            day = draft.get("details", {}).get("schedule_date") or (draft.get("start_at") or "")[:10] or None
            if deleted(day):
                context.pop("last_draft", None)
            # Reject proposals that were still being generated when the schedule was deleted.
            connection.execute("UPDATE agent_sessions SET context = ?, revision = revision + 1 WHERE id = ?",
                               (encode(context), row["id"]))

    def _session_row(self, connection, profile_id: str, session_id: str):
        row = connection.execute(
            "SELECT * FROM agent_sessions WHERE id = ? AND profile_id = ?", (session_id, profile_id)
        ).fetchone()
        if row is None:
            raise RecordNotFound("대화 세션을 찾을 수 없어요.")
        return row

    def open_session(self, profile_id: str, session_id: str) -> tuple[dict, int]:
        with self.connect(write=True) as connection:
            self._profile(connection, profile_id)
            connection.execute(
                "INSERT OR IGNORE INTO agent_sessions(id, profile_id, updated_at) VALUES (?, ?, ?)",
                (session_id, profile_id, utc_now()),
            )
            row = self._session_row(connection, profile_id, session_id)
            return json.loads(row["context"]), row["revision"]

    def save_turn(
        self, profile_id: str, session_id: str, revision: int, context: dict,
        execution_id: str, proposal: PlanDraft | None, target: dict | None, replan: bool,
        *, explicit_equipment_id: int | None = None, weekly_proposals: dict[str, PlanDraft] | None = None,
        meal_times: list[tuple[str, datetime]] | None = None,
        meal_draft: tuple[str, date] | None = None,
        prepared_meals: PreparedMeals | None = None,
        meal_replacement: MealReplacement | None = None,
        workout_edits: list[tuple[dict, PlanDraft]] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        saved = []
        with self.connect(write=True) as connection:
            row = self._session_row(connection, profile_id, session_id)
            if row["revision"] != revision:
                raise RecordConflict("대화 조건이 갱신됐어요. 최근 응답을 확인하고 다시 요청해 주세요.")
            if prepared_meals is not None:
                self._store_meal_batch(connection, profile_id, prepared_meals, meal_times or [])
            if explicit_equipment_id is not None:
                settings = self._profile(connection, profile_id)
                settings.pop("id")
                settings["equipment_ids"] = [explicit_equipment_id]
                connection.execute(
                    "UPDATE profiles SET settings = ? WHERE id = ?", (encode(settings), profile_id)
                )
            drafts = [
                (f"{execution_id}:{proposal_id}", draft, None, False)
                for proposal_id, draft in (weekly_proposals or {}).items()
            ]
            if proposal is not None:
                drafts.insert(0, (execution_id, proposal, target, replan))
            for key, draft, original, should_reset in drafts:
                applied_id = None
                if original is None and (draft.start_at or draft.details.get("schedule_date")):
                    created = self._save_draft(connection, profile_id, draft, draft.start_at)
                    plan = created["plan"]
                    applied_id = plan["id"]
                    saved.append({
                        **{name: plan[name] for name in ("id", "kind", "workout_date", "start_at", "schedule_status")},
                        "proposal_id": key.split(":")[-1] if key != execution_id else None,
                        "overlaps": created["overlaps"],
                    })
                connection.execute(
                    """INSERT INTO plan_proposals
                       (execution_id, session_id, draft, target_id, target_updated_at, replan, applied_plan_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        key, session_id, draft.model_dump_json(),
                        original["id"] if original else None,
                        original["updated_at"] if original else None,
                        should_reset, applied_id,
                    ),
                )
            saved_meals = [
                self._schedule_recommended_meal(connection, profile_id, recommendation_id, start_at)
                for recommendation_id, start_at in meal_times or ()
            ]
            if meal_draft:
                recommendation_id, meal_day = meal_draft
                plan_id = self._insert_meal_plan(connection, profile_id, recommendation_id, meal_day)
                saved_meals.append({
                    "id": plan_id, "kind": "meal", "recommendation_id": recommendation_id,
                    "occupied": False, "meal_date": meal_day.isoformat(), "start_at": None,
                })
            if meal_replacement:
                saved_meals.append(self._replace_saved_meal(connection, profile_id, meal_replacement))
            for original, draft in workout_edits or ():
                try:
                    current = self._plan_row(connection, profile_id, original["id"])
                except RecordNotFound as error:
                    raise RecordConflict("바꾸려던 운동 일정이 삭제됐어요. 플래너를 확인해 주세요.") from error
                if current["updated_at"] != original["updated_at"]:
                    raise RecordConflict("바꾸려던 운동 일정이 갱신됐어요. 플래너를 확인해 주세요.")
                changed = self._save_draft(connection, profile_id, draft, draft.start_at, target_id=original["id"],
                                           allow_date_change=original["kind"] == "running" == draft.kind)
                plan = changed["plan"]
                saved.append({
                    **{name: plan[name] for name in ("id", "kind", "workout_date", "start_at", "schedule_status")},
                    "overlaps": changed["overlaps"],
                })
            if entries := saved + [meal for meal in saved_meals if not meal["occupied"]]:
                references = [{"kind": entry["kind"], "id": entry["id"]} for entry in entries]
                if meal_replacement or workout_edits:
                    prior = context.get("last_planner_entries", [])
                    references = prior + [ref for ref in references if ref not in prior]
                context["last_planner_entries"] = references
            connection.execute(
                "UPDATE agent_sessions SET context = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
                (encode(context), utc_now(), session_id),
            )
        return saved, saved_meals

    def apply_proposal(
        self, profile_id: str, session_id: str, execution_id: str, *, start_at: datetime | None = None,
        proposal_id: str | None = None,
    ) -> dict:
        proposal_key = f"{execution_id}:{proposal_id}" if proposal_id else execution_id
        with self.connect(write=True) as connection:
            self._session_row(connection, profile_id, session_id)
            row = connection.execute(
                "SELECT * FROM plan_proposals WHERE execution_id = ? AND session_id = ?",
                (proposal_key, session_id),
            ).fetchone()
            if row is None:
                raise RecordNotFound("적용할 계획 초안을 찾을 수 없어요.")
            if row["applied_plan_id"] is not None:
                plan = self._plan_row(connection, profile_id, row["applied_plan_id"])
                if not plan["start_at"]:
                    if start_at is None:
                        raise ValueError("운동 시작 시각을 입력해 주세요.")
                    return self._confirm_draft(connection, profile_id, plan, start_at)
                return self._save_result(connection, profile_id, plan["id"])
            draft = PlanDraft.model_validate_json(row["draft"])
            if draft.kind == "running" and draft.start_at is None:
                raise RecordConflict("러닝은 시작 시각의 날씨와 운동 조건을 확인하고 확정해 주세요.")
            if draft.start_at is not None and start_at is not None and seoul_time(start_at) != draft.start_at:
                raise RecordConflict("초안에 들어 있는 시작 시각으로 적용해 주세요.")
            start = draft.start_at or start_at
            if start is None:
                raise ValueError("운동 시작 시각을 입력해 주세요.")
            if (day := draft.details.get("schedule_date")) and seoul_time(start).date().isoformat() != day:
                raise RecordConflict(f"초안에 지정한 {day}의 시작 시각을 선택해 주세요.")
            running_start_update = draft.details.pop("running_start_update", False)
            allow_date_change = False
            if row["target_id"] is not None:
                target = self._plan_row(connection, profile_id, row["target_id"])
                if target["updated_at"] != row["target_updated_at"]:
                    raise RecordConflict("운동 일정이 수정됐어요. 최신 일정으로 다시 초안을 만들어 주세요.")
                allow_date_change = bool(running_start_update and target["kind"] == "running")
            result = self._save_draft(
                connection, profile_id, draft, start,
                target_id=row["target_id"], reset_day=bool(row["replan"]), allow_date_change=allow_date_change,
            )
            connection.execute(
                "UPDATE plan_proposals SET applied_plan_id = ? WHERE execution_id = ?",
                (result["plan"]["id"], proposal_key),
            )
            return result

    def append_logs(self, events: list[dict]) -> None:
        with self.connect(write=True, timeout=0.25) as connection:
            connection.executemany(
                """INSERT INTO agent_logs
                   (session_id, execution_id, sequence, event_type, stage, tool, data, elapsed_ms, occurred_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    (
                        event["session_id"], event["execution_id"], event["sequence"], event["event_type"],
                        event["stage"], event["tool"], encode(event["data"]), event["elapsed_ms"], event["occurred_at"],
                    )
                    for event in events
                ),
            )

    def list_log_sessions(self, profile_id: str) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT logs.session_id, COUNT(*) AS event_count, MAX(logs.occurred_at) AS updated_at
                   FROM agent_logs AS logs JOIN agent_sessions AS sessions ON sessions.id = logs.session_id
                   WHERE sessions.profile_id = ? GROUP BY logs.session_id ORDER BY updated_at DESC""",
                (profile_id,),
            )
            return [dict(row) for row in rows]

    def get_logs(self, profile_id: str, session_id: str) -> list[dict]:
        with self.connect() as connection:
            self._session_row(connection, profile_id, session_id)
            rows = connection.execute(
                """SELECT * FROM agent_logs WHERE session_id = ?
                   ORDER BY MIN(occurred_at) OVER (PARTITION BY execution_id), execution_id, sequence""",
                (session_id,),
            )
            return [{**dict(row), "data": json.loads(row["data"])} for row in rows]

    def delete_logs(self, profile_id: str, session_id: str) -> int:
        with self.connect(write=True) as connection:
            self._session_row(connection, profile_id, session_id)
            return connection.execute("DELETE FROM agent_logs WHERE session_id = ?", (session_id,)).rowcount
