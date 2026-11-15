/* The multi-session canvas — `#/canvas?project=<name>` (contract
   `claunch-canvas-view-mode-e6w1s`, 4절 1단계).

   A view mode of its own, beside the session screen: one project's sessions
   laid out as tiles that are moved, sized, raised and closed, kept in named
   presets that survive a reload. It is a page and nothing more — `route()`
   opens it with `open(project)` and leaves it with `stop()`, exactly as it
   does every other page module.

   What it reuses rather than copies:
     FloatPool      the registry, z-order, the box clamp and the budget with
                    its LRU, as a pool of this surface's own (`FloatPool.create`,
                    2.1). A tile is a member whose key is its session; the pool
                    is what decides which tiles hold a slot, and it holds none
                    of the session screen's windows.
     SplitFrame     a tile's head and body: the same frame the split panes sit
                    in, so a tile gets ⤢, A−/A+, × and a grip without drawing
                    any of them.
     railMetaText   the state word the session rail uses for a record
                    (`exit 3`, `hold`, `paused`), so a tile says what the rail
                    says.
     sessionsCache  the list the dashboard already polls. No request of its
                    own: `refresh()` is called after each poll.
     api            the page's request layer, handed over by `create({api})`
                    (contract 0b's spec convention, as `TermView.create`
                    takes its accessors). A batch read goes through it, so it
                    spends the connection budget and a 401 raises the
                    re-login prompt instead of leaving a blank tile
                    (claunch-canvas-implement-lntx1.2).

   What a tile shows in this stage is its session's STATE, not its program
   (4절: 「내용은 상태 표시」). Attaching terminals is stage 3 and the daemon
   route that fills a stopped tile is 3b, so this page opens no socket and
   spends no channel — which is also why it stores a budget it does not yet
   spend on streams: the LRU it applies today decides which TILES hold a slot,
   and stage 3 hands the same slots to the sockets.

   The canvas is one of two surfaces (2.1). While it is on screen it is the
   active one and the pool it owns is active; `stop()` hands that back. */

globalThis.CanvasPage = (() => {
  "use strict";

  // This surface's own pool (contract 2.1: one pool per surface). The session
  // screen keeps the `FloatPool` singleton; a tile registered here is not a
  // member of that one, so it never takes a session window's slot, and this
  // surface being on screen never moves the other surface's `active` flag.
  const pool = FloatPool.create();
  pool.configure({rankOf: (n) => Number(n.style.zIndex) || 0});
  // Where each tile paints now, read off the DOM (claunch-canvas-implement-
  // lntx1.1). `renumber()` sorts the band by this hook; without it every rank
  // is 0, so a renumber would decide the background tiles' order arbitrarily
  // and the ones behind the pressed tile could swap. The session screen sets
  // the same hook on its own pool for the same reason.

  const FORMAT = 1;
  // The layout key: one entry below `${BASE}` per project, as the contract's
  // 1절 table spells it. The selected preset is per tab (sessionStorage), so
  // two tabs can look at two presets of the same project; the last preset
  // this browser used per project rides in the blob and is a new tab's
  // default (2.6 「선택 상태」).
  const LAYOUT = "claunch_canvaslayout:";
  const SELECTED = "claunch_canvaspreset:";
  const BUDGET = pool.BUDGET_DEFAULT;
  const STEP = 26;            // cascade offset for a tile that opens by itself
  const DEFAULT_W = 460;
  const DEFAULT_H = 300;
  // How often one tile may read its session's screen (2.7 「타일당 조회 주기의
  // 하한」, fixed in 3b). A stopped tile is a picture, not a stream: the floor
  // keeps N tiles from becoming N polls a second on a daemon that also pumps
  // every attached terminal, and `refresh()` — which runs after the page's own
  // dashboard poll — is what asks whether a tile is due.
  const SCREEN_EVERY_MS = 5000;
  // How many sessions one request may carry. It is the daemon's own cap for
  // `POST /api/batch` (`BATCH_MAX` in daemon/api.py, and the page's copy in
  // app.js), which is the value 3b settled on for the screen-read route: the
  // transport already answers "how many sessions may one request name", so
  // this is not a second ceiling. `tests/web/canvaspage_check.js` reads both
  // files and fails when the three drift apart.
  const SCREEN_BATCH_MAX = 24;

  let host = null;            // #canvas-view
  let head = null;            // the bar above the board
  let board = null;           // the canvas the tiles are laid on
  let projectTitle = null;
  let presetPick = null;
  let budgetBox = null;
  let addPick = null;
  let countText = null;
  let project = "";           // the project whose sessions this canvas shows
  let active = false;         // is this surface the one on screen
  let presets = [];           // its presets, oldest first
  let presetId = "";          // the one on screen
  let tiles = new Map();      // session -> tile record
  let focused = "";           // the tile a press last raised
  let order = 0;              // a counter, so "used before" survives a reload
  // Repaints write nothing: saving happens on the reader's actions, and a
  // rebuild that saved as it went would write the half-built canvas over the
  // preset it is rebuilding from.
  let quiet = 0;

  /* ---- app.js's hooks ------------------------------------------------

     A static module does not read app.js's functions off a page-wide
     global; it receives them through a spec, the way `TermView.create(spec)`
     takes its accessors (contract 0b). This file is loaded BEFORE app.js, so
     the spec arrives by a call made from app.js's own load, not at load time.

     `api` is the page's request layer: it spends the connection budget
     (`budgeted` in app.js) and turns a 401 into the re-login prompt
     (`relogin()` → `showAuth()`). This page may not build its own `fetch`
     for a daemon read — a request that skips `api` spends no budget and
     answers an expired login with a blank tile (claunch-canvas-implement-
     lntx1.2). With no spec the capture is not read at all; the tiles keep
     their state words, which is what 3b showed before it could read. */
  let hooks = { api: null };
  let warnedNoApi = false;

  function create(spec) {
    const s = spec || {};
    hooks = { api: typeof s.api === "function" ? s.api : null };
    return hooks;
  }

  const doc = () => document;

  function el(tag, cls, text) {
    const n = doc().createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  /* The page's base path. app.js declares `BASE` with a top-level `const`,
     which is a binding in the shared script scope rather than a property of
     window — and this file is loaded BEFORE app.js, so it may not read BASE
     at load time. Called later it is there; the fallback covers a reduced
     harness that slices this module without app.js. */
  function base() {
    try {
      if (typeof BASE === "string") return BASE;
    } catch { /* app.js has not run yet */ }
    return location.pathname.replace(/[^/]*$/, "");
  }

  /* ---------------------------------------------------------------- */
  /* storage                                                            */
  /* ---------------------------------------------------------------- */

  function readBlob() {
    try {
      const raw = localStorage.getItem(LAYOUT + base());
      if (!raw) return { v: FORMAT, projects: {} };
      const data = JSON.parse(raw);
      if (!data || data.v !== FORMAT || typeof data.projects !== "object") {
        return { v: FORMAT, projects: {} };
      }
      return data;
    } catch {
      // A blob that will not parse is not an error to report: the canvas
      // starts empty, the way `loadSessLayouts` starts a session's layout
      // from {} (2.6 「손상」).
      return { v: FORMAT, projects: {} };
    }
  }

  /* Write only this project's own entry, re-reading first: another tab may
     have saved a different project's canvas, or another preset of this one,
     while this tab was working (2.6 「쓰기」). */
  function writeBlob(mutate) {
    const data = readBlob();
    const mine = data.projects[project] || { presets: [], last: "" };
    if (!Array.isArray(mine.presets)) mine.presets = [];
    mutate(mine);
    data.projects[project] = mine;
    try {
      localStorage.setItem(LAYOUT + base(), JSON.stringify(data));
    } catch { /* a full or blocked store leaves the canvas running in memory */ }
  }

  function selectedKey() { return SELECTED + base(); }

  function readSelected() {
    try {
      const raw = sessionStorage.getItem(selectedKey());
      const obj = raw ? JSON.parse(raw) : {};
      return (obj && typeof obj === "object" && obj[project]) || "";
    } catch {
      return "";
    }
  }

  function writeSelected(id) {
    try {
      const raw = sessionStorage.getItem(selectedKey());
      const obj = raw ? JSON.parse(raw) : {};
      obj[project] = id;
      sessionStorage.setItem(selectedKey(), JSON.stringify(obj));
    } catch { /* a blocked sessionStorage only costs this tab's selection */ }
  }

  function newPreset(name) {
    return { id: "p" + Date.now().toString(36) + (order++).toString(36),
             name: name || "캔버스", budget: BUDGET, focus: "", members: [] };
  }

  /* A preset is usable if it has an id and a member list; anything else is
     what a partly written or hand-edited blob looks like. */
  function usable(p) {
    return !!p && typeof p.id === "string" && p.id !== ""
      && Array.isArray(p.members);
  }

  function loadPresets() {
    const data = readBlob();
    const mine = data.projects[project] || { presets: [], last: "" };
    presets = Array.isArray(mine.presets) ? mine.presets.filter(usable) : [];
    if (!presets.length) presets = [newPreset("캔버스 1")];
    const wanted = readSelected() || mine.last || "";
    presetId = presets.some((p) => p.id === wanted) ? wanted : presets[0].id;
    writeSelected(presetId);
  }

  function current() {
    return presets.find((p) => p.id === presetId) || presets[0] || null;
  }

  function budget() {
    const p = current();
    const boxed = budgetBox ? Number(budgetBox.value) : NaN;
    return pool.clampBudget(Number.isFinite(boxed) ? boxed : (p && p.budget));
  }

  function savePreset() {
    if (quiet) return;
    // Resolve `presetId` itself, without `current()`'s fallback: on the write
    // path a missing preset means the one being viewed was just deleted, and
    // the tiles still on the board belong to nobody. Falling back to
    // `presets[0]` here would write the deleted canvas into the survivor
    // (switchTo() saves while `presetId` still names the one it is leaving).
    const p = presets.find((x) => x.id === presetId);
    if (!p) return;
    // The box, the rank and the use order live on the tiles while the canvas
    // is up — the DOM is the truth about where a window actually paints, the
    // same reason FloatPool.renumber takes `rankOf` (0a).
    p.members = [...tiles.values()].map((t) => ({
      session: t.session,
      w: t.box.w,
      h: t.box.h,
      right: t.box.right,
      bottom: t.box.bottom,
      scale: t.scale,
      z: Number(t.node.style.zIndex) || 0,
      use: t.use,
    }));
    p.focus = focused;
    p.budget = budget();
    writeBlob((mine) => {
      const at = mine.presets.findIndex((x) => x && x.id === p.id);
      if (at < 0) mine.presets.push(p);
      else mine.presets[at] = p;
      mine.last = p.id;
    });
  }

  /* ---------------------------------------------------------------- */
  /* the page                                                           */
  /* ---------------------------------------------------------------- */

  function mount() {
    if (host) return;
    host = doc().getElementById("canvas-view");
    if (!host || host.dataset.mounted) {
      host = host || null;
      return;
    }
    host.dataset.mounted = "1";
    host.replaceChildren();

    head = el("div", "canvas-head");
    projectTitle = el("span", "canvas-project");
    presetPick = el("select", "canvas-preset");
    presetPick.setAttribute("aria-label", "이 프로젝트의 캔버스 프리셋");
    const mkBtn = (text, title, handler) => {
      const b = el("button", "canvas-btn", text);
      b.type = "button";
      b.title = title;
      b.addEventListener("click", handler);
      return b;
    };
    const newBtn = mkBtn("＋", "새 프리셋 — 지금 배치를 복사하지 않고 빈 캔버스로 시작한다", () => {
      const p = newPreset(`캔버스 ${presets.length + 1}`);
      writeBlob((mine) => { mine.presets.push(p); mine.last = p.id; });
      presets.push(p);
      switchTo(p.id);
    });
    const renameBtn = mkBtn("이름", "이 프리셋의 이름을 바꾼다", () => {
      const p = current();
      if (!p || !globalThis.prompt) return;
      const next = globalThis.prompt("프리셋 이름", p.name);
      if (!next) return;
      p.name = String(next).slice(0, 60);
      savePreset();
      drawHead();
    });
    const dupBtn = mkBtn("복제", "이 프리셋을 복사해 새 프리셋으로 저장한다", () => {
      const p = current();
      if (!p) return;
      savePreset();
      const copy = JSON.parse(JSON.stringify(p));
      copy.id = newPreset().id;
      copy.name = `${p.name} 복사`;
      writeBlob((mine) => { mine.presets.push(copy); mine.last = copy.id; });
      presets.push(copy);
      switchTo(copy.id);
    });
    const delBtn = mkBtn("삭제", "이 프리셋을 지운다 — 마지막 하나는 지울 수 없다", () => {
      // 「마지막 프리셋은 삭제할 수 없다」 (2.6): an empty canvas still needs the
      // preset it is empty in.
      if (presets.length < 2) return;
      const p = current();
      if (!p) return;
      presets = presets.filter((x) => x.id !== p.id);
      writeBlob((mine) => {
        mine.presets = mine.presets.filter((x) => x && x.id !== p.id);
        mine.last = presets[0].id;
      });
      switchTo(presets[0].id);
    });
    budgetBox = el("input", "canvas-budget");
    budgetBox.type = "number";
    budgetBox.min = String(pool.BUDGET_MIN);
    budgetBox.max = String(pool.BUDGET_MAX);
    budgetBox.title = "이 캔버스가 한 번에 살려 두는 타일 수 (계약 2.1 예산 N)";
    budgetBox.addEventListener("change", () => {
      const p = current();
      if (p) p.budget = budget();
      syncBudget();
      savePreset();
    });
    addPick = el("select", "canvas-add");
    addPick.setAttribute("aria-label", "이 캔버스에 더할 세션");
    const addBtn = mkBtn("타일 추가", "고른 세션을 이 캔버스에 더한다", () => {
      if (addPick.value) openTile(addPick.value, {});
    });
    countText = el("span", "canvas-count");

    head.append(projectTitle, presetPick, newBtn, renameBtn, dupBtn, delBtn,
      el("span", "canvas-sep"), el("span", "canvas-lbl", "예산"), budgetBox,
      el("span", "canvas-sep"), addPick, addBtn, countText);
    board = el("div", "canvas-board");
    host.append(head, board);

    presetPick.addEventListener("change", () => switchTo(presetPick.value));
  }

  function drawHead() {
    if (!head) return;
    projectTitle.textContent = project ? `캔버스 — ${project}` : "캔버스 — 모든 프로젝트";
    const wanted = presetId;
    presetPick.replaceChildren();
    for (const p of presets) {
      const o = el("option", null, p.name);
      o.value = p.id;
      presetPick.append(o);
    }
    presetPick.value = wanted;
    if (budgetBox) budgetBox.value = String(budget());
    fillAddPick();
    drawCount();
  }

  /* The picker lists what this canvas could add: the project's sessions that
     are not already tiles. Rebuilt only when the list actually changes, so a
     poll does not pull the reader's half-made choice out from under them. */
  function fillAddPick() {
    if (!addPick) return;
    const rows = projectSessions().filter((s) => !tiles.has(s.name));
    const sig = rows.map((s) => `${s.name}:${stateWord(s)}`).join("|");
    if (addPick.dataset.sig === sig) return;
    addPick.dataset.sig = sig;
    const kept = addPick.value;
    addPick.replaceChildren();
    for (const s of rows) {
      const o = el("option", null, `${s.name} — ${stateWord(s)}`);
      o.value = s.name;
      addPick.append(o);
    }
    if (!addPick.children.length) {
      const o = el("option", null, "(더할 세션이 없다)");
      o.value = "";
      addPick.append(o);
    }
    if (kept && [...addPick.children].some((o) => o.value === kept)) addPick.value = kept;
  }

  function drawCount() {
    if (!countText) return;
    const live = pool.openKeys().length;
    countText.textContent = `${tiles.size}개 타일 · 풀 ${live} / 예산 ${budget()}`;
  }

  /* ---------------------------------------------------------------- */
  /* sessions                                                           */
  /* ---------------------------------------------------------------- */

  function cache() {
    return (typeof sessionsCache !== "undefined" && Array.isArray(sessionsCache))
      ? sessionsCache : [];
  }

  /* The records this canvas may name. A route without a project shows every
     unarchived session: a reader who did not say which project meant all of
     them, and a preset naming a session of another project still resolves. */
  function projectSessions() {
    const all = cache().filter((s) => !s.archived_at);
    if (!project) return all;
    return all.filter((s) => (s.project || "") === project);
  }

  function record(name) {
    return cache().find((s) => s.name === name) || null;
  }

  /* The state word, in the rail's own spelling when this page runs beside
     app.js (`railMetaText`), and the bare status when it does not. A record
     the daemon does not list is not "exited" — it is unknown to this daemon,
     which is the `missing` of the contract (2.2). */
  function stateWord(row) {
    if (!row) return "기록 없음";
    if (typeof railMetaText === "function") {
      const word = railMetaText(row);
      if (word) return word;
    }
    if (row.status === "exited") return "종료됨";
    return row.status || "";
  }

  /* ---------------------------------------------------------------- */
  /* tiles                                                              */
  /* ---------------------------------------------------------------- */

  function boardRect() {
    return board ? board.getBoundingClientRect() : { width: 1200, height: 700 };
  }

  function defaultBox(index) {
    const off = (index % 6) * STEP;
    return { w: DEFAULT_W, h: DEFAULT_H, right: 24 + off, bottom: 24 + off };
  }

  function paintBox(t) {
    const n = t.node;
    n.style.width = `${t.box.w}px`;
    n.style.height = `${t.box.h}px`;
    n.style.right = `${t.box.right}px`;
    n.style.bottom = `${t.box.bottom}px`;
  }

  function clampTile(t) {
    t.box = pool.clampBox(t.box, t.box, boardRect(), 0);
    paintBox(t);
  }

  /* One tile, one pool member. The pool's own furniture is what a tile
     borrows: `raise` for the press, `sync` for the budget, and the suspended
     class for the tile that has given up its slot. Nothing here draws a
     stream — the member's hooks only say so on the tile. */
  function addTile(name, spec) {
    if (!name) return null;
    if (tiles.has(name)) return tiles.get(name);
    const s = spec || {};
    const node = el("div", "canvas-tile");
    node.dataset.session = name;
    board.append(node);
    const pct = Number.isFinite(Number(s.scale)) && Number(s.scale) > 0
      ? Number(s.scale) : 1;
    const t = {
      session: name,
      node,
      host: el("div", "canvas-tile-host"),
      scale: pool.clamp(pct > 5 ? pct : pct * 100, 60, 160) / 100,
      box: { w: Number(s.w) || DEFAULT_W, h: Number(s.h) || DEFAULT_H,
             right: s.right != null ? Number(s.right) : 24,
             bottom: s.bottom != null ? Number(s.bottom) : 24 },
      use: typeof s.use === "number" ? s.use : (order += 1),
      maxed: false,
      before: null,
    };
    node.append(t.host);
    tiles.set(name, t);
    pool.register(name, {
      node,
      session: name,
      channelUse: false,
      // A tile's slot is spent on being reachable, so a tile that loses it
      // says so and keeps everything else it had.
      paint: (suspended) => paintState(t, suspended),
      suspend: () => paintState(t, true),
      resume: () => paintState(t, false),
    });
    t.frame = SplitFrame.mount(t.host, {
      kind: "canvas-tile",
      title: name,
      scale: t.scale,
      onScale: (z) => { t.scale = z; savePreset(); },
      onMax: () => toggleMax(t),
      onClose: () => closeTile(name),
    });
    // The canvas is already the floating surface: a tile has nowhere to float
    // to, and ⤢ here means "this tile alone on the canvas".
    const floatWrap = t.frame.root.querySelector(".split-frame-float");
    if (floatWrap) floatWrap.hidden = true;
    const toScreen = el("button", "split-frame-btn canvas-tile-screen", "⧉");
    toScreen.type = "button";
    toScreen.title = "이 세션을 세션 화면으로 연다";
    toScreen.setAttribute("aria-label", "세션 화면으로 열기");
    toScreen.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openInSessionScreen(name);
    });
    t.frame.lead.append(toScreen);
    // What the session's program last painted, for a tile that is not
    // attached (2.7 · 4절 3b). Hidden until a read answers, so a tile with no
    // screen looks exactly as it did in 1단계: the state word alone.
    t.screen = el("pre", "canvas-tile-capture");
    t.screen.hidden = true;
    t.frame.body.append(t.screen);
    t.frame.body.append(el("div", "canvas-tile-state"));
    t.frame.grip.addEventListener("pointerdown", (ev) => startDrag(ev, t, "size"));
    t.frame.head.addEventListener("pointerdown", (ev) => startDrag(ev, t, "move"));
    node.addEventListener("pointerdown", () => focusTile(name), true);

    if (Number.isFinite(Number(s.z)) && Number(s.z) > 0) {
      node.style.zIndex = String(s.z);
    } else {
      pool.raise(name, node);
    }
    clampTile(t);
    paintState(t, pool.isSuspended(name));
    return t;
  }

  function paintState(t, suspended) {
    if (!t || !t.frame) return;
    const row = record(t.session);
    const word = stateWord(row);
    const box = t.frame.body.querySelector(".canvas-tile-state");
    if (box) {
      box.textContent = suspended
        ? `${word} · 예산 밖 — 누르면 자리를 되찾는다`
        : word;
      box.dataset.state = row ? (row.archived_at ? "archived" : row.status || "") : "missing";
    }
    t.frame.lead.dataset.state = row ? (row.status || "") : "missing";
    t.frame.lead.title = row ? `${t.session} — ${word}` : `${t.session} — 이 데몬에 없는 세션`;
  }

  /* ---------------------------------------------------------------- */
  /* the screens of stopped tiles (2.7 「화면 읽기 라우트」 · 4절 3b)      */
  /* ---------------------------------------------------------------- */

  /* The route is the daemon's own capture — `GET /api/sessions/{name}/capture
     --format json` — which already meets the conditions 2.7 lists for a screen
     read: it wakes nothing, records no visit and counts as no focus.
     `tests/test_canvas_screen_read.py` holds those still. What 3b adds here is
     the reading: the route existed, and nothing called it for a tile. */
  function screenPath(name) {
    return `/api/sessions/${encodeURIComponent(name)}/capture?format=json`;
  }

  /* Several reads on one connection. A browser holds six to one origin and
     the terminal needs one of them, so a tile per request is how a canvas
     starves its own socket — the reason `POST /api/batch` exists. A batch
     carries at most `SCREEN_BATCH_MAX` paths; more tiles go out as more
     batches, never as more connections.

     The request goes through the injected `api` (`create({api})`), which is
     what keeps it inside the page's connection budget and behind its 401
     re-login. `api("/api/batch", …)` is not re-batched: app.js's `batchable`
     takes out the batch endpoint itself and every non-GET (`batchable` at
     app.js, `BATCH_MAX` below is the same value the daemon holds). */
  async function readSlice(slice) {
    const paths = slice.map((d) => screenPath(d.name));
    let answers = null;
    try {
      const resp = await hooks.api("/api/batch", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ paths }),
      });
      // The daemon's reply is an envelope: `{errors, statuses, answers}`, and
      // each read sits under its own path inside `answers` (`_with_answers`
      // in daemon/api.py). A flat `{path: value}` map is not this route.
      if (resp && resp.ok) {
        const body = await resp.json();
        answers = (body && body.answers) || null;
      }
    } catch {
      // A 401 that does not re-login reaches here after `showAuth()` has put
      // the prompt up; the next due tick tries again, and nothing is kept.
      answers = null;
    }
    slice.forEach((d, i) => {
      const value = answers ? answers[paths[i]] : null;
      paintScreen(d.t, value && Array.isArray(value.lines) ? value.lines : null);
    });
  }

  function paintScreen(t, lines) {
    if (!t || !t.screen) return;
    if (!lines || !lines.length) {
      // No screen is not a blank screen: the tile falls back to the state
      // word it had before this stage, so a stopped session and an unknown
      // one do not both look like an empty terminal.
      t.screen.textContent = "";
      t.screen.hidden = true;
      return;
    }
    // The daemon trims the blank tail itself (`trim` defaults to on), so the
    // lines that arrive are the painted rows and nothing below them.
    t.screen.textContent = lines.join("\n");
    t.screen.hidden = false;
  }

  async function readScreens() {
    if (!active) return;
    if (!hooks.api) {
      // app.js has not handed over its request layer, so there is no way to
      // the daemon that this page is allowed to take: a capture read built
      // here would be the raw fetch this stage closed. Say it once and leave
      // the tiles at their state words rather than failing silently.
      if (!warnedNoApi) {
        warnedNoApi = true;
        if (globalThis.console && console.warn) {
          console.warn("canvas-page: no api() injected — tiles show state only");
        }
      }
      return;
    }
    const now = Date.now();
    const due = [];
    for (const [name, t] of tiles) {
      // A session this daemon does not list has no screen to ask for — that
      // is the `missing` tile of 2.2, and it stays a state word.
      if (!record(name)) continue;
      if (now - (t.readAt || 0) < SCREEN_EVERY_MS) continue;
      // Claimed before the request, not after: two dashboard ticks must not
      // both read the same tile, and a refused read still spends its floor.
      t.readAt = now;
      due.push({ name, t });
    }
    // Awaiting one batch at a time keeps a big canvas from opening N requests
    // at once; the batches are sequential and each is one connection.
    for (let i = 0; i < due.length; i += SCREEN_BATCH_MAX) {
      await readSlice(due.slice(i, i + SCREEN_BATCH_MAX));
    }
  }

  function focusTile(name) {
    const t = tiles.get(name);
    if (!t) return;
    focused = name;
    pool.raise(name, t.node);
    if (pool.isSuspended(name)) pool.resume(name);
    for (const [key, other] of tiles) other.node.classList.toggle("focused", key === name);
    syncBudget();
    savePreset();
  }

  function toggleMax(t) {
    if (!t) return;
    if (!t.maxed) {
      t.before = { ...t.box };
      const rect = boardRect();
      t.box = { w: Math.max(pool.MIN_W, Math.round(rect.width - 24)),
                h: Math.max(pool.MIN_H, Math.round(rect.height - 24)),
                right: 12, bottom: 12 };
      t.maxed = true;
    } else {
      if (t.before) t.box = { ...t.before };
      t.before = null;
      t.maxed = false;
    }
    paintBox(t);
    savePreset();
  }

  function closeTile(name) {
    const t = tiles.get(name);
    if (!t) return;
    // forget() before unregister(): the tile is gone from the canvas, so
    // nothing about it may be resumed by a later sync.
    pool.forget(name);
    pool.unregister(name);
    if (t.node.parentNode) t.node.parentNode.removeChild(t.node);
    SplitFrame.unmount(t.host);
    tiles.delete(name);
    if (focused === name) focused = "";
    // A tile is removed only when the reader closes it — a session that
    // disappears from the daemon keeps its place (2.6 「사라진 세션」).
    savePreset();
    syncBudget();
    drawHead();
  }

  /* ---- drag and resize ---- */

  function startDrag(ev, t, kind) {
    if (!t || (ev.button != null && ev.button !== 0)) return;
    // A press on a control is the control's, not the tile's.
    const tag = (ev.target && ev.target.tagName) || "";
    if (kind === "move" && /^(BUTTON|INPUT|SELECT|TEXTAREA|A)$/.test(tag)) return;
    const rect = boardRect();
    const start = { x: ev.clientX, y: ev.clientY, ...t.box };
    focusTile(t.session);
    t.node.classList.add(kind === "move" ? "moving" : "sizing");
    const move = (e) => {
      const dx = e.clientX - start.x;
      const dy = e.clientY - start.y;
      // The box is anchored to the canvas's right and bottom edges, so the
      // edge the pointer is on is the one that moves: right grows as the
      // pointer goes left.
      const next = kind === "move"
        ? { w: start.w, h: start.h, right: start.right - dx, bottom: start.bottom - dy }
        : { w: start.w + dx, h: start.h + dy, right: start.right - dx, bottom: start.bottom - dy };
      t.box = pool.clampBox(next, next, rect, 0);
      paintBox(t);
    };
    const up = () => {
      t.node.classList.remove("moving", "sizing");
      globalThis.removeEventListener("pointermove", move);
      globalThis.removeEventListener("pointerup", up);
      savePreset();
    };
    globalThis.addEventListener("pointermove", move);
    globalThis.addEventListener("pointerup", up);
    if (ev.preventDefault) ev.preventDefault();
  }

  /* ---------------------------------------------------------------- */
  /* budget                                                             */
  /* ---------------------------------------------------------------- */

  function syncBudget() {
    if (!board) return null;
    pool.setActive(active);
    const out = pool.sync({ budget: budget() });
    for (const [key, t] of tiles) paintState(t, pool.isSuspended(key));
    drawCount();
    return out;
  }

  /* ---------------------------------------------------------------- */
  /* presets                                                            */
  /* ---------------------------------------------------------------- */

  function clearBoard() {
    quiet += 1;
    try {
      for (const name of [...tiles.keys()]) closeTile(name);
    } finally {
      quiet -= 1;
    }
    tiles = new Map();
    focused = "";
  }

  function placePreset() {
    quiet += 1;
    try {
      clearBoard();
      const p = current();
      if (!p) return;
      if (budgetBox) budgetBox.value = String(pool.clampBudget(p.budget));
      // The most used first, so the budget's LRU order survives the reload: a
      // tile the reader touched last comes back holding a slot.
      const members = (p.members || []).filter((m) => m && m.session)
        .slice().sort((a, b) => (Number(b.use) || 0) - (Number(a.use) || 0));
      members.forEach((m, i) => {
        addTile(m.session, { ...m, use: Number.isFinite(Number(m.use)) ? Number(m.use) : i });
      });
      // The rank each tile paints at, restored from the saved numbers: the
      // pool only needs the order, never the exact values, so a gap between
      // them is harmless.
      const ranks = members.map((m) => ({ name: m.session, z: Number(m.z) || 0 }));
      if (ranks.some((r) => r.z > 0)) {
        ranks.sort((a, b) => a.z - b.z);
        ranks.forEach((r, i) => {
          const t = tiles.get(r.name);
          if (t) t.node.style.zIndex = String(pool.Z_MIN + i);
        });
      }
    } finally {
      quiet -= 1;
    }
    focused = (current() && current().focus && tiles.has(current().focus))
      ? current().focus : "";
    for (const [key, t] of tiles) t.node.classList.toggle("focused", key === focused);
    syncBudget();
    drawHead();
  }

  function switchTo(id) {
    if (!id || id === presetId) { drawHead(); return; }
    savePreset();
    presetId = id;
    writeSelected(id);
    writeBlob((mine) => { mine.last = id; });
    placePreset();
  }

  /* ---------------------------------------------------------------- */
  /* the page's own verbs                                               */
  /* ---------------------------------------------------------------- */

  function open(projectArg) {
    mount();
    if (!host) return;
    const want = projectArg || "";
    const changed = (want !== project) || !presets.length;
    project = want;
    active = true;
    pool.setActive(true);
    if (changed) loadPresets();
    placePreset();
  }

  function stop() {
    if (!active) return;
    savePreset();
    active = false;
    pool.setActive(false);
    // The tiles keep their DOM and their last state, and the pool counts none
    // of them as open (`FloatPool.apply` answers 0 for a surface that is not
    // active), so nothing here works for a page nobody is looking at. No badge
    // goes up: the suspended class says a tile lost its slot to the budget,
    // and this one has only left the screen.
  }

  /* Is the canvas the surface on screen? The one question app.js asks this
     page: `openSession`'s branch, and the poll gate. */
  function covers() {
    return active;
  }

  /* Open a session ON this canvas: a tile, not a page change (2.5). This is
     what `openSession` calls while the canvas is on screen — every link and
     card in the page reaches the canvas through it. */
  function openTile(name, opts) {
    if (!name || !active) return null;
    const o = opts || {};
    if (o.screen) { openInSessionScreen(name); return null; }
    const had = tiles.get(name);
    if (had) { focusTile(name); return had; }
    const t = addTile(name, defaultBox(tiles.size));
    if (t) focusTile(name);
    drawHead();
    return t;
  }

  /* The way out of the canvas for one session: the tile head's ⧉, and what
     an address typed by hand or an external link already does. */
  function openInSessionScreen(name) {
    if (!name) return;
    location.hash = "#/s/" + encodeURIComponent(name);
  }

  /* Repaint from the dashboard's poll, with no request of its own — and ask
     for the screens that are due on the same tick (2.7: a tile reads at most
     once per `SCREEN_EVERY_MS`). The read is not awaited: this call is the
     dashboard's tick, and a canvas that made it wait on five screens would
     hold up everything else the tick draws. */
  function refresh() {
    if (!active || doc().hidden === true) return;
    for (const [key, t] of tiles) paintState(t, pool.isSuspended(key));
    fillAddPick();
    drawCount();
    readScreens();
  }

  return {
    // The one hook app.js calls: the page's request layer (`api`), handed
    // over through a spec rather than read off a global.
    create,
    open, stop, covers, openTile, refresh, closeTile, focusTile, switchTo,
    // Readable from outside; written only through the verbs above.
    get project() { return project; },
    get preset() { return (current() || {}).name || ""; },
    get presetId() { return presetId; },
    get sessions() { return [...tiles.keys()]; },
    get focused() { return focused; },
    get budget() { return budget(); },
    // `members` is the count the checks compare; `sessions` is the set those
    // members stand for, so an assertion can say WHICH tiles a preset holds
    // and not only how many.
    presets: () => presets.map((p) => ({
      id: p.id,
      name: p.name,
      members: p.members.length,
      sessions: p.members.map((m) => m.session),
    })),
  };
})();
