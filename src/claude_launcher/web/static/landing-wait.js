/* Landing progress is independent of person gates. All remote prose is text.

   Where the landing line lives (claunch-y3fxf, claunch-y3fxf.1, th-e4f8bf):

   - The header keeps ONE button-sized control, on the session screen and on a
     canvas tile alike. It says the short form (`대기 3/7`) and carries the
     whole sentence in `title`.
   - The detail is a ROW under the header, opened by pressing that control and
     closed by pressing it again: `#term-landing-row` on the session screen,
     `#mobile-landing-row` on the phone, and a `.tile-landing-row` inside a
     tile's header copy. Both kinds are drawn by `status-row.js`.
   - The old inline panel (`<pre>` under a `<details>` inside the bar) and the
     `landing-open` second row (claunch-pens8) are gone: the bar does not grow. */
globalThis.LandingWaitUi = (() => {
  const phases = {routing: "라우팅 확인 중", failed: "큐 등록 실패", unacknowledged: "리더 접수 대기",
    queued: "착지 대기", preflight: "심사 중", preview: "미리보기 중", merging: "머지 처리 중",
    deferred: "보류", landed: "착지 확인됨", rejected: "요청 거절", unavailable: "접수 정보 없음",
    unsupported: "접수 정보 미지원", "owner-changed": "큐 소유 실행 변경"};
  /* The button's words: a short phase and the position. A tile is as narrow as
     a window and the screen's sentence pushed the toolbar buttons aside
     (claunch-y3fxf); the two surfaces now say the same short thing so the
     control reads the same wherever it is drawn. */
  const shortPhases = {routing: "라우팅", failed: "실패", unacknowledged: "접수 대기",
    queued: "대기", preflight: "심사", preview: "미리보기", merging: "머지",
    deferred: "보류", landed: "착지", rejected: "거절", unavailable: "정보 없음",
    unsupported: "미지원", "owner-changed": "소유 변경", partial: "부분 등록"};
  /* The row a copy's detail stands in. The session screen and the phone name
     theirs; a canvas tile has no id-bearing row, so one is made inside the
     tile's own header host the first time it is needed. */
  const SCREEN_ROWS = {"term-landing": "term-landing-row", "mobile-landing": "mobile-landing-row"};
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
    const label = `${shortPhases[v.partial ? "partial" : v.state] || "착지"}`
      + (pos ? ` ${pos.index}/${pos.total}` : "");
    return {summary: `${state}${position} · ${eta}${suffix}`, label, message,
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
  function isTileBox(el) {
    return !!(el && el.dataset && !el.id && el.dataset.sh === "term-landing");
  }
  function tileMounts() {
    if (typeof SessionHeader === "undefined" || !SessionHeader) return [];
    const mounts = SessionHeader.mounts;
    /* `primed` is the session screen's own copy: it keeps the ids and is
       already filled above. Only the anonymised copies are left. */
    return Array.isArray(mounts) ? mounts.filter((m) => m && !m.primed && m.find) : [];
  }
  function headerHostOf(box) {
    let el = box;
    while (el) {
      if (el.classList && el.classList.contains("canvas-tile-head")) return el;
      el = el.parentElement || null;
    }
    return null;
  }
  function rowFor(box) {
    const screen = SCREEN_ROWS[box.id];
    if (screen) return document.getElementById(screen);
    const host = headerHostOf(box);
    if (!host) return null;
    let row = host.querySelector(".tile-landing-row");
    if (!row) {
      row = document.createElement("div");
      row.className = "status-line tile-landing-row hidden";
      host.appendChild(row);
    }
    return row;
  }
  function showRow(box, d) {
    const row = rowFor(box);
    if (!row) return;
    if (!globalThis.StatusRow) return;
    if (!d || !box.open || box.classList.contains("hidden")) {
      globalThis.StatusRow.hide(row);
      return;
    }
    /* The whole sentence leads: the compact button dropped it, and a touch
       device has no hover for the `title` (th-08f517). The message follows it
       on the same line; the rest of the detail stays in `title`. */
    StatusRow.apply(row, {
      kind: "landing",
      tone: d.warning ? "warn" : "neutral",
      text: d.message ? `${d.summary} · ${d.message}` : d.summary,
      title: `${d.summary}\n${d.detail}`,
      dismiss: "none",
    });
  }
  /* Paint one copy: the button's label and title, then the row its `open`
     state selects. The element is found by its owner, never here. */
  function paint(box, d) {
    box.classList.toggle("hidden", !d);
    box.classList.toggle("landing-warning", !!d?.warning);
    const summary = box.querySelector("summary");
    if (summary) {
      summary.textContent = d ? d.label : "";
      if (d) summary.setAttribute("title", d.summary); else summary.removeAttribute("title");
    }
    if (!d) box.open = false;
    showRow(box, d);
  }
  function header() {
    const name = typeof currentName === "undefined" ? null : currentName;
    const cache = typeof cflow2RailCache === "object" ? cflow2RailCache : {};
    const skew = typeof railClockSkew === "number" && Number.isFinite(railClockSkew) ? railClockSkew : 0;
    const now = Date.now() / 1000 - skew;
    const d = describe(name && cache[name]?.landing_wait, now);
    const sig = JSON.stringify([name, d]);
    for (const id of ["term-landing", "mobile-landing"]) {
      const box = document.getElementById(id);
      if (!box) continue;
      if (box.dataset.sig === sig) continue;
      if (box.dataset.session !== name) box.open = false;
      box.dataset.session = name || "";
      box.dataset.sig = sig;
      paint(box, d);
    }
    /* Every canvas tile mounts its own copy of the header (canvas-page.js),
       and that copy carries `data-sh` names instead of ids
       (session-header.js) -- so the id lookups above never reach it. The copy
       belongs to the tile's session, not to the selected one: the tile's node
       carries `data-session` (canvas-page.js:addTile), and the walk below
       climbs from the copy's root to it. */
    for (const m of tileMounts()) {
      const box = m.find("term-landing");
      if (!box) continue;
      const owner = tileSession(m.root, box);
      const t = describe(owner ? cache[owner]?.landing_wait : null, now);
      const row = JSON.stringify([owner, t]);
      if (box.dataset.sig === row) continue;
      if (box.dataset.session !== owner) box.open = false;
      box.dataset.session = owner || "";
      box.dataset.sig = row;
      paint(box, t);
    }
  }
  function tileSession(...roots) {
    for (const start of roots) {
      let el = start;
      while (el) {
        if (el.dataset && el.dataset.session) return el.dataset.session;
        el = el.parentElement || null;
      }
    }
    return null;
  }
  /* `toggle` does not bubble; a capture listener on the document still sees
     it, and it is the only way to hear a disclosure whose header app.js
     mounts later than this script runs. The press is the platform's (the
     native disclosure opens and closes); this listener only mirrors that
     state into the row. */
  if (typeof document !== "undefined") {
    document.addEventListener("toggle", (e) => {
      const box = e.target;
      if (!box || !box.classList || !box.classList.contains("term-landing")) return;
      const name = box.dataset && box.dataset.session ? box.dataset.session : null;
      const cache = typeof cflow2RailCache === "object" ? cflow2RailCache : {};
      const skew = typeof railClockSkew === "number" && Number.isFinite(railClockSkew) ? railClockSkew : 0;
      const now = Date.now() / 1000 - skew;
      /* A tile's copy reads its own session; the screen and phone copies read
         the selected one. */
      const owner = isTileBox(box) ? (name || null) : (typeof currentName === "undefined" ? null : currentName);
      showRow(box, describe(owner ? cache[owner]?.landing_wait : null, now));
    }, true);
    /* A press on a canvas tile's landing control is the tile's own: without
       this it fell through to the tile header's forward path, which set
       location.hash and took the reader off the canvas (th-e4f8bf m-9af756d3).
       The default action is left alone so the native toggle still happens. */
    document.addEventListener("click", (e) => {
      const el = e.target && e.target.closest ? e.target.closest(".term-landing") : null;
      if (!el || !isTileBox(el)) return;
      e.stopPropagation();
    }, true);
  }
  function connection(ok) { disconnected = !ok; header(); }
  // Recompute expiry and ETA locally. No network request or agent turn.
  if (typeof window !== "undefined") window.setInterval(header, 15000);
  return {describe, header, connection};
})();
