"use strict";

const byId = (id) => document.getElementById(id);
const activeStates = new Set(["COUNTDOWN", "RECORDING", "POST_ROLL", "STOPPING"]);
const doneStates = new Set(["SAVED", "FAILED", "ABORTED", "BLOCKED", "NEXT"]);
const connectionWords = {
  connected: "연결됨", blocked: "전송 일시 중단", decommissioned: "등록 해제",
  stale: "수신 지연", unknown: "연결 확인 중",
};
const colorWords = {blue: "파란", green: "초록", amber: "노란", red: "빨간"};
const sketches = {
  light: {supplies: "손 또는 무광 카드", drawing:
    '<rect class="sketch-prop" x="234" y="31" width="47" height="21" rx="3" transform="rotate(-12 257 42)"/><path class="sketch-arrow" d="M253 52v17m-5-6 5 6 5-6"/><text class="sketch-small" x="259" y="26" text-anchor="middle">손 / 카드</text>'},
  tempC: {supplies: "미지근한 물을 담아 뚜껑을 닫은 병", drawing:
    '<path class="sketch-prop" d="M240 36h18v7l5 5v19h-28V48l5-5z"/><path class="sketch-arrow" d="M239 59h20"/><text class="sketch-small" x="250" y="29" text-anchor="middle">미지근한 병</text>'},
  humidity: {supplies: "투명 컵, 물기를 꼭 짠 휴지. 비교 컷은 마른 휴지도 준비", drawing:
    '<path class="sketch-prop" d="M233 41h38l-5 24h-28z"/><path class="sketch-arrow" d="m239 54 7-4 6 5 7-4 6 3"/><text class="sketch-small" x="251" y="34" text-anchor="middle">휴지 컵</text>'},
  motion: {supplies: "센서 앞을 지나갈 사람 한 명. 스마트폰 거치대 사용 가능", drawing:
    '<circle class="sketch-prop" cx="247" cy="35" r="8"/><path class="sketch-arrow" d="M247 44v16l-7 7m7-7 6 7m-17-16 11-6 9 7m11 2h28m-6-5 6 5-6 5"/><text class="sketch-small" x="283" y="40" text-anchor="middle">옆으로 통과</text>'},
  imu: {supplies: "상자를 놓을 평평한 자리와 케이블 여유", drawing:
    '<rect class="sketch-prop" x="244" y="36" width="54" height="22" rx="4" transform="rotate(-13 271 47)"/><path class="sketch-arrow" d="M225 58c0-16 10-24 20-25m-6-4 6 4-6 5"/><text class="sketch-small" x="308" y="32" text-anchor="middle">가벼운 동작</text>'},
  camera: {supplies: "Pi 카메라와 참가자", monitor: "라이브 카메라",
    display: '<rect class="sketch-arrow" x="42" y="43" width="49" height="53" rx="4"/><circle class="sketch-prop" cx="66" cy="58" r="7"/><path class="sketch-arrow" d="M66 66v21m-13-9h26"/><path class="sketch-axis" d="M102 49v45h60"/><path class="sketch-line" d="M105 84h13V61h31v23h10"/>',
    drawing: '<circle class="sketch-prop" cx="277" cy="31" r="10"/><path class="sketch-arrow" d="M277 42v25m-13-15h26m-35 3h-26m8-6-8 6 8 6"/><text class="sketch-small" x="313" y="36">참가자</text>'},
  pair: {monitor: "출입 사건 타임라인",
    display: '<rect class="sketch-prop" x="44" y="54" width="34" height="28" rx="5"/><rect class="sketch-prop" x="126" y="54" width="34" height="28" rx="5"/><path class="sketch-arrow" d="M79 67h45"/><text class="sketch-small" x="56" y="72">A</text><text class="sketch-small" x="138" y="72">B</text>',
    drawing: '<circle class="sketch-prop" cx="242" cy="32" r="9"/><path class="sketch-arrow" d="M242 42v22m-12-11h24m16-13h47m-7-6 7 6-7 6"/><text class="sketch-small" x="310" y="61">A → B</text>'},
  relay: {monitor: "중앙 응답 순서",
    display: '<path class="sketch-arrow" d="M42 80h32l14-26h45l24 26"/><text class="sketch-small" x="44" y="95">A</text><text class="sketch-small" x="101" y="46">노트북</text><text class="sketch-small" x="152" y="95">B</text>',
    drawing: '<path class="sketch-arrow" d="M235 52h83m-8-7 8 7-8 7"/><text class="sketch-small" x="237" y="40">삐</text><text class="sketch-small" x="290" y="40">삐삐</text>'},
};
const ui = {
  status: null, shots: [], selected: null, presentation: 0, online: false,
  busy: false, polling: false, generation: 0, lastUpdated: 0, nextCatalog: 0,
  listKey: "", lastVoice: "", voice: null, speechEnabled: false, countdownSeconds: 5, presentations: {},
};

function escapeText(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) =>
    ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[char]);
}

async function request(path, payload) {
  const options = {cache: "no-store"};
  if (payload) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify({...payload, action_id: crypto.randomUUID()});
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "콘솔에서 요청을 처리하지 못했습니다.");
  return data;
}

function currentTake() {
  const take = ui.status?.take;
  return take?.variant === "automatic" && take.film_plan?.mode !== "screen" ? take : null;
}

function selectedClip() {
  return ui.shots.find((shot) => shot.id === (currentTake()?.shot_id || ui.selected));
}

function nextReadyClip() {
  const current = ui.shots.findIndex((shot) => shot.id === selectedClip()?.id);
  return ui.shots.slice(current + 1).find((shot) => shot.automatic && shot.mode !== "screen" && shot.ready &&
    (shot.completed_count || 0) < (shot.repeat_goal || 1));
}

function liveState() {
  return activeStates.has(ui.status?.take?.state);
}

function acceptStatus(status) {
  ui.status = status;
  ui.lastUpdated = performance.now();
  const take = currentTake();
  if (take) ui.selected = take.shot_id;
  ui.online = true;
}

function acceptCatalog(catalog) {
  ui.shots = catalog.shots;
  ui.countdownSeconds = catalog.countdown_seconds;
  ui.presentations = catalog.presentations || {};
  if (!ui.selected) {
    const physical = ui.shots.filter((shot) => shot.automatic && shot.mode !== "screen");
    ui.selected = (physical.find((shot) => shot.ready) || physical[0])?.id;
  }
}

async function refresh(force = false) {
  if (ui.polling || ui.busy) return;
  ui.polling = true;
  const generation = ui.generation;
  try {
    const needsCatalog = force || performance.now() >= ui.nextCatalog;
    const [status, catalog] = await Promise.all([
      request("/api/status"),
      needsCatalog ? request("/api/filming") : Promise.resolve(null),
    ]);
    if (generation !== ui.generation) return;
    acceptStatus(status);
    if (catalog) {
      acceptCatalog(catalog);
      ui.nextCatalog = performance.now() + 1800;
    }
  } catch {
    if (generation === ui.generation) ui.online = false;
  } finally {
    ui.polling = false;
    render();
  }
}

async function change(work) {
  if (ui.busy) return;
  ui.busy = true;
  ui.generation += 1;
  showError();
  render();
  try {
    await work();
  } catch (error) {
    showError(error.message);
  } finally {
    ui.busy = false;
    ui.nextCatalog = 0;
    render();
    refresh();
  }
}

function showError(value = "") {
  byId("error").textContent = value;
  byId("error").hidden = !value;
}

function selectedNumber(shot) {
  return `프레젠테이션 ${shot.presentation} · ${Number(shot.id.split("-")[1])}번 영상`;
}

function renderPlaylist() {
  const shots = ui.shots.filter((shot) => ui.presentation === 0 || shot.presentation === ui.presentation);
  const automatic = shots.filter((shot) => shot.automatic && shot.mode !== "screen");
  const screen = shots.filter((shot) => shot.mode === "screen");
  const waiting = shots.filter((shot) => !shot.automatic);
  const lock = liveState() || ui.busy;
  const key = JSON.stringify([
    ui.presentation, ui.selected, lock,
    automatic.map((shot) => [shot.id, shot.ready, shot.completed_count]),
    screen.map((shot) => [shot.id, shot.ready, shot.completed_count]),
  ]);
  if (key === ui.listKey) return;
  ui.listKey = key;
  byId("filters").innerHTML = [0, 1, 2, 3, 4].map((index) =>
    `<button type="button" data-presentation="${index}" aria-label="${index ? `프레젠테이션 ${index}` : "전체 발표"}" aria-pressed="${ui.presentation === index}"${lock ? " disabled" : ""}>${index ? `발표 ${index}` : "전체"}</button>`).join("");
  const plan = ui.presentations[String(ui.presentation)];
  byId("presentation-plan").hidden = !plan;
  if (plan) {
    byId("plan-heading").textContent = `${plan.date} · ${plan.theme}`;
    byId("plan-shots").textContent = plan.shots;
    byId("plan-measure").textContent = plan.measure;
  }
  byId("clips").innerHTML = automatic.map((shot) => {
    const summary = shot.repeat_goal ?
      `반복 ${shot.completed_count || 0}/${shot.repeat_goal}회${shot.ready ? "" : " · 장비 확인 필요"}` :
      shot.completed ? "시연 기록 저장됨" : !shot.ready ? "장비 확인 중" : "";
    return `<button type="button" class="clip" data-shot="${escapeText(shot.id)}" aria-current="${shot.id === ui.selected}"${lock ? " disabled" : ""}>
      <span class="slot-id">${escapeText(shot.id)}</span>
      <span>${escapeText(shot.title)}${summary ? `<small class="clip-result">${escapeText(summary)}</small>` : ""}</span>
    </button>`;
  }).join("");
  byId("screen-clips").hidden = screen.length === 0;
  byId("screen-list").innerHTML = screen.map((shot) => `<a class="clip" href="/validation?shot=${escapeText(shot.id)}">
    <span class="slot-id">${escapeText(shot.id)}</span><span>${escapeText(shot.title)}
    ${!shot.ready ? '<small class="clip-result">장비 확인 필요</small>' : ""}</span></a>`).join("");
  byId("pending-count").parentElement.hidden = waiting.length === 0;
  byId("pending-count").textContent = `현장 검증 후 촬영할 장면 ${waiting.length}개`;
  byId("pending").innerHTML = waiting.map((shot) =>
    `<li>${escapeText(shot.id)} · ${escapeText(shot.title)}</li>`).join("");
}

function sceneView(shot, take) {
  const step = shot.steps[0];
  const progress = take?.film_progress;
  if (take?.state === "COUNTDOWN") return {
    phase: "countdown", label: "녹화 유지 · 시작까지", title: "곧 행동 안내가 시작됩니다",
    detail: step.detail, next: step.title, countdown: true,
  };
  if (take?.state === "RECORDING") return {
    phase: "recording", label: progress?.phase === "acting" ? "지금 할 행동 · 촬영 중" : "지금 촬영하세요",
    title: progress?.text || "촬영을 유지하세요",
    detail: progress?.detail || (!progress ? step.detail : ""),
    next: shot.steps[(progress?.index ?? -1) + 1]?.title,
  };
  if (take?.state === "POST_ROLL") return {
    phase: "recording", label: "녹화 유지", title: "시연이 끝났습니다",
    detail: "마지막 화면과 상자 반응이 영상에 담기도록 잠시만 유지하세요.",
  };
  if (take?.state === "SAVED") return {
    phase: "saved", label: "촬영 종료", title: "스마트폰 녹화를 끄세요",
    detail: "실제 시연 기록을 저장했습니다.",
  };
  if (take?.state === "STOPPING") return {
    phase: "stopping", label: "중단 중", title: "실험 상태를 복구하고 있습니다",
    detail: "중단이 확인될 때까지 잠시만 기다려 주세요.",
  };
  if (take?.state === "FAILED" || take?.state === "ABORTED") return {
    phase: "failed", label: take.state === "FAILED" ? "시연 확인 필요" : "시연 중단",
    title: "스마트폰 녹화를 끄세요", detail: take.error || "중단된 장면의 기록을 남겼습니다.",
  };
  if (!shot.ready) return {
    phase: "failed", label: "장비 확인 중", title: "시연 준비를 확인하고 있습니다",
    detail: shot.block_reasons?.join(" ") || take?.error || "Pi 연결 상태를 확인해 주세요.",
  };
  return {
    phase: "preview", label: "촬영 준비", title: "스마트폰 녹화를 시작하세요",
    detail: shot.scope, next: shot.sensor ? "" : shot.steps.map((item) => item.title).join(" → "), nextLabel: "촬영 순서",
  };
}

function renderStoryboard(shot, visible) {
  const panel = byId("storyboard");
  const sketch = sketches[shot.visual || shot.sensor];
  panel.hidden = !visible || !sketch;
  if (panel.hidden) return;
  const key = `${shot.id}/${shot.revision}`;
  if (panel.dataset.key === key) return;
  panel.dataset.key = key;
  panel.open = true;
  byId("sketch-stimulus").innerHTML = sketch.drawing;
  byId("sketch-preview").innerHTML = sketch.display || "";
  byId("sketch-chart").style.display = sketch.display ? "none" : "";
  byId("sketch-screen-label").textContent = sketch.monitor || "노트북 그래프";
  byId("sketch-title").textContent = `스마트폰 가로 화면에 ${sketch.monitor || "노트북 그래프"}와 상자를 담는 구도`;
  byId("sketch-box-label").textContent = `상자 ${shot.devices.join(" · ")}`;
  byId("story-supplies").textContent = shot.supplies || (shot.steps.length > 1 ?
    `${sketch.supplies}, 물기를 꼭 짠 휴지가 담긴 컵` : sketch.supplies);
  const prompts = shot.steps.flatMap((item) => item.prompts || []);
  byId("story-actions").innerHTML = (shot.story_actions || [
    "스마트폰을 가로로 잡고 센서·노트북 그래프·LED가 모두 프레임에 들어오게 맞추세요.",
    ...prompts.map((prompt) => prompt.title).filter(Boolean),
  ]).map((text) => `<li>${escapeText(text)}</li>`).join("");
}

function renderStage() {
  const slot = selectedClip();
  const snapshot = currentTake()?.film_plan;
  const shot = snapshot && snapshot.revision !== slot?.revision ? {...slot, ...snapshot} : slot;
  if (!shot) return;
  const take = currentTake();
  const scene = sceneView(shot, take);
  const next = nextReadyClip();
  byId("scene-number").textContent = selectedNumber(shot);
  byId("scene-title").textContent = shot.title;
  byId("framing").textContent = shot.framing;
  const cameraShot = ["camera", "pair"].includes(shot.visual);
  byId("scene-monitor").hidden = !shot.monitor;
  byId("scene-monitor").href = cameraShot ? "/graph" : (shot.monitor || "/graph");
  byId("scene-monitor").textContent = cameraShot ? "영상과 그래프를 함께 열기 ↗" : "이 장면의 노트북 화면 열기 ↗";
  byId("camera-settings").hidden = !cameraShot;
  if (cameraShot) byId("camera-settings").href = shot.monitor || "/camera";
  byId("slate").hidden = !take;
  byId("slate").textContent = `${shot.id} · ${take?.id || ""}`;
  byId("stage").dataset.phase = scene.phase;
  byId("cue-label").textContent = scene.label;
  const cueText = scene.title;
  byId("cue-title").textContent = cueText;
  byId("cue-detail").textContent = scene.detail || "";
  renderStoryboard(shot, scene.phase === "preview" || take?.state === "BLOCKED" || !shot.ready && !liveState());
  const nextCue = scene.next;
  byId("next-cue").hidden = !nextCue;
  byId("next-cue").textContent = nextCue ? `${scene.nextLabel || "다음 화면"} · ${nextCue}` : "";

  byId("countdown").hidden = !scene.countdown && take?.state !== "POST_ROLL";
  renderCountdown();

  const finished = doneStates.has(take?.state) && take.state !== "BLOCKED";
  const primary = byId("primary");
  primary.hidden = liveState() || (finished && !next);
  primary.textContent = finished ? "다음 영상 준비" : "녹화 중 · 행동 안내 시작";
  primary.disabled = ui.busy || !ui.online || (!finished && !shot.ready);
  byId("replay").hidden = !finished;
  byId("replay").disabled = ui.busy || !ui.online;
  const conditions = byId("confirm-conditions");
  conditions.hidden = take?.state !== "SAVED" || take?.sensor_comparisons?.length !== 2;
  conditions.disabled = ui.busy || !ui.online || Boolean(take?.conditions_confirmed_at);
  conditions.textContent = take?.conditions_confirmed_at ? "P4 검증용 촬영 조건 확인됨" : "두 동작을 영상에서 확인했어요";
  byId("stop").hidden = !liveState() || !take;
  byId("stop").disabled = take?.state === "STOPPING";

  if (liveState() && !take) {
    byId("action-note").textContent = "실험 화면에서 진행 중인 테이크가 있습니다.";
  } else if (finished) {
    const count = slot.completed_count || 0;
    const same = shot.repeat_goal && count < shot.repeat_goal ?
      `반복 ${count}/${shot.repeat_goal}회. 같은 구도로 다시 찍으세요.` : "";
    byId("action-note").textContent = same || (next ?
      `다음 · ${selectedNumber(next)} · ${next.title}` : "다른 장면을 목록에서 선택할 수 있습니다.");
  } else if (liveState()) {
    byId("action-note").textContent = "촬영 종료 신호가 나타날 때까지 녹화를 유지하세요.";
  } else {
    byId("action-note").textContent = `스마트폰 녹화를 시작한 뒤 버튼을 누르세요. ${ui.countdownSeconds}초 뒤 행동 안내가 시작됩니다.`;
  }
  const key = `${take?.id || shot.id}:${take?.state || "preview"}:${take?.film_progress?.text || ""}`;
  if (byId("announcer").dataset.key !== key) {
    byId("announcer").dataset.key = key;
    byId("announcer").textContent = `${scene.label}. ${cueText}`;
  }
  const spokenCue = take?.film_progress?.phase === "acting" ? take.film_progress.text : "";
  const speechKey = `${shot.id}:${take?.id || "preview"}:${take?.state || "preview"}:${spokenCue}`;
  if (ui.speechEnabled && !document.hidden && speechKey !== ui.lastVoice) {
    ui.lastVoice = speechKey;
    if (scene.phase === "preview") {
      speak(`프레젠테이션 ${shot.presentation}의 ${Number(shot.id.split("-")[1])}번 영상입니다. ${shot.framing} 휴대폰 녹화를 시작하고 행동 안내 시작 버튼을 누르세요.`);
    } else if (spokenCue && take.state === "RECORDING") {
      speak(spokenCue);
    } else if (scene.phase === "saved") {
      speak("촬영 기록이 저장됐습니다. 스마트폰 녹화를 꺼 주세요.");
    }
  }
  sensorChart.show({...shot, sensor: take?.film_progress?.sensor || shot.sensor}, take, ui.status?.devices || []);
}

function renderCountdown() {
  const state = currentTake()?.state;
  if (state !== "COUNTDOWN" && state !== "POST_ROLL") return;
  const elapsed = (performance.now() - ui.lastUpdated) / 1000;
  const remaining = Math.ceil(Number(currentTake()?.remaining_seconds || 0) - elapsed);
  byId("countdown").textContent = String(Math.max(1, remaining));
}

function deviceStatus(device) {
  const connection = connectionWords[device.connection] || "확인 중";
  const last = device.last_received ? new Date(device.last_received).toLocaleTimeString("ko-KR") : "수신 대기";
  const sensor = device.latest_sample || {};
  const lit = device.alarm_detail?.filming_output;
  const light = device.sensor_health?.light?.status;
  const hasSamples = device.serial_status === "streaming";
  const actual = device.connection === "connected";
  const readings = hasSamples && actual ? [
    light === "read_error" ? '<span class="attention">조도 읽기 오류</span>' : `<span>조도 <b>${escapeText(sensor.light ?? "—")}</b></span>`,
    `<span>온도 <b>${escapeText(sensor.tempC ?? "—")}</b> °C</span>`,
    `<span>습도 <b>${escapeText(sensor.humidity ?? "—")}</b> % RH</span>`,
  ].join("") : actual ? '<span class="attention">센서 데이터 미수신</span>' : '<span>센서 수신 대기</span>';
  return `<article class="device">
    <div class="device-head"><div><b>상자 ${escapeText(device.id)}</b> <small>${escapeText(device.ip)}</small></div>
        <span class="state-label ${actual ? "ok" : "attention"}">${escapeText(connection)}</span></div>
    <p class="device-info">${readings}${lit ? `<span><b>${escapeText(colorWords[lit.color] || "상태")}</b> LED 구동 응답</span>` : ""}</p>
    <p class="device-foot">최근 수신 ${escapeText(last)} · 적용 ${escapeText(device.applied_config_version || "—")}
      ${device.desired_config_version && device.desired_config_version !== device.applied_config_version ?
      `· 요청 <b>${escapeText(device.desired_config_version)}</b>` : ""}${device.pending > 0 ? ` · 대기 ${escapeText(device.pending)}건` : ""}</p>
  </article>`;
}

function render() {
  byId("server-state").dataset.online = String(ui.online);
  byId("server-state").textContent = ui.online ?
    (ui.status?.execution_mode === "simulation" ? "테스트 환경" : "로컬 콘솔 연결됨") : "콘솔 연결 확인 중";
  byId("session").textContent = ui.status?.session_id || "";
  renderPlaylist();
  renderStage();
  byId("devices").innerHTML = (ui.status?.devices || []).map(deviceStatus).join("");
}

async function select(shot) {
  if (!shot) return;
  ui.selected = shot.id;
  acceptStatus(await request("/api/action", {action: "select", shot_id: shot.id, variant: "automatic"}));
}

function ready() {
  change(async () => {
    const shot = selectedClip();
    if (doneStates.has(currentTake()?.state) && currentTake().state !== "BLOCKED") return select(nextReadyClip());
    if (!shot?.ready) throw new Error("장비 연결을 확인한 뒤 시연을 시작해 주세요.");
    if (!currentTake() || currentTake().shot_id !== shot.id || currentTake().state === "BLOCKED") {
      await select(shot);
    }
    window.speechSynthesis?.cancel();
    acceptStatus(await request("/api/action", {
      action: "ready", take_id: currentTake().id, phone_confirmed: true,
    }));
  });
}

function abort() {
  if (!liveState() || !currentTake() || currentTake().state === "STOPPING") return;
  if (ui.busy) {
    const takeId = currentTake().id;
    window.setTimeout(() => { if (currentTake()?.id === takeId) abort(); }, 175);
    return;
  }
  window.speechSynthesis?.cancel();
  change(async () => acceptStatus(await request("/api/action", {action: "abort", take_id: currentTake().id})));
}

function speak(text) {
  if (!ui.voice || !window.speechSynthesis) return;
  window.speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.voice = ui.voice;
  utterance.lang = ui.voice.lang;
  window.speechSynthesis.speak(utterance);
}

byId("filters").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-presentation]");
  if (!button || liveState()) return;
  ui.presentation = Number(button.dataset.presentation);
  render();
});

byId("clips").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-shot]");
  if (!button || liveState()) return;
  const shot = ui.shots.find((item) => item.id === button.dataset.shot);
  if (shot?.id === currentTake()?.shot_id && !doneStates.has(currentTake().state)) return;
  change(() => select(shot));
});

byId("primary").addEventListener("click", ready);
byId("stop").addEventListener("click", abort);
byId("replay").addEventListener("click", () => change(async () => {
  acceptStatus(await request("/api/action", {action: "retry", take_id: currentTake().id}));
}));
byId("confirm-conditions").addEventListener("click", () => change(async () => {
  acceptStatus(await request("/api/action", {action: "confirm_conditions", take_id: currentTake().id}));
}));
byId("voice").addEventListener("click", () => {
  if (ui.speechEnabled) {
    ui.speechEnabled = false;
    window.speechSynthesis.cancel();
  } else {
    const voices = window.speechSynthesis?.getVoices() || [];
    ui.voice = voices.find((voice) => voice.localService && /^ko([-_]|$)/i.test(voice.lang));
    if (!ui.voice) {
      showError("이 브라우저에서 한국어 오프라인 음성을 찾지 못했습니다. 행동 안내는 화면에서 확인할 수 있습니다.");
      return;
    }
    showError();
    ui.speechEnabled = true;
    ui.lastVoice = "";
  }
  byId("voice").setAttribute("aria-pressed", String(ui.speechEnabled));
  render();
});
byId("fullscreen").addEventListener("click", async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch {
    showError("이 창에서 전체 화면을 열 수 없습니다.");
  }
});
document.addEventListener("fullscreenchange", () => {
  byId("fullscreen").setAttribute("aria-pressed", String(Boolean(document.fullscreenElement)));
});
document.addEventListener("keydown", (event) => {
  if (event.repeat || event.altKey || event.ctrlKey || event.metaKey) return;
  if (event.key === "Escape" && liveState()) {
    event.preventDefault();
    abort();
  }
  if (event.code === "Space" && event.target === document.body && !byId("primary").hidden && !byId("primary").disabled) {
    event.preventDefault();
    ready();
  }
});
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(true); });

render();
refresh(true).then(() => {
  const requested = new URLSearchParams(location.search).get("shot");
  const shot = ui.shots.find((item) => item.id === requested && item.automatic && item.mode !== "screen");
  if (shot) {
    ui.presentation = shot.presentation;
    if (!liveState() && currentTake()?.shot_id !== shot.id) change(() => select(shot));
    render();
  }
});
window.setInterval(() => refresh(), 450);
window.setInterval(renderCountdown, 120);
