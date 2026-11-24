/* Landing progress is independent of person gates. All remote prose is text. */
globalThis.LandingWaitUi = (() => {
  const phases = {routing: "라우팅 확인 중", failed: "큐 등록 실패", unacknowledged: "리더 접수 대기",
    queued: "착지 대기", preflight: "심사 중", preview: "미리보기 중", merging: "머지 처리 중",
    deferred: "보류", landed: "착지 확인됨", rejected: "요청 거절", unavailable: "접수 정보 없음",
    unsupported: "접수 정보 미지원", "owner-changed": "큐 소유 실행 변경"};
  let disconnected = false;
  function describe(v, now) {
    if (!v) return null;
    const stale = v.freshness === "stale" || (Number.isFinite(v.review_by) && now >= v.review_by)
      || (v.expected_start && now > v.expected_start.latest);
    const pos = v.position;
    let state = phases[v.state] || "착지 대기";
    if (v.partial) state = "일부 등록 · 확인 필요";
    const unavailable = v.owner_state && !["busy", "idle", "starting", "running"].includes(v.owner_state);
    const suffix = disconnected ? " · 연결 끊김" : unavailable ? " · 소유 세션 중지"
      : stale ? " · 갱신 필요" : "";
    let eta = "예상 미정";
    if (!disconnected && !unavailable && !stale && v.expected_start && v.state === "queued" && !v.partial) {
      const first = Math.max(0, Math.ceil((v.expected_start.earliest - now) / 60));
      const last = Math.max(0, Math.ceil((v.expected_start.latest - now) / 60));
      eta = `처리 시작 예상 ${first}–${last}분`;
    }
    const position = pos ? ` ${pos.index}/${pos.total}${pos.provisional ? "(등록 순)" : ""}` : "";
    const message = String(v.message || "");
    return {summary: `${state}${position} · ${eta}${suffix}`, message,
      warning: !!(stale || unavailable || disconnected || v.partial),
      detail: [message, v.owner && `담당: ${v.owner}`,
        v.owner_state && `담당 세션 상태: ${v.owner_state}`,
        v.issues?.length && `이슈: ${v.issues.join(", ")}`,
        v.tip && `제출 커밋: ${v.tip}`,
        v.target && `통합 대상: ${v.target}`,
        v.pr_url && `PR: ${v.pr_url}`,
        Number.isFinite(v.registered_at) && `큐 등록: ${new Date(v.registered_at * 1000).toLocaleString()}`,
        Number.isFinite(v.updated_at) && `응답 갱신: ${new Date(v.updated_at * 1000).toLocaleString()}`,
        Number.isFinite(v.review_by) && `재확인 예정: ${new Date(v.review_by * 1000).toLocaleString()}`,
        "예상 시간은 처리 시작까지이며, 머지 완료 시각은 별도입니다.",
      ].filter(Boolean).join("\n")};
  }
  function header() {
    const name = typeof currentName === "undefined" ? null : currentName;
    const cache = typeof cflow2RailCache === "object" ? cflow2RailCache : {};
    const v = name && cache[name]?.landing_wait;
    const skew = typeof railClockSkew === "number" && Number.isFinite(railClockSkew) ? railClockSkew : 0;
    const d = describe(v, Date.now() / 1000 - skew);
    const sig = JSON.stringify([name, d]);
    for (const id of ["term-landing", "mobile-landing"]) {
      const box = document.getElementById(id);
      if (!box) continue;
      if (box.dataset.sig === sig) continue;
      if (box.dataset.session !== name) box.open = false;
      box.dataset.session = name || "";
      box.dataset.sig = sig;
      box.classList.toggle("hidden", !d);
      box.classList.toggle("landing-warning", !!d?.warning);
      const summary = box.querySelector("summary");
      const detail = box.querySelector("pre");
      if (summary) summary.textContent = d ? `${d.summary} · ${d.message.slice(0, 80)}` : "";
      if (detail) detail.textContent = d?.detail || "";
    }
    syncOpenRow();
  }
  /* The header bar grows while this detail is open (claunch-pens8): the
     `landing-open` class on #term-header is the one switch the stylesheet
     (style.css, the open-state rules), the header's wrap and the width fitter
     (toolbar.js) read. Set from the disclosure's own state so a person's
     click -- not the poll -- decides when the bar grows, and only for the
     session screen's bar: a canvas tile's copy has no ids and keeps its
     floating panel. */
  function syncOpenRow() {
    if (typeof document === "undefined") return;
    const box = document.getElementById("term-landing");
    const bar = document.getElementById("term-header");
    if (!box || !bar) return;
    bar.classList.toggle("landing-open", box.open && !box.classList.contains("hidden"));
  }
  /* `toggle` does not bubble; a capture listener on the document still sees
     it, and it is the only way to hear a disclosure whose header app.js
     mounts later than this script runs. */
  if (typeof document !== "undefined") {
    document.addEventListener("toggle", (e) => {
      if (e.target && e.target.id === "term-landing") syncOpenRow();
    }, true);
  }
  function connection(ok) { disconnected = !ok; header(); }
  // Recompute expiry and ETA locally. No network request or agent turn.
  if (typeof window !== "undefined") window.setInterval(header, 15000);
  return {describe, header, connection};
})();
