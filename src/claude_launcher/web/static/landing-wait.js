/* Landing progress is independent of person gates. All remote prose is text. */
globalThis.LandingWaitUi = (() => {
  const phases = {routing: "라우팅 확인 중", failed: "큐 등록 실패", unacknowledged: "리더 접수 대기",
    queued: "착지 대기", preflight: "심사 중", preview: "미리보기 중", merging: "머지 처리 중",
    deferred: "보류", landed: "착지 확인됨", rejected: "요청 거절", unavailable: "접수 정보 없음",
    unsupported: "접수 정보 미지원", "owner-changed": "큐 소유 실행 변경"};
  /* A canvas tile's header has no room for the screen's sentence: the tile is
     as narrow as a window and the line used to push the toolbar buttons aside
     (claunch-y3fxf). The tile draws this short form inside a fixed-size
     control instead, and the whole summary lives in the tile's expand view
     (the <pre> panel) and in the control's `title`. */
  const shortPhases = {routing: "라우팅", failed: "실패", unacknowledged: "접수 대기",
    queued: "대기", preflight: "심사", preview: "미리보기", merging: "머지",
    deferred: "보류", landed: "착지", rejected: "거절", unavailable: "정보 없음",
    unsupported: "미지원", "owner-changed": "소유 변경", partial: "부분 등록"};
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
    /* The tile's compact form: a short state word and, when the position is
       known, " N/M". No message text -- a tile is not wide enough for prose
       and the message is one click away in the panel. */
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
  /* Write one landing line into one <details>. The same call serves the
     session screen's copies (ids) and a canvas tile's copy (data-sh): the
     element is found by its owner, never here. `open` is the caller's -- a
     screen copy collapses when the selected session changes; a tile's copy
     is its own tile's and nothing has to be reset for it. `compact` picks the
     tile's fixed-size form (`d.label`) over the screen's full sentence
     (claunch-y3fxf). */
  function paint(box, d, compact) {
    box.classList.toggle("hidden", !d);
    box.classList.toggle("landing-warning", !!d?.warning);
    const summary = box.querySelector("summary");
    const detail = box.querySelector("pre");
    if (summary) {
      summary.textContent = d ? (compact ? d.label : `${d.summary} · ${d.message.slice(0, 80)}`) : "";
      /* The truncated control still answers a hover with the whole summary,
         and the panel below carries the rest. */
      if (compact && summary.setAttribute) summary.setAttribute("title", d?.summary || "");
    }
    /* The tile's control carries only the short label, so the panel has to
       carry the whole line the screen copy still shows inline: the state
       sentence (ETA, `갱신 필요` / `소유 세션 중지` / `연결 끊김`) above the
       message and the rest (claunch-y3fxf rework, th-08f517). `title` keeps
       it for a hover, but a touch device has none. */
    if (detail) detail.textContent = d ? (compact ? `${d.summary}\n${d.detail}` : d.detail) : "";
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
       climbs from the copy's root to it. The line is the same one and it is
       read the same way; what the tile keeps is its floating panel for the
       detail, so no `landing-open` row is set here (`syncOpenRow` is the
       screen's bar). A page without SessionHeader (a reduced harness) has no
       tiles to fill. */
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
      paint(box, t, true);
      if (box.open) placeTilePanel(box);
    }
    syncOpenRow();
  }
  /* A tile's header copy sits inside `.float-win`, and that window clips
     (`overflow: hidden`, style.css): its landing detail would be cut off at
     the window's edge, which on a 380px tile is most of it. The panel is
     therefore fixed to the viewport for tile copies (style.css,
     `.canvas-tile-head .term-landing pre`) and clamped into the viewport
     here -- above the summary when there is no room below. Fixed ignores an
     ancestor's overflow, and nothing on the canvas is transformed. */
  function placeTilePanel(box) {
    if (typeof window === "undefined" || !window) return;
    const pre = box.querySelector("pre");
    const summary = box.querySelector("summary");
    if (!pre || !summary || !pre.style || typeof pre.getBoundingClientRect !== "function") return;
    const s = summary.getBoundingClientRect();
    const p = pre.getBoundingClientRect();
    const pad = 8, gap = 6;
    let top = s.bottom + gap;
    if (top + p.height > window.innerHeight - pad) top = s.top - p.height - gap;
    top = Math.min(Math.max(pad, top), Math.max(pad, window.innerHeight - p.height - pad));
    const left = Math.min(Math.max(pad, s.left), Math.max(pad, window.innerWidth - p.width - pad));
    pre.style.left = Math.round(left) + "px";
    pre.style.top = Math.round(top) + "px";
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
     mounts later than this script runs. A tile's copy opens its detail the
     same way and needs its panel placed (placeTilePanel); a panel left open
     while its tile is dragged would float over the wrong tile, so a press
     anywhere outside it closes it. */
  if (typeof document !== "undefined") {
    document.addEventListener("toggle", (e) => {
      if (!e.target) return;
      if (e.target.id === "term-landing") syncOpenRow();
      else if (isTileBox(e.target) && e.target.open) placeTilePanel(e.target);
    }, true);
    document.addEventListener("pointerdown", (e) => {
      for (const m of tileMounts()) {
        const box = m.find("term-landing");
        if (!box || !box.open || !isTileBox(box)) continue;
        if (box.contains && box.contains(e.target)) continue;
        box.open = false;
      }
    }, true);
    /* The panel is sized against the viewport, so a window resize can leave it
       outside: the poll's signature compare would skip it (the line's text did
       not change), so the placement runs here instead. */
    document.defaultView?.addEventListener?.("resize", () => {
      for (const m of tileMounts()) {
        const box = m.find("term-landing");
        if (box && box.open && isTileBox(box)) placeTilePanel(box);
      }
    });
  }
  function connection(ok) { disconnected = !ok; header(); }
  // Recompute expiry and ETA locally. No network request or agent turn.
  if (typeof window !== "undefined") window.setInterval(header, 15000);
  return {describe, header, connection};
})();
