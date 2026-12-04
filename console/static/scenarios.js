"use strict";

const status = document.getElementById("coverage-status");
const list = document.getElementById("groups");
const statusWords = {
  verified_pass:"확인 완료", verified_fail:"불일치", blocked:"장비·현장 확인 필요",
  not_started:"검증 대기", verified_partial:"부분 확인", pending:"검증 대기",
};
function safe(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

async function load() {
  try {
    const response = await fetch("/api/scenarios", {cache:"no-store"});
    if (!response.ok) throw new Error("콘솔과 연결할 수 없습니다.");
    const {groups} = await response.json();
    const mapped = groups.filter((group) => group.slots.length).length;
    const checks = groups.reduce((count, group) => count + group.checks.length, 0);
    const done = groups.reduce((count, group) => count + group.verified, 0);
    status.textContent = "배치 " + mapped + "/" + groups.length + "개 · 세부 검증 " + done + "/" + checks + "개";
    list.innerHTML = groups.map((group) => {
      const items = group.slots.map((slot) => {
        const href = slot.mode === "screen" ? "/validation?shot=" : "/?shot=";
        const flag = slot.completed_count ? " · 실행 " + slot.completed_count + "회" : slot.ready ? "" : " · 준비 확인";
        return '<a class="slot-link" href="' + href + encodeURIComponent(slot.id) + '"><span class="slot-id">' +
          safe(slot.id) + "</span>" + safe(slot.title) + "<small>" + safe(flag) + "</small></a>";
      }).join("");
      const subcases = group.checks.map((row) => "<li>" + safe(row.check) + "<small>" +
        safe(row.check_id + " · " + (statusWords[row.status] || row.status)) + "</small></li>").join("");
      return "<details><summary>" + safe(group.id) + " <strong>" + safe(group.title) +
        '</strong><span class="counts">' + group.verified + "/" + group.checks.length + "</span></summary>" +
        '<div class="group-body"><p class="note">' + safe(group.summary) + '</p><div class="row">' +
        items + '</div><ul class="check-list">' + subcases + "</ul></div></details>";
    }).join("");
  } catch (error) {
    status.textContent = error.message;
    status.dataset.error = "true";
  }
}
load();
