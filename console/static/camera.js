"use strict";

const $ = (id) => document.getElementById(id);
const query = new URLSearchParams(location.search);
const focused = query.get("demo") === "two";
const selected = query.get("box");
const boxes = focused || selected === "both" ? ["A", "B"] : [selected === "A" ? "A" : "B"];
const owner = sessionStorage.getItem("camera-preview-owner") || "view-" + crypto.randomUUID();
sessionStorage.setItem("camera-preview-owner", owner);
const policies = {
  "Open Anytime":"모두 언제든 출입", "Open Periodic":"정해진 시간에는 모두 출입",
  "Closed Anytime":"등록자만 언제든 출입", "Closed Periodic":"등록자만 정해진 시간에 출입", "Closed":"모든 출입 거절",
};
const clock = new Intl.DateTimeFormat("ko-KR", {hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false, timeZone:"America/New_York"});
const time = (value) => value ? clock.format(new Date(value)) : "—";
const pending = new Map();
const panels = new Map();
const activeStates = new Set(["COUNTDOWN","RECORDING","POST_ROLL","STOPPING"]);
const focusFlow = {
  cut:query.get("cut") === "relay" ? "relay" : "access", name:sessionStorage.getItem("two-cuts-participant") || "",
  pending:false, takeId:sessionStorage.getItem("two-cuts-take"), autoPreview:new Set(),
  accessPaused:sessionStorage.getItem("two-cuts-access-paused") === "true", nextAccessAttempt:0,
};
const participant = "촬영 참가자";
const accessOwner = "b-access-preview";
let status = null;

function cameraText(english, korean) {
  return focused ? english : korean;
}

function safe(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

async function api(path, body) {
  const options = body ? {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)} : {};
  const response = await fetch(path, {...options, cache:"no-store"});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "장비와 연결할 수 없습니다.");
  return data;
}

function message(text, error = false) {
  $("camera-message").textContent = text;
  $("camera-message").dataset.error = String(error);
}

function cameraPanel(box) {
  const panel = document.createElement("article");
  panel.className = "feed";
  panel.innerHTML = '<header class="feed-header"><strong>' + cameraText("Box " + box,"상자 " + box) +
    '</strong><button type="button" class="camera-toggle">' + cameraText("Start preview","미리보기 켜기") + '</button></header>' +
    '<figure class="camera-frame"><img hidden alt="' + cameraText("Box " + box + " live camera","상자 " + box + "의 실시간 카메라") +
    '"><svg hidden viewBox="0 0 480 360" aria-hidden="true"></svg><div class="placeholder">' +
    cameraText("Starting the live camera…","미리보기를 켜거나 촬영 콘솔에서 카메라 장면을 시작하세요.") + '</div></figure>' +
    '<div class="feed-status"><b>' + cameraText("Waiting for camera","카메라 대기") + '</b><small></small></div>';
  $("feeds").append(panel);
  const toggle = panel.querySelector("button");
  const entry = {panel, toggle, frame:null, image:panel.querySelector("img"), svg:panel.querySelector("svg"),
                 placeholder:panel.querySelector(".placeholder"), footer:panel.querySelector(".feed-status")};
  panels.set(box, entry);
  toggle.onclick = async () => {
    toggle.disabled = true;
    try {
      await api("/api/camera", {action:"control", device_id:box, owner, mode:entry.frame?.owner === owner ? "idle" : "preview",
                               seconds:300});
      message("카메라 상태를 갱신하고 있습니다.");
    } catch (error) {
      message(error.message, true);
    } finally {
      toggle.disabled = false;
    }
  };
}

function rects(boxes, faces, present) {
  const out = [];
  for (const [x,y,right,bottom] of boxes) {
    const label = Math.max(3, y - 22);
    out.push('<rect class="camera-box" x="' + x + '" y="' + y + '" width="' + (right - x) + '" height="' + (bottom - y) +
      '" rx="4"/><rect class="camera-label" x="' + x + '" y="' + label +
      '" width="58" height="21" rx="3"/><text class="camera-box-text" x="' + (x + 7) +
      '" y="' + (label + 16) + '">' + cameraText("Person","사람") + '</text>');
  }
  for (const [x,y,w,h] of faces) {
    out.push('<rect class="camera-face" x="' + x + '" y="' + y + '" width="' + w + '" height="' + h + '" rx="4"/>');
  }
  return out.join("");
}

function updateFrame(entry, frame, error = false) {
  if (frame?.frame_id && frame.frame_id === entry.frame?.frame_id && frame.owner === entry.frame?.owner) return;
  entry.frame = frame;
  const isOwn = frame?.owner === owner;
  const isTrial = frame?.owner?.startsWith("take-");
  entry.toggle.disabled = Boolean(isTrial);
  entry.toggle.textContent = isTrial ? cameraText("In use by the take","촬영 콘솔에서 사용 중") :
    isOwn ? cameraText("Stop preview","미리보기 끄기") : cameraText("Start preview","미리보기 켜기");
  const footer = entry.footer.querySelector("b");
  const detail = entry.footer.querySelector("small");
  const hasFrame = Boolean(frame?.jpeg);
  entry.footer.dataset.tone = frame?.decision === "authorized" ? "allow" : frame?.decision === "unauthorized" ? "deny" : "";
  if (hasFrame) {
    const verdicts = focused ? {
      authorized:"Access granted", unauthorized:"Access denied · Red LED + beep",
      checking:"Checking access…", face_needed:"Face the camera, one person at a time",
      waiting:"Waiting for someone to approach",
      preview:frame.people ? (frame.people === 1 ? "1 person detected" : frame.people + " people detected") : "No person detected",
    } : {
      authorized: frame.person ? "출입 허용 · " + frame.person : "출입 허용",
      unauthorized:"출입 거절 · 빨간 LED와 부저", checking:"출입 권한 판정 중", face_needed:"한 사람의 얼굴이 보이게 서 주세요",
      waiting:"빈 화면 · 출입 대기", preview:frame.person_present ? "사람 감지 · " + frame.people + "명" : "사람을 기다리는 중",
    };
    footer.textContent = verdicts[frame.decision] || cameraText("Live camera","실시간 프레임");
    if (!focused && frame.decision === "preview" && frame.person_present === false) footer.textContent = "감지된 사람 없음";
    detail.textContent = cameraText("Pi inference ","Pi 추론 ") + frame.inference_ms + " ms" +
      (frame.face_stable ? cameraText(" · Ready to enroll"," · 참가자 등록 가능") : "");
    entry.image.onload = () => {
      if (entry.frame !== frame) return;
      entry.image.hidden = false;
      entry.svg.innerHTML = rects(frame.person_boxes, frame.face_boxes, frame.person_present);
      entry.svg.hidden = false;
      entry.placeholder.hidden = true;
    };
    entry.image.src = "data:image/jpeg;base64," + frame.jpeg;
  } else {
    entry.image.onload = null;
    entry.image.removeAttribute("src");
    entry.image.hidden = entry.svg.hidden = true;
    entry.placeholder.hidden = false;
    entry.placeholder.textContent = error ? cameraText("Waiting for the Pi connection","중앙 수신이 중단됐거나 Pi 연결을 확인 중입니다.") :
      frame?.mode === "idle" ? cameraText("Starting the live camera…","미리보기를 켜거나 촬영 콘솔에서 카메라 장면을 시작하세요.") :
      cameraText("Waiting for new camera frames","Pi에서 새 카메라 프레임을 기다리고 있습니다.");
    footer.textContent = error ? cameraText("Waiting for connection","수신 대기") : frame?.status === "frame_read_confirmed" ?
      cameraText("USB camera ready","USB 카메라 준비됨") : cameraText("Checking camera status","카메라 상태 확인 중");
    detail.textContent = "YOLO26n · YuNet · SFace";
  }
}

async function frames() {
  if (!focused || focusFlow.cut === "access") {
    await Promise.all(boxes.map(async (box) => {
      const entry = panels.get(box);
      try {
        const frame = await api("/api/camera?box=" + box);
        updateFrame(entry, frame);
        const automaticAccess = box === "B" && bApplied() && !focusFlow.accessPaused;
        if (focused && !automaticAccess && frame.mode === "idle" && frame.status === "frame_read_confirmed" &&
            !activeStates.has(status?.take?.state) && !focusFlow.autoPreview.has(box)) {
          focusFlow.autoPreview.add(box);
          api("/api/camera", {action:"control", device_id:box, owner, mode:"preview", seconds:300})
            .catch(() => {}).finally(() => setTimeout(() => focusFlow.autoPreview.delete(box),1600));
        }
      } catch {
        updateFrame(entry, null, true);
      }
    }));
    if (focused) renderFocus();
  }
  setTimeout(frames, document.hidden ? 1200 : 330);
}

function renderEvents(events) {
  const activity = events.filter((item) => item.kind.startsWith("camera_")).slice(0,7);
  const target = $("camera-events");
  target.innerHTML = activity.map(({kind, device_id, ts, received_at, details}) => {
    const grouping = kind === "camera_cross_box_incident";
    const titles = {
      camera_access_authorized:"출입 허용", camera_access_unauthorized:"출입 거절",
      camera_access_exit:"관측 종료", camera_cross_box_incident:"두 상자의 출입 거절을 하나의 알림으로 연결",
    };
    const label = grouping ? details.box_order.join(" → ") : "상자 " + device_id;
    const extra = grouping ?
      "발생 " + details.event_times.map(time).join(" → ") + " · 수신 " + (details.arrival_reversed ? "역순" : "발생 순서") :
      (details.person ? details.person + " · " : "") + (details.observed_seconds === undefined ?
        "중앙 수신 " + time(received_at) : details.observed_seconds + "초 보임");
    return "<li><time>" + safe(time(ts)) + "</time><strong>" + safe(label + " · " + titles[kind]) + "</strong><small>" + safe(extra) + "</small></li>";
  }).join("") || "<li>아직 기록된 카메라 출입 사건이 없습니다.</li>";
}

async function viewState() {
  try {
    status = await api("/api/status");
    renderEvents(status.events);
    if (focused) {
      renderFocus();
      await autoArmB();
    }
    const chosen = status.devices.find((item) => item.id === $("policy-box").value);
    const syncing = chosen?.desired_config_version && chosen.desired_config_version !== chosen.applied_config_version;
    $("policy-status").textContent = "현재 적용 · " + (policies[chosen?.policy] || "확인 중") +
      " · 등록 인원 " + (chosen?.camera_personnel?.length || 0) + "명" + (syncing ? " · Pi 동기화 대기" : "");
    for (const [box, version] of pending) {
      if (status.devices.find((item) => item.id === box)?.applied_config_version === version) pending.delete(box);
    }
    if (!pending.size && $("camera-message").textContent.startsWith("권한·설정 전송")) message("권한·설정이 선택한 Pi에 적용됐습니다.");
  } catch {
    $("policy-status").textContent = "콘솔 연결 대기";
  }
  setTimeout(viewState, 800);
}

async function profile(action) {
  const name = $("profile-name").value.trim();
  const scopes = ["A","B"].filter((box) => $("permit-" + box.toLowerCase()).checked);
  const result = await api("/api/camera", {action, name, device_id:$("enroll-camera").value, boxes:scopes,
                                        consent:$("profile-consent").checked});
  for (const [box,value] of Object.entries(result.versions)) pending.set(box,value);
  message("권한·설정 전송 · 상자 " + scopes.join(", ") + " 적용 확인 중");
  $("profile-consent").checked = false;
}

async function submit(event, action) {
  event.preventDefault();
  const button = event.submitter || event.currentTarget;
  button.disabled = true;
  try {
    await action();
  } catch (error) {
    message(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function focusShot() {
  return focusFlow.cut === "relay" ? "P3-12" : "P3-11";
}

function activeFocusTake() {
  const take = status?.take;
  return take?.id === focusFlow.takeId && take.shot_id === focusShot() ? take : null;
}

function focusError(error = "") {
  const node = $("cut-error");
  node.textContent = englishFailure(error);
  node.hidden = !error;
}

function englishFailure(error = "") {
  if (!/[가-힣]/u.test(error)) return error;
  if (/구동 준비 상태/u.test(error)) return "Wait for the box's LED and buzzer to be ready.";
  if (/LED|부저|표시등/u.test(error)) return "The box did not confirm the LED or buzzer output.";
  if (/시간 초과|예상 상태|얼굴/u.test(error)) return "The expected camera result timed out. Face Box B alone and hold still.";
  if (/동기화|권한|등록/u.test(error)) return "Box B is still applying the access settings.";
  if (/진행 중|끝나면/u.test(error)) return "Wait for the current take to finish.";
  if (/연결|경로|수신/u.test(error)) return "Check that both boxes are connected, then try again.";
  return "This step could not start. Check the live box status and try again.";
}

function guidedCue(take, relay, receipts) {
  const progress = take?.film_progress;
  if (relay) {
    const next = ["Box A sends one beep", "Box B replies with two beeps", "Box A replies with one beep"];
    return {
      title: progress?.phase === "confirmed" && receipts.length ?
        "Laptop received Box " + receipts.at(-1).box + "'s reply" : next[receipts.length] || "All three replies received",
      detail:"Keep both LEDs and the signal chart in frame.",
    };
  }
  const instructions = [
    ["Clear the area in front of Box B", "Both participants should wait outside the frame."],
    ["Registered participant, face Box B", "Capture the green LED and the access granted message."],
    ["Registered participant, step out of view", "Wait for an empty frame before swapping participants."],
    ["Unregistered participant, face Box B", "Capture the red LED, the beep, and the access denied message."],
    ["Unregistered participant, step out of view", "Capture the empty frame and the recorded decision."],
  ];
  if (progress?.phase === "acting") {
    const prompts = take.film_plan?.steps?.[progress.index]?.prompts || [];
    const index = prompts.findIndex((prompt) => prompt.title === progress.text);
    if (instructions[index]) return {title:instructions[index][0], detail:instructions[index][1]};
  }
  if (progress?.phase === "confirmed") {
    const text = progress.text || "";
    const title = text.includes("허용") ? "Access granted" :
      text.includes("거절") ? "Access denied" :
      text.includes("빈 화면") ? "Empty frame confirmed" : "Camera results confirmed";
    return {title, detail:"Hold the shot briefly to show the camera result and LED."};
  }
  return {title:"Keep recording", detail:"Clear the area in front of Box B and wait for the next cue."};
}

function action(body) {
  return api("/api/action", {...body, action_id:crypto.randomUUID()});
}

function focusPeers() {
  const boxes = status?.devices || [];
  return {a:boxes.find((box) => box.id === "A"), b:boxes.find((box) => box.id === "B")};
}

function bApplied() {
  const {b} = focusPeers();
  return Boolean(b?.connection === "connected" && b.policy === "Closed Anytime" &&
    b.camera_personnel.length &&
    (!b.desired_config_version || b.applied_config_version === b.desired_config_version));
}

function quickAccessMode() {
  const {b} = focusPeers();
  const camera = b?.camera_detail;
  return camera?.mode === "access" && camera?.owner === accessOwner;
}

function accessReady() {
  const {b} = focusPeers();
  return bApplied() && b?.camera_status === "frame_read_confirmed" && b.alarm_detail?.filming_supported;
}

function quickAccess(mode) {
  return api("/api/camera", {action:"control",device_id:"B",owner:accessOwner,mode,seconds:600});
}

async function autoArmB() {
  if (focusFlow.cut !== "access" || document.hidden || focusFlow.pending || focusFlow.accessPaused ||
      activeStates.has(status?.take?.state) || Date.now() < focusFlow.nextAccessAttempt) return;
  const mode = quickAccessMode() && !bApplied() ? "idle" :
    accessReady() && focusPeers().b?.camera_detail?.mode !== "access" ? "access" : null;
  if (!mode) return;
  focusFlow.nextAccessAttempt = Date.now() + 2500;
  try {
    await quickAccess(mode);
    focusError();
  } catch (error) {
    focusError("Could not change Box B access mode. " + englishFailure(error.message));
  }
}

function renderFocus() {
  const relay = focusFlow.cut === "relay";
  const take = activeFocusTake();
  const {a,b} = focusPeers();
  const alreadyRunning = activeStates.has(status?.take?.state);
  const currentRunning = activeStates.has(take?.state);
  const enrolled = bApplied();
  const armed = quickAccessMode();
  const live = armed && b?.connection === "connected" && b.camera_status === "frame_read_confirmed";
  const reconnecting = b && b.connection !== "connected";
  const face = panels.get("A")?.frame?.face_stable;
  const ready = relay ? [a,b].every((item) => item?.connection === "connected" && item.alarm_detail?.filming_supported) :
    accessReady();
  const receipts = take?.film_progress?.relay || [];
  const cue = guidedCue(take,relay,receipts);
  const messages = {
    COUNTDOWN:"Keep recording and wait for the cue",
    RECORDING:cue.title,
    POST_ROLL:"Hold the shot for a moment",
    SAVED:"Stop recording on your phone",
    FAILED:"Stop recording and prepare another take",
    ABORTED:"Take stopped",
    STOPPING:"Stopping the take…",
  };
  const start = take?.recording_started_at ? Date.parse(take.recording_started_at) : null;
  const events = (status?.events || []).filter((event) =>
    event.device_id === "B" && (start ? Date.parse(event.received_at) >= start :
      armed && event.details?.camera_trial === accessOwner && Date.now() - Date.parse(event.received_at) <= 600_000));
  $("access-cut").setAttribute("aria-pressed",String(!relay));
  $("relay-cut").setAttribute("aria-pressed",String(relay));
  $("access-cut").disabled = $("relay-cut").disabled = alreadyRunning || focusFlow.pending;
  $("camera-graph").href = relay ? "/graph?view=relay" : "/graph?view=camera&box=both";
  $("camera-graph").textContent = relay ? "Signal chart ↗" : "Camera + chart ↗";
  $("feeds").hidden = relay;
  $("focused-relay-plot").hidden = !relay;
  $("access-beats").hidden = relay;
  $("transfer-form").hidden = relay || enrolled || currentRunning;
  $("transfer-register").disabled = (alreadyRunning || focusFlow.pending || !face || !$("transfer-consent").checked ||
    b?.connection !== "connected");
  $("beat-grant").dataset.confirmed = String(enrolled);
  $("beat-allow").dataset.confirmed = String(events.some((item) => item.kind === "camera_access_authorized"));
  $("beat-deny").dataset.confirmed = String(events.some((item) => item.kind === "camera_access_unauthorized"));
  $("cut-start").hidden = !relay && !enrolled || currentRunning;
  $("cut-start").disabled = !ready || alreadyRunning || focusFlow.pending;
  $("cut-start").textContent = relay ? "Start beep exchange" : "Start guided take";
  $("quick-access").hidden = relay || !enrolled || alreadyRunning;
  $("quick-access").disabled = !ready || focusFlow.pending;
  $("quick-access").setAttribute("aria-pressed",String(armed));
  $("quick-access").textContent = armed ? "Pause B access check" : "Start B access check";
  $("cut-stop").hidden = !currentRunning;
  $("cut-stop").disabled = focusFlow.pending || take?.state === "STOPPING";
  $("cut-framing").textContent = relay ?
    "Landscape shot · Put A on the left, B on the right, and the chart behind them. Keep the phone mic on." :
    "Landscape shot · Frame the enrollment screen, the participant at Box B, and Box B's LED.";
  const initial = relay ? "Start recording, then run the beep exchange" :
    reconnecting ? "Waiting for Box B to reconnect" :
    live ? "B access check is live · One person at a time" :
      enrolled && focusFlow.accessPaused ? "B access check is paused" :
        enrolled ? "Starting Box B's live access check…" :
      focusFlow.name ? "Waiting for Box B to apply permissions…" : "Start recording, then enroll one person on Box A";
  $("cut-cue").textContent = alreadyRunning && !currentRunning ? "Another take is in progress" :
    (!relay && !currentRunning ? initial : messages[take?.state] || initial);
  const detail = currentRunning ? cue.detail :
    take?.state === "FAILED" ? englishFailure(take.error) : take?.state === "SAVED" ? "The Pi replies were recorded." :
    relay ? "The laptop records each reply before the next box beeps." :
    reconnecting ? "Live access results will appear when the connection returns." :
    enrolled ? "Face Box B for two seconds, one person at a time. Green means access granted. Red and a beep mean access denied." :
      "Have one participant face Box A for two seconds to enable enrollment.";
  $("cut-detail").textContent = detail || "";
  $("cut-progress").textContent = !relay && enrolled ? (live ? "B permissions synced · Live access check" : "B permissions synced") : "";
  if (relay) {
    $("focused-relay-count").textContent = receipts.length + " / 3 received";
    relayChart.plot($("focused-relay-canvas"),receipts);
    relayChart.renderCards($("focused-relay-receipts"),receipts);
  }
}

async function runFocused(work) {
  if (focusFlow.pending) return;
  focusFlow.pending = true;
  focusError();
  renderFocus();
  try {
    await work();
  } catch (error) {
    focusError(error.message);
  } finally {
    focusFlow.pending = false;
    renderFocus();
  }
}

function focusMode(cut) {
  if (focusFlow.pending || activeStates.has(status?.take?.state)) return;
  focusFlow.cut = cut;
  const url = new URL(location.href);
  if (cut === "relay") url.searchParams.set("cut","relay");
  else url.searchParams.delete("cut");
  history.replaceState(null,"",url);
  if (cut === "relay") {
    quickAccess("idle").catch(() => {});
    for (const box of boxes) {
      if (panels.get(box)?.frame?.owner === owner) {
        api("/api/camera",{action:"control",device_id:box,owner,mode:"idle",seconds:30}).catch(() => {});
      }
    }
  }
  focusError();
  renderFocus();
}

function startFocusPage() {
  document.body.classList.add("two-cut-page");
  document.documentElement.lang = "en";
  document.title = "Two Demo Shots · Asset Box";
  document.querySelector(".brand").textContent = "Asset Box · Filming Console";
  $("camera-title").textContent = "Two Demo Shots";
  $("camera-fullscreen").textContent = "Full screen";
  $("feeds").setAttribute("aria-label","Live camera feeds");
  $("two-cuts").hidden = false;
  for (const id of ["camera-picker","camera-scenarios","camera-history","camera-config"]) $(id).hidden = true;
  $("access-cut").onclick = () => focusMode("access");
  $("relay-cut").onclick = () => focusMode("relay");
  $("transfer-consent").onchange = renderFocus;
  $("transfer-form").onsubmit = (event) => {
    event.preventDefault();
    runFocused(async () => {
      await api("/api/camera", {
        action:"enroll",device_id:"A",boxes:["B"],name:participant,consent:$("transfer-consent").checked,
      });
      focusFlow.name = participant;
      focusFlow.accessPaused = false;
      sessionStorage.removeItem("two-cuts-access-paused");
      sessionStorage.setItem("two-cuts-participant",participant);
      $("transfer-consent").checked = false;
      if (focusPeers().b?.policy !== "Closed Anytime") {
        await api("/api/camera", {action:"policy",device_id:"B",policy:"Closed Anytime",window:["09:00","17:00"]});
      }
    });
  };
  $("quick-access").onclick = () => runFocused(async () => {
    const pause = quickAccessMode();
    await quickAccess(pause ? "idle" : "access");
    focusFlow.accessPaused = pause;
    sessionStorage.setItem("two-cuts-access-paused",String(pause));
    status = await api("/api/status");
  });
  $("cut-start").onclick = () => runFocused(async () => {
    await quickAccess("idle");
    const selected = await action({action:"select",shot_id:focusShot(),variant:"automatic"});
    if (selected.take?.state !== "EXPLAIN") throw new Error(selected.take?.error || "Check the box connection and try again.");
    focusFlow.takeId = selected.take.id;
    sessionStorage.setItem("two-cuts-take",focusFlow.takeId);
    status = await action({action:"ready",take_id:focusFlow.takeId,phone_confirmed:true});
  });
  $("cut-stop").onclick = () => runFocused(async () => {
    status = await action({action:"abort",take_id:focusFlow.takeId});
  });
  new ResizeObserver(() => {
    if (focusFlow.cut === "relay") renderFocus();
  }).observe($("focused-relay-canvas"));
  renderFocus();
}

$("feeds").dataset.layout = boxes.length > 1 ? "pair" : "single";
for (const box of boxes) cameraPanel(box);
if (selected === "A") {
  $("enroll-camera").value = $("policy-box").value = "A";
  $("permit-a").checked = true;
  $("permit-b").checked = false;
}
$("profile-form").onsubmit = (event) => submit(event, () => profile("enroll"));
$("revoke-profile").onclick = (event) => submit(event, () => profile("revoke"));
$("policy-form").onsubmit = (event) => submit(event, async () => {
  const box = $("policy-box").value;
  const result = await api("/api/camera", {action:"policy", device_id:box, policy:$("policy-mode").value,
                                           window:[$("policy-start").value,$("policy-end").value]});
  pending.set(box,result.version);
  message("권한·설정 전송 · 상자 " + box + " 적용 확인 중");
});
$("camera-fullscreen").onclick = async () => {
  if (document.fullscreenElement) await document.exitFullscreen();
  else await (focused ? document.querySelector(".evidence") : $("feeds")).requestFullscreen();
};
if (focused) startFocusPage();
frames();
viewState();
