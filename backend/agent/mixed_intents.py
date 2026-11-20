import re
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from openai import OpenAIError
from pydantic import BaseModel, Field

from ..domain.schedule import RUNNING
from ..domain.time_words import requested_minutes
from .events import emit
from .graph import create_gms_model
from .meal_schedule import MEAL_WORKOUT_DAY
from .nutrition import LEAN_MEAL, MEAL_SIGNAL
from .scheduling import HOME_SIGNAL


WORKOUT_ACTION = re.compile(
    r"(?:루틴|체크리스트|운동\s*(?:계획|일정)?|홈트|러닝)\s*(?:을|를|도)?\s*(?:짜|만들|잡아|추천|구성)"
)
ACTIVITY_WISH = re.compile(
    r"뛰(?:고\s*싶|어\s*볼|어야|려고|려\s*해|어\s*줘)|"
    r"(?:러닝|런닝|조깅|달리기|달리고|홈트|유산소|전신|근력\s*운동|운동)"
    r"\s*(?:은|는|을|를|도)?\s*(?:(?:좀|빡세게|강하게)\s*)?"
    r"(?:하고\s*싶|할\s*(?:거|래|까)|하려(?:고|\s*해)|해\s*볼|해야겠)"
)
PAIRED_WORKOUT = re.compile(r"(러닝|런닝|근력\s*운동|홈트(?:레이닝)?|운동|루틴)(?:과|와|이랑|랑)\s*")
REQUEST_SEPARATOR = re.compile(r"(?:^|\s)(?:아\s*)?그리고\s+|[.!?](?=\s)|[;\n]")
MEAL_ONLY_CONTEXT = re.compile(r"(?:전후|전에|이후|끝나고|후에|하고\s*나서|하고\s*먹|하고\s*마실|어울리는|곁들일)")
WEATHER_BRANCH = re.compile(
    r"(?:비(?:가|만)?\s*(?:오면|오거나|안\s*오면)|날씨(?:가|는)?\s*(?:괜찮으면|좋으면|안\s*좋으면)|강수|우천)"
)
WEATHER_QUESTION = re.compile(r"비.{0,8}(?:오려나|올까|올지|오나요|올까요)|날씨.{0,12}(?:어때|기상|알려|확인)")
RAIN_TRIGGER = re.compile(r"비(?:가)?\s*(?:오면|오거나|오는\s*(?:날|경우))|날씨(?:가|는)?\s*안\s*좋으면|우천|강수\s*(?:시|예상)")
INDOOR_BRANCH = re.compile(r"집에서|거실|집\s*운동|실내|홈트")
POST_WORKOUT_FOOD = re.compile(r"(?:운동|러닝|런닝|달리기)\s*(?:끝나고|끝난\s*(?:후|뒤)|후|하고\s*나서)")
EXISTING_WORKOUT = re.compile(r"기존(?:에)?|저장(?:된|해둔|한)|등록(?:된|해둔)|잡아\s*(?:둔|놓은)|플래너의")
COMPOUND_TURN = re.compile(r"그리고|그런데|근데|그러면|대신|(?:으|다)면|싶은데")
EARLIER_PLAN = re.compile(r"아까|방금|이전에|저번에|전에\s*(?:짜|추천)|나머(?:지|진).{0,8}그대로|" + EXISTING_WORKOUT.pattern)
EDIT_WORD = re.compile(r"바꿔|바꾸|바꿀|변경|교체|조정|수정|줄여|줄이|낮춰|낮추|옮겨|옮기|미뤄|미루|연기|재계획")
EASIER = re.compile(r"덜\s*(?:힘들|빡세)|가볍|수월|강도.{0,8}(?:낮|줄)|부담.{0,8}(?:덜|줄|낮)")
MOVE = re.compile(r"미뤄|미루|옮겨|옮기|연기|일정\s*이동")
RUN_EDIT = re.compile(RUNNING.pattern + r"|뛰는|뛰던|뛰기")
MEAL_EDIT = re.compile(r"아침|점심|저녁|식단|메뉴|끼니|식사")
EDIT_BREAK = re.compile(r"[,;\n]+|[.!?](?=\s|$)|\s+(?:아\s+)?그리고\s+|(?<=주고)\s+")
MIXED_PROMPT = """사용자가 운동 계획과 식단 추천을 둘 다 요구하는지 확인한다.
- workout과 meal에는 실제로 요청한 서로 겹치지 않는 원문 구절을 그대로 복사한다.
- 운동에 날짜, 시간, 페이스, 장비, 날씨나 실내 대안 조건이 있으면 workout에 포함한다.
- workout_action은 새 계획이면 create, 실제 저장한 일정을 수정하는 요청이면 update다.
  '비가 오면 집에서 할 것으로 바꿔줘'는 새 운동 계획 안의 조건부 대안이다.
- workout_kind는 home/running/mixed 중 하나다. 날씨가 나쁘면 실내 운동으로 전환하도록 요청하면 indoor_if_rain을 true로 표시한다.
  날씨에 따라 대안을 고르는 한 건의 러닝은 running이다. 각각 별도 일정이 필요한 경우에만 mixed로 둔다.
- '운동 끝나고 먹을 만한 것도 추천'은 식단 요청이며 meal_after_workout을 true로 표시한다.
- 기름진 음식을 피하거나 담백한 메뉴를 원하면 prefer_lower_fat을 true로 표시한다.
- '밖에서 뛰고 싶어'는 러닝 계획을 원할 수 있다. '러닝 후 먹을 음식'처럼
  운동을 식사의 배경으로 언급한 경우와 설명 질문은 운동 요청에서 제외한다.
- 실제로 요청하지 않은 쪽은 null을 반환한다. 날짜와 시각을 보충하거나 메뉴를 추천하지 않는다."""


class MixedIntents(BaseModel):
    workout: str | None = Field(default=None, max_length=1000)
    meal: str | None = Field(default=None, max_length=1000)
    workout_action: Literal["create", "update"] | None = None
    workout_kind: Literal["home", "running", "mixed"] | None = None
    indoor_if_rain: bool = False
    meal_after_workout: bool = False
    prefer_lower_fat: bool = False


class PlanRevision(BaseModel):
    action: Literal["ease_home", "move_run", "replace_meal"]
    text: str = Field(min_length=1, max_length=1000, description="수정 대상과 조건을 포함하는 요청의 원문 구절")


class PlanRevisions(BaseModel):
    edits: list[PlanRevision] = Field(max_length=6)


def wants_plan_revisions(message: str) -> bool:
    if WEATHER_BRANCH.search(message) and not EARLIER_PLAN.search(message):
        return False
    changes = len(EDIT_WORD.findall(message))
    return changes > 0 and bool(
        (EARLIER_PLAN.search(message) and (changes > 1 or EASIER.search(message) or MOVE.search(message)))
        or (changes > 1 and (EASIER.search(message) or MOVE.search(message)))
        or (MOVE.search(message) and RUN_EDIT.search(message))
    )


def route_plan_revisions(message: str) -> tuple[list[PlanRevision], int]:
    prompt = """기존 운동·식단의 변경 요청을 수정 건별로 분리한다.
    ease_home은 기존 근력·홈트의 강도를 낮추는 요청이다. '내일 하는 건 덜 힘들게, 뛰는 건 모레로'처럼
    달리기를 따로 지시하면 ease_home과 move_run 두 건으로 나눈다.
    move_run은 기존 러닝의 날짜 이동, replace_meal은 기존 끼니를 다른 메뉴로 교체하는 요청이다.
    text에는 날짜와 조건이 들어 있는 서로 겹치지 않는 원문 구절만 그대로 복사한다.
    '아까'나 '저녁 추천했던 것'은 이전 계획을 가리킨다. 현재 날짜를 대신 넣거나 새 일정을 만들지 않는다.
    변경하라는 내용만 반환하고 '나머지 그대로'는 작업으로 추가하지 않는다."""
    calls = 0
    try:
        parser = create_gms_model().with_structured_output(PlanRevisions, method="function_calling")
        calls = 1
        parsed = parser.invoke([SystemMessage(content=prompt), HumanMessage(content=message)])
    except (OpenAIError, ValueError):
        emit("ERROR_OCCURRED", {"code": "MIXED_INTENT_MODEL_UNAVAILABLE"})
        parsed = None

    edits = []
    if isinstance(parsed, PlanRevisions):
        for edit in parsed.edits:
            if edit.text in message and not any(edit.text in item.text or item.text in edit.text for item in edits):
                edits.append(edit)
    for part in EDIT_BREAK.split(message):
        clause = part.strip()
        if not EDIT_WORD.search(clause):
            continue
        if EASIER.search(clause):
            action = "ease_home"
        elif MOVE.search(clause) and RUN_EDIT.search(clause):
            action = "move_run"
        elif MEAL_EDIT.search(clause) and not RUN_EDIT.search(clause):
            action = "replace_meal"
        else:
            continue
        if not any(edit.action == action and (edit.text in clause or clause in edit.text) for edit in edits):
            edits = [edit for edit in edits if edit.text not in clause and clause not in edit.text]
            edits.append(PlanRevision(action=action, text=clause))
    return sorted(edits, key=lambda item: message.index(item.text)), calls


def _rule_split(message: str) -> tuple[str, str] | None:
    meal = MEAL_SIGNAL.search(message)
    if meal is None:
        return None
    prefix = message[:meal.start()]
    action = WORKOUT_ACTION.search(prefix)
    if not action and (pair := PAIRED_WORKOUT.search(prefix)):
        if not re.search(r"어울|먹을|먹고", prefix[pair.end():]):
            return message[:pair.end(1)].strip(), message[pair.end():].strip()
    if action and (HOME_SIGNAL.search(prefix) or RUNNING.search(prefix)):
        boundary = MEAL_WORKOUT_DAY.search(prefix, action.end())
        if boundary is None:
            separators = list(REQUEST_SEPARATOR.finditer(prefix, action.end()))
            if separators:
                last = separators[-1]
                if not (HOME_SIGNAL.search(prefix, last.end()) or RUNNING.search(prefix, last.end())):
                    boundary = last
        split_at = boundary.start() if boundary else meal.start()
        return message[:split_at].strip(), message[split_at:].strip()

    if (ACTIVITY_WISH.search(prefix) or WEATHER_BRANCH.search(prefix)) and (
        requested_minutes(prefix) is not None or re.search(r"날씨|비\s*(?:안\s*오|오면)|같이|함께", message)
    ):
        split_at = meal.start()
        if separator := next(reversed(list(REQUEST_SEPARATOR.finditer(prefix))), None):
            if not (HOME_SIGNAL.search(prefix, separator.end()) or RUNNING.search(prefix, separator.end())):
                split_at = separator.end()
        return message[:split_at].strip(), message[split_at:].strip()
    for separator in REQUEST_SEPARATOR.finditer(message, meal.end()):
        tail = message[separator.end():].strip()
        if (WORKOUT_ACTION.search(tail) or ACTIVITY_WISH.search(tail)) and not MEAL_SIGNAL.search(tail):
            return tail, message[:separator.start()].strip()
    return None


def _indoor_fallback(message: str) -> bool:
    return any(INDOOR_BRANCH.search(re.split(r"[.!?\n]", message[trigger.end():], maxsplit=1)[0])
               for trigger in RAIN_TRIGGER.finditer(message))


def _needs_model(message: str) -> bool:
    if len(message) >= 40 and COMPOUND_TURN.search(message):
        return True
    if not (RUNNING.search(message) or HOME_SIGNAL.search(message)):
        return False
    if WEATHER_BRANCH.search(message) or WEATHER_QUESTION.search(message):
        return True
    meal = MEAL_SIGNAL.search(message)
    if not meal:
        return False
    if (MEAL_ONLY_CONTEXT.search(message[:meal.start()]) and not ACTIVITY_WISH.search(message)
            and not WORKOUT_ACTION.search(message[meal.end():])):
        return False
    return bool(ACTIVITY_WISH.search(message) or WORKOUT_ACTION.search(message) or PAIRED_WORKOUT.search(message)
                or re.search(r"그리고|같이|함께|도\s*(?:추천|알려)|[.!?]", message))


def _validated_intent(message: str, result: MixedIntents) -> MixedIntents | None:
    workout, meal = (result.workout or "").strip(), (result.meal or "").strip()
    if not (workout or meal) or (workout and workout not in message) or (meal and meal not in message):
        return None
    if workout and meal:
        wpos, mpos = message.find(workout), message.find(meal)
        if not (wpos + len(workout) <= mpos or mpos + len(meal) <= wpos):
            return None
    scoped_weather = _indoor_fallback(workout)
    action = result.workout_action if workout else None
    if EXISTING_WORKOUT.search(workout) and re.search(r"바꿔|수정|변경|옮겨", workout):
        action = "update"
    elif scoped_weather and action == "update":
        action = "create"
    return MixedIntents(
        workout=workout or None, meal=meal or None,
        workout_action=action or ("create" if workout else None),
        workout_kind=("running" if scoped_weather and RUNNING.search(workout) else result.workout_kind) if workout else None,
        indoor_if_rain=scoped_weather,
        meal_after_workout=bool(meal and (POST_WORKOUT_FOOD.search(meal) or (
            result.meal_after_workout and re.search(r"끝나고|후에|하고\s*나서|이후", meal)
        ))),
        prefer_lower_fat=bool(meal and LEAN_MEAL.search(meal)),
    )


def route_chat_request(message: str) -> tuple[MixedIntents | None, int, str]:
    if not _needs_model(message):
        return None, 0, "rules"
    calls = 0
    try:
        parser = create_gms_model().with_structured_output(MixedIntents, method="function_calling")
        calls = 1
        result = parser.invoke([SystemMessage(content=MIXED_PROMPT), HumanMessage(content=message)])
    except (OpenAIError, ValueError):
        emit("ERROR_OCCURRED", {"code": "MIXED_INTENT_MODEL_UNAVAILABLE"})
        result = None
    fallback = _rule_split(message)
    has_weather_fallback = bool(RUNNING.search(message) and _indoor_fallback(message))
    if isinstance(result, MixedIntents) and (intent := _validated_intent(message, result)):
        # A recognized clause can recover a field omitted by the model without changing the other intent.
        if (not fallback or (intent.workout and intent.meal)) and (not has_weather_fallback or intent.indoor_if_rain):
            return intent, calls, "llm"
    if fallback:
        workout, meal = fallback
        action = "update" if EXISTING_WORKOUT.search(workout) and re.search(r"바꿔|수정|변경|옮겨", workout) else "create"
        return _validated_intent(message, MixedIntents(workout=workout, meal=meal, workout_action=action)), calls, "rules"
    if has_weather_fallback:
        action = "update" if EXISTING_WORKOUT.search(message) else "create"
        return _validated_intent(message, MixedIntents(workout=message, workout_action=action, workout_kind="running")), calls, "rules"
    return None, calls, "rules"
