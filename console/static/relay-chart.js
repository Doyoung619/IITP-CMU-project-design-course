"use strict";

const relayChart = (() => {
  const colors = {A:"#79d4ff", B:"#8af1ad", host:"#f6dc9e"};
  const plan = [{box:"A",pulses:1},{box:"B",pulses:2},{box:"A",pulses:1}];

  function plot(canvas, receipts, language = "en") {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!width || !height) return;
    const scale = Math.min(devicePixelRatio || 1,2);
    const pixelW = Math.round(width * scale);
    const pixelH = Math.round(height * scale);
    if (canvas.width !== pixelW || canvas.height !== pixelH) {
      canvas.width = pixelW;
      canvas.height = pixelH;
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(scale,0,0,scale,0,0);
    ctx.clearRect(0,0,width,height);
    const left = Math.min(105,Math.max(width * .20,61));
    const right = width - 23;
    const timeLimit = Math.max(6_000,Math.ceil((receipts.at(-1)?.elapsed_ms || 0) / 2_000) * 2_000 + 500);
    const x = (ms) => left + (ms / timeLimit) * (right - left);
    const tracks = {A:height * .23, host:height * .46, B:height * .68};
    const tickStep = timeLimit <= 8_000 ? 2000 : 4000;
    const baseFont = Math.max(12,Math.min(18,width / 68));
    ctx.font = "600 " + baseFont + 'px "Segoe UI", "Malgun Gothic", sans-serif';
    ctx.textBaseline = "middle";
    ctx.textAlign = "right";
    for (const [lane,y] of Object.entries(tracks)) {
      ctx.fillStyle = colors[lane];
      const label = lane === "host" ? (language === "ko" ? "노트북" : "Laptop") :
        (language === "ko" ? "상자 " + lane : "Box " + lane);
      ctx.fillText(label,left - 12,y);
      ctx.strokeStyle = "#3e5a4d";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(left,y);
      ctx.lineTo(right,y);
      ctx.stroke();
    }
    ctx.textAlign = "center";
    for (let ms = 0; ms <= timeLimit; ms += tickStep) {
      ctx.fillStyle = "#abbfb3";
      ctx.fillText(ms / 1000 + "s",x(ms),height * .88);
    }
    let prior = null;
    for (const item of receipts.filter((entry) => Number.isFinite(entry.sent_ms) && Number.isFinite(entry.accepted_ms))) {
      const targetY = tracks[item.box];
      const color = colors[item.box];
      if (prior && item.upstream_record_id === prior.record_id) {
        ctx.strokeStyle = "#c6b782";
        ctx.lineWidth = 1.5;
        ctx.setLineDash([5,5]);
        ctx.beginPath();
        ctx.moveTo(x(prior.elapsed_ms),tracks.host);
        ctx.lineTo(x(item.sent_ms),tracks.host);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.strokeStyle = color;
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.moveTo(x(item.sent_ms),tracks.host);
      ctx.lineTo(x(item.accepted_ms),targetY);
      ctx.lineTo(x(item.elapsed_ms),tracks.host);
      ctx.stroke();
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(x(item.accepted_ms),targetY,5,0,2*Math.PI);
      ctx.fill();
      ctx.fillStyle = colors.host;
      ctx.beginPath();
      ctx.arc(x(item.elapsed_ms),tracks.host,4.5,0,2*Math.PI);
      ctx.fill();
      ctx.fillStyle = color;
      ctx.fillText("●".repeat(item.pulses),x(item.accepted_ms),targetY - 19);
      prior = item;
    }
    canvas.dataset.receipts = String(receipts.length);
  }

  function renderCards(target, receipts, language = "en") {
    const ko = language === "ko";
    const key = receipts.map((item) => item.record_id).join("/");
    if (target.dataset.key === key) return;
    target.dataset.key = key;
    target.replaceChildren(...plan.map((part,index) => {
      const receipt = receipts[index];
      const element = document.createElement("article");
      element.className = "relay-receipt";
      element.dataset.received = String(Boolean(receipt));
      element.style.setProperty("--hop-color",colors[part.box]);
      const name = document.createElement("b");
      name.textContent = (ko ? "상자 " : "Box ") + part.box + " · " + (ko ? "삐".repeat(part.pulses) : "●".repeat(part.pulses));
      const detail = document.createElement("small");
      detail.textContent = receipt ?
        (ko ? "중앙 수신 " : "Central receipt ") + receipt.ack_ms + " ms · " + receipt.record_id.slice(0,8) :
        (ko ? "응답 대기" : "Waiting for reply");
      element.append(name,detail);
      return element;
    }));
  }

  return {plot, renderCards};
})();
