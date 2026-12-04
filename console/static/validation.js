"use strict";

const $ = (id) => document.getElementById(id);
const canvas = $("validation-board");
const ctx = canvas.getContext("2d");
const params = new URLSearchParams(location.search);
const watch = params.get("watch");
const activeStates = new Set(["COUNTDOWN","RECORDING","POST_ROLL","STOPPING"]);
const finishedStates = new Set(["SAVED","FAILED","ABORTED","NEXT"]);
const palette = {back:"#111a16", plate:"#1d2923", line:"#344d40", white:"#f1f8f4", muted:"#a8bfb3",
                 mint:"#a4f0c6", amber:"#ffd28c", blue:"#84cfff", red:"#ffaaa1"};
const modeWords = {EXPLAIN:"실행 준비", COUNTDOWN:"시작 준비", RECORDING:"실험 진행", POST_ROLL:"결과 확인",
                   SAVED:"실행 완료", FAILED:"확인 필요", ABORTED:"중단", BLOCKED:"준비 확인", STOPPING:"중단 처리"};
const store = {clips:[], selection:null, status:null, take:null, sample:[], startedAt:0,
               trackId:params.get("take_id"), steps:[], video:null, run:null, busy:false};
const browserCapture = Boolean(canvas.captureStream && window.MediaRecorder);

async function api(path, body) {
  const options = body ? {method:"POST", headers:{"Content-Type":"application/json"},
                          body:JSON.stringify({...body, action_id:crypto.randomUUID()})} : {};
  const response = await fetch(path, {...options, cache:"no-store"});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "실험 요청에 실패했습니다.");
  return result;
}

function note(text, error = false) {
  const element = $("validation-status");
  element.textContent = text;
  element.dataset.error = String(error);
}

function ink(content, left, top, opts = {}) {
  ctx.fillStyle = opts.color || palette.white;
  ctx.font = (opts.weight || 500) + " " + (opts.size || 25) + 'px "Malgun Gothic", "Segoe UI", sans-serif';
  ctx.textBaseline = "middle";
  const value = String(content ?? "");
  if (opts.width && ctx.measureText(value).width > opts.width) {
    let text = value;
    while (text && ctx.measureText(text + "…").width > opts.width) text = text.slice(0,-1);
    ctx.fillText(text + "…", left, top);
    return;
  }
  ctx.fillText(value,left,top);
}
function fill(x,y,w,h,color) {
  ctx.fillStyle = color;
  ctx.fillRect(x,y,w,h);
}

function metrics() {
  const step = [...store.steps].reverse().find((mark) =>
    mark.outcome?.metrics || mark.outcome?.comparisons_summary || mark.outcome?.chain);
  return step?.outcome || {};
}

function stateOf(device) {
  if (!device || device.connection === "unknown") return 0;
  if (device.connection !== "connected") return 1;
  const faulty = Object.values(device.sensor_health || {}).some((item) =>
    ["read_error","stale","disconnected","degraded"].includes(item.status));
  if (faulty || ["read_error","stale","disconnected"].includes(device.camera_status)) return 2;
  return 3;
}

function drawStatus() {
  const x0 = 155, y0 = 342, plotWidth = 1017, stepY = 40;
  const windowSeconds = 45;
  const viewEnd = store.sample.at(-1)?.elapsed || 0;
  const viewStart = Math.max(0,viewEnd - windowSeconds);
  fill(43,268,1194,315,palette.plate);
  ink("Live device state",65,295,{size:22,weight:750});
  ink("A",1048,295,{size:20,color:palette.blue,weight:750});
  ink("B",1121,295,{size:20,color:palette.mint,weight:750});
  for (const [index,label] of ["Waiting","Offline","Degraded","Connected"].entries()) {
    const y = y0 + (3 - index) * stepY;
    ink(label,65,y,{size:15,color:palette.muted});
    fill(x0,y,plotWidth,1,palette.line);
  }
  for (let interval = 0; interval <= 45; interval += 15) {
    const x = x0 + interval * plotWidth / windowSeconds;
    ink(Math.round(viewStart + interval) + " s", x - 7, 492,{size:15,color:palette.muted});
  }
  for (let box = 0; box < 2; box += 1) {
    const tone = box === 0 ? palette.blue : palette.mint;
    let previous = null;
    ctx.beginPath();
    ctx.strokeStyle = tone;
    ctx.lineWidth = 3;
    for (const sample of store.sample.filter((item) => item.elapsed >= viewStart)) {
      const state = sample.boxes[box];
      const x = x0 + (sample.elapsed - viewStart) * plotWidth / windowSeconds;
      const y = y0 + (3 - state) * stepY + (box === 0 ? -3 : 4);
      if (previous) {
        ctx.lineTo(x,previous.y);
        ctx.lineTo(x,y);
      } else {
        ctx.moveTo(x,y);
      }
      previous = {x,y};
    }
    ctx.stroke();
    if (previous) fill(previous.x - 3,previous.y - 3,7,7,tone);
  }
  const words = ["대기","연결 중단","제한 운전","연결됨"];
  const devices = store.status?.devices || [];
  for (let i = 0; i < devices.length; i += 1) {
    const device = devices[i];
    const shape = 65 + i * 530;
    const queue = Number.isFinite(device.pending) ? " · Pi 큐 " + device.pending : "";
    ink("상자 " + device.id + "  " + words[stateOf(device)] + queue,shape,532,
        {size:20,color:i === 0 ? palette.blue : palette.mint,width:480});
  }
}

function drawDesign(outcome) {
  const rows = outcome.comparisons_summary || [];
  fill(43,268,1194,325,palette.plate);
  ink("정상 / 자극 구간별 반응 비교",66,292,{size:23,weight:750});
  ink("Raw",717,292,{size:17,color:palette.blue,weight:750});
  ink("3-sample median",861,292,{size:17,color:palette.mint,weight:750});
  for (const [i, row] of rows.entries()) {
    const y = 337 + i * 65;
    const label = row.label + "   " + row.trials + "/3회";
    ink(label,66,y,{size:20,weight:750,width:590});
    const result = row.passed === true ? "기준 통과" : row.passed === false ? "기준 미달" : "확정 촬영 부족";
    ink(result,66,y + 24,{size:16,color:row.passed === true ? palette.mint : palette.amber});
    if (!row.trials) {
      ink("확인한 촬영 조건이 들어오면 결과를 그립니다",487,y,{size:16,color:palette.muted});
      continue;
    }
    for (const [j, name] of ["normal","stimulus"].entries()) {
      const left = 570 + j * 299, measure = row[name], width = 122;
      ink((j === 0 ? "정상 " : "자극 ") + measure.raw + " → " + measure.filtered + " / " + row.trials, left,y,{size:17});
      fill(left,y + 14,width,4,palette.line);
      fill(left,y + 14,width * measure.raw / row.trials,4,palette.blue);
      fill(left,y + 22,width,4,palette.line);
      fill(left,y + 22,width * measure.filtered / row.trials,4,palette.mint);
    }
  }
}

function drawRelay(outcome) {
  fill(43,268,1194,315,palette.plate);
  ink("각 Pi 기록을 중앙에서 수신한 뒤에 다음 신호를 보냅니다",67,298,{size:22,weight:750});
  const chain = outcome.chain || [];
  for (const [i, box] of ["A","B","A"].entries()) {
    const x = 67 + i * 391, note = chain[i];
    fill(x,349,338,174,note ? "#30493f" : "#24342d");
    ink("상자 " + box, x + 24,387,{size:30,weight:800,color:note ? palette.mint : palette.muted});
    ink(box === "B" ? "삐 · 삐" : "삐", x + 24,434,{size:34,color:note ? palette.white : palette.muted});
    ink(note ? "중앙 수신 · " + note.record_id.slice(0,8) : "응답 대기",
        x + 24,479,{size:18,color:note ? palette.mint : palette.muted});
    if (i < 2) ink("→",x + 350,432,{size:28,color:palette.muted});
  }
}

function draw() {
  const shot = store.selection;
  const take = store.take;
  const progress = take?.film_progress;
  const outcome = metrics();
  fill(0,0,1280,720,palette.back);
  ink("ASSET BOX",46,43,{size:20,color:palette.mint,weight:800});
  ink(shot?.id || watch || "P3 · P4",210,43,{size:20,color:palette.muted});
  ink(modeWords[take?.state] || "실행 준비",1050,43,{size:22,weight:750,
      color:take?.state === "FAILED" ? palette.red : palette.mint});
  ink(shot?.title || "자동 실험과 결과 영상",46,100,{size:40,weight:800,width:1190});
  fill(43,148,1194,102,"#263a31");
  ink(take?.error || progress?.text || shot?.steps?.[0]?.title || "실험을 선택하세요",66,181,
      {size:26,weight:750,width:1138,color:take?.error ? palette.red : palette.white});
  ink(progress?.detail || shot?.scope || "실제 장비 응답을 그래프와 함께 담습니다.",66,222,
      {size:19,color:palette.muted,width:1138});
  if (watch === "P3-12") drawRelay(outcome);
  else if (outcome.comparisons_summary) drawDesign(outcome);
  else drawStatus();
  const values = outcome.metrics || [];
  for (const [i,value] of values.slice(0,4).entries()) {
    const x = 47 + i * 302;
    fill(x,607,290,72,"#263a31");
    ink(value.label,x+11,626,{size:15,color:palette.muted,width:270});
    const result = value.value === null ? "—" : String(value.value) + " " + (value.unit || "");
    ink(result + (value.target ? "  ·  " + value.target : ""),x+11,653,
        {size:19,weight:750,color:value.passed === false ? palette.red : palette.mint,width:267});
  }
  if (!values.length) {
    ink(take ? "기록 " + take.id + "  ·  " + (take.execution_mode === "simulation" ? "테스트 세션" : "실제 Pi 세션") :
      "콘솔에서 시작하면 진행 순서와 실제 결과가 여기에 표시됩니다.",47,640,{size:20,color:palette.muted,width:1178});
  }
}

function saveLink(media) {
  if (!media) return;
  const url = "/api/screen-video?take_id=" + encodeURIComponent(media.take_id) + "&id=" + encodeURIComponent(media.media_id);
  $("recorded-result").hidden = false;
  $("recording-preview").src = url;
  $("download-recording").href = url + "&download=1";
  $("download-recording").download = media.original_name;
}

function capture() {
  const stream = canvas.captureStream(24);
  const types = ["video/webm;codecs=vp9","video/webm;codecs=vp8","video/webm"];
  const mimeType = types.find((type) => MediaRecorder.isTypeSupported(type));
  if (!mimeType) {
    stream.getTracks().forEach((track) => track.stop());
    throw new Error("이 브라우저가 WebM 자동 녹화를 지원하지 않습니다.");
  }
  const recorder = new MediaRecorder(stream,{mimeType,videoBitsPerSecond:2_000_000});
  const chunks = [];
  recorder.addEventListener("dataavailable",(event) => { if (event.data.size) chunks.push(event.data); });
  const result = new Promise((resolve,reject) => {
    recorder.addEventListener("stop", () => {
      stream.getTracks().forEach((track) => track.stop());
      resolve(new Blob(chunks,{type:"video/webm"}));
    },{once:true});
    recorder.addEventListener("error", (event) => {
      stream.getTracks().forEach((track) => track.stop());
      reject(event.error);
    },{once:true});
  });
  result.catch(() => {});
  recorder.start(500);
  return {
    async finish() {
      if (recorder.state !== "inactive") recorder.stop();
      return result;
    },
  };
}

function updateControls() {
  const shot = store.selection;
  const running = Boolean(store.run || store.busy);
  const activeTake = activeStates.has(store.status?.take?.state);
  $("validation-run").disabled = running || activeTake || !shot?.ready || !browserCapture;
  $("validation-stop").hidden = !store.run || !activeStates.has(store.take?.state);
  $("validation-select").disabled = running || activeTake;
  $("experiment-guide").textContent = shot ? shot.scope + (shot.ready ? "" : " " + shot.block_reasons.join(" ")) : "";
}

async function finish() {
  const run = store.run;
  if (!run || run.finishing) return;
  run.finishing = true;
  const take = store.take;
  note("결과 화면을 노트북에 저장하고 있습니다.");
  try {
    await new Promise((resolve) => setTimeout(resolve,1400));
    const blob = await run.recorder.finish();
    if (!blob.size) throw new Error("브라우저에서 영상 프레임을 만들지 못했습니다.");
    const name = run.shot.id + "-" + run.id + ".webm";
    if (store.video) URL.revokeObjectURL(store.video);
    store.video = URL.createObjectURL(blob);
    $("recorded-result").hidden = false;
    $("recording-preview").src = store.video;
    $("download-recording").href = store.video;
    $("download-recording").download = name;
    const url = "/api/media?take_id=" + encodeURIComponent(run.id) + "&name=" + encodeURIComponent(name);
    const response = await fetch(url,{method:"PUT",body:blob});
    const media = await response.json();
    if (!response.ok) throw new Error(media.error || "세션에 영상을 저장할 수 없습니다.");
    saveLink(media);
    const info = media.duration_s ? Math.round(media.duration_s) + "초" : "길이 검증 대기";
    note((take.state === "SAVED" ? "실험 영상 저장됨" : "실험 결과 확인 필요 · 중단 영상 저장됨") +
      " · " + run.id + " · " + info,take.state !== "SAVED");
  } catch (error) {
    note(error.message + (store.video ? " 화면에서 영상 받기를 사용할 수 있습니다." : ""),true);
  } finally {
    store.run = null;
    updateControls();
  }
}

async function begin() {
  const shot = store.selection;
  if (!shot || !browserCapture || store.run || store.busy) return;
  store.busy = true;
  $("recorded-result").hidden = true;
  note("실험 조건과 Pi 연결을 확인하고 있습니다.");
  updateControls();
  let recorder = null;
  try {
    const selected = await api("/api/action",{action:"select",shot_id:shot.id,variant:"automatic"});
    if (selected.take?.state !== "EXPLAIN") throw new Error(selected.take?.error || "실험 준비 상태를 확인해 주세요.");
    store.status = selected;
    store.take = selected.take;
    store.trackId = selected.take.id;
    store.sample = [];
    store.steps = [];
    store.startedAt = performance.now();
    draw();
    recorder = capture();
    const ready = await api("/api/action",{action:"ready",take_id:store.trackId,measurement_only:true,screen_capture:true});
    store.take = ready.take;
    store.status = ready;
    store.run = {id:ready.take.id,recorder,shot,finishing:false};
    note("실험과 그래프 녹화가 진행 중입니다.");
  } catch (error) {
    if (recorder) await recorder.finish().catch(() => {});
    note(error.message,true);
  } finally {
    store.busy = false;
    updateControls();
  }
}

async function poll() {
  try {
    if (!store.busy) {
      store.status = await api("/api/status");
      const current = store.status.take;
      const currentMatches = current && (watch ? current.shot_id === watch : current.shot_id === store.selection?.id);
      if (!store.run && currentMatches && !params.has("take_id") && store.trackId !== current.id) {
        store.trackId = current.id;
        store.startedAt = performance.now();
        store.steps = [];
        store.sample = [];
      }
      if (store.trackId) {
        const snapshot = await api("/api/screen-take?take_id=" + encodeURIComponent(store.trackId));
        store.take = snapshot.take;
        store.steps = snapshot.steps;
        if (!store.run && snapshot.media.length && $("recorded-result").hidden) saveLink(snapshot.media.at(-1));
      }
      if (!store.startedAt) store.startedAt = performance.now();
      store.sample.push({elapsed:(performance.now() - store.startedAt) / 1000,boxes:store.status.devices.map(stateOf)});
      if (store.sample.length > 160) store.sample.shift();
      if (store.run && finishedStates.has(store.take?.state)) finish();
      updateControls();
    }
  } catch (error) {
    if (!store.run) note(error.message,true);
  } finally {
    draw();
    setTimeout(poll,520);
  }
}

async function prepare() {
  try {
    const catalog = await api("/api/filming");
    store.clips = catalog.shots.filter((clip) => clip.mode === "screen");
    if (watch) {
      store.selection = catalog.shots.find((clip) => clip.id === watch);
      $("experiment-controls").hidden = true;
      $("validation-title").textContent = "두 Pi의 신호 왕복";
      $("validation-lede").textContent = "촬영 콘솔에서 P3-12를 시작하면 이 창에 실제 응답 기록이 나타납니다.";
    } else {
      for (const clip of store.clips) {
        $("validation-select").add(new Option(clip.id + " · " + clip.title,clip.id));
      }
      $("validation-select").value = params.get("shot") || store.clips[0]?.id;
      store.selection = store.clips.find((clip) => clip.id === $("validation-select").value) || store.clips[0];
      if (!browserCapture) note("이 브라우저에서 자동 영상 녹화를 시작할 수 없습니다.",true);
    }
    updateControls();
  } catch (error) {
    note(error.message,true);
  }
  poll();
}

$("validation-select").onchange = (event) => {
  store.selection = store.clips.find((clip) => clip.id === event.target.value);
  store.trackId = store.take = null;
  store.steps = [];
  store.sample = [];
  store.startedAt = 0;
  $("recorded-result").hidden = true;
  note("");
  updateControls();
  draw();
};
$("validation-run").onclick = begin;
$("validation-stop").onclick = async () => {
  try {
    await api("/api/action",{action:"abort",take_id:store.run.id});
  } catch (error) {
    note(error.message,true);
  }
};
draw();
prepare();
