"use strict";

const el = (id) => document.getElementById(id);
const query = new URLSearchParams(location.search);
const owner = "graph-" + crypto.randomUUID();
const colors = {A:"#79d4ff", B:"#80efad", face:"#ffce77"};
const active = new Set(["COUNTDOWN","RECORDING","POST_ROLL","STOPPING"]);
const cameraVisual = new Set(["camera","pair"]);
const lookback = 25_000;
const panels = new Map();
const starting = new Set();
const graph = {
  sensor: {id:"initial-light", sensor:"light", devices:["B"]},
  mode: ["camera","relay"].includes(query.get("view")) ? query.get("view") : "follow",
  manualBox: ["A","B","both"].includes(query.get("box")) ? query.get("box") : "B",
  view: "sensor", boxes: [], status: null, generation: 0,
};
const clock = new Intl.DateTimeFormat("en-US", {hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false,timeZone:"America/New_York"});

async function get(path, body) {
  const options = body ? {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)} : {};
  const response = await fetch(path,{...options,cache:"no-store"});
  if (!response.ok) throw new Error("Pi camera unavailable");
  return response.json();
}

function cameraCommand(box, mode) {
  return get("/api/camera",{action:"control", device_id:box, owner, mode, seconds:300});
}

function chooseMode(mode) {
  graph.mode = mode;
  syncMode();
}

function feed(box) {
  const element = document.createElement("article");
  element.className = "vision-feed";
  element.style.setProperty("--feed-color", colors[box]);
  element.innerHTML = '<header class="vision-feed-head"><b>Box ' + box +
    '</b><small>USB camera</small></header><div class="vision-frame"><canvas width="480" height="360" hidden role="img" aria-label="Box ' + box +
    ' live camera with detection boxes"></canvas><p>Starting preview…</p></div><div class="vision-footer"><strong>Waiting for Pi frames</strong></div>';
  const item = {
    box, element, canvas:element.querySelector("canvas"), placeholder:element.querySelector(".vision-frame p"),
    footer:element.querySelector(".vision-footer"), detail:element.querySelector("small"), points:[],
    frame:null, ticket:0, latest:null,
  };
  panels.set(box,item);
  return item;
}

function syncMode() {
  const take = graph.status?.take;
  const cameraShot = cameraVisual.has(take?.film_plan?.visual);
  const relayShot = take?.film_plan?.visual === "relay";
  const useCamera = graph.mode === "camera" || (graph.mode === "follow" && cameraShot);
  const useRelay = graph.mode === "relay" || (graph.mode === "follow" && relayShot);
  const sources = graph.mode === "follow" && cameraShot ? take.film_plan.devices :
    graph.manualBox === "both" ? ["A","B"] : [graph.manualBox];
  const boxes = useCamera ? sources : [];
  const id = boxes.join("");
  graph.view = useCamera ? "camera" : useRelay ? "relay" : "sensor";
  el("sensor-surface").hidden = useCamera || useRelay;
  el("vision-surface").hidden = !useCamera;
  el("relay-surface").hidden = !useRelay;
  el("follow-shot").setAttribute("aria-pressed",String(graph.mode === "follow"));
  el("show-sensors").setAttribute("aria-pressed",String(graph.mode === "sensor"));
  el("show-camera").setAttribute("aria-pressed",String(graph.mode === "camera"));
  el("show-relay").setAttribute("aria-pressed",String(graph.mode === "relay"));
  if (useRelay) drawRelayGraph();
  el("vision-box").value = boxes.length === 2 ? "both" : (boxes[0] || graph.manualBox);
  el("vision-model").textContent = take?.film_plan?.steps?.some((step) => step.mode === "access" || step.kind === "camera_pair") ?
    "YOLO26n person detection · YuNet/SFace access check · on Pi" : "YOLO26n person detection · on Pi";
  if (id === graph.boxes.join("")) return;
  const previous = graph.boxes;
  graph.boxes = boxes;
  graph.generation += 1;
  for (const box of previous) {
    if (!boxes.includes(box) && panels.get(box)?.frame?.owner === owner) cameraCommand(box,"idle").catch(() => {});
  }
  el("vision-feeds").replaceChildren(...boxes.map((box) => (panels.get(box) || feed(box)).element));
  el("vision-layout").dataset.pair = String(boxes.length > 1);
  const legend = boxes.map((box) => [colors[box],"Box " + box + " people"]);
  if (boxes.length === 1) legend.push([colors.face,"Visible faces"]);
  el("vision-legend").replaceChildren(...legend.map(([color,label]) => {
    const item = document.createElement("span");
    item.style.setProperty("--legend-color",color);
    item.textContent = label;
    return item;
  }));
  drawVisionChart();
}

function canvasFrame(panel, frame, picture) {
  const ctx = panel.canvas.getContext("2d");
  ctx.drawImage(picture,0,0,480,360);
  ctx.font = "bold 15px Segoe UI, sans-serif";
  ctx.lineWidth = 3;
  for (const [x,y,x2,y2] of frame.person_boxes) {
    const labelY = Math.max(2,y - 21);
    const shade = colors[panel.box];
    ctx.strokeStyle = shade;
    ctx.strokeRect(x,y,x2 - x,y2 - y);
    ctx.fillStyle = shade;
    ctx.fillRect(x,labelY,57,20);
    ctx.fillStyle = "#102019";
    ctx.fillText("Person",x + 5,labelY + 15);
  }
  ctx.lineWidth = 2.5;
  ctx.strokeStyle = colors.face;
  for (const [x,y,w,h] of frame.face_boxes) ctx.strokeRect(x,y,w,h);
  panel.canvas.hidden = false;
  panel.placeholder.hidden = true;
  panel.canvas.dataset.frameId = frame.frame_id;
}

function acceptFrame(panel, frame, picture) {
  canvasFrame(panel,frame,picture);
  const event = frame.event_id && frame.event_id !== panel.lastEvent ? frame.decision : null;
  if (frame.event_id) panel.lastEvent = frame.event_id;
  const point = {time:Date.now(), people:frame.people, faces:frame.faces, event};
  panel.points.push(point);
  panel.latest = point;
  panel.detail.textContent = "Pi inference " + Math.round(frame.inference_ms) + " ms";
  panel.footer.dataset.tone = frame.decision;
  const words = {authorized:"Access authorized", unauthorized:"Access denied", checking:"Checking face…",
                 face_needed:"Face needed", waiting:"Waiting for a person",
                 preview:frame.people ? (frame.people === 1 ? "1 person detected" : frame.people + " people detected") : "No person detected"};
  panel.footer.querySelector("strong").textContent = words[frame.decision] || "Live detection";
  drawVisionChart();
}

function missing(panel, label) {
  panel.ticket += 1;
  panel.latest = null;
  if (panel.points.length && panel.points.at(-1).people !== null) {
    panel.points.push({time:Date.now(),people:null,faces:null});
  }
  panel.canvas.hidden = true;
  panel.placeholder.hidden = false;
  panel.placeholder.textContent = label;
  panel.footer.querySelector("strong").textContent = label;
  panel.footer.dataset.tone = "";
  panel.detail.textContent = "USB camera";
}

async function updateCamera(box, generation) {
  const panel = panels.get(box);
  const device = graph.status?.devices.find((item) => item.id === box);
  if (device?.connection === "blocked" || device?.connection === "decommissioned") {
    missing(panel,device.connection === "blocked" ? "Central feed paused · Pi runs locally" : "Box is decommissioned");
    return;
  }
  try {
    const frame = await get("/api/camera?box=" + box);
    if (generation !== graph.generation) return;
    const previous = panel.frame;
    panel.frame = frame;
    if (!frame.jpeg) {
      const ready = frame.status === "frame_read_confirmed";
      const inactive = !active.has(graph.status?.take?.state);
      if (ready && inactive && frame.mode === "idle" && !starting.has(box)) {
        starting.add(box);
        cameraCommand(box,"preview").catch(() => {}).finally(() => {
          setTimeout(() => starting.delete(box),1800);
        });
      }
      const text = !ready ? "Waiting for Pi camera" : !inactive ? "Waiting for the shot" : "Waiting for live preview";
      missing(panel,text);
      return;
    }
    if (previous?.frame_id === frame.frame_id && previous?.owner === frame.owner) return;
    const picture = new Image();
    const ticket = ++panel.ticket;
    picture.onload = () => {
      if (generation === graph.generation && ticket === panel.ticket) acceptFrame(panel,frame,picture);
    };
    picture.src = "data:image/jpeg;base64," + frame.jpeg;
  } catch {
    if (generation === graph.generation) missing(panel,"Waiting for Pi connection");
  }
}

function drawVisionChart() {
  if (graph.view !== "camera") return;
  const canvas = el("vision-chart");
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const scale = Math.min(devicePixelRatio || 1,2);
  const nativeWidth = Math.round(width * scale);
  const nativeHeight = Math.round(height * scale);
  if (canvas.width !== nativeWidth || canvas.height !== nativeHeight) {
    canvas.width = nativeWidth;
    canvas.height = nativeHeight;
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(scale,0,0,scale,0,0);
  ctx.clearRect(0,0,width,height);
  const now = Date.now();
  const earliest = now - lookback;
  const live = graph.boxes.map((box) => panels.get(box));
  const single = live.length === 1;
  const series = live.map((panel) => {
    panel.points = panel.points.filter((point) => point.time >= earliest - 1000);
    return {panel, color:colors[panel.box], key:"people"};
  });
  if (single) series.push({panel:live[0], color:colors.face, key:"faces"});
  const sampleValues = series.flatMap(({panel,key}) => panel.points.map((point) => point[key]).filter(Number.isFinite));
  const top = Math.max(2,...sampleValues);
  const box = {left:29, right:width - 16, top:13, bottom:height - 27};
  const x = (time) => Math.max(box.left,box.right - (now - time) / lookback * (box.right - box.left));
  const y = (count) => box.bottom - count / top * (box.bottom - box.top);
  const gridStep = Math.max(1,Math.ceil(top / 4));
  ctx.font = Math.max(12,Math.min(17,width / 27)) + "px Segoe UI, sans-serif";
  ctx.lineWidth = 1;
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  ctx.fillStyle = "#b7c9be";
  for (let tick = 0; tick <= top; tick += gridStep) {
    ctx.strokeStyle = "#385044";
    ctx.beginPath();
    ctx.moveTo(box.left,y(tick));
    ctx.lineTo(box.right,y(tick));
    ctx.stroke();
    ctx.fillText(tick,box.left - 8,y(tick));
  }
  ctx.textAlign = "center";
  for (const ago of [25,20,15,10,5,0]) {
    ctx.fillText(ago ? "−" + ago + "s" : "Now",x(now - ago*1000),height - 8);
  }
  for (const {panel,color,key} of series) {
    ctx.lineWidth = key === "faces" ? 2 : 3;
    ctx.setLineDash(key === "faces" ? [5,6] : []);
    ctx.strokeStyle = color;
    ctx.beginPath();
    let previous = null;
    for (const point of panel.points) {
      const count = point[key];
      if (!Number.isFinite(count)) {
        previous = null;
        continue;
      }
      if (previous !== null) {
        ctx.lineTo(x(point.time),y(previous));
        ctx.lineTo(x(point.time),y(count));
      } else {
        ctx.moveTo(x(point.time),y(count));
      }
      previous = count;
    }
    ctx.stroke();
    ctx.setLineDash([]);
    if (panel.latest) {
      ctx.beginPath();
      ctx.fillStyle = color;
      ctx.arc(x(panel.latest.time),y(panel.latest[key]),4,0,Math.PI * 2);
      ctx.fill();
    }
    if (key === "people") {
      for (const point of panel.points.filter((item) => item.event)) {
        ctx.fillStyle = point.event === "authorized" ? "#8df7b0" : "#ff998e";
        ctx.fillRect(x(point.time) - 3,y(point.people) - 13,6,9);
      }
    }
  }
  const counts = live.map((panel) => panel.latest?.people ?? "—");
  el("vision-current").textContent = counts.length > 1 ? counts.join(" / ") : (counts[0] ?? "—");
}

function renderVisionEvent() {
  const section = el("vision-event");
  const take = graph.status?.take;
  const started = take?.recording_started_at ? Date.parse(take.recording_started_at) : null;
  const expected = cameraVisual.has(take?.film_plan?.visual) && graph.mode === "follow";
  const threshold = expected ? started : Date.now() - 120_000;
  const events = graph.status?.events || [];
  const event = threshold && events.find((item) =>
    ["camera_access_authorized","camera_access_unauthorized","camera_cross_box_incident"].includes(item.kind) &&
    Date.parse(item.ts) >= threshold && (item.device_id === "OPS" || graph.boxes.includes(item.device_id)));
  section.hidden = graph.view !== "camera" || !event;
  if (!event) return;
  const paired = event.kind === "camera_cross_box_incident";
  const denied = event.kind === "camera_access_unauthorized";
  section.dataset.kind = denied ? "denied" : "";
  el("vision-event-title").textContent = paired ? "Access events linked · " + event.details.box_order.join(" → ") :
    "Box " + event.device_id + " · " + (denied ? "Access denied" : "Access authorized");
  el("vision-event-detail").textContent = paired ?
    "Event order " + event.details.event_times.map((time) => clock.format(new Date(time))).join(" → ") +
    " · " + (event.details.arrival_reversed ? "received in reverse order" : "received in event order") :
    "Pi event " + clock.format(new Date(event.ts)) + " · Central receipt " + clock.format(new Date(event.received_at));
}

function drawRelayGraph() {
  if (graph.view !== "relay") return;
  const take = graph.status?.take;
  const receipts = take?.film_plan?.visual === "relay" ? take.film_progress?.relay || [] : [];
  relayChart.plot(el("relay-graph-canvas"),receipts);
  relayChart.renderCards(el("relay-graph-receipts"),receipts);
  el("relay-graph-count").textContent = receipts.length + " / 3 received";
}

async function followFilmingConsole() {
  try {
    graph.status = await get("/api/status");
    const take = graph.status.take;
    const plan = take?.film_plan;
    if (plan?.sensor) {
      const step = plan.steps?.[take.film_progress?.index ?? 0];
      graph.sensor = {
        id: take.shot_id,
        sensor: take.film_progress?.sensor || step?.sensor || plan.sensor,
        devices: [step?.device || plan.devices[0]],
        compare: plan.compare,
      };
    }
    syncMode();
    renderVisionEvent();
    if (graph.view === "sensor") sensorChart.show(graph.sensor,plan?.sensor ? take : null,graph.status.devices);
  } catch {
    // Keep the current display while the console reconnects.
  } finally {
    setTimeout(followFilmingConsole,450);
  }
}

async function cameraFrames() {
  if (!document.hidden && graph.view === "camera") {
    const generation = graph.generation;
    await Promise.all(graph.boxes.map((box) => updateCamera(box,generation)));
    drawVisionChart();
  }
  setTimeout(cameraFrames,250);
}

el("follow-shot").onclick = () => chooseMode("follow");
el("show-sensors").onclick = () => chooseMode("sensor");
el("show-camera").onclick = () => chooseMode("camera");
el("show-relay").onclick = () => chooseMode("relay");
el("vision-box").onchange = (event) => {
  graph.manualBox = event.target.value;
  chooseMode("camera");
};
new ResizeObserver(drawVisionChart).observe(el("vision-chart"));
new ResizeObserver(drawRelayGraph).observe(el("relay-graph-canvas"));
window.addEventListener("pagehide",() => {
  for (const box of graph.boxes) {
    if (panels.get(box)?.frame?.owner !== owner) continue;
    fetch("/api/camera",{method:"POST", headers:{"Content-Type":"application/json"}, keepalive:true,
      body:JSON.stringify({action:"control", device_id:box, owner, mode:"idle", seconds:30})}).catch(() => {});
  }
});
syncMode();
followFilmingConsole();
cameraFrames();
