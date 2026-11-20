import { openCourseMap } from "./course-map.js";

const DAY_LABELS = ["월", "화", "수", "목", "금", "토", "일"];
const COURSE_POINT_LABELS = { start: "출발점", turnaround: "반환점", waypoint: "경유지" };
const EQUIPMENT = {
  1: "바벨", 2: "EZ 바", 3: "덤벨", 4: "매트", 5: "짐볼", 6: "철봉",
  7: "맨몸", 8: "벤치", 9: "인클라인 벤치", 10: "케틀벨", 11: "밴드", 12: "케이블 머신", 13: "안정적인 의자",
};
const HOME_EQUIPMENT = [7, 3, 11, 4, 13, 6];
const STAGES = {
  analyze: "요청 분석", plan: "작업 계획", execute_tools: "Tool 실행",
  validate: "조건 검증", evaluate: "거리·날씨 검증", replan: "실내 재계획", respond: "응답 생성",
  nutrition_lookup: "영양성분 조회", meal_recommend: "한 끼 추천", meal_history: "식단 이력 조회",
};
const TOOL_NAMES = {
  search_exercises: "wger 운동 검색", get_exercise_details: "wger 운동 상세",
  get_weather: "Open-Meteo 날씨 조회", search_places: "카카오 장소 검색",
  get_walking_route: "카카오 도보 경로",
  search_nutrition: "식약처 영양성분 조회",
};
const ERROR_MESSAGES = {
  AUTH_ERROR: "외부 API의 인증키 설정을 확인해 주세요.",
  GMS_CONFIG_MISSING: "서버의 GMS_API_KEY, GMS_BASE_URL, GMS_MODEL 설정을 확인해 주세요.",
  GMS_UNAVAILABLE: "GMS에 연결하지 못했어요. 서버 설정이나 크레딧을 확인해 주세요.",
  TIMEOUT: "외부 서비스 응답 시간이 초과됐어요.",
  RATE_LIMITED: "외부 API 호출 한도에 도달했어요.",
  NO_ROUTE: "선택한 두 지점 사이의 도보 경로를 찾지 못했어요.",
  INVALID_RESPONSE: "외부 서비스에서 필요한 값을 확인하지 못했어요.",
  UPSTREAM_ERROR: "외부 서비스에 연결하지 못했어요.",
  MEAL_HISTORY_UNAVAILABLE: "식단 추천 이력을 읽거나 저장할 수 없어요.",
};
const SEOUL = "Asia/Seoul";
const dateParts = new Intl.DateTimeFormat("en-CA", {
  timeZone: SEOUL, year: "numeric", month: "2-digit", day: "2-digit",
});
const fullDate = new Intl.DateTimeFormat("ko-KR", {
  timeZone: SEOUL, year: "numeric", month: "long", day: "numeric", weekday: "short",
});
const logTime = new Intl.DateTimeFormat("ko-KR", {
  timeZone: SEOUL, month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
});

const $ = (id) => document.getElementById(id);
const sessionKey = "homefit.session";
const sessionId = localStorage.getItem(sessionKey) || crypto.randomUUID();
localStorage.setItem(sessionKey, sessionId);
const today = seoulDate(new Date());
const state = {
  week: monday(today), target: null, selectedPlanKey: null, profile: null,
  points: {}, weekRequest: 0, detailRequest: 0, logRequest: 0,
  courseMap: null, coursePreview: null, courseRoute: null,
  courseSelectionVersion: 0, previewPending: false, courseSaving: false,
};

function seoulDate(value) {
  const fields = Object.fromEntries(dateParts.formatToParts(value).map(({ type, value }) => [type, value]));
  return `${fields.year}-${fields.month}-${fields.day}`;
}

function addDays(day, amount) {
  const date = new Date(`${day}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + amount);
  return date.toISOString().slice(0, 10);
}

function monday(day) {
  const weekday = new Date(`${day}T00:00:00Z`).getUTCDay();
  return addDays(day, -((weekday + 6) % 7));
}

function duration(seconds) {
  const minutes = Math.floor(seconds / 60);
  const remainder = seconds % 60;
  return [minutes ? `${minutes}분` : "", remainder || !minutes ? `${remainder}초` : ""].filter(Boolean).join(" ");
}

function durationInputValue(seconds) {
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, "0")}`;
}

function clockLabel(value) {
  const clock = value.slice(11, 19);
  return clock.endsWith(":00") ? clock.slice(0, 5) : clock;
}

function el(tag, text = "", className = "") {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function button(text, className, click) {
  const item = el("button", text, className);
  item.type = "button";
  item.addEventListener("click", click);
  return item;
}

function setStatus(id, text = "", isError = false) {
  $(id).textContent = text;
  $(id).classList.toggle("is-error", isError);
}

async function api(path, method = "GET", body) {
  const headers = body === undefined ? {} : { "Content-Type": "application/json" };
  let response;
  try {
    response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new Error("서버에 연결할 수 없어요. Uvicorn 실행 상태를 확인해 주세요.");
  }
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail?.message || data?.detail;
    throw new Error(typeof detail === "string" ? detail : "요청을 처리하지 못했어요.");
  }
  return data;
}

function onSubmit(form, statusId, pending, handle) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (form.dataset.busy) return;
    form.dataset.busy = "true";
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    setStatus(statusId, pending);
    try {
      await handle();
    } catch (error) {
      setStatus(statusId, error.message, true);
    } finally {
      delete form.dataset.busy;
      submit.disabled = false;
    }
  });
}

function externalLink(url, text) {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    if (!["https:", "http:"].includes(parsed.protocol)) return null;
    const link = el("a", text);
    link.href = parsed.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch {
    return null;
  }
}

function labelFor(input, text) {
  const label = el("label", text);
  label.append(input);
  return label;
}

function exerciseList(items, onCheck) {
  const roleLabels = {
    squat: "하체 · 스쿼트", hinge: "하체 · 엉덩이와 허벅지 뒤", lunge: "하체 · 런지",
    hip: "하체 · 엉덩이 옆", push: "상체 · 밀기", pull: "상체 · 당기기", core: "코어", cardio: "유산소",
  };
  const list = el("ul", "", "exercise-list");
  for (const item of items) {
    const row = el("li");
    if (onCheck) {
      const label = el("label", "", "checkbox");
      const input = el("input");
      input.type = "checkbox";
      input.checked = item.completed;
      input.addEventListener("change", () => onCheck(item, input));
      label.append(input, el("span", item.name));
      row.append(label);
    } else {
      row.append(el("span", item.name));
    }
    const role = roleLabels[item.movement_role];
    if (item.sets) {
      const timing = `${item.sets}세트 · 운동 ${item.work_seconds}초 · 휴식 ${item.rest_seconds}초`;
      row.append(el("small", role ? `${role} · ${timing}` : timing));
    }
    if (item.instruction) row.append(el("p", item.instruction, "form-note"));
    const source = externalLink(item.source_url, "운동 설명");
    if (source) row.append(" ", source);
    if (item.exercise_id) {
      const exclude = button("추천에서 제외", "quiet exercise-exclusion", (event) => toggleExerciseExclusion(item, event.currentTarget));
      exclude.dataset.exclusionId = item.exercise_id;
      updateExclusionButton(exclude);
      row.append(exclude);
    }
    list.append(row);
  }
  return list;
}

function eventTitle(event) {
  const stage = STAGES[event.stage] || event.stage;
  const tool = TOOL_NAMES[event.tool] || event.tool;
  const titles = {
    NODE_STARTED: `${stage} 시작`, NODE_FINISHED: `${stage} 종료`,
    TOOL_CALLED: `${tool} 요청`, TOOL_RESULT: `${tool} ${event.data.ok ? "응답" : "실패"}`,
    TOOL_PLAN_READY: "실행 전 Tool 계획",
    DECISION_MADE: event.data.by === "llm" ? "모델 판단" : "조건 판단",
    REPLAN_TRIGGERED: event.data.attempt ? `실내 재계획 ${event.data.attempt}회차` : "일정 재계획",
    ERROR_OCCURRED: tool ? `${tool} 오류` : "실행 오류",
    MEAL_RECOMMENDED: "식단 추천 저장",
  };
  return titles[event.event_type] || event.event_type;
}

function timeline(events, showTimes = false) {
  const list = el("ol", "", "timeline");
  for (const event of events) {
    const row = el("li");
    if (event.event_type === "REPLAN_TRIGGERED") row.classList.add("event-replan");
    if (event.event_type === "ERROR_OCCURRED" || event.data.ok === false) row.classList.add("event-error");
    const elapsed = event.elapsed_ms === null ? "" : ` · ${event.elapsed_ms}ms`;
    row.append(el("strong", eventTitle(event) + elapsed));
    if (showTimes) {
      const time = el("time", logTime.format(new Date(event.occurred_at)));
      time.dateTime = event.occurred_at;
      row.append(time);
    }
    const code = event.data.code || event.data.error_code;
    const summary = event.data.reason || ERROR_MESSAGES[code] || code || [
      event.data.exercise_id && `운동 ID ${event.data.exercise_id}`,
      event.data.exercise_ids && `후보 ID ${event.data.exercise_ids.join(", ") || "없음"}`,
      event.data.equipment_id && `장비 ${EQUIPMENT[event.data.equipment_id] || event.data.equipment_id}`,
      event.data.reference_date && `식약처 확인 자료 · ${event.data.reference_date}`,
    ].filter(Boolean).join(" · ");
    if (summary) row.append(el("p", summary));
    if (event.data.decision === "weekly_schedule_grouping") {
      const evidence = event.data.groups.map(({ kind, keyword }) => `${kind === "running" ? "러닝" : "근력·홈트"} (${keyword})`);
      row.append(el("p", evidence.join(" · ")));
    }
    if (event.event_type === "TOOL_PLAN_READY") {
      const steps = el("ol", "", "tool-plan");
      for (const step of event.data.steps || []) {
        const label = TOOL_NAMES[step.tool] || step.tool;
        const dependencies = step.after.map((name) => TOOL_NAMES[name] || name);
        const argumentsText = [step.arguments.category_id && `부위 ${step.arguments.category_id}`,
          step.arguments.equipment_id && EQUIPMENT[step.arguments.equipment_id], step.arguments.offset && `다음 후보 ${step.arguments.offset}`,
          step.arguments.exercise_id, step.arguments.start_at, step.arguments.end_at].filter(Boolean).join(" · ");
        const description = [dependencies.length && `${dependencies.join(", ")} 이후`, argumentsText, step.when].filter(Boolean).join(" · ");
        steps.append(el("li", `${label} · ${description}`));
      }
      row.append(steps);
    }
    list.append(row);
  }
  return list;
}

function setTarget(plan) {
  state.target = plan;
  $("chat-target").hidden = !plan;
  if (!plan) return;
  $("target-name").textContent = plan.kind === "meal"
    ? `${plan.meal_date} ${clockLabel(plan.start_at)} · ${plan.title}`
    : `${plan.workout_date} · ${plan.title}`;
}

function scrollChat() {
  const feed = $("chat-feed");
  feed.scrollTop = feed.scrollHeight;
}

function runningMetrics(estimate, targetDistance = null) {
  const metrics = el("dl", "", "metrics");
  const values = estimate ? [
    ["왕복 거리", `${(estimate.distance_m / 1000).toFixed(2)} km`],
    ["예상 이동 시간", duration(estimate.expected_moving_seconds)],
  ] : [["목표 거리", `약 ${(targetDistance / 1000).toFixed(1)} km`]];
  if (estimate?.estimated_active_kcal != null) values.push(["활동 소모량 추정", `${estimate.estimated_active_kcal} kcal`]);
  if (estimate?.over_limit_seconds > 0) values.push(["희망 시간 초과", duration(estimate.over_limit_seconds)]);
  if (estimate?.allowed_seconds) values.push(["허용 최대 시간", duration(estimate.allowed_seconds)]);
  for (const [label, value] of values) {
    const group = el("div");
    group.append(el("dt", label), el("dd", value));
    metrics.append(group);
  }
  return metrics;
}

function courseSettingsLink() {
  const link = el("a", "러닝 코스 설정하기");
  link.href = "#course-title";
  return link;
}

function overlapMessage(overlaps) {
  return overlaps.length ? `시간이 겹치는 일정 · ${overlaps.map((plan) => plan.title).join(", ")}` : "";
}

function homeWorkoutSummary(plan) {
  if (plan.kind !== "home") return [];
  const ids = plan.details.equipment_used || plan.checklist.flatMap((item) => item.equipment_ids || []);
  const gear = [...new Set(ids)].map((id) => EQUIPMENT[id]).filter(Boolean);
  const parts = [
    gear.length && `사용 장비 ${gear.join(", ")}`,
    plan.details.strength_seconds > 0 && `근력 ${duration(plan.details.strength_seconds)}`,
    plan.details.cardio_seconds > 0 && `유산소 ${duration(plan.details.cardio_seconds)}`,
  ].filter(Boolean);
  return parts.length ? [el("p", parts.join(" · "), "form-note")] : [];
}

function proposalCard(result, isUpdate, saved = null) {
  const proposal = result.proposal;
  const card = el("div", "", "proposal");
  card.append(el("strong", `${proposal.title} · ${duration(proposal.duration_seconds)}`),
    ...homeWorkoutSummary(proposal), exerciseList(proposal.checklist));
  if (proposal.details.warmup_seconds !== undefined) {
    card.append(el("p", `준비 ${duration(proposal.details.warmup_seconds)} · 정리 ${duration(proposal.details.cooldown_seconds)}`, "form-note"));
  }
  if (proposal.details.rationale) card.append(el("p", proposal.details.rationale, "form-note"));
  if (saved) {
    const draft = saved.schedule_status === "draft";
    const summary = draft ? "플래너에 시각 미정 초안으로 추가했어요." : `플래너에 저장됨 · 시작 ${clockLabel(saved.start_at)}`;
    card.append(el("p", summary, "form-note"));
    if (saved.overlaps.length) card.append(el("p", overlapMessage(saved.overlaps), "status overlap"));
    card.append(button(draft ? "플래너에서 시작 시각 정하기" : "플래너에서 보기", "secondary", async () => {
      await showSavedPlan(saved);
      $("calendar").scrollIntoView({ block: "nearest" });
    }));
    return card;
  }
  const form = el("form", "", "proposal-form");
  const scheduleDate = proposal.details.schedule_date;
  const start = el("input");
  start.type = scheduleDate ? "time" : "datetime-local";
  start.required = true;
  if (!scheduleDate) start.value = `${state.week > today ? state.week : today}T18:00`;
  if (proposal.start_at) {
    card.append(el("p", `시작 ${proposal.start_at.slice(0, 16).replace("T", " ")}`, "form-note"));
  } else {
    form.append(labelFor(start, scheduleDate ? `${scheduleDate} 시작 시각` : "운동 시작 시각"));
  }
  const apply = el("button", isUpdate ? "재계획 적용" : "일정에 저장", "primary");
  apply.type = "submit";
  form.append(apply);
  const status = el("p", "", "status");
  status.setAttribute("role", "status");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (apply.disabled) return;
    apply.disabled = true;
    status.textContent = "저장 중…";
    try {
      const { plan, overlaps } = await api("/api/plans", "POST", {
        session_id: result.session_id, execution_id: result.execution_id,
        ...(result.proposal_id ? { proposal_id: result.proposal_id } : {}),
        ...(proposal.start_at ? {} : { start_at: `${scheduleDate ? `${scheduleDate}T` : ""}${start.value}+09:00` }),
      });
      status.textContent = overlapMessage(overlaps) || "주간 플래너에 반영했어요.";
      status.classList.toggle("overlap", overlaps.length > 0);
      if (state.target && planKey(state.target) === planKey(plan)) setTarget(null);
      await showSavedPlan(plan);
    } catch (error) {
      status.textContent = error.message;
      status.classList.add("is-error");
      apply.disabled = false;
    }
  });
  card.append(form, status);
  return card;
}

function renderWorkoutDecisions(container, decisions, onChairConfirm) {
  const rejected = decisions.filter((item) => item.status !== "eligible");
  if (!rejected.length) return;
  const details = el("details");
  details.append(el("summary", "추천에서 제외한 운동"));
  const list = el("ul", "", "exercise-list");
  for (const item of rejected) {
    const reason = item.status === "conditional" && !item.chair_confirmation
      ? "보유 장비나 자세 지지 조건을 추가로 확인해야 해서 제외했어요."
      : item.reason;
    const row = el("li", `${item.name || "운동 동작"} · ${reason}`);
    const source = externalLink(item.source_url, "운동 설명");
    if (source) row.append(" ", source);
    list.append(row);
  }
  details.append(list);
  container.append(details);
  if (onChairConfirm && rejected.some((item) => item.chair_confirmation)) {
    container.append(button("안정적인 의자가 있어요", "secondary", onChairConfirm));
  }
}

function renderRainSummary(container, rain) {
  if (!rain) return;
  const percent = (value) => value == null ? "확인 불가" : `${value}%`;
  container.append(el("p", `최고 강수확률 · 전 ${percent(rain.probabilities.before)} · 운동 중 ${percent(rain.probabilities.during)} · 후 ${percent(rain.probabilities.after)}`, "form-note"));
  const prior = rain.prior_rain_mm == null ? "확인 불가" : `${rain.prior_rain_mm}mm`;
  container.append(el("p", `운동 전 당일 누적 강수량 ${prior} · ${rain.prior_hours_checked}/${rain.prior_hours_expected}시간 확인`, "form-note"));
  if (!rain.outside_coverage_complete) container.append(el("p", "운동 전후 시간대의 예보가 일부 비어 있어요.", "form-note"));
}

async function confirmChair(payload, target, control) {
  const form = $("chat-form");
  if (form.dataset.busy) return;
  form.dataset.busy = "true";
  control.disabled = true;
  $("send-chat").disabled = true;
  try {
    const request = `${payload.message.slice(0, 960)}\n안정적인 의자가 있어요.`;
    await submitChatTurn({ ...payload, message: request }, "안정적인 의자가 있어요.", target);
  } catch (error) {
    setStatus("chat-status", error.message, true);
    control.disabled = false;
  } finally {
    delete form.dataset.busy;
    $("send-chat").disabled = false;
  }
}

function renderAnswer(answer, result, target, payload) {
  answer.replaceChildren(el("p", result.message, "chat-message"));
  if (result.revision_items?.length) {
    const changes = el("ul", "", "form-note");
    for (const summary of result.revision_items) changes.append(el("li", summary));
    answer.append(changes);
  }
  const plannerEntries = [...result.saved_plans, ...result.draft_plans];
  if (result.weekly_items?.length) {
    for (const item of result.weekly_items) {
      const section = el("section", "", "weekly-workout");
      const { date, kind } = item.schedule;
      const day = date ? fullDate.format(new Date(`${date}T00:00:00+09:00`)) : "날짜 확인 필요";
      section.append(el("strong", `${day} · ${kind === "running" ? "러닝" : "근력·홈트"}`));
      section.append(el("p", item.message, "form-note"));
      if (item.proposal) {
        const { estimate, target_distance_m } = item.proposal.details;
        if (estimate || target_distance_m != null) section.append(runningMetrics(estimate, target_distance_m));
        if (target_distance_m != null && !estimate) section.append(courseSettingsLink());
        const saved = plannerEntries.find((plan) => plan.proposal_id === item.proposal_id);
        section.append(proposalCard({ ...item, session_id: result.session_id, execution_id: result.execution_id }, false, saved));
      }
      for (const notice of item.search_adjustments) section.append(el("p", notice, "form-note"));
      renderRainSummary(section, item.rain_summary);
      if (item.weather_error) section.append(el("p", item.weather_error.message, "form-note"));
      if (item.weather_preview) section.append(el("p", item.weather_preview, "form-note"));
      renderWorkoutDecisions(section, item.decisions || [], item.chair_retry_message ? (event) => confirmChair({
        session_id: payload.session_id, week_start: payload.week_start, message: item.chair_retry_message,
      }, null, event.currentTarget) : null);
      if (item.daily_meals) {
        const meals = el("details", "", "nutrition-record");
        const count = item.daily_meals.entries.length === 2 ? "두 끼" : "세 끼";
        const style = item.daily_meals.entries[0].meal.meal_style === "protein" ? "단백질 중심" : "균형식";
        const primary = item.daily_meals.primary_condition;
        meals.append(el("summary", [ "식단", count, style, primary ].filter(Boolean).join(" · ")),
          el("p", item.meal_message, "form-note"), renderDailyMeals(item.daily_meals, result.saved_meals, false));
        section.append(meals);
      } else if (item.meal) {
        const card = renderMeal(item.meal);
        card.append(mealPlanControl(item.meal, result.saved_meals));
        section.append(card);
      } else if (item.meal_message) {
        section.append(el("p", item.meal_message, "form-note"));
      }
      answer.append(section);
    }
  } else if (result.schedule_items?.length) {
    const entries = el("ul", "", "exercise-list");
    for (const item of result.schedule_items) {
      const start = item.start_time || item.start_at?.slice(11, 16);
      const deadline = item.deadline_time || item.deadline_at?.slice(11, 16);
      const details = [
        item.date, item.kind === "running" ? "러닝" : "근력·홈트",
        start && `시작 ${start.slice(0, 5)}`,
        deadline && `${deadline.slice(0, 5)}까지 종료`,
        item.preferred_minutes && `희망 ${item.preferred_minutes}분`,
        item.maximum_minutes && `최대 ${item.maximum_minutes}분`,
        item.pace && `페이스 ${item.pace}/km`,
        item.missing.length && `확인 필요: ${item.missing.join(", ")}`,
      ].filter(Boolean);
      entries.append(el("li", details.join(" · ")));
    }
    answer.append(entries);
  }
  for (const notice of result.search_adjustments) answer.append(el("p", notice, "form-note"));
  const conditions = result.conditions;
  if (conditions) {
    const gear = result.proposal?.kind === "home" ? null : conditions.indoor_equipment_id;
    const applied = [
      conditions.available_minutes && `가용 시간 ${conditions.available_minutes}분`,
      conditions.pace && `페이스 ${conditions.pace}/km`,
      gear && EQUIPMENT[gear] && `장비 ${EQUIPMENT[gear]}`,
      conditions.allow_indoor === true && (conditions.indoor_if_rain ? "강수 시 실내 대안" : "실내 대안 허용"),
    ].filter(Boolean);
    if (applied.length) answer.append(el("p", `이번 요청에 적용 · ${applied.join(" · ")}`, "form-note"));
  }
  if (result.estimate) answer.append(runningMetrics(result.estimate));
  if (result.target_distance_m != null) answer.append(runningMetrics(null, result.target_distance_m));
  if (result.needs_running_course) answer.append(courseSettingsLink());
  if (result.weather_preview) answer.append(el("p", result.weather_preview, "form-note"));
  if (!result.rain_summary && result.start_at && result.estimate && result.weather?.hourly) {
    const start = Date.parse(result.start_at);
    const end = start + result.estimate.expected_moving_seconds * 1000;
    const rain = result.weather.hourly
      .filter((row) => Date.parse(row.at) > start && Date.parse(row.precipitation_start_at) < end)
      .map((row) => row.precipitation_probability_pct)
      .filter(Number.isFinite);
    if (rain.length) answer.append(el("p", `운동 시간대에 확인된 강수확률 최고 ${Math.max(...rain)}%`, "form-note"));
  }
  if (result.weather_error) answer.append(el("p", result.weather_error.message, "form-note"));
  renderRainSummary(answer, result.rain_summary);
  if (result.memory_warning && result.status !== "conflict") {
    answer.append(el("p", result.memory_warning, "status is-error"));
  }
  if (result.proposal) {
    answer.append(proposalCard(result, Boolean(target || result.target_plan_id) || result.status === "replanned", plannerEntries[0]));
  }
  if (result.food_lookup) renderFoodResults(answer, result.food_lookup);
  if (result.meal) {
    const meal = renderMeal(result.meal);
    meal.append(mealPlanControl(result.meal, result.saved_meals));
    answer.append(meal);
  }
  if (result.daily_meals) answer.append(renderDailyMeals(result.daily_meals, result.saved_meals));
  if (result.meal_notice) answer.append(el("p", result.meal_notice, "form-note"));
  renderWorkoutDecisions(answer, result.decisions, result.proposal ? null : (event) => confirmChair(payload, target, event.currentTarget));
  if (result.events.length) {
    const notices = new Set(result.events.filter((event) => event.event_type === "ERROR_OCCURRED")
      .map((event) => ERROR_MESSAGES[event.data.code]).filter(Boolean));
    for (const notice of notices) answer.append(el("p", notice, "status is-error"));
    const details = el("details");
    details.append(el("summary", "실행 단계와 Tool 호출"), timeline(result.events));
    answer.append(details);
  }
}

const NUTRIENT_LABELS = [
  ["energy_kcal", "열량", "kcal"], ["carbohydrate_g", "탄수화물", "g"],
  ["protein_g", "단백질", "g"], ["fat_g", "지방", "g"],
];
const nutritionNumber = new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 2 });

function nutritionMetrics(values) {
  const metrics = el("dl", "", "metrics");
  for (const [field, name, unit] of NUTRIENT_LABELS) {
    const group = el("div");
    const value = values[field] === null ? "확인 불가" : `${nutritionNumber.format(values[field])} ${unit}`;
    group.append(el("dt", name), el("dd", value));
    metrics.append(group);
  }
  return metrics;
}

function renderFoodResults(answer, lookup) {
  if (!lookup.items.length) return;
  const list = el("div", "", "nutrition-results");
  for (const food of lookup.items) {
    const card = el("article", "", "nutrition-record");
    const basis = food.basis_amount === null ? "기준량 확인 불가" : `기준량 ${food.basis_amount} ${food.basis_unit}`;
    card.append(el("strong", food.food_name), el("p", basis, "form-note"), nutritionMetrics(food));
    const source = externalLink(food.source_url, food.source);
    if (source) card.append(source);
    if (lookup.items.length > 1) {
      card.append(" ", button("이 식품 선택", "secondary", () => chooseFood(food, lookup.requested_amount)));
    }
    list.append(card);
  }
  if (lookup.calculation) {
    const { amount, unit, nutrients } = lookup.calculation;
    const card = el("div", "", "nutrition-record");
    card.append(el("strong", `${amount} ${unit} 섭취 기준`), nutritionMetrics(nutrients));
    list.append(card);
  }
  answer.append(list);
}

function renderMeal(meal) {
  const card = el("div", "", "nutrition-record");
  card.append(el("strong", meal.name));
  if (meal.applied_conditions?.length) {
    card.append(el("p", `이번 추천에 적용 · ${meal.applied_conditions.join(" · ")}`, "form-note"));
  }
  card.append(el("p", "한 끼 영양성분 추정치", "form-note"), nutritionMetrics(meal.totals));
  if (meal.steps?.length) {
    card.append(el("p", "간단 조리법", "label"));
    const steps = el("ol", "", "recipe-steps");
    for (const step of meal.steps) steps.append(el("li", step));
    card.append(steps);
  }
  for (const ingredient of meal.items) {
    const details = el("details");
    details.append(
      el("summary", `${ingredient.name} · ${ingredient.amount} ${ingredient.unit}`),
      nutritionMetrics(ingredient.nutrients),
      el("p", `식약처 기준 식품 · ${ingredient.food.food_name}`, "form-note"),
    );
    const source = externalLink(ingredient.food.source_url, ingredient.food.source);
    if (source) details.append(source);
    card.append(details);
  }
  card.append(el("p", meal.reason, "form-note"));
  return card;
}

function renderDailyMeals(day, savedMeals, showDate = true) {
  const result = el("section", "", "nutrition-results");
  const summary = el("div", "", "nutrition-record");
  const count = day.entries.length === 2 ? "두 끼" : "세 끼";
  const dateLabel = showDate && day.date ? `${fullDate.format(new Date(`${day.date}T00:00:00+09:00`))} · ` : showDate ? "하루 " : "";
  const label = `${dateLabel}${count} 영양성분 합계`;
  summary.append(el("strong", label), nutritionMetrics(day.totals));
  if (day.estimated_maintenance_kcal !== null) {
    const reference = nutritionNumber.format(day.estimated_maintenance_kcal);
    summary.append(el("p", `개인 설정 기준 하루 유지 열량 추정 · ${reference} kcal`, "form-note"));
  } else if (day.entries.length === 3) {
    summary.append(el("p", "기본 분량으로 구성했어요. 개인 설정을 채우면 유지 열량을 추정해 분량에 반영해요.", "form-note"));
  }
  result.append(summary);
  const slots = { breakfast: "아침", lunch: "점심", dinner: "저녁" };
  for (const { slot, meal } of day.entries) {
    const section = el("section", "", "weekly-workout");
    const card = renderMeal(meal);
    card.append(mealPlanControl(meal, savedMeals));
    section.append(el("h3", slots[slot]), card);
    result.append(section);
  }
  return result;
}

function mealPlanControl(meal, savedMeals) {
  const saved = savedMeals.find((item) => item.recommendation_id === meal.recommendation_id);
  if (!saved) return document.createDocumentFragment();
  const control = el("div", "", "form-actions");
  const displayDay = fullDate.format(new Date(`${saved.meal_date}T00:00:00+09:00`));
  const slot = saved.start_at ? `${displayDay} ${clockLabel(saved.start_at)}` : `${displayDay} · 식사 시각 미정`;
  control.append(el("p", saved.occupied ? `${slot}에 이미 식단이 있어요.` : `플래너에 저장됨 · ${slot}`, "form-note"));
  control.append(button("플래너에서 보기", "secondary", async () => {
    await showSavedPlan(saved);
    $("planner").scrollIntoView({ block: "nearest" });
  }));
  if (saved.occupied) control.append(mealConflictForm(meal, saved.start_at.slice(0, 16)));
  return control;
}

function mealConflictForm(meal, occupiedTime) {
  const form = el("form", "", "proposal-form");
  const time = el("input");
  time.type = "datetime-local";
  time.required = true;
  time.value = occupiedTime;
  const save = el("button", "다른 시각에 저장", "primary");
  save.type = "submit";
  const status = el("p", "", "status");
  status.setAttribute("role", "status");
  form.append(labelFor(time, "식사 날짜와 시각"), save, status);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    if (time.value.slice(0, 16) === occupiedTime) {
      status.className = "status is-error";
      status.textContent = "다른 식사 시각을 골라 주세요.";
      return;
    }
    save.disabled = true;
    status.className = "status";
    status.textContent = "저장 중…";
    try {
      const plan = await api("/api/plans/meals", "POST", {
        recommendation_id: meal.recommendation_id, start_at: `${time.value}+09:00`,
      });
      status.textContent = "주간 플래너에 식단을 저장했어요.";
      await showSavedPlan(plan);
    } catch (error) {
      status.textContent = error.message;
      status.classList.add("is-error");
    } finally {
      save.disabled = false;
    }
  });
  return form;
}

function listInput(id) {
  return $(id).value.split(",").map((item) => item.trim()).filter(Boolean);
}

async function chooseFood(food, amount) {
  const form = $("chat-form");
  if (form.dataset.busy) return;
  form.dataset.busy = "true";
  $("send-chat").disabled = true;
  setStatus("chat-status", "선택한 식품을 확인하는 중…");
  try {
    await submitChatTurn({
      session_id: sessionId,
      nutrition: { action: "lookup", food_name: food.food_name, food_code: food.food_code, ...amount },
    }, `${food.food_name} · ${food.basis_amount ?? ""}${food.basis_unit || ""}`, null);
  } catch (error) {
    setStatus("chat-status", error.message, true);
  } finally {
    delete form.dataset.busy;
    $("send-chat").disabled = false;
  }
}

async function sendChat() {
  const message = $("chat-message").value.trim();
  if (!message) {
    setStatus("chat-status", "운동, 식단 또는 바꿀 일정을 입력해 주세요.", true);
    return;
  }
  const target = state.target;
  const payload = { session_id: sessionId, message, week_start: state.week, default_date: seoulDate(new Date()) };
  if (target) {
    if (target.kind === "meal") payload.target_meal_plan_id = target.id;
    else payload.target_plan_id = target.id;
  }
  const result = await submitChatTurn(payload, message, target);
  if (result.status === "meal_replaced" && state.target === target) setTarget(null);
  if (result.status !== "conflict" && $("chat-message").value.trim() === message) $("chat-message").value = "";
}

async function submitChatTurn(payload, summary, target) {
  $("chat-empty")?.remove();
  const turn = el("article", "", "chat-turn");
  const answer = el("div", "조건을 확인하고 있어요…", "chat-answer");
  turn.append(el("p", summary, "chat-user chat-message"), answer);
  $("chat-feed").append(turn);
  scrollChat();
  let showFromStart = false;
  try {
    const result = await api("/api/chat", "POST", payload);
    renderAnswer(answer, result, target, payload);
    showFromStart = Boolean(result.weekly_items?.length);
    const first = [...result.saved_plans, ...result.draft_plans, ...result.saved_meals.filter((entry) => !entry.occupied)]
      .sort((left, right) => planDay(left).localeCompare(planDay(right)))[0];
    if (first) await showSavedPlan(first);
    setStatus("chat-status", result.status === "conflict" ? result.message : "", result.status === "conflict");
    if (result.conditions?.equipment_id && /만\s*있/.test(payload.message || "")) void loadProfile();
    void loadLogSessions();
    return result;
  } catch (error) {
    answer.textContent = error.message;
    answer.classList.add("is-error");
    throw error;
  } finally {
    if (showFromStart) {
      const feed = $("chat-feed");
      feed.scrollTop += turn.getBoundingClientRect().top - feed.getBoundingClientRect().top;
    } else {
      scrollChat();
    }
  }
}

function planKey(plan) {
  return `${plan.kind}:${plan.id}`;
}

function planDay(plan) {
  return plan.meal_date || plan.workout_date;
}

async function showSavedPlan(plan) {
  state.week = monday(planDay(plan));
  state.selectedPlanKey = planKey(plan);
  await loadWeek();
}

function checklistProgress(checklist) {
  const completed = checklist.filter((item) => item.completed).length;
  return { completed, total: checklist.length, done: checklist.length > 0 && completed === checklist.length };
}

function renderCalendar(plans) {
  const calendar = $("calendar");
  calendar.replaceChildren();
  for (const [index, weekday] of DAY_LABELS.entries()) {
    const day = addDays(state.week, index);
    const row = el("li", "", day === today ? "day today-row" : "day");
    const date = el("time", weekday, "day-label");
    date.dateTime = day;
    date.append(el("strong", String(Number(day.slice(-2)))));
    row.append(date);
    const items = plans.filter((plan) => planDay(plan) === day);
    if (!items.length) {
      row.append(el("p", "예정된 일정 없음", "day-empty"));
    } else {
      const group = el("div", "", "day-plans");
      for (const plan of items) {
        const meal = plan.kind === "meal";
        const className = meal ? "day-plan day-plan-meal" : "day-plan";
        const progress = meal ? null : checklistProgress(plan.checklist);
        const select = button("", className, () => loadPlan(plan));
        select.dataset.planKey = planKey(plan);
        select.setAttribute("aria-pressed", String(planKey(plan) === state.selectedPlanKey));
        const heading = el("span", "", "plan-heading");
        heading.append(el("span", plan.title, "plan-name"));
        const meta = [plan.start_at ? clockLabel(plan.start_at) : "시각 미정 초안"];
        if (meal) meta.push("식단");
        else if (plan.schedule_status === "draft") meta.push(duration(plan.duration_seconds));
        else if (progress.done) {
          heading.append(el("span", "✓ 운동 완료", "completion-badge"));
          select.classList.add("is-complete");
        } else {
          meta.push(`완료 ${progress.completed}/${progress.total}`);
        }
        select.append(heading, el("span", meta.join(" · "), "day-plan-meta"));
        group.append(select);
      }
      row.append(group);
    }
    calendar.append(row);
  }
}

async function loadWeek() {
  const request = ++state.weekRequest;
  const week = state.week;
  $("week-range").textContent = `${week.replaceAll("-", ".")} — ${addDays(week, 6).slice(5).replace("-", ".")}`;
  setStatus("planner-status", "일정을 불러오는 중…");
  try {
    const [workouts, drafts, meals] = await Promise.all([
      api(`/api/plans?week=${week}`), api(`/api/plans/drafts?week=${week}`), api(`/api/plans/meals?week=${week}`),
    ]);
    if (request !== state.weekRequest) return;
    const plans = [...workouts, ...drafts, ...meals].sort((first, second) => {
      const key = (plan) => plan.start_at || `${planDay(plan)}T99`;
      return key(first).localeCompare(key(second));
    });
    renderCalendar(plans);
    setStatus("planner-status");
    const selected = plans.find((plan) => planKey(plan) === state.selectedPlanKey);
    if (selected) {
      await loadPlan(selected);
    } else {
      state.selectedPlanKey = null;
      state.detailRequest++;
      $("plan-detail").hidden = true;
    }
  } catch (error) {
    if (request === state.weekRequest) setStatus("planner-status", error.message, true);
  }
}

function showWeek(week) {
  state.week = week;
  state.selectedPlanKey = null;
  state.detailRequest++;
  $("plan-detail").hidden = true;
  void loadWeek();
}

async function deleteSchedule(allWeeks) {
  const controls = [$("delete-week"), $("delete-all-weeks")];
  if (controls.some((control) => control.disabled)) return;
  const week = state.week;
  const range = `${week} ~ ${addDays(week, 6)}`;
  const scope = allWeeks ? "모든 주의" : `${range} 주간`;
  if (!window.confirm(`${scope} 운동 일정, 시각 미정 초안, 식단 일정을 삭제할까요? 삭제한 일정은 복구할 수 없어요.`)) return;

  for (const control of controls) control.disabled = true;
  setStatus("planner-status", "일정을 삭제하는 중…");
  try {
    const url = allWeeks ? "/api/plans/all" : `/api/plans/week?week=${week}`;
    const { workouts, meals } = await api(url, "DELETE");
    if (state.target && (allWeeks || monday(planDay(state.target)) === week)) setTarget(null);
    if (allWeeks || state.week === week) {
      state.selectedPlanKey = null;
      state.detailRequest++;
      $("plan-detail").hidden = true;
    }
    await loadWeek();
    const message = workouts || meals
      ? `${scope} 운동 일정(초안 포함) ${workouts}건과 식단 일정 ${meals}건을 삭제했어요.`
      : `${scope} 삭제할 일정이 없어요.`;
    setStatus("planner-status", message);
  } catch (error) {
    setStatus("planner-status", error.message, true);
  } finally {
    for (const control of controls) control.disabled = false;
  }
}

async function loadPlan(selected) {
  const request = ++state.detailRequest;
  const container = $("plan-detail");
  container.hidden = false;
  container.replaceChildren(el("p", "일정 상세를 불러오는 중…", "status"));
  try {
    const section = selected.kind === "meal" ? "meals/" : selected.schedule_status === "draft" ? "drafts/" : "";
    const plan = await api(`/api/plans/${section}${selected.id}`);
    if (request !== state.detailRequest) return;
    state.selectedPlanKey = planKey(plan);
    for (const item of $("calendar").querySelectorAll("[data-plan-key]")) {
      item.setAttribute("aria-pressed", String(item.dataset.planKey === state.selectedPlanKey));
    }
    if (plan.kind === "meal") renderMealPlan(plan);
    else if (plan.schedule_status === "draft") renderDraft(plan);
    else renderPlan(plan);
  } catch (error) {
    if (request === state.detailRequest) container.replaceChildren(el("p", error.message, "status is-error"));
  }
}

function renderMealPlan(plan) {
  const form = el("form", "", "proposal-form");
  const hasTime = Boolean(plan.start_at);
  const start = el("input");
  start.type = hasTime ? "datetime-local" : "time";
  start.required = true;
  if (hasTime) start.value = plan.start_at.slice(0, 16);
  const save = el("button", hasTime ? "식사 시각 수정" : "식사 시각 정하기", "secondary");
  save.type = "submit";
  const status = el("p", "", "status");
  status.setAttribute("role", "status");
  const url = `/api/plans/meals/${plan.id}`;
  const remove = button("식단 일정 삭제", "danger", async () => {
    if (!window.confirm(`‘${plan.title}’ 일정을 삭제할까요?`)) return;
    remove.disabled = true;
    try {
      await api(url, "DELETE");
      if (state.target && planKey(state.target) === planKey(plan)) setTarget(null);
      await loadWeek();
      setStatus("planner-status", "식단 일정을 삭제했어요.");
    } catch (error) {
      status.textContent = error.message;
      status.classList.add("is-error");
      remove.disabled = false;
    }
  });
  const change = button("이 끼니를 채팅에서 변경", "secondary", () => {
    setTarget(plan);
    $("trainer").scrollIntoView({ block: "start" });
    $("chat-message").focus();
  });
  form.append(labelFor(start, hasTime ? "식사 날짜와 시각" : "식사 시각"), save, change, remove);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = true;
    try {
      const dateAndTime = hasTime ? start.value : `${plan.meal_date}T${start.value}`;
      await showSavedPlan(await api(url, "PATCH", { start_at: `${dateAndTime}+09:00` }));
      setStatus("planner-status", "식사 날짜와 시각을 수정했어요.");
    } catch (error) {
      status.textContent = error.message;
      status.classList.add("is-error");
      save.disabled = false;
    }
  });
  $("plan-detail").replaceChildren(renderMeal(plan.meal), form, status);
}

async function checkRunningStart(plan, startAt, status, review, options = {}) {
  status.textContent = "날씨와 운동 조건을 확인하는 중…";
  review.replaceChildren();
  const { check, confirmation } = await api(`/api/plans/${plan.id}/running-start`, "POST", {
    session_id: sessionId, start_at: startAt, ...options,
  });
  void loadLogSessions();
  if (!confirmation) {
    status.textContent = check?.message || "시작 시각을 확인해 주세요.";
    if (check?.rain_summary) renderRainSummary(review, check.rain_summary);
    if (check?.weather_error) review.append(el("p", check.weather_error.message, "form-note"));
    if (check?.needs_running_course) review.append(courseSettingsLink());
    if (check?.proposal) review.append(proposalCard(check, true));
  }
  return { confirmation, message: check?.message };
}

function renderDraft(plan) {
  const status = el("p", "", "status");
  status.setAttribute("role", "status");
  const review = el("div");
  const start = el("input");
  start.type = "time";
  const day = el("input");
  day.type = "date";
  day.value = plan.workout_date;
  if (plan.details.preferred_start_at) start.value = plan.details.preferred_start_at.slice(11, 16);
  const url = `/api/plans/drafts/${plan.id}`;
  async function confirmStart() {
    if (!start.value || !day.value || start.disabled) return;
    start.disabled = true;
    day.disabled = true;
    status.className = "status";
    status.textContent = plan.kind === "running" ? "날씨와 운동 조건을 확인하는 중…" : "일정을 확정하는 중…";
    review.replaceChildren();
    try {
      const startAt = `${day.value}T${start.value}+09:00`;
      let confirmation;
      let message;
      if (plan.kind === "running") {
        ({ confirmation, message } = await checkRunningStart(plan, startAt, status, review));
        if (!confirmation) {
          start.disabled = false;
          day.disabled = false;
          return;
        }
      } else {
        confirmation = await api(url, "PATCH", { start_at: startAt });
      }
      const { plan: saved, overlaps } = confirmation;
      await showSavedPlan(saved);
      const confirmedMessage = message ? `러닝 일정을 확정했어요. ${message}` : "일정을 확정했어요.";
      setStatus("planner-status", overlapMessage(overlaps) || confirmedMessage, overlaps.length > 0);
    } catch (error) {
      start.disabled = false;
      day.disabled = false;
      start.value = "";
      status.className = "status is-error";
      status.textContent = error.message;
    }
  }
  start.addEventListener("change", () => {
    if (document.activeElement !== start) void confirmStart();
  });
  start.addEventListener("blur", confirmStart);
  day.addEventListener("change", () => { if (start.value) void confirmStart(); });
  start.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && start.value) {
      event.preventDefault();
      start.blur();
    }
  });
  const actions = el("div", "", "form-actions");
  if (plan.kind !== "running") {
    actions.append(button("채팅에서 변경", "secondary", () => {
      setTarget(plan);
      $("trainer").scrollIntoView({ block: "start" });
      $("chat-message").focus();
    }));
  }
  actions.append(button("초안 삭제", "danger", async (event) => {
    if (!window.confirm(`‘${plan.title}’ 초안을 삭제할까요?`)) return;
    const remove = event.currentTarget;
    remove.disabled = true;
    try {
      await api(url, "DELETE");
      if (state.target && planKey(state.target) === planKey(plan)) setTarget(null);
      await loadWeek();
      setStatus("planner-status", "초안을 삭제했어요.");
    } catch (error) {
      remove.disabled = false;
      status.className = "status is-error";
      status.textContent = error.message;
    }
  }));
  const needsCourse = plan.kind === "running" && !plan.details.course && plan.details.target_distance_m != null;
  const nextStep = needsCourse ? "러닝 코스를 저장하고 시작 시각을 정하면 날씨를 확인해요."
    : plan.kind === "running" ? "시각을 정하면 날씨와 운동 조건을 확인해요." : "시작 시각을 정하면 일정이 자동 확정돼요.";
  $("plan-detail").replaceChildren(
    el("h3", plan.title), el("p", `시각 미정 초안 · ${duration(plan.duration_seconds)}`, "form-note"),
    ...(plan.details.rationale ? [el("p", plan.details.rationale, "form-note")] : []),
    ...homeWorkoutSummary(plan),
    ...(plan.details.estimate ? [runningMetrics(plan.details.estimate)] : []),
    ...(plan.details.target_distance_m != null ? [runningMetrics(null, plan.details.target_distance_m)] : []),
    ...(plan.details.weather_preview ? [el("p", plan.details.weather_preview, "form-note")] : []),
    exerciseList(plan.checklist),
    ...(plan.kind === "running" ? [labelFor(day, "러닝 날짜")] : []),
    labelFor(start, "시작 시각"),
    el("p", nextStep, "form-note"),
    ...(needsCourse ? [courseSettingsLink()] : []),
    actions, status, review,
  );
}

function renderPlan(plan) {
  const container = $("plan-detail");
  const status = el("p", "", "status");
  status.setAttribute("role", "status");
  const heading = el("div", "", "plan-heading");
  heading.append(el("h3", plan.title, "plan-name"));
  if (checklistProgress(plan.checklist).done) heading.append(el("span", "✓ 운동 완료", "completion-badge"));
  const checklist = exerciseList(plan.checklist, async (item, input) => {
    input.disabled = true;
    try {
      await api(`/api/plans/${plan.id}`, "PATCH", { completed: { [item.id]: input.checked } });
      await loadWeek();
    } catch (error) {
      input.disabled = false;
      input.checked = !input.checked;
      status.textContent = error.message;
      status.classList.add("is-error");
    }
  });

  const edit = el("details");
  edit.append(el("summary", "일정 수정"));
  const form = el("form", "", "fields");
  const title = el("input");
  title.value = plan.title;
  title.maxLength = 120;
  title.required = true;
  const start = el("input");
  start.type = "datetime-local";
  start.step = "1";
  start.value = plan.start_at.slice(0, 19);
  start.required = true;
  const elapsed = el("input");
  elapsed.type = "text";
  elapsed.inputMode = "text";
  elapsed.required = true;
  elapsed.pattern = "[0-9]{1,4}:[0-5][0-9]";
  elapsed.maxLength = 7;
  elapsed.placeholder = "30:00";
  elapsed.title = "30:00처럼 분과 초를 입력해 주세요.";
  elapsed.value = durationInputValue(plan.duration_seconds);
  const save = el("button", "수정 저장", "primary");
  save.type = "submit";
  const review = el("div");
  form.append(labelFor(title, "제목"), labelFor(start, "시작 시각"), labelFor(elapsed, "소요 시간 (분:초)"), save);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    const [minutes, seconds] = elapsed.value.split(":").map(Number);
    const durationSeconds = minutes * 60 + seconds;
    if (durationSeconds < 1 || durationSeconds > 86400) {
      status.className = "status is-error";
      status.textContent = "소요 시간은 1초부터 24시간까지 입력할 수 있어요.";
      return;
    }
    save.disabled = true;
    status.className = "status";
    status.textContent = "수정 중…";
    try {
      const editedStart = start.value.length === 16 ? `${start.value}:00` : start.value;
      const startAt = `${editedStart}+09:00`;
      let response;
      if (plan.kind === "running" && editedStart !== plan.start_at.slice(0, 19)) {
        const options = { title: title.value.trim() };
        if (durationSeconds !== plan.duration_seconds) options.available_minutes = Math.ceil(durationSeconds / 60);
        ({ confirmation: response } = await checkRunningStart(plan, startAt, status, review, options));
        if (!response) {
          save.disabled = false;
          return;
        }
      } else {
        response = await api(`/api/plans/${plan.id}`, "PATCH", {
          title: title.value.trim(), start_at: startAt, duration_seconds: durationSeconds,
        });
      }
      state.week = monday(response.plan.workout_date);
      await loadWeek();
      const overlaps = overlapMessage(response.overlaps);
      setStatus("planner-status", overlaps || "일정을 수정했어요.", Boolean(overlaps));
    } catch (error) {
      status.textContent = error.message;
      status.classList.add("is-error");
      save.disabled = false;
    }
  });
  edit.append(form, review);

  const actions = el("div", "", "form-actions");
  if (plan.kind === "home" && (plan.details.running_origin || plan.details.replan_reason)) {
    actions.append(button("러닝으로 다시 검토", "secondary", () => {
      if ($("chat-form").dataset.busy) return;
      setTarget(plan);
      $("chat-message").value = "이 일정은 러닝으로 다시 검토해 줘.";
      $("trainer").scrollIntoView({ block: "start" });
      $("chat-form").requestSubmit();
    }));
  }
  actions.append(
    button("채팅에서 변경", "secondary", () => {
      setTarget(plan);
      $("trainer").scrollIntoView({ block: "start" });
      $("chat-message").focus();
    }),
    button("삭제", "danger", async (event) => {
      if (!window.confirm(`‘${plan.title}’ 일정을 삭제할까요?`)) return;
      const remove = event.currentTarget;
      remove.disabled = true;
      try {
        await api(`/api/plans/${plan.id}`, "DELETE");
        if (state.target && planKey(state.target) === planKey(plan)) setTarget(null);
        await loadWeek();
        setStatus("planner-status", "일정을 삭제했어요.");
      } catch (error) {
        status.textContent = error.message;
        status.classList.add("is-error");
        remove.disabled = false;
      }
    }),
  );
  container.replaceChildren(
    heading,
    el("p", `${clockLabel(plan.start_at)}–${clockLabel(plan.end_at)} · ${duration(plan.duration_seconds)}`, "form-note"),
    ...homeWorkoutSummary(plan),
    ...(plan.details.rationale ? [el("p", plan.details.rationale, "form-note")] : []), checklist, edit, actions, status,
  );
}

function addChoices(id, entries) {
  for (const [value, label] of entries) {
    const input = el("input");
    input.type = "checkbox";
    input.value = value;
    const choice = el("label", "", "checkbox");
    choice.append(input, el("span", label));
    $(id).append(choice);
  }
}

function markChoices(id, values) {
  for (const input of $(id).querySelectorAll("input")) input.checked = values.includes(Number(input.value));
}

function selectedChoices(id) {
  return Array.from($(id).querySelectorAll("input:checked"), (input) => Number(input.value));
}

function exclusionLabel(value) {
  return state.profile?.excluded_exercise_names?.[value] || value;
}

function updateExclusionButton(control) {
  const excluded = state.profile?.excluded_exercises.includes(control.dataset.exclusionId) || false;
  control.textContent = excluded ? "제외 해제" : "추천에서 제외";
  control.setAttribute("aria-pressed", String(excluded));
}

async function toggleExerciseExclusion(item, control) {
  control.disabled = true;
  try {
    const excluded = state.profile?.excluded_exercises.includes(String(item.exercise_id));
    state.profile = excluded
      ? await api(`/api/profile/excluded-exercises?value=${encodeURIComponent(item.exercise_id)}`, "DELETE")
      : await api(`/api/profile/excluded-exercises/${item.exercise_id}`, "PUT", { name: item.name });
    renderProfileExclusions();
    renderProfileSummary();
  } catch (error) {
    setStatus("chat-status", error.message, true);
    setStatus("profile-status", error.message, true);
  } finally {
    control.disabled = false;
  }
}

function renderProfileExclusions() {
  const list = $("profile-exclusions");
  list.replaceChildren();
  if (!state.profile.excluded_exercises.length) list.append(el("li", "추천 체크리스트에서 제외할 동작을 선택할 수 있어요.", "form-note"));
  for (const value of state.profile.excluded_exercises) {
    const row = el("li", exclusionLabel(value));
    row.append(button("제외 해제", "quiet exercise-exclusion", async (event) => {
      event.currentTarget.disabled = true;
      try {
        state.profile = await api(`/api/profile/excluded-exercises?value=${encodeURIComponent(value)}`, "DELETE");
        renderProfileExclusions();
        renderProfileSummary();
      } catch (error) {
        setStatus("profile-status", error.message, true);
      } finally {
        row.querySelector("button").disabled = false;
      }
    }));
    list.append(row);
  }
  for (const control of document.querySelectorAll("[data-exclusion-id]")) updateExclusionButton(control);
}

function renderProfileSummary() {
  const profile = state.profile;
  if (!profile) return;
  const gear = profile.equipment_ids.map((id) => EQUIPMENT[id]).filter(Boolean);
  const level = { beginner: "입문", intermediate: "중급", advanced: "상급" }[profile.level];
  const time = profile.available_minutes ? `가용 시간 ${profile.available_minutes}분` : "기본 가용 시간 미설정";
  const values = [
    time,
    profile.running_pace && `러닝 페이스 ${profile.running_pace}/km`,
    gear.length ? `장비 ${gear.join(", ")}` : "보유 장비 미설정",
    level && `수준 ${level}`,
    profile.goal && `목표 ${profile.goal}`,
    profile.excluded_foods.length && `제외 식품 ${profile.excluded_foods.join(", ")}`,
  ];
  $("trainer-profile-summary").textContent = `저장한 기본 설정 · ${values.filter(Boolean).join(" · ")}`;
}

async function loadProfile() {
  try {
    const profile = await api("/api/profile");
    state.profile = profile;
    renderProfileSummary();
    renderProfileExclusions();
    const goal = $("profile-goal");
    if (profile.goal && !Array.from(goal.options).some((option) => option.value === profile.goal)) {
      goal.add(new Option(profile.goal, profile.goal));
    }
    $("profile-goal").value = profile.goal;
    $("profile-level").value = profile.level;
    $("profile-minutes").value = profile.available_minutes ?? "";
    $("profile-running-pace").value = profile.running_pace ?? "";
    $("profile-weight").value = profile.weight_kg ?? "";
    $("profile-height").value = profile.height_cm ?? "";
    $("profile-age").value = profile.age_years ?? "";
    $("profile-nutrition-sex").value = profile.nutrition_sex ?? "";
    $("profile-activity").value = profile.activity_level ?? "";
    $("profile-meal-style").value = profile.meal_style === "protein" ? "protein" : "balanced";
    $("profile-meal-exclusions").value = profile.excluded_foods.join(", ");
    $("profile-indoor").checked = profile.allow_indoor;
    markChoices("equipment", profile.equipment_ids);
    markChoices("workout-days", profile.workout_days);
  } catch (error) {
    setStatus("profile-status", error.message, true);
    if (!state.profile) $("trainer-profile-summary").textContent = "저장한 설정을 불러올 수 없어요.";
  }
}

async function saveProfile() {
  state.profile = await api("/api/profile", "PUT", {
    goal: $("profile-goal").value.trim(),
    level: $("profile-level").value,
    available_minutes: $("profile-minutes").value ? Number($("profile-minutes").value) : null,
    running_pace: $("profile-running-pace").value.trim() || null,
    weight_kg: $("profile-weight").value ? Number($("profile-weight").value) : null,
    height_cm: $("profile-height").value ? Number($("profile-height").value) : null,
    age_years: $("profile-age").value ? Number($("profile-age").value) : null,
    nutrition_sex: $("profile-nutrition-sex").value || null,
    activity_level: $("profile-activity").value || null,
    meal_style: $("profile-meal-style").value,
    excluded_foods: listInput("profile-meal-exclusions"),
    allow_indoor: $("profile-indoor").checked,
    equipment_ids: selectedChoices("equipment"),
    workout_days: selectedChoices("workout-days"),
  });
  renderProfileSummary();
  setStatus("profile-status", "설정을 저장하고 트레이너 기본값에 반영했어요.");
}

function refreshPoints() {
  $("course-start").textContent = state.points.start?.name || "선택해 주세요";
  $("course-turnaround").textContent = state.points.turnaround?.name || "선택해 주세요";
  $("course-waypoint").textContent = state.points.waypoint?.name || "";
  $("course-waypoint-row").hidden = !state.points.waypoint;
  $("remove-waypoint").disabled = state.courseSaving;
  $("course-route-mode").disabled = state.courseSaving;
  $("preview-course").disabled = state.previewPending || state.courseSaving || !(state.points.start && state.points.turnaround);
  $("save-course").disabled = state.previewPending || state.courseSaving || !state.coursePreview;
}

function invalidateCoursePreview() {
  state.courseSelectionVersion++;
  state.coursePreview = null;
  state.courseRoute = null;
  $("course-preview").hidden = true;
  state.courseMap?.setRoute(null);
  setStatus("course-status");
  refreshPoints();
}

function chooseCoursePoint(role, point) {
  if (state.courseSaving) return;
  if (point) state.points[role] = point;
  else delete state.points[role];
  state.courseMap?.setPoints(state.points);
  invalidateCoursePreview();
}

function chooseMapPoint(position) {
  if (state.courseSaving) return;
  const selected = document.querySelector('input[name="course-point"]:checked');
  const role = selected.value;
  const label = COURSE_POINT_LABELS[role];
  chooseCoursePoint(role, { ...position, name: `지도에서 찍은 ${label}` });
  if (role === "start" && !state.points.turnaround) {
    document.querySelector('input[name="course-point"][value="turnaround"]').checked = true;
    setStatus("course-map-status", "이제 지도에서 반환점을 찍어 주세요.");
  } else {
    setStatus("course-map-status", `${label}을 선택했어요.`);
  }
}

async function showCourseMap(focalPoint) {
  if (state.courseMap) {
    if (focalPoint) state.courseMap.focus(focalPoint);
    return;
  }
  const button = $("open-course-map");
  if (button.disabled) return;
  button.disabled = true;
  setStatus("course-map-status", "카카오 지도를 불러오는 중…");
  try {
    const { javascript_key: key } = await api("/api/running-course/map-config");
    if (!key) throw new Error("서버의 KAKAO_JAVASCRIPT_KEY를 설정해 주세요. 장소 검색은 사용할 수 있어요.");
    $("course-map-controls").hidden = false;
    const map = await openCourseMap($("course-map"), key, chooseMapPoint);
    map.setPoints(state.points, !focalPoint);
    if (state.courseRoute) map.setRoute(state.courseRoute, !focalPoint);
    if (focalPoint) map.focus(focalPoint);
    state.courseMap = map;
    if (!$("course-preview").hidden && state.courseRoute) renderCoursePreview(state.courseRoute);
    button.hidden = true;
    setStatus("course-map-status", "지도에서 달리기를 시작할 곳과 돌아설 곳을 찍어 주세요.");
  } catch (error) {
    $("course-map-controls").hidden = true;
    setStatus("course-map-status", error.message, true);
  } finally {
    button.disabled = false;
  }
}

function updateCourse(course, restoreSelection = false) {
  const output = $("saved-course");
  output.replaceChildren();
  if (!course) {
    output.textContent = "지도에서 출발점과 반환점을 직접 고를 수 있어요.";
    return;
  }
  const { start, turnaround, waypoint, start_name, turnaround_name, waypoint_name, outward, returning, route_mode } = course.course;
  const startName = start_name || "출발점";
  const endName = turnaround_name || "반환점";
  const distance = ((outward.distance_m + returning.distance_m) / 1000).toFixed(2);
  output.append(el("strong", `${course.name} · 왕복 ${distance} km`));
  const stops = waypoint ? [startName, waypoint_name || "경유지", endName, waypoint_name || "경유지", startName] : [startName, endName, startName];
  output.append(el("p", stops.join(" → ")));
  for (const [leg, title] of [[outward, "가는 길 지도"], [returning, "돌아오는 길 지도"]]) {
    const link = externalLink(leg.map_url, title);
    if (link) output.append(link);
  }
  const guidance = [...new Set([...outward.guidance, ...returning.guidance]
    .filter((step) => /계단|횡단보도|지하|육교/.test(step)))];
  if (guidance.length) output.append(el("p", guidance.join(" · ")));
  if (restoreSelection) {
    state.points = { start: { ...start, name: startName }, turnaround: { ...turnaround, name: endName } };
    if (waypoint) state.points.waypoint = { ...waypoint, name: waypoint_name || "경유지" };
    if (route_mode) $("course-route-mode").value = route_mode;
    $("course-name").value ||= course.name;
    state.courseRoute = course.course;
    state.courseMap?.setPoints(state.points, true);
    state.courseMap?.setRoute(state.courseRoute, true);
    refreshPoints();
  }
}

async function loadCourse() {
  const version = state.courseSelectionVersion;
  try {
    const saved = await api("/api/running-course");
    updateCourse(saved, version === state.courseSelectionVersion);
  } catch (error) {
    setStatus("course-status", error.message, true);
  }
}

async function searchPlaces() {
  const parameters = new URLSearchParams({ query: $("place-query").value.trim() });
  if ($("place-region").value.trim()) parameters.set("region", $("place-region").value.trim());
  const list = $("places");
  list.replaceChildren();
  const found = await api(`/api/places?${parameters}`);
  for (const place of found.items) {
    const item = el("li");
    const pin = { name: place.name, latitude: place.latitude, longitude: place.longitude };
    item.append(el("strong", place.name));
    if (place.address) item.append(el("p", place.address));
    item.append(button("지도에서 보기", "quiet", () => showCourseMap(pin)));
    for (const [key, label] of [["start", "출발점으로 선택"], ["turnaround", "반환점으로 선택"]]) {
      item.append(button(label, "quiet", () => {
        chooseCoursePoint(key, pin);
      }));
    }
    list.append(item);
  }
  setStatus("course-status", found.items.length ? "" : "검색된 장소가 없어요. 다른 이름으로 검색해 주세요.");
}

function renderCoursePreview(course) {
  const preview = $("course-preview");
  const { outward, returning } = course;
  const distance = (meters) => `${(meters / 1000).toFixed(2)} km`;
  preview.replaceChildren(
    el("strong", `왕복 ${distance(outward.distance_m + returning.distance_m)}`),
    el("p", `가는 길 ${distance(outward.distance_m)} · 돌아오는 길 ${distance(returning.distance_m)}`, "form-note"),
  );
  const legend = el("p", "", "route-legend");
  if (outward.path_points.length > 1) legend.append(el("span", "초록 실선 · 가는 길", "outward"));
  if (returning.path_points.length > 1) legend.append(el("span", "파란 점선 · 돌아오는 길", "returning"));
  if (state.courseMap && legend.childNodes.length) preview.append(legend);
  for (const [leg, title] of [[outward, "가는 길 지도"], [returning, "돌아오는 길 지도"]]) {
    const link = externalLink(leg.map_url, title);
    if (link) preview.append(link);
  }
  preview.hidden = false;
}

async function previewCourse() {
  if ($("preview-course").disabled) return;
  invalidateCoursePreview();
  const version = state.courseSelectionVersion;
  state.previewPending = true;
  refreshPoints();
  setStatus("course-status", "왕복 경로를 조회하는 중…");
  try {
    const preview = await api("/api/running-course/preview", "POST", {
      start: state.points.start, turnaround: state.points.turnaround,
      waypoint: state.points.waypoint || null, route_mode: $("course-route-mode").value,
    });
    if (version !== state.courseSelectionVersion) return;
    state.coursePreview = preview;
    state.courseRoute = preview.course;
    state.courseMap?.setRoute(state.courseRoute, true);
    renderCoursePreview(preview.course);
    setStatus("course-status", "경로를 확인한 뒤 저장해 주세요.");
  } catch (error) {
    if (version === state.courseSelectionVersion) setStatus("course-status", error.message, true);
  } finally {
    state.previewPending = false;
    refreshPoints();
  }
}

async function saveCourse(event) {
  event.preventDefault();
  if ($("save-course").disabled || !state.coursePreview) return;
  state.courseSaving = true;
  refreshPoints();
  setStatus("course-status", "코스를 저장하는 중…");
  try {
    const saved = await api("/api/running-course", "PUT", {
      name: $("course-name").value.trim(), preview_id: state.coursePreview.preview_id,
    });
    updateCourse(saved);
    state.coursePreview = null;
    state.courseRoute = saved.course;
    setStatus("course-status", "미리 확인한 왕복 코스를 저장했어요.");
  } catch (error) {
    setStatus("course-status", error.message, true);
  } finally {
    state.courseSaving = false;
    refreshPoints();
  }
}

async function loadLogSessions() {
  if (!$("logs").open) return;
  try {
    const sessions = await api("/api/logs");
    const select = $("log-session");
    const previous = select.value;
    select.replaceChildren();
    if (!sessions.length) select.add(new Option("저장된 로그 없음", ""));
    for (const session of sessions) {
      const label = session.session_id === sessionId ? "현재 대화" : session.session_id.slice(0, 12);
      select.add(new Option(`${label} · ${session.event_count}개 이벤트`, session.session_id));
    }
    if (sessions.some((session) => session.session_id === previous)) select.value = previous;
    await loadLogs();
  } catch (error) {
    setStatus("logs-status", error.message, true);
  }
}

async function loadLogs() {
  const current = $("log-session").value;
  const output = $("saved-logs");
  const request = ++state.logRequest;
  $("delete-logs").disabled = !current;
  output.replaceChildren();
  if (!current) {
    setStatus("logs-status");
    return;
  }
  setStatus("logs-status", "로그를 불러오는 중…");
  try {
    const events = await api(`/api/logs/${encodeURIComponent(current)}`);
    if (request !== state.logRequest) return;
    const executions = new Map();
    for (const event of events) {
      if (!executions.has(event.execution_id)) executions.set(event.execution_id, []);
      executions.get(event.execution_id).push(event);
    }
    for (const [executionId, records] of executions) {
      const details = el("details", "", "log-run");
      details.append(el("summary", `${logTime.format(new Date(records[0].occurred_at))} · 실행 ${executionId.slice(0, 8)}`));
      details.append(timeline(records, true));
      output.append(details);
    }
    setStatus("logs-status", events.length ? "" : "저장된 로그가 없어요.");
  } catch (error) {
    if (request === state.logRequest) setStatus("logs-status", error.message, true);
  }
}

async function deleteLogs() {
  const selected = $("log-session").value;
  if (!selected || !window.confirm("선택한 세션의 실행 로그를 모두 삭제할까요?")) return;
  $("delete-logs").disabled = true;
  try {
    await api(`/api/logs/${encodeURIComponent(selected)}`, "DELETE");
    await loadLogSessions();
    setStatus("logs-status", "실행 로그를 삭제했어요.");
  } catch (error) {
    setStatus("logs-status", error.message, true);
    $("delete-logs").disabled = false;
  }
}

$("today").dateTime = today;
$("today").textContent = fullDate.format(new Date());
addChoices("home-equipment", HOME_EQUIPMENT.map((id) => [id, EQUIPMENT[id]]));
addChoices("other-equipment", Object.entries(EQUIPMENT).filter(([id]) => !HOME_EQUIPMENT.includes(Number(id))));
addChoices("workout-days", DAY_LABELS.entries());
$("clear-target").addEventListener("click", () => setTarget(null));
for (const id of ["example-home", "example-running", "example-meals"]) {
  $(id).addEventListener("click", (event) => {
    setTarget(null);
    $("chat-message").value = event.currentTarget.textContent.trim();
    $("chat-message").focus();
  });
}
$("previous-week").addEventListener("click", () => showWeek(addDays(state.week, -7)));
$("current-week").addEventListener("click", () => showWeek(monday(today)));
$("next-week").addEventListener("click", () => showWeek(addDays(state.week, 7)));
$("delete-week").addEventListener("click", () => deleteSchedule(false));
$("delete-all-weeks").addEventListener("click", () => deleteSchedule(true));
$("log-session").addEventListener("change", loadLogs);
$("delete-logs").addEventListener("click", deleteLogs);
$("logs").addEventListener("toggle", loadLogSessions);
$("logs-link").addEventListener("click", () => { $("logs").open = true; });
function openLogsFromHash() {
  if (location.hash === "#logs") $("logs").open = true;
}
window.addEventListener("hashchange", openLogsFromHash);

onSubmit($("chat-form"), "chat-status", "처리 중…", sendChat);
$("chat-message").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (!event.repeat) $("chat-form").requestSubmit();
});
onSubmit($("profile-form"), "profile-status", "저장 중…", saveProfile);
onSubmit($("place-form"), "course-status", "장소를 검색하는 중…", searchPlaces);
$("open-course-map").addEventListener("click", () => showCourseMap());
$("remove-waypoint").addEventListener("click", () => chooseCoursePoint("waypoint", null));
$("course-route-mode").addEventListener("change", invalidateCoursePreview);
$("preview-course").addEventListener("click", previewCourse);
$("course-form").addEventListener("submit", saveCourse);
$("send-chat").disabled = false;
setStatus("chat-status");

void loadWeek();
void loadProfile();
void loadCourse();
openLogsFromHash();
