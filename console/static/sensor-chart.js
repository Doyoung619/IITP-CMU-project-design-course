"use strict";

const sensorChart = (() => {
  const element = (id) => document.getElementById(id);
  const panel = element("sensor-trace");
  const canvas = element("trace-chart");
  const preview = element("graph-preview");
  const standalone = document.body.classList.contains("graph-page");
  const horizon = 45;
  const metrics = {
    light: {name: "Light", unit: "raw units", floor: 8, group: "light", color: "#6bd2ff"},
    tempC: {name: "Temperature", unit: "°C", floor: 0.6, group: "temperature_humidity", color: "#ff9b75"},
    humidity: {name: "Relative humidity", unit: "% RH", floor: 3, group: "temperature_humidity", color: "#65e3bc"},
    motion: {name: "PIR motion", unit: "0 / 1", floor: 1, group: "pir", color: "#c4a2ff"},
    imu: {name: "IMU acceleration", unit: "raw units", floor: 0.8, group: "imu", color: "#ffe27b"},
  };
  const colors = {normal: "#91e6b8", warning: "#ffc97d", alarm: "#ff9186"};
  let selected = null;
  let demo = null;
  let connection = null;
  let trace = null;
  let fetching = false;

  function actualValue(values, sensor, baseline) {
    if (sensor === "motion") return typeof values.motion === "boolean" ? Number(values.motion) : null;
    if (sensor === "imu") {
      const axes = [values.ax, values.ay, values.az];
      if (!axes.every(Number.isFinite)) return null;
      const reference = Array.isArray(baseline) ? baseline : [0, 0, 0];
      return Math.hypot(...axes.map((value, index) => value - reference[index]));
    }
    const value = values[sensor];
    return Number.isFinite(value) ? value : null;
  }

  function displayNumber(value) {
    return Number.isFinite(value) ? value.toLocaleString("en-US", {maximumFractionDigits: 2}) : "—";
  }

  function guides(sensor, data) {
    if (!data || data.phase !== "armed") return [];
    const lines = [];
    const center = sensor === "imu" ? 0 : data.baseline;
    if (!Number.isFinite(center)) return lines;
    if (sensor !== "motion") lines.push({value: center, color: "#9baea2", name: "Baseline"});
    for (const [key, name] of [["warning", "Warning"], ["alarm", "Alarm"]]) {
      const threshold = data[key];
      if (!Number.isFinite(threshold)) continue;
      lines.push({value: center + threshold, color: colors[key], name});
      if (sensor === "light" && center >= threshold) {
        lines.push({value: center - threshold, color: colors[key], name});
      }
    }
    return lines;
  }

  function startCanvas() {
    const scale = Math.min(window.devicePixelRatio || 1, 3);
    const width = Math.round(canvas.clientWidth);
    const height = Math.round(canvas.clientHeight);
    if (!width || !height) return null;
    if (canvas.width !== Math.round(width * scale) || canvas.height !== Math.round(height * scale)) {
      canvas.width = Math.round(width * scale);
      canvas.height = Math.round(height * scale);
    }
    const context = canvas.getContext("2d");
    context.setTransform(scale, 0, 0, scale, 0, 0);
    context.lineWidth = 1;
    context.setLineDash([]);
    context.clearRect(0, 0, width, height);
    return {context, width, height};
  }

  function plot({context, width, height}, points, guide, sensor, markers, compare) {
    const fontSize = standalone ? Math.max(14, Math.min(22, Math.round(width / 65))) : 12;
    const traceColor = metrics[sensor].color;
    context.font = `${fontSize}px "Segoe UI", sans-serif`;
    const latest = points.at(-1);
    if (!latest) {
      context.fillStyle = "#b3c5b8";
      context.textAlign = "center";
      context.fillText("Waiting for live sensor readings", width / 2, height / 2);
      return;
    }
    const values = [...points.map((item) => item.value), ...guide.map((item) => item.value)];
    const floor = metrics[sensor].floor;
    const bottom = sensor === "motion" ? -0.12 : Math.min(...values) - floor * 0.3;
    const top = sensor === "motion" ? 1.15 : Math.max(Math.max(...values) + floor * 0.3, bottom + floor);
    const rect = {left: fontSize * 3.6, right: width - fontSize, top: fontSize, bottom: height - fontSize * 1.9};
    const x = (time) => rect.right + (time - latest.t) * (rect.right - rect.left) / horizon;
    const y = (value) => rect.bottom - (value - bottom) * (rect.bottom - rect.top) / (top - bottom);
    const tickCount = standalone && height > 330 ? 6 : 4;
    const ticks = sensor === "motion" ? [0, 1] :
      Array.from({length: tickCount}, (_, i) => bottom + (top - bottom) * i / (tickCount - 1));
    context.textAlign = "right";
    for (const tick of ticks) {
      const screenY = y(tick);
      context.strokeStyle = "#33473c";
      context.beginPath();
      context.moveTo(rect.left, screenY);
      context.lineTo(rect.right, screenY);
      context.stroke();
      context.fillStyle = "#bdcabe";
      const decimals = sensor === "light" || sensor === "motion" || sensor === "humidity" ? 0 : 1;
      context.fillText(tick.toFixed(decimals), rect.left - 8, screenY + fontSize / 3);
    }
    context.fillStyle = "#bdcabe";
    for (const age of [45, 30, 15, 0]) {
      context.textAlign = age === 45 ? "left" : age === 0 ? "right" : "center";
      context.fillText(age ? `−${age}s` : "Latest", x(latest.t - age), height - fontSize / 3);
    }
    context.save();
    context.beginPath();
    context.rect(rect.left, 0, rect.right - rect.left + 2, rect.bottom + 4);
    context.clip();
    for (const line of guide) {
      context.strokeStyle = line.color;
      context.setLineDash([4, 4]);
      context.beginPath();
      context.moveTo(rect.left, y(line.value));
      context.lineTo(rect.right, y(line.value));
      context.stroke();
      context.fillStyle = line.color;
      context.textAlign = "left";
      context.fillText(line.name, rect.left + 4, Math.max(10, y(line.value) - 3));
    }
    context.setLineDash([]);
    for (const marker of markers) {
      if (!Number.isFinite(marker.t)) continue;
      context.strokeStyle = colors[marker.level] || colors.normal;
      context.beginPath();
      context.moveTo(x(marker.t), rect.top);
      context.lineTo(x(marker.t), rect.bottom);
      context.stroke();
    }
    const lineWidth = standalone ? 3 : 2;
    lineThrough(context, points, x, y, compare ? `${traceColor}80` : traceColor, sensor === "motion",
      compare ? lineWidth * 0.7 : lineWidth, compare);
    if (compare) {
      const smoothed = points.slice(2).map((point, index) => {
        const values = points.slice(index, index + 3).map((item) => item.value).sort((a, b) => a - b);
        return {...point, value: values[1]};
      });
      lineThrough(context, smoothed, x, y, traceColor, false, lineWidth);
    }
    context.fillStyle = traceColor;
    context.beginPath();
    context.arc(x(latest.t), y(latest.value), standalone ? 4.2 : 3.1, 0, Math.PI * 2);
    context.fill();
    context.restore();
  }

  function lineThrough(context, points, x, y, color, stepped, width, dashed = false) {
    context.strokeStyle = color;
    context.lineWidth = width;
    context.setLineDash(dashed ? [5, 4] : []);
    context.lineCap = "round";
    context.lineJoin = "round";
    context.beginPath();
    let previous = null;
    for (const point of points) {
      if (!previous || point.t - previous.t > 3.5) {
        context.moveTo(x(point.t), y(point.value));
      } else {
        if (stepped) context.lineTo(x(point.t), y(previous.value));
        context.lineTo(x(point.t), y(point.value));
      }
      previous = point;
    }
    context.stroke();
    context.setLineDash([]);
  }

  function draw() {
    if (!selected || panel.hidden || (preview && !preview.open)) return;
    const metric = metrics[selected.sensor];
    const baseline = demo?.baseline;
    const points = (trace?.points || []).filter((point) =>
      !point.fault_targets.includes(metric.group) && !point.fault_targets.includes("serial"),
    ).map((point) => ({t: point.t, value: actualValue(point.values, selected.sensor, baseline)}))
      .filter((point) => point.value !== null);
    const latest = points.at(-1);
    const recent = latest ? points.filter((item) => item.t >= latest.t - horizon) : [];
    panel.dataset.sensor = selected.sensor;
    panel.style.setProperty("--sensor-color", metric.color);
    element("trace-name").textContent = `Box ${selected.device} · ${metric.name}`;
    element("trace-value").textContent = displayNumber(latest?.value);
    element("trace-unit").textContent = metric.unit;
    const levels = {normal: "Normal · green", warning: "Warning · yellow", alarm: "Alarm · red"};
    const state = element("trace-state");
    const stopped = ["blocked", "stale", "decommissioned"].includes(connection);
    const label = stopped ? "Data paused" : !latest ? "Waiting for readings" :
      demo?.phase === "calibrating" ? `Measuring baseline ${demo.baseline_frames}/${demo.baseline_target}` :
      levels[demo?.level] || "Live sensor readings";
    state.textContent = label;
    state.dataset.level = stopped || demo?.phase === "calibrating" ? "" : demo?.level ?? "";
    element("trace-baseline").textContent = demo?.phase === "armed" ?
      (selected.sensor === "imu" ? "Relative to the resting position" : `Baseline: ${displayNumber(baseline)} ${metric.unit}`) :
      "";
    const driver = demo?.driver;
    element("trace-driver").textContent = stopped ? "Showing the last received readings" : selected.compare && demo?.phase === "armed" ?
      `Immediate reactions: ${demo.raw_hits} · Three-sample filter: ${demo.filtered_hits}` :
      driver?.result === "gpio_command_accepted" && driver.pulses ?
      `${driver.pulses} buzzer ${driver.pulses === 1 ? "pulse" : "pulses"}` : "";
    const measure = selected.sensor === "imu" ? (Array.isArray(baseline) ? "Acceleration change" : "Acceleration magnitude") : metric.name;
    element("trace-caption").textContent = `${measure} (${metric.unit}) · Last ${horizon} seconds` +
      (selected.compare ? " · Dashed: raw / solid: three-sample median" : "");
    const drawing = startCanvas();
    if (!drawing) return;
    const markers = (trace?.markers || []).filter((marker) => demo?.command_id && marker.demo_id === demo.command_id);
    plot(drawing, recent, guides(selected.sensor, demo), selected.sensor, markers, selected.compare);
  }

  async function update() {
    if (!selected || fetching || document.hidden || (preview && !preview.open)) return;
    const requested = selected.device;
    fetching = true;
    try {
      const response = await fetch(`/api/sensor-trace?device=${encodeURIComponent(requested)}`, {cache: "no-store"});
      if (response.ok && selected?.device === requested) trace = await response.json();
    } catch {
      // The latest received trace stays available during a local network interruption.
    } finally {
      fetching = false;
      draw();
    }
  }

  function show(shot, take, devices) {
    if (!shot?.sensor || !metrics[shot.sensor]) {
      selected = null;
      panel.hidden = true;
      if (preview) preview.hidden = true;
      return;
    }
    const device = devices.find((item) => item.id === shot.devices[0]);
    const key = `${shot.id}/${take?.id || ""}/${shot.sensor}`;
    if (selected?.key !== key) {
      const nextDevice = device?.id || shot.devices[0];
      if (selected?.device !== nextDevice) trace = null;
      selected = {key, device: nextDevice, sensor: shot.sensor, compare: shot.compare};
      pollSoon();
    }
    connection = device?.connection;
    const observed = take?.state === "RECORDING" && device?.sensor_demo?.sensor === shot.sensor ? device.sensor_demo : null;
    demo = observed || take?.film_progress?.sensor_demo || null;
    panel.hidden = false;
    if (preview) preview.hidden = false;
    draw();
  }

  function pollSoon() {
    window.setTimeout(update, 0);
  }

  window.setInterval(update, 800);
  window.addEventListener("resize", draw);
  preview?.addEventListener("toggle", pollSoon);
  return {show};
})();
