"use strict";

const byId = (id) => document.getElementById(id);
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (character) => (
  {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[character]
));
const plain = (value) => typeof value === "object" && value !== null ? JSON.stringify(value) : String(value ?? "미확인");
const list = (value) => Array.isArray(value) ? value : [];
const activeStages = new Set(["COUNTDOWN", "RECORDING", "POST_ROLL", "PAUSED"]);
const finalStages = new Set(["SAVED", "NEXT", "ABORTED", "BLOCKED", "FAILED"]);
const modeLabels = {
  real_hardware: "실제 Raspberry Pi",
  live_dev: "노트북 개발 구성",
  replay: "기록 재생",
  simulation: "시뮬레이션",
};
const stageLabels = {
  PREFLIGHT: "장비 확인", EXPLAIN: "동작 안내", WAIT_READY: "촬영 준비 대기",
  COUNTDOWN: "촬영 시작 준비", RECORDING: "동작 및 관찰", POST_ROLL: "마무리 관찰",
  REVIEW: "동작 확인", SAVED: "테이크 저장됨", NEXT: "다음 장면 선택",
  PAUSED: "일시정지", ABORTED: "중단됨", BLOCKED: "보류", FAILED: "저장 또는 실행 오류",
};
const equipmentLabels = {
  connected: ["ok", "연결됨"], stale: ["warn", "오래된 수신"], unknown: ["neutral", "미확인"],
  blocked: ["warn", "실험 차단"], decommissioned: ["neutral", "운영 제외"],
  ok: ["ok", "정상"], ready: ["ok", "준비됨"], streaming: ["ok", "수신 중"],
  healthy: ["ok", "정상"], frame_ok: ["ok", "영상 수신 확인"],
  frame_read_confirmed: ["ok", "영상 수신 확인"], configured: ["warn", "설정 확인"],
  pending: ["warn", "검증 대기"], unavailable: ["bad", "사용 불가"], no_frames: ["warn", "센서 프레임 미수신"],
  gpio_ready_physical_response_unverified: ["warn", "실제 경보 확인 필요"],
  disconnected: ["bad", "연결 끊김"], error: ["bad", "오류"],
  degraded: ["warn", "일부 기능 저하"], warning: ["warn", "주의"],
  alarm: ["bad", "경보"], critical: ["bad", "심각"], info: ["neutral", "정보"],
};
const model = {
  catalog: null, status: null, presentation: 0, view: "home", busy: false, online: false,
  mainSignature: "", shotSignature: "", eventSignature: "",
  report: null, reportError: "", lastCatalogRequest: 0, polling: false,
  currentExplanation: null, speechApproved: false, speechChoice: false,
  lastStageKey: "", syncedCycles: new Set(),
  queueMode: "all", captureStream: null, capture: null, audio: null,
};

function timeLabel(value) {
  if (!value) return "수신 기록 없음";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return plain(value);
  return new Intl.DateTimeFormat("ko-KR", {dateStyle: "short", timeStyle: "medium"}).format(date);
}

function localInput(value) {
  return new Date(value.getTime() - value.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

function badge(label, tone = "neutral") {
  return `<span class="status ${tone}"><i></i>${esc(label)}</span>`;
}

function statusBadge(value) {
  const [tone, label] = equipmentLabels[value] || ["neutral", value || "미확인"];
  return badge(label, tone);
}

function sayStatus(message) {
  byId("announcement").textContent = message;
}

function showError(error) {
  const box = byId("global-error");
  box.hidden = !error;
  box.textContent = error || "";
}

async function request(url, options = {}) {
  const response = await fetch(url, {cache: "no-store", ...options});
  const body = await response.json().catch(() => null);
  if (!response.ok || body?.error) throw new Error(body?.error || `서버 응답 ${response.status}`);
  if (!body) throw new Error("서버 응답을 읽을 수 없습니다.");
  return body;
}

function currentTake() {
  return model.status?.take || null;
}

function currentShot() {
  const take = currentTake();
  const catalog = model.catalog?.shots?.find((shot) => shot.id === take?.shot_id);
  if (!take || (!catalog && !take.shot)) return null;
  return {...catalog, ...take.shot, ...(take.variant === "single_box" ? catalog?.alternate : null)};
}

function currentStage() {
  return currentTake()?.state;
}

function newActionId() {
  return typeof crypto.randomUUID === "function" ? crypto.randomUUID() :
    `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

async function postAction(action, fields = {}, quiet = false) {
  if (model.busy && !quiet) return false;
  if (!quiet) {
    model.busy = true;
    showError(null);
  }
  const takeId = currentTake()?.id;
  try {
    const body = await request("/api/action", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action_id: newActionId(), action, take_id: takeId, ...fields}),
    });
    applyStatus(body.status || body);
    return true;
  } catch (error) {
    if (!quiet) showError(error.message);
    else if (action === "marker") sayStatus("화면 동기화 표시가 서버 로그에 저장되지 않았습니다.");
    return false;
  } finally {
    if (!quiet) {
      model.busy = false;
      if (model.abortRequested) {
        model.abortRequested = false;
        performTakeAction("abort");
      }
    }
  }
}

async function poll(force = false) {
  if (model.polling) return;
  model.polling = true;
  try {
    if (force || !model.catalog || Date.now() - model.lastCatalogRequest > 4500) {
      const [status, catalog] = await Promise.allSettled([request("/api/status"), request("/api/catalog")]);
      if (catalog.status === "fulfilled") {
        model.catalog = catalog.value;
        model.lastCatalogRequest = Date.now();
      }
      if (status.status === "rejected") throw status.reason;
      applyStatus(status.value);
    } else {
      applyStatus(await request("/api/status"));
    }
  } catch (error) {
    model.online = false;
    renderConnection();
    if (force || !model.status) showError(error.message);
  } finally {
    model.polling = false;
  }
}

function applyStatus(status) {
  if (!status || !Object.hasOwn(status, "session_id")) return;
  const generated = Date.parse(status.generated_at);
  const previous = Date.parse(model.status?.generated_at);
  if (Number.isFinite(generated) && Number.isFinite(previous) && generated < previous) return;
  model.status = status;
  model.online = true;
  renderConnection();
  renderHome();
  renderDirector();
  if (model.view === "equipment" || model.view === "clean") renderEquipment();
  if (model.view === "director") processStage();
  processCapture();
}

function renderConnection() {
  const value = byId("connection");
  value.className = `status ${model.online ? "ok" : "warn"}`;
  value.innerHTML = `<i></i>${model.online ? "서버 연결됨" : "서버 연결 확인 필요"}`;
}

function deviceCards(isClean = false) {
  const devices = model.status?.devices || [];
  return ["A", "B"].map((id) => {
    const item = devices.find((device) => device.id === id) || {id};
    const sample = item.latest_sample?.payload?.values || item.latest_sample?.payload ||
      item.latest_sample?.values || item.latest_sample?.sensors || item.latest_sample || {};
    const actual = [
      ["온도", sample.tempC, "°C"],
      ["습도", sample.humidity, "%"],
      ["조도 센서", sample.light, ""],
      ["움직임", typeof sample.motion === "boolean" ? (sample.motion ? "감지" : "미감지") : null, ""],
    ].filter(([, value]) => typeof value === "number" || typeof value === "string");
    const connection = statusBadge(item.connection);
    const windowStatus = item.window_status && item.window_status !== item.connection ? statusBadge(item.window_status) : "";
    const facts = [["센서", item.serial_status], ["카메라", item.camera_status], ["경보", item.alarm_status]];
    return `<article class="box-card"><div class="box-header">
      <div class="box-title"><span class="box-letter" aria-hidden="true">${id}</span><div>
      <h3>상자 ${id}</h3><p>${esc(item.ip || "주소 확인 중")}</p></div></div>
      <div>${connection} ${windowStatus}</div></div>
      <dl class="box-facts">${facts.map(([label, value]) => `<div><dt>${label}</dt><dd>${statusBadge(value)}</dd></div>`).join("")}</dl>
      <div class="sample-strip"><span><strong>최근 수신</strong> ${esc(timeLabel(item.last_received))}</span>
      ${actual.map(([label, value, unit]) => `<span><strong>${label}</strong> ${esc(typeof value === "number" ? value.toLocaleString("ko-KR", {maximumFractionDigits: 2}) : value)}${unit}</span>`).join("")}
      ${!actual.length && isClean ? "<span>최근 센서 값 없음</span>" : ""}</div></article>`;
  }).join("");
}

function renderHome() {
  const shots = model.catalog?.shots;
  const status = model.status;
  byId("home-session").textContent = status?.session_id || "새 세션";
  byId("ready-count").textContent = shots ? shots.filter((shot) => shot.ready).length : "—";
  byId("held-count").textContent = shots ? shots.filter((shot) => !shot.ready).length : "—";
  byId("saved-count").textContent = status?.counts?.saved_takes ?? status?.counts?.takes ?? "—";
  byId("home-mode").textContent = modeLabels[status?.execution_mode] || status?.execution_mode || "실행 모드 확인 중";
  byId("pilot-available").hidden = !shots?.some((shot) => shot.alternate?.ready);
  byId("home-boxes").innerHTML = deviceCards();
  byId("resume").disabled = !currentTake();
}

function shownShots() {
  return list(model.catalog?.shots).filter((shot) => {
    if (model.presentation && shot.presentation !== model.presentation) return false;
    if (model.queueMode === "held") return !shot.ready;
    if (model.queueMode === "overview") return list(shot.overview_tags).length > 0;
    return true;
  });
}

function renderShotList() {
  const selected = currentTake()?.shot_id;
  const variant = currentTake()?.variant;
  const shots = shownShots();
  const alternate = shots.some((shot) => shot.alternate?.ready);
  byId("queue-estimate").textContent = `총 ${shots.length}장면 · 가능 ${shots.filter((shot) => shot.ready).length} · 보류 ${shots.filter((shot) => !shot.ready).length}${alternate ? " · B 파일럿 가능" : ""}`;
  const signature = JSON.stringify([model.presentation, model.queueMode, selected, variant, shots.map((shot) => [shot.id, shot.ready, shot.title, shot.alternate?.ready])]);
  if (signature === model.shotSignature) return;
  model.shotSignature = signature;
  byId("shot-filters").innerHTML = ["전체", "P1", "P2", "P3", "P4"].map((name, index) =>
    `<button type="button" data-presentation="${index}" aria-pressed="${model.presentation === index}">${name}</button>`
  ).join("");
  const shotList = byId("shot-list");
  const previousScroll = shotList.scrollTop;
  shotList.innerHTML = shots.map((shot) => `<button type="button" class="shot-item" data-shot="${esc(shot.id)}" aria-current="${shot.id === selected && !variant}">
    <span><span>${esc(shot.id)}</span>${badge(shot.ready ? "가능" : "보류", shot.ready ? "ok" : "warn")}</span>
    <b>${esc(shot.title)}</b></button>${shot.alternate && model.queueMode !== "held" ?
      `<button type="button" class="shot-item" data-shot="${esc(shot.id)}" data-variant="single_box" aria-current="${shot.id === selected && variant === "single_box"}">
      <span><span>${esc(shot.alternate.id || shot.id)}</span>${badge(shot.alternate.ready ? "파일럿 가능" : "파일럿 보류", shot.alternate.ready ? "ok" : "warn")}</span>
      <b>${esc(shot.alternate.title)}</b></button>` : ""}`).join("") || '<p class="muted small">이 조건에 해당하는 장면이 없습니다.</p>';
  shotList.scrollTop = previousScroll;
}

function shotIntro(shot, take) {
  const number = Number(shot.id.split("-")[1]);
  const total = list(model.catalog?.shots).filter((item) => item.presentation === shot.presentation).length;
  const mode = modeLabels[take.execution_mode || model.status?.execution_mode];
  return `<div class="shot-header"><span>Presentation ${esc(shot.presentation)} · 영상 ${esc(number)} / ${total}${take.variant === "single_box" ? " · 상자 B 파일럿" : ""} · ${esc(take.id)}</span>
    <div>${mode ? badge(mode) : ""} ${badge(stageLabels[take.state] || take.state, take.state === "BLOCKED" ? "warn" : "neutral")}</div></div>
    <h2>${esc(shot.title)}</h2>`;
}

function instructions(shot) {
  const rows = [
    ["대상", list(shot.devices).map((id) => `상자 ${plain(id)}`).join(" · ")],
    ["준비", shot.prepare],
    ["촬영", shot.framing],
    ["동작", list(shot.cues).map((cue) => cue.text).join(" / ")],
    ["관찰", Number.isFinite(shot.duration_seconds) ? `약 ${shot.duration_seconds}초` : ""],
  ];
  return `<dl class="instructions">${rows.filter(([, value]) => value).map(([label, value]) => `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>`;
}

function takeButtons(buttons) {
  return `<div class="action-row">${buttons.map(([name, label, style, primary]) =>
    `<button class="button ${style}${primary ? " stretch" : ""}" type="button" data-take-action="${name}"${primary ? ' id="primary-shot-action"' : ""}>${label}</button>`
  ).join("")}</div>`;
}

function reviewForm(shot, take) {
  const planned = plain(take.planned_label || take.condition || list(shot.subcases)[0]?.label || shot.title);
  return `<p>실제로 한 동작과 촬영 상태를 확인해 주세요.</p>
    <div class="notice">예정 동작 · ${esc(planned)}</div>
    <form id="review-form">
      <div class="form-grid">
        <label class="field span-two">관찰한 동작 <input name="observed_label" placeholder="실제로 한 동작을 입력하세요" maxlength="200"></label>
        <label class="field">시험 유효성 <select name="validity" required>
          <option value="" disabled selected>선택해 주세요</option>
          <option value="valid">절차대로 시행함</option>
          <option value="invalid">절차에서 벗어남</option>
          <option value="unknown">동작 확인 어려움</option></select></label>
        <label class="field">영상 품질 <select name="recording_quality">
          <option value="unknown">영상 확인 대기</option><option value="usable">구도와 녹화 상태 양호</option>
          <option value="retake_requested">다시 촬영 필요</option><option value="measurement_only">측정만 진행</option></select></label>
        <label class="field span-two">관찰 출처 <select name="ground_truth_source"><option value="operator_confirmation">현장 수행자 확인</option>
          <option value="independent_observer">별도 관찰자 확인</option><option value="video_annotation">영상 검토</option><option value="unknown">확인 대기</option></select></label>
        <label class="field span-two">절차 이탈 또는 확인 대기 사유 <textarea name="reason" rows="2" maxlength="500"></textarea></label>
      </div>
      <p class="muted small">안내된 동작을 수행했다면 시스템이 사건을 놓친 경우에도 시험은 유효합니다.</p>
      <div class="action-row"><button class="button primary stretch" type="submit">테이크 저장</button></div>
    </form>`;
}

function shotStatus(shot, take) {
  switch (take.state) {
    case "PREFLIGHT":
      return `${instructions(shot)}<p class="notice">장면의 장비와 적용 설정을 확인하는 중입니다.</p>`;
    case "EXPLAIN":
    case "WAIT_READY": {
      const measuring = model.queueMode === "measure" || ["measurement", "calibration", "training"].includes(take.run_kind);
      const readyLabel = measuring ? "준비 완료 / 측정 시작" : "준비 완료 / 녹화 중";
      const options = list(shot.subcases);
      return `${instructions(shot)}
        ${options.length > 1 ? `<label class="field">이번 테이크의 동작 또는 조건
          <select id="trial-condition">${options.map((item) => `<option value="${esc(item.id)}"${item.id === take.condition ? " selected" : ""}>${esc(item.label)}</option>`).join("")}</select>
          </label>` : ""}
        <label class="check-field"><input type="checkbox" id="phone-confirm">${measuring ? "측정 준비를 완료했습니다." : "휴대폰에서 녹화를 시작했습니다."}</label>
        ${takeButtons([["ready", readyLabel, "primary", true], ["explain", "설명 다시 듣기", "secondary"], ["defer", "보류", "secondary"]])}`;
    }
    case "COUNTDOWN": {
      const device = list(shot.devices).join(" · ");
      const slate = [model.status?.session_id, shot.id, take.id, take.method_id || "방법 미확인", device, modeLabels[model.status?.execution_mode]].filter(Boolean).join(" / ");
      return `<div class="slate"><p>${esc(slate)}</p><strong class="slate-time" id="countdown-value">${esc(Math.ceil(take.remaining_seconds ?? 3))}</strong></div>
        <p>화면과 상자를 촬영하세요. 시작 안내가 보이면 동작하세요.</p>
        ${takeButtons([["pause", "잠시 멈춤", "secondary"], ["abort", "지금 중단", "danger"]])}`;
    }
    case "RECORDING":
    case "POST_ROLL":
      return `<div class="cue"><span>${take.state === "RECORDING" ? "지금 할 동작" : "마무리 관찰"}</span>
        <b id="active-cue">${esc(cueText(shot, take))}</b><p>남은 시간 <strong id="remaining-value">—</strong></p></div>
        <p class="notice">촬영과 로그를 유지하세요. 소리는 경보 측정 구간이 끝날 때까지 재생하지 않습니다.</p>
        ${takeButtons([["pause", "잠시 멈춤", "secondary"], ["abort", "지금 중단", "danger"]])}`;
    case "REVIEW":
      return reviewForm(shot, take);
    case "PAUSED":
      return `<p class="notice warning">동작을 멈추세요. 다시 시작하기 전에 상자와 촬영 상태를 확인해 주세요.</p>
        ${takeButtons([["resume", "계속 진행", "primary", true], ["abort", "지금 중단", "danger"]])}`;
    case "SAVED":
    case "NEXT":
      return `<p class="notice">테이크가 저장되었습니다. 영상 원본을 가져오기 전까지 영상 연결은 대기 상태입니다.</p>
        ${takeButtons([["next", "다음 장면", "primary", true], ["retry", "다시 촬영", "secondary"], ["defer", "보류", "secondary"]])}`;
    case "BLOCKED": {
      const reasons = [...new Set(list(shot.block_reasons).filter(Boolean))];
      return `${instructions(shot)}
        <div class="notice warning"><strong>촬영 전에 확인할 사항</strong>
        ${reasons.length ? `<ul class="detail-list">${reasons.map((reason) => `<li>${esc(reason)}</li>`).join("")}</ul>` : `<p>${esc(take.error || "준비 상태를 다시 확인해 주세요.")}</p>`}</div>
        ${takeButtons([["retry", "준비 상태 다시 확인", "secondary"], ["next", "다음 가능한 장면", "primary", true]])}`;
    }
    case "ABORTED":
    case "FAILED":
      return `<p class="notice ${take.state === "FAILED" ? "failure" : "warning"}">${esc(take.error || (take.state === "ABORTED" ? "실험 동작을 멈추세요. 이 테이크는 중단으로 기록되었습니다." : "실험 상태를 확인한 뒤 다시 시도하세요."))}</p>
        ${takeButtons([["retry", "다시 촬영", "primary", true], ["next", "다음 장면", "secondary"]])}`;
    default:
      return `<p class="notice warning">${esc(take.error || "장면 상태를 확인할 수 없습니다.")}</p>`;
  }
}

function cueText(shot, take) {
  if (take.state === "POST_ROLL") return "상자를 그대로 두고 화면을 계속 촬영하세요.";
  if (typeof take.active_cue === "string" && take.active_cue) return take.active_cue;
  if (typeof take.active_cue?.text === "string") return take.active_cue.text;
  if (Number.isInteger(take.active_cue) && shot.cues?.[take.active_cue]?.text) return shot.cues[take.active_cue].text;
  return "현재 화면의 진행 신호를 확인하세요.";
}

function renderDirector() {
  renderShotList();
  const take = currentTake();
  const shot = currentShot();
  byId("director-session").textContent = model.status?.session_id ? `세션 ${model.status.session_id}` : "세션 확인 중";
  const signature = JSON.stringify([take?.id, take?.state, shot?.id, take?.error,
    take?.state === "BLOCKED" ? shot?.block_reasons : null, model.queueMode]);
  if (signature !== model.mainSignature) {
    model.mainSignature = signature;
    const card = byId("shot-main");
    if (take && shot) {
      card.innerHTML = shotIntro(shot, take) + shotStatus(shot, take);
    } else {
      card.innerHTML = `<h2>촬영할 장면을 고르세요</h2><p>촬영 가능한 장면을 열면 준비물과 동작을 안내합니다.</p>
        ${takeButtons([["start", "첫 장면 시작", "primary", true]])}`;
    }
  }
  if (take && byId("countdown-value")) {
    byId("countdown-value").textContent = take.remaining_seconds == null ? "—" : Math.ceil(take.remaining_seconds);
  }
  if (take && byId("remaining-value")) {
    const remaining = Number(take.remaining_seconds);
    byId("remaining-value").textContent = take.remaining_seconds != null && Number.isFinite(remaining) ?
      `${Math.round(Math.max(remaining, 0))}초` : "상태 확인 중";
  }
  if (take && shot && byId("active-cue")) byId("active-cue").textContent = cueText(shot, take);
  const technical = byId("technical-details");
  if (shot) {
    const configuration = list(shot.prerequisites).map((token) => {
      const item = model.status?.capabilities?.[token];
      return `<li>${esc(token)} · ${item?.ready ? "준비" : "검증 대기"}${item?.reason ? ` · ${esc(item.reason)}` : ""}</li>`;
    }).join("");
    const duration = Number(shot.duration_seconds);
    technical.innerHTML = `<p class="muted small shot-stats">이번 테이크는 1회입니다. 반복 목표는 측정 기록에 남습니다.
      ${Number.isFinite(duration) ? ` · 관찰 약 ${duration}초` : ""}</p>${configuration ? `<ul class="detail-list small">${configuration}</ul>` : ""}`;
  } else {
    technical.replaceChildren();
  }
}

function koreanVoice() {
  return "speechSynthesis" in window ?
    speechSynthesis.getVoices().find((voice) => voice.localService && /^ko(?:[-_]|$)/i.test(voice.lang)) : null;
}

function stopSpeech() {
  if ("speechSynthesis" in window) speechSynthesis.cancel();
  const pending = model.currentExplanation;
  if (pending) pending.finish(false);
}

function speak(text, allowUnconfirmed = false) {
  const voice = koreanVoice();
  if ((!model.speechApproved && !allowUnconfirmed) || !voice || document.hidden) return Promise.resolve(false);
  stopSpeech();
  return new Promise((resolve) => {
    const message = new SpeechSynthesisUtterance(text);
    message.voice = voice;
    message.lang = voice.lang;
    message.rate = 0.97;
    let timer;
    const finish = (success) => {
      window.clearTimeout(timer);
      if (model.currentExplanation?.finish === finish) model.currentExplanation = null;
      resolve(success);
    };
    timer = window.setTimeout(() => {
      finish(false);
      speechSynthesis.cancel();
    }, Math.max(3500, Math.min(26_000, text.length * 115)));
    model.currentExplanation = {finish};
    message.onend = () => finish(true);
    message.onerror = () => finish(false);
    speechSynthesis.speak(message);
  });
}

function voiceStatus() {
  byId("voice-status").textContent = model.speechApproved ? "스피커 재생 확인됨" :
    model.speechChoice ? "큰 자막으로 진행" : "한국어 안내 확인";
}

function testVoice() {
  if (activeStages.has(currentStage())) {
    showError("측정 중에는 음성 테스트를 실행할 수 없습니다.");
    return;
  }
  const dialog = byId("voice-dialog");
  const result = byId("voice-result");
  const voice = koreanVoice();
  model.voiceTestAvailable = false;
  byId("voice-heard").disabled = true;
  dialog.returnValue = "";
  result.textContent = voice ? `한국어 음성 ${voice.name}을(를) 재생합니다.` : "설치된 한국어 오프라인 음성을 찾지 못했습니다. 화면의 큰 자막과 카운트다운을 사용하세요.";
  dialog.showModal();
  if (voice) speak("안녕하세요. 촬영이 준비되면 준비 완료 버튼을 눌러 주세요.", true).then((played) => {
    if (!dialog.open) return;
    model.voiceTestAvailable = played;
    byId("voice-heard").disabled = !played;
    result.textContent = played ? "스피커에서 안내를 들었다면 ‘들렸어요’를 선택하세요." :
      "브라우저에서 재생을 완료하지 못했습니다. 스피커 설정을 확인하거나 자막으로 진행하세요.";
  });
}

async function explainShot(shot, take, manual = false) {
  if (document.hidden || !shot || !take || (take.state !== "EXPLAIN" && take.state !== "WAIT_READY")) return;
  const number = Number(shot.id.split("-")[1]);
  const cues = list(shot.cues).slice(0, 2).map((cue) => cue.text).join(" ");
  const intro = `프레젠테이션 ${shot.presentation}번의 ${number}번 영상입니다. ${shot.prepare || ""} ${cues} 촬영이 준비되면 준비 완료 버튼을 눌러 주세요.`;
  sayStatus(intro);
  const spoken = await speak(intro);
  if (!spoken && manual) sayStatus("화면에 동작 안내가 표시되어 있습니다.");
  if (currentTake()?.id === take.id && currentStage() === "EXPLAIN" && !model.busy) {
    await postAction("explain_done", {voice_played: spoken}, true);
  }
}

function warmAudio() {
  const Context = window.AudioContext || window.webkitAudioContext;
  if (!Context) return;
  try {
    model.audio ||= new Context();
    if (model.audio.state === "suspended") model.audio.resume().catch(() => {});
  } catch {
    model.audio = null;
  }
}

function flashAndBeep(take) {
  const cycleId = `${take.id}:${take.cycle ?? 1}`;
  if (document.hidden || model.syncedCycles.has(cycleId)) return;
  let alreadyMarked = false;
  try { alreadyMarked = sessionStorage.getItem(`asset-box-sync:${cycleId}`) === "1"; } catch {}
  if (alreadyMarked) return;
  model.syncedCycles.add(cycleId);
  try { sessionStorage.setItem(`asset-box-sync:${cycleId}`, "1"); } catch {}
  byId("slate-flash").hidden = false;
  clearTimeout(model.flashTimer);
  model.flashTimer = window.setTimeout(() => { byId("slate-flash").hidden = true; }, 110);
  let beepPlayed = false;
  if (model.audio?.state === "running") {
    const context = model.audio;
    const oscillator = context.createOscillator();
    const gain = context.createGain();
    oscillator.frequency.value = 880;
    gain.gain.value = 0.12;
    oscillator.connect(gain).connect(context.destination);
    oscillator.start();
    oscillator.stop(context.currentTime + 0.11);
    beepPlayed = true;
  }
  postAction("marker", {take_id: take.id, kind: "display_sync", browser_wall_time: new Date().toISOString(), flash_displayed: true, beep_played: beepPlayed}, true);
}

function processStage() {
  const take = currentTake();
  const shot = currentShot();
  if (!take || !shot) return;
  const key = `${take.id}:${take.state}:${take.cycle ?? 1}`;
  if (key === model.lastStageKey) return;
  model.lastStageKey = key;
  if (take.state === "EXPLAIN") explainShot(shot, take);
  if (take.state === "COUNTDOWN") {
    stopSpeech();
    if (Number(take.remaining_seconds) > 1) flashAndBeep(take);
  }
  if (take.state === "REVIEW") {
    const end = "촬영 동작이 끝났습니다. 실제로 수행한 동작을 확인한 뒤 테이크를 저장해 주세요.";
    sayStatus(end);
    speak(end);
  }
  if (take.state === "PAUSED" || take.state === "ABORTED" || take.state === "FAILED") {
    stopSpeech();
    sayStatus(stageLabels[take.state]);
  }
}

function captureStatus(message, recording = false) {
  byId("capture-state").textContent = message;
  byId("capture").classList.toggle("recording", recording);
  byId("capture").textContent = recording ? "화면 녹화 중" : model.captureStream ? "화면 녹화 연결됨" : "화면 녹화 연결";
}

async function connectCapture() {
  if (activeStages.has(currentStage())) {
    showError("화면 녹화 선택은 테이크를 시작하기 전에 진행해 주세요.");
    return;
  }
  if (model.captureStream) {
    model.captureStream.getTracks().forEach((track) => track.stop());
    model.captureStream = null;
    captureStatus("화면 녹화 연결이 종료되었습니다.");
    return;
  }
  if (!navigator.mediaDevices?.getDisplayMedia || !window.MediaRecorder) {
    captureStatus("이 브라우저에서 화면 녹화를 사용할 수 없습니다. 휴대폰 영상과 관측 로그를 사용하세요.");
    return;
  }
  try {
    model.captureStream = await navigator.mediaDevices.getDisplayMedia({
      video: {frameRate: {ideal: 15, max: 20}, width: {ideal: 1280}},
      audio: false,
    });
    const stream = model.captureStream;
    stream.getVideoTracks()[0].addEventListener("ended", () => {
      if (model.captureStream !== stream) return;
      model.captureStream = null;
      endScreenCapture();
      captureStatus("화면 공유가 종료되었습니다. 다음 테이크 전에 다시 연결할 수 있습니다.");
    });
    captureStatus("화면 공유가 연결되었습니다. 테이크별 화면 영상을 저장합니다.");
  } catch (error) {
    captureStatus(error.name === "NotAllowedError" ? "화면 녹화 선택이 취소되었습니다. 휴대폰 영상과 로그를 사용할 수 있습니다." :
      "화면 공유를 연결하지 못했습니다. 휴대폰 영상과 로그를 사용할 수 있습니다.");
  }
}

function beginScreenCapture(take) {
  if (!model.captureStream || model.capture) return false;
  try {
    const recorder = new MediaRecorder(model.captureStream, {videoBitsPerSecond: 850_000});
    const capture = {recorder, chunks: [], takeId: take.id, cancelled: false};
    recorder.ondataavailable = (event) => { if (event.data.size) capture.chunks.push(event.data); };
    recorder.onstop = () => saveCapture(capture);
    recorder.onerror = () => {
      endScreenCapture();
      captureStatus("브라우저 화면 녹화 오류가 발생했습니다. 휴대폰으로 촬영을 계속할 수 있습니다.");
    };
    recorder.start(400);
    model.capture = capture;
    captureStatus("이 테이크의 화면을 녹화하고 있습니다.", true);
    return true;
  } catch {
    captureStatus("화면 녹화를 시작하지 못했습니다. 휴대폰 영상으로 촬영을 계속할 수 있습니다.");
    return false;
  }
}

async function saveCapture(capture) {
  if (capture.cancelled) return;
  const type = capture.recorder.mimeType || "video/webm";
  const data = new Blob(capture.chunks, {type});
  if (!data.size) {
    captureStatus("이 테이크의 화면 영상이 생성되지 않았습니다.");
    return;
  }
  const ext = type.startsWith("video/mp4") ? "mp4" : "webm";
  const name = `${capture.takeId}-screen.${ext}`;
  const query = new URLSearchParams({take_id: capture.takeId, name});
  try {
    const response = await fetch(`/api/media?${query}`, {method: "PUT", headers: {"Content-Type": type}, body: data});
    if (!response.ok) throw new Error();
    captureStatus(`화면 영상 파일 저장됨 · ${name} · ${Math.ceil(data.size / 1024)} KB`);
  } catch {
    captureStatus("서버에 화면 영상을 저장하지 못했습니다. 파일을 내려받아 보존하세요.");
    if (model.downloadURL) URL.revokeObjectURL(model.downloadURL);
    model.downloadURL = URL.createObjectURL(data);
    let link = byId("capture-download");
    if (!link) {
      link = document.createElement("a");
      link.id = "capture-download";
      link.className = "text-link small";
      byId("capture-state").after(link);
    }
    link.href = model.downloadURL;
    link.download = name;
    link.textContent = `${name} 내려받기`;
  }
}

function endScreenCapture(discard = false) {
  const capture = model.capture;
  if (!capture) return;
  model.capture = null;
  capture.cancelled = discard;
  if (capture.recorder.state !== "inactive") capture.recorder.stop();
  if (discard) captureStatus("현재 테이크의 화면 녹화가 시작되지 않았습니다.");
}

function processCapture() {
  if (!model.capture) return;
  const take = currentTake();
  const state = model.capture.recorder.state;
  if (!take || take.id !== model.capture.takeId || !activeStages.has(take.state)) {
    if (model.capture.pendingReady) return;
    endScreenCapture();
  } else if (take.state === "PAUSED" && state === "recording") {
    model.capture.recorder.pause();
  } else if (take.state !== "PAUSED" && state === "paused") {
    model.capture.recorder.resume();
  }
}

async function selectShot(shot, variant = "") {
  if (!shot) return;
  if (activeStages.has(currentStage()) || currentStage() === "REVIEW") {
    showError("현재 테이크를 저장하거나 중단한 뒤 다른 장면을 선택하세요.");
    return;
  }
  if (currentTake()?.shot_id === shot.id && (currentTake()?.variant || "") === variant && !finalStages.has(currentStage())) return;
  stopSpeech();
  const selected = variant === "single_box" ? shot.alternate : shot;
  await postAction("select", {
    shot_id: shot.id, variant,
    run_kind: variant === "single_box" ? "pilot" : byId("run-purpose").value,
    measurement_only: model.queueMode === "measure",
    repeat_budget: Number(byId("run-budget").value),
    condition: list(selected?.subcases)[0]?.id || "",
  });
}

function goDirector() {
  if (model.view !== "director") location.hash = "director";
  setView("director");
}

async function beginFirst() {
  goDirector();
  if (activeStages.has(currentStage()) || currentStage() === "REVIEW") {
    sayStatus("진행 중인 테이크를 열었습니다.");
    return;
  }
  model.presentation = 0;
  model.queueMode = "all";
  byId("queue-mode").value = "all";
  const shots = shownShots();
  const shot = shots.find((item) => item.ready || item.alternate?.ready) || shots[0];
  await selectShot(shot, !shot?.ready && shot?.alternate?.ready ? "single_box" : "");
}

async function ensureReady() {
  if (model.busy || !["WAIT_READY", "EXPLAIN"].includes(currentStage())) return;
  const checkbox = byId("phone-confirm");
  if (!checkbox?.checked) {
    showError("녹화 또는 측정 준비 확인 칸에 표시한 뒤 버튼을 눌러 주세요.");
    checkbox?.focus();
    return;
  }
  const take = currentTake();
  const measurementOnly = model.queueMode === "measure" || ["measurement", "calibration", "training"].includes(take.run_kind);
  const condition = byId("trial-condition")?.value || take.condition || list(currentShot()?.subcases)[0]?.id || "";
  stopSpeech();
  warmAudio();
  const captureStarted = beginScreenCapture(take);
  if (captureStarted) model.capture.pendingReady = true;
  const ready = await postAction("ready", {
    phone_confirmed: !measurementOnly, measurement_only: measurementOnly, condition,
    repeat_budget: Number(byId("run-budget").value), run_kind: byId("run-purpose").value,
    screen_capture: captureStarted,
  });
  if (!ready || !activeStages.has(currentStage())) endScreenCapture(true);
  if (model.capture) delete model.capture.pendingReady;
}

async function performTakeAction(action) {
  if (action === "abort") {
    stopSpeech();
    clearTimeout(model.flashTimer);
    byId("slate-flash").hidden = true;
    if (!currentTake()) return;
    sayStatus("실험 동작을 즉시 멈추세요.");
    showError("지금 동작을 멈추세요. 실험 상태를 복구하는 중입니다.");
    if (model.busy) {
      model.abortRequested = true;
      return;
    }
    await postAction("abort");
    return;
  }
  if (model.busy) return;
  if (action === "start") return beginFirst();
  if (action === "ready") return ensureReady();
  if (action === "explain") return explainShot(currentShot(), currentTake(), true);
  stopSpeech();
  if (action === "next") {
    const queue = shownShots();
    const current = queue.findIndex((shot) => shot.id === currentTake()?.shot_id);
    const next = queue.slice(current + 1).find((shot) => shot.ready || shot.alternate?.ready);
    if (!next) {
      sayStatus("이 목록에 다음 촬영 가능 장면이 없습니다.");
      showError("이 목록에 다음 촬영 가능 장면이 없습니다. 다른 발표를 선택하거나 자료를 내보내세요.");
      return;
    }
    if (await postAction("next")) await selectShot(next, next.ready ? "" : "single_box");
    return;
  }
  await postAction(action);
}

async function submitReview(form) {
  if (model.busy) return;
  const fields = Object.fromEntries(new FormData(form));
  fields.observed_label = fields.observed_label.trim();
  fields.reason = fields.reason.trim();
  if (fields.validity === "valid" && !fields.observed_label) {
    showError("유효한 테이크로 저장하려면 실제 관찰한 동작을 적어 주세요.");
    form.elements.observed_label.focus();
    return;
  }
  if (fields.validity !== "valid" && !fields.reason) {
    showError("절차 이탈 또는 확인 대기 사유를 적어 주세요.");
    form.elements.reason.focus();
    return;
  }
  if (fields.validity === "unknown") fields.ground_truth_source = "unknown";
  const result = await postAction("review", fields);
  if (result) sayStatus("테이크를 저장했습니다. 다음 장면으로 이동하거나 다시 촬영할 수 있습니다.");
}

function eventTable(events, allowAck = false, simple = false) {
  if (!events.length) return '<p class="table-empty">표시할 사건이 없습니다.</p>';
  const rows = events.map((event) => {
    const severity = statusBadge(event.severity);
    const label = event.label || event.kind;
    const detail = event.details;
    return `<tr>
      <td>${esc(timeLabel(event.ts || event.event_time || event.received_at))}</td>
      <td>${esc(event.device_id || event.device || "—")}</td>
      <td>${severity}</td>
      <td>${esc(label || "상태 기록")}${simple || !detail ? "" : `<details><summary class="small">상세</summary><pre>${esc(plain(detail))}</pre></details>`}</td>
      ${simple ? "" : `<td><span class="small">${esc(event.id || "—")}</span></td>`}
      ${allowAck ? `<td>${event.acknowledged ? badge("운영자 확인", "ok") : (event.id ?
        `<button class="button secondary" type="button" data-ack="${esc(event.id)}">수신 확인</button>` : "—")}</td>` : ""}
    </tr>`;
  }).join("");
  return `<div class="table-wrap"><table><thead><tr><th scope="col">시각</th><th scope="col">상자</th>
    <th scope="col">수준</th><th scope="col">기록</th>${simple ? "" : '<th scope="col">사건 ID</th>'}
    ${allowAck ? '<th scope="col">운영 확인</th>' : ""}</tr></thead><tbody>${rows}</tbody></table></div>`;
}

function renderEquipment() {
  byId("detail-boxes").innerHTML = deviceCards();
  byId("clean-boxes").innerHTML = deviceCards(true);
  byId("clean-mode").textContent = modeLabels[model.status?.execution_mode] || "실행 모드 확인 중";
  const devices = model.status?.devices || [];
  const box = (id) => devices.find((device) => device.id === id);
  const rows = [
    ["상자 연결", box("A")?.connection, box("B")?.connection, true],
    ["카메라", box("A")?.camera_status, box("B")?.camera_status, true],
    ["경보", box("A")?.alarm_status, box("B")?.alarm_status, true],
    ["저장", box("A")?.storage_status, box("B")?.storage_status, true],
    ["서버 수신", timeLabel(box("A")?.last_received), timeLabel(box("B")?.last_received)],
    ["장치", box("A")?.model || box("A")?.hostname, box("B")?.model || box("B")?.hostname],
    ["식별자", box("A")?.identity, box("B")?.identity],
    ["정책", box("A")?.policy, box("B")?.policy],
    ["요청한 설정", box("A")?.desired_config_version, box("B")?.desired_config_version],
    ["적용된 설정", box("A")?.applied_config_version, box("B")?.applied_config_version],
    ["버전", box("A")?.version, box("B")?.version],
    ["대기 전송", box("A")?.pending, box("B")?.pending],
    ["최근 장치 오류", box("A")?.last_error || box("A")?.sensor_detail?.error, box("B")?.last_error || box("B")?.sensor_detail?.error],
  ];
  byId("equipment-table").innerHTML = `<div class="table-wrap"><table><thead><tr>
    <th scope="col">항목</th><th scope="col">상자 A</th><th scope="col">상자 B</th></tr></thead><tbody>
    ${rows.map(([label, a, b, state]) => `<tr><th class="row-label" scope="row">${label}</th>
      <td>${state ? statusBadge(a) : esc(plain(a))}</td><td>${state ? statusBadge(b) : esc(plain(b))}</td></tr>`).join("")}
    </tbody></table></div>`;
  const events = list(model.status?.events).slice(0, 30);
  const signature = JSON.stringify(events);
  if (signature !== model.eventSignature) {
    model.eventSignature = signature;
    byId("equipment-events").innerHTML = eventTable(events);
    byId("clean-events").innerHTML = eventTable(events.slice(0, 12), false, true);
  }
}

function reportValue(value) {
  if (value == null) return "확인 대기";
  if (!Array.isArray(value) && typeof value !== "object") return esc(value);
  const entries = Array.isArray(value) ? value.map((entry) => ["", entry]) : Object.entries(value);
  if (!entries.length) return "이 기간에 기록이 없습니다.";
  return `<ul class="detail-list">${entries.map(([label, entry]) =>
    `<li>${label ? `<b>${esc(label)}</b> · ` : ""}${esc(plain(entry))}</li>`).join("")}</ul>`;
}

function reportSection(title, value) {
  return `<div class="section-heading"><h2>${esc(title)}</h2></div><div class="panel report-list">${reportValue(value)}</div>`;
}

function reportEnvironment(environment) {
  const ids = model.reportBox ? [model.reportBox] : ["A", "B"];
  return `<div class="section-heading"><div><h2>환경 관측</h2><p>조회 범위 내 최근 원신호</p></div></div><div class="environment-grid">
    ${ids.map((id) => {
      const samples = list(environment?.[id]);
      if (!samples.length) return `<article class="panel environment-card"><h3>상자 ${id}</h3><p class="muted small">조회 범위에 환경 센서 수신 기록이 없습니다.</p></article>`;
      const last = samples.at(-1);
      return `<article class="panel environment-card"><h3>상자 ${id}</h3>
        <p class="muted small">${samples.length}개 수신 · ${esc(timeLabel(samples[0]?.ts))}부터 ${esc(timeLabel(last?.ts))}까지</p>
        ${[["tempC", "온도", "°C"], ["humidity", "상대 습도", "%"]].map(([key, label, unit]) => {
          const values = samples.map((sample) => sample[key]).filter((value) => Number.isFinite(value));
          if (!values.length) return `<p class="muted small">${label} 기록 없음</p>`;
          const minimum = Math.min(...values).toFixed(1);
          const maximum = Math.max(...values).toFixed(1);
          return `<p class="small"><strong>${label}</strong> ${esc(minimum)}–${esc(maximum)}${unit}</p>
            <canvas width="440" height="74" id="chart-${id}-${key}" role="img" aria-label="상자 ${id} ${label} 추세, 시간은 왼쪽에서 오른쪽으로 흐름, 범위 ${minimum}부터 ${maximum}${unit}"></canvas>`;
        }).join("")}</article>`;
    }).join("")}</div>`;
}

function drawEnvironment(environment) {
  for (const id of ["A", "B"]) {
    for (const [key, color] of [["tempC", "#a54e21"], ["humidity", "#226f61"]]) {
      const canvas = byId(`chart-${id}-${key}`);
      const context = canvas?.getContext("2d");
      if (!context) continue;
      const points = list(environment?.[id]).map((sample) => ({time: Date.parse(sample.ts), value: sample[key]}))
        .filter(({time, value}) => Number.isFinite(time) && Number.isFinite(value));
      if (!points.length) continue;
      const minTime = Math.min(...points.map((point) => point.time));
      const timeRange = Math.max(1, ...points.map((point) => point.time - minTime));
      const minValue = Math.min(...points.map((point) => point.value));
      const valueRange = Math.max(.01, ...points.map((point) => point.value - minValue));
      const y = (point) => canvas.height - 12 - (point.value - minValue) / valueRange * (canvas.height - 24);
      const x = (point) => 13 + (point.time - minTime) / timeRange * (canvas.width - 26);
      context.fillStyle = "#edf4eb";
      context.fillRect(0, 0, canvas.width, canvas.height);
      context.strokeStyle = color;
      context.lineWidth = 2;
      context.beginPath();
      points.forEach((point, index) => {
        if (index === 0) context.moveTo(x(point), y(point));
        else context.lineTo(x(point), y(point));
      });
      context.stroke();
      const latest = points.at(-1);
      context.fillStyle = color;
      context.beginPath();
      context.arc(x(latest), y(latest), 3, 0, 2 * Math.PI);
      context.fill();
    }
  }
}

function reportDevices(devices) {
  return list(devices).filter((device) => !model.reportBox || device.id === model.reportBox)
    .map((device) => `상자 ${device.id} · ${equipmentLabels[device.connection]?.[1] || device.connection || "미확인"} · 최근 수신 ${timeLabel(device.last_received)}`);
}

function reportControl() {
  return `<div class="section-heading"><h2>운영 조치</h2></div>
    <div class="panel"><form class="inline-form" id="operator-form">
      <label class="field">담당자 <input name="operator" value="${esc(model.operator || "")}" maxlength="80" placeholder="담당자 이름 또는 ID" required></label>
      <label class="field">대상 <select name="device_id"><option value="A">상자 A</option><option value="B">상자 B</option></select></label>
      <label class="field grow">조치 사유 <input name="note" maxlength="250" placeholder="조치 내용과 사유"></label>
      <label class="field">만료 <select name="duration_seconds"><option value="60">1분 후</option><option value="180">3분 후</option><option value="300">5분 후</option></select></label>
      <button class="button primary" type="submit">임시 조치</button>
      <button class="button secondary" type="button" id="clear-override">조치 종료</button>
    </form></div>`;
}

function renderReport() {
  const body = byId("report-body");
  if (model.reportError) {
    body.innerHTML = `<p class="notice warning report-note">${esc(model.reportError)}</p>`;
    return;
  }
  if (!model.report) {
    body.innerHTML = '<p class="muted report-note">관측 기록을 조회하는 중입니다.</p>';
    return;
  }
  const report = model.report;
  const reportEvents = list(report.events);
  const events = model.reportBox ? reportEvents.filter((event) => (event.device_id || event.device) === model.reportBox) : reportEvents;
  const counts = model.reportBox ? events.reduce((groups, event) => {
    const key = event.severity || "unknown";
    groups[key] = (groups[key] || 0) + 1;
    return groups;
  }, {}) : report.event_counts || {};
  const cards = Object.entries(counts).filter(([, count]) => Number.isFinite(count));
  const notes = report.notes ?? report.recommendations;
  body.innerHTML = `${cards.length ? `<div class="section-heading"><h2>사건 요약</h2></div><div class="report-cards">${cards.map(([label, count]) => `<div class="panel">${statusBadge(label)}<strong>${count}</strong></div>`).join("")}</div>` : ""}
    ${reportControl()}
    <div class="section-heading"><div><h2>사건 기록</h2><p>수신 확인은 운영자가 사건을 확인한 기록입니다.</p></div></div><div class="panel">${eventTable(events, true)}</div>
    ${reportSection("장비와 연결", reportDevices(report.devices))}
    ${reportEnvironment(report.environment)}
    ${reportSection("연관 사건", report.correlations)}
    ${reportSection("출입 관측과 체류시간", report.occupancy)}
    ${reportSection("업데이트", report.ota)}
    ${reportSection("운영 및 설정 변경 기록", report.operator_actions)}
    ${reportSection("대응 및 확인 사항", notes)}`;
  drawEnvironment(report.environment);
}

async function loadReport() {
  if (model.loadingReport) return;
  model.loadingReport = true;
  model.reportError = "";
  if (!model.report) renderReport();
  const form = byId("report-form");
  const start = new Date(form.elements.start.value);
  const end = new Date(form.elements.end.value);
  try {
    if (!Number.isFinite(+start) || !Number.isFinite(+end) || start >= end) {
      throw new Error("시작과 끝 시각을 순서대로 입력해 주세요.");
    }
    model.reportBox = form.elements.box.value;
    const parameters = new URLSearchParams({start: start.toISOString(), end: end.toISOString()});
    if (model.reportBox) parameters.set("box", model.reportBox);
    model.report = await request(`/api/report?${parameters}`);
  } catch (error) {
    model.reportError = error.message;
  } finally {
    model.loadingReport = false;
    renderReport();
  }
}

async function handleOperator(action, eventId) {
  const form = byId("operator-form");
  const operator = form?.elements.operator.value.trim();
  if (!operator) {
    showError("운영 조치를 실행하기 전에 담당자를 입력해 주세요.");
    form?.elements.operator.focus();
    return;
  }
  model.operator = operator;
  const fields = {operator, device_id: form.elements.device_id.value};
  if (action === "ack") fields.event_id = eventId;
  if (action === "override") {
    fields.note = form.elements.note.value.trim();
    fields.duration_seconds = Number(form.elements.duration_seconds.value);
    if (!fields.note) {
      showError("임시 조치를 실행하기 전에 조치 사유를 입력해 주세요.");
      form.elements.note.focus();
      return;
    }
  }
  const saved = await postAction(action, fields);
  if (saved) {
    sayStatus("운영 조치를 기록했습니다.");
    await loadReport();
  }
}

function openExport() {
  const dialog = byId("export-dialog");
  byId("export-result").textContent = "저장된 관측, 영상 목록과 측정 자료를 ZIP으로 묶습니다.";
  byId("export-link").replaceChildren();
  byId("media-result").textContent = "";
  dialog.showModal();
  loadMediaCandidates();
}

async function loadMediaCandidates() {
  const form = byId("media-form");
  byId("media-submit").disabled = true;
  const source = form.elements.source_path.value;
  const takeId = form.elements.take_id.value;
  try {
    const data = await request("/api/media");
    model.media = data;
    byId("media-incoming").textContent = data.incoming_directory ?
      `휴대폰 원본을 이 폴더에 복사한 뒤 다시 조회하세요. ${data.incoming_directory}` :
      "현재 세션의 휴대폰 원본 폴더를 확인할 수 없습니다.";
    const makeOption = ([value, label]) => {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      return option;
    };
    const files = list(data.candidates)
      .filter((file) => (file.source_path || file.path) && !file.error)
      .map((file) => {
        const path = file.source_path || file.path;
        const name = file.name || path.split(/[\\/]/).at(-1);
        const duration = file.duration_seconds ?? file.duration_s;
        return [path, `${name}${duration != null ? ` · ${Number(duration).toFixed(1)}초` : ""}`];
      });
    const takes = list(data.pending_takes).filter((take) => take.phone_confirmed)
      .map((take) => [take.id, `${take.shot_id} · ${take.id}`]);
    form.elements.source_path.replaceChildren(...[["", "원본 선택"], ...files].map(makeOption));
    form.elements.take_id.replaceChildren(...[["", "테이크 선택"], ...takes].map(makeOption));
    if (files.some(([path]) => path === source)) form.elements.source_path.value = source;
    if (takes.some(([id]) => id === takeId)) form.elements.take_id.value = takeId;
    byId("media-submit").disabled = !files.length || !takes.length;
    if (!files.length || !takes.length) {
      byId("media-selection").textContent = !files.length ? "원본 폴더에 연결할 영상 파일이 없습니다." : "휴대폰 영상이 필요한 테이크가 없습니다.";
    } else {
      describeMediaSelection();
    }
  } catch (error) {
    byId("media-incoming").textContent = `원본 목록 조회 실패 · ${error.message}`;
    byId("media-submit").disabled = true;
  }
}

function describeMediaSelection() {
  const form = byId("media-form");
  const file = list(model.media?.candidates).find((item) =>
    (item.source_path || item.path) === form.elements.source_path.value);
  const take = list(model.media?.pending_takes).find((item) => item.id === form.elements.take_id.value);
  const summary = [take?.slate ? `슬레이트 ${take.slate}` : null,
    file?.sha256 ? `SHA-256 ${file.sha256.slice(0, 16)}…` : null,
    "연속 촬영 원본이면 해당 테이크의 구간을 지정해 주세요."].filter(Boolean);
  byId("media-selection").textContent = summary.join(" · ");
}

async function linkMedia(form) {
  if (model.linkingMedia) return;
  const values = Object.fromEntries(new FormData(form));
  const optionalSeconds = (value) => value === "" ? null : Number(value);
  const start = optionalSeconds(values.segment_start_s);
  const end = optionalSeconds(values.segment_end_s);
  const status = byId("media-result");
  if ((start == null) !== (end == null) || (start != null && (!Number.isFinite(start) || !Number.isFinite(end) || end <= start))) {
    status.textContent = "구간을 지정하려면 끝 시각보다 이른 시작 시각을 함께 입력해 주세요.";
    return;
  }
  const file = list(model.media?.candidates).find((item) => (item.source_path || item.path) === values.source_path);
  const duration = file?.duration_seconds ?? file?.duration_s;
  if (end != null && duration != null && end > Number(duration)) {
    status.textContent = "영상 길이 안에서 구간 끝을 지정해 주세요.";
    return;
  }
  model.linkingMedia = true;
  byId("media-submit").disabled = true;
  try {
    const result = await request("/api/action", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        action: "link_phone_media", action_id: newActionId(), source_path: values.source_path,
        take_id: values.take_id, segment_start_s: start, segment_end_s: end,
      }),
    });
    applyStatus(result.status || result);
    status.textContent = "선택한 원본과 테이크를 연결했습니다.";
    form.reset();
    await loadMediaCandidates();
  } catch (error) {
    status.textContent = `영상 연결 실패 · ${error.message}`;
    byId("media-submit").disabled = false;
  } finally {
    model.linkingMedia = false;
  }
}

async function exportFiles() {
  const button = byId("export-run");
  button.disabled = true;
  byId("export-result").textContent = "발표 자료를 만드는 중입니다.";
  try {
    const response = await fetch("/api/export", {cache: "no-store"});
    if (!response.ok) {
      const error = await response.json().catch(() => null);
      throw new Error(error?.error || `서버 응답 ${response.status}`);
    }
    const zip = await response.blob();
    if (!zip.size || !/zip|octet-stream/i.test(zip.type)) throw new Error("서버에서 ZIP 파일을 받지 못했습니다.");
    if (model.exportURL) URL.revokeObjectURL(model.exportURL);
    model.exportURL = URL.createObjectURL(zip);
    const link = document.createElement("a");
    link.href = model.exportURL;
    link.download = `asset-box-${model.status?.session_id || "handoff"}.zip`;
    link.className = "text-link";
    link.textContent = "발표 자료 ZIP 내려받기";
    byId("export-link").replaceChildren(link);
    byId("export-result").textContent = `발표 자료 파일을 만들었습니다. ${Math.ceil(zip.size / 1024)} KB`;
    link.focus();
  } catch (error) {
    byId("export-result").textContent = `내보내기 실패 · ${error.message}`;
  } finally {
    button.disabled = false;
  }
}

function setView(view) {
  if (!["home", "director", "equipment", "report", "clean"].includes(view)) view = "home";
  model.view = view;
  document.querySelectorAll(".view").forEach((element) => { element.hidden = element.id !== view; });
  document.querySelectorAll(".topbar nav a").forEach((anchor) => {
    const selected = anchor.hash.slice(1) === (view === "clean" ? "equipment" : view);
    if (selected) anchor.setAttribute("aria-current", "page");
    else anchor.removeAttribute("aria-current");
  });
  document.title = `Asset Box · ${{home: "실험 콘솔", director: "촬영 진행", equipment: "장비 점검", report: "운영 보고", clean: "장비 상태"}[view]}`;
  if (view === "equipment" || view === "clean") renderEquipment();
  if (view === "director") {
    renderDirector();
    processStage();
  } else {
    stopSpeech();
  }
  if (view === "report" && !model.report) loadReport();
}

function route() {
  setView(location.hash.slice(1) || (location.pathname === "/dashboard" ? "clean" : "home"));
}

function shortcut(event) {
  const target = event.target instanceof Element ? event.target : document.body;
  if (event.repeat || event.altKey || event.ctrlKey || event.metaKey ||
      document.querySelector("dialog[open]") || target.closest("input, select, textarea, [contenteditable]")) return;
  const stage = currentStage();
  const key = event.key.toLowerCase();
  if (key === "escape" && stage && !finalStages.has(stage) && (model.view === "director" || activeStages.has(stage))) {
    event.preventDefault();
    performTakeAction("abort");
    return;
  }
  if (model.view !== "director") return;
  if (key === " " && !activeStages.has(stage) && stage !== "REVIEW" && !target.closest("button, a")) {
    const button = byId("primary-shot-action");
    if (button) {
      event.preventDefault();
      button.click();
    }
  }
  if (key === "r" && finalStages.has(stage)) {
    event.preventDefault();
    performTakeAction("retry");
  }
  if (key === "p" && activeStages.has(stage)) {
    event.preventDefault();
    performTakeAction(stage === "PAUSED" ? "resume" : "pause");
  }
}

byId("start").addEventListener("click", beginFirst);
byId("resume").addEventListener("click", goDirector);
byId("voice-test").addEventListener("click", testVoice);
byId("voice-dialog").addEventListener("close", () => {
  const choice = byId("voice-dialog").returnValue;
  if (choice) {
    model.speechChoice = true;
    model.speechApproved = choice === "heard" && model.voiceTestAvailable;
  }
  stopSpeech();
  voiceStatus();
});
byId("refresh").addEventListener("click", () => { showError(null); poll(true); });
byId("capture").addEventListener("click", connectCapture);
byId("home-export").addEventListener("click", openExport);
byId("report-export").addEventListener("click", openExport);
byId("export-run").addEventListener("click", exportFiles);
byId("media-refresh").addEventListener("click", loadMediaCandidates);
byId("media-form").addEventListener("change", describeMediaSelection);
byId("media-form").addEventListener("submit", (event) => {
  event.preventDefault();
  linkMedia(event.target);
});
byId("fullscreen").addEventListener("click", async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch {
    sayStatus("브라우저의 전체 화면을 켤 수 없습니다.");
  }
});
document.addEventListener("fullscreenchange", () => {
  const label = document.fullscreenElement ? "전체 화면 종료" : "전체 화면";
  byId("fullscreen").setAttribute("aria-label", label);
  byId("fullscreen").title = label;
});
byId("shot-filters").addEventListener("click", (event) => {
  const filter = event.target.closest("[data-presentation]");
  if (!filter) return;
  model.presentation = Number(filter.dataset.presentation);
  renderShotList();
  byId("shot-filters").querySelector(`[data-presentation="${model.presentation}"]`)?.focus();
});
byId("queue-mode").addEventListener("change", (event) => {
  model.queueMode = event.target.value;
  renderDirector();
});
byId("shot-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-shot]");
  if (button) selectShot(model.catalog?.shots?.find((shot) => shot.id === button.dataset.shot), button.dataset.variant || "");
});
byId("shot-main").addEventListener("click", (event) => {
  const button = event.target.closest("[data-take-action]");
  if (button) performTakeAction(button.dataset.takeAction);
});
byId("shot-main").addEventListener("submit", (event) => {
  event.preventDefault();
  if (event.target.id === "review-form") submitReview(event.target);
});
byId("report-form").addEventListener("submit", (event) => {
  event.preventDefault();
  loadReport();
});
byId("report-body").addEventListener("click", (event) => {
  const ack = event.target.closest("[data-ack]");
  if (ack) handleOperator("ack", ack.dataset.ack);
  if (event.target.id === "clear-override") handleOperator("clear_override");
});
byId("report-body").addEventListener("submit", (event) => {
  event.preventDefault();
  if (event.target.id === "operator-form") handleOperator("override");
});
const deviceForm = byId("device-form");
deviceForm.elements.mode.addEventListener("change", () => {
  const mode = deviceForm.elements.mode.value;
  byId("policy-input").hidden = mode !== "request_policy";
  byId("block-input").hidden = mode !== "transport_block";
  byId("device-action-note").textContent = mode === "transport_block" ?
    "선택한 상자의 실험 데이터 수신만 잠시 멈춥니다. 제한 시간이 지나면 자동으로 다시 받습니다." :
    "노트북에서 보낸 요청과 장치에 적용된 버전을 확인하세요.";
});
deviceForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const fields = Object.fromEntries(new FormData(deviceForm));
  const {mode, ...data} = fields;
  data.duration_seconds = Number(data.duration_seconds);
  if (await postAction(mode, data)) {
    byId("device-action-note").textContent = mode === "request_policy" ?
      "정책 변경 요청을 기록했습니다. 장치의 적용 버전이 바뀌면 표에 표시됩니다." :
      "운영 조치를 기록했습니다. 위 표에서 최근 상태를 확인하세요.";
  }
});
window.addEventListener("hashchange", route);
document.addEventListener("keydown", shortcut);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopSpeech();
  else poll(true);
});

const reportForm = byId("report-form");
const now = new Date();
reportForm.elements.end.value = localInput(new Date(+now + 60_000));
reportForm.elements.start.value = localInput(new Date(+now - 24 * 60 * 60_000));
if ("speechSynthesis" in window) speechSynthesis.getVoices();
renderHome();
route();
poll(true);
let lastQuery = 0;
window.setInterval(() => {
  const interval = activeStages.has(currentStage()) ? 310 : 1800;
  if (Date.now() - lastQuery >= interval) {
    lastQuery = Date.now();
    poll();
  }
}, 180);
