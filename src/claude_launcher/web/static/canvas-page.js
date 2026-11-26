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
     #term-session  a tile's window: the floating session window's markup,
                    cloned (`windowFrame`), so a tile wears `.float-win` with
                    its head, body and grip and the session window's CSS.
     term-fit.js    a tile's grid and its size rules, through the terminal
                    hook app.js hands over (`canvasTileTerminal`): the session
                    screen's own recipe over the tile's own state.
     paintWinPause  the session window's 「paused — press to resume」 badge.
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

   What a tile shows is its session itself: a real xterm over the tile's own
   channel (4절 3단계), with the session's header mounted above it (session
   A/B) so the reader reaches that session's controls from the tile. Attaching
   follows contract 2.2 — `visit: false` (a tile nobody is reading is a
   viewer, not a visit), `wake: false` for every automatic attach (opening a
   canvas must not resurrect the held sessions in it), and `focused` for the
   one tile the reader is on. A tile that cannot attach — over the budget,
   held, exited, or refused — shows the daemon's last screen for it instead
   (2.7 · 4절 3b), which is also all stage 1 could show.

   The canvas is one of two surfaces (2.1). While it is on screen it is the
   active one and the pool it owns is active; `stop()` hands that back and
   takes every tile's channel with it. */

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

  // 2: a preset also carries its panel windows (`panels`, claunch-canvas-
  // implement-lntx1.5). A version-1 blob is the same shape without them, so
  // it is read as it is rather than dropped (its presets have no panels).
  const FORMAT = 2;
  const READABLE = [1, 2];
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
  // How often a tile's HEADER is refreshed, by whether the reader is on that
  // tile. The user's rule: the focused tile's header updates as the session
  // screen's does, and the tiles the reader is not on are updated later (and
  // drawn dimmed, which is what says so). Both are floors measured against the
  // page's own dashboard tick, so the work is bounded by the tick rather than
  // by a timer of this module's.
  const HEADER_FOCUSED_MS = 2000;
  const HEADER_BEHIND_MS = 5000;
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
  // The panel windows: one per (session, slot), keyed `${session}\u0001${slot}`.
  // The slot is the pane's kind, except that threads, questions and both are
  // one conversation window with three modes (slot "talk"), as on the
  // session screen.
  let panels = new Map();
  let focused = "";           // the tile a press last raised
  let order = 0;              // a counter, so "used before" survives a reload
  // Repaints write nothing: saving happens on the reader's actions, and a
  // rebuild that saved as it went would write the half-built canvas over the
  // preset it is rebuilding from.
  let quiet = 0;

  /* ---- the stacking order (claunch-gjy42) ----

     Which window paints over which is ONE list, back to front: every tile and
     every pane window of this canvas, by id. `front(ids)` takes those ids out
     and puts them back at the end in the order given; `paintStack()` writes
     every window's z-index from its index. Nothing else on this canvas writes
     `style.zIndex` -- not the pool (`FloatPool.raise` is not called here),
     not a preset restore -- so the number a window paints at is always its
     place in this list: no counter to fall behind, no renumber that skips a
     kind of window, no two windows on one number (th-0cdcb8 m-97b73558).
     The board isolates its stacking context (style.css `.canvas-board`), so
     however many windows there are they stay under the notice strip.

     A window over the budget (suspended) keeps its place: it stops drawing,
     not being where it is. */
  const Z_BASE = 1;
  let stack = [];
  const TILE_ID = "t\u0001";
  const PANEL_ID = "p\u0001";
  function tileId(name) { return TILE_ID + name; }
  function panelId(key) { return PANEL_ID + key; }
  function stackNode(id) {
    if (id.startsWith(TILE_ID)) {
      const t = tiles.get(id.slice(TILE_ID.length));
      return t ? t.node : null;
    }
    const w = panels.get(id.slice(PANEL_ID.length));
    return w ? w.node : null;
  }
  /* Closing a window takes it out (`dropFromStack`) and a cleared canvas
     empties the list, so every id here names a window on the board. */
  function paintStack() {
    stack.forEach((id, i) => {
      const n = stackNode(id);
      if (n && n.style) n.style.zIndex = String(Z_BASE + i);
    });
  }
  function front(ids) {
    const want = ids.filter(Boolean);
    stack = stack.filter((id) => !want.includes(id)).concat(want);
    paintStack();
  }
  function dropFromStack(id) {
    stack = stack.filter((x) => x !== id);
    paintStack();
  }
  /* A session's pane windows, back to front, leaving `except` out. */
  function panelIdsOf(session, except) {
    return stack.filter((id) => {
      if (!id.startsWith(PANEL_ID) || id === except) return false;
      const w = panels.get(id.slice(PANEL_ID.length));
      return !!w && w.session === session;
    });
  }
  /* The two things a press can mean (th-0cdcb8):
     a session -- its tile, a new tile, its tab while the canvas is up: the
       session's pane windows come forward in the order they had, and the
       tile one above them (m-96dc0a43, m-fbfb1700, m-2a179001);
     one of its panes -- clicked, or opened or brought up from the tile's
       header: the session's other panes, then the tile, then that pane on
       top (m-576b67d9, m-390fcc00).

     A press on a tile header's pane button runs both: the tile's capture
     listener (focusTile -> frontSession) and then the button
     (togglePanel -> frontPanel). That ends in the order frontPanel alone
     gives: `front` keeps the relative order of every window it does not
     move, frontSession moves only this session's windows, and frontPanel
     moves all of them again -- so the windows of other sessions are where
     they were and this session's are in frontPanel's order. */
  function frontSession(name) {
    front([...panelIdsOf(name), tileId(name)]);
  }
  function frontPanel(w) {
    const id = panelId(w.key);
    const tile = tiles.has(w.session) ? tileId(w.session) : null;
    front([...panelIdsOf(w.session, id), tile, id]);
  }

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
    hooks = {
      api: typeof s.api === "function" ? s.api : null,
      // The terminal itself: `terminal(spec)` builds one grid and its fit
      // addon (xterm is the session screen's, not this module's), and
      // `openChannel(name, opts)` / `setLinkFocus(link, on)` / `closeLink(link)`
      // are the channel transport app.js already owns. They arrive here for
      // the same reason `api` does: both files are separate scripts, and a
      // tile must use the page's ONE channel protocol rather than a second
      // one of its own (contract 2.2 「채널 프로토콜」).
      terminal: typeof s.terminal === "function" ? s.terminal : null,
      openChannel: typeof s.openChannel === "function" ? s.openChannel : null,
      setLinkFocus: typeof s.setLinkFocus === "function" ? s.setLinkFocus : null,
      // app.js runHeaderVerb(id, name, "canvas", btn): the header verbs, shared
      // with the session screen (claunch-1ltfz.1).
      verb: typeof s.verb === "function" ? s.verb : null,
      // app.js HEADER_PANES and openHeaderPane(id, name, "canvas"): which
      // header controls open a pane, and the press that opens a canvas window
      // of the tile's session (claunch-1ltfz.2).
      panes: typeof s.panes === "function" ? s.panes : null,
      openPane: typeof s.openPane === "function" ? s.openPane : null,
      // `visit(session)`: a press on a tile is the reader going to that
      // session, so the page's session tab list records it the way opening
      // the session's own page does (app.js showView).
      visit: typeof s.visit === "function" ? s.visit : null,
      // `screenHoldsSize(session)`: this page's session screen is attached to
      // that session and holds its size, so a tile on it takes the size at
      // attach (the same reader, no contention).
      screenHoldsSize: typeof s.screenHoldsSize === "function" ? s.screenHoldsSize : null,
      // How many session terminals one control socket carries, as the daemon
      // reports it (`/api/daemon`, contract 2.1 「상한 Tmax」).
      maxChannels: typeof s.maxChannels === "function" ? s.maxChannels : null,
      // The floating window's 「paused — press to resume」 badge
      // (`paintWinPause(node, on, onPress)`), drawn by the same function on a
      // tile as on a session window.
      pause: typeof s.pause === "function" ? s.pause : null,
      // The session header's painter, `header(name, status, find)` (app.js
      // paintHeaderState): what a tile's bar says is what the session
      // screen's says about the same session.
      header: typeof s.header === "function" ? s.header : null,
      // The page's text-size rule: `{min(), max(), size()}` (FONT_MIN,
      // FONT_MAX and the reader's chosen size).
      font: s.font && typeof s.font === "object" ? s.font : null,
      // A tile's session panes, drawn as canvas windows (claunch-canvas-
      // implement-lntx1.5): `pane(kind, body, session, opts)` returns a handle
      // with `unmount()` (app.js mountPaneInstance), one instance per window;
      // `paneKinds()` names the kinds it draws and `paneTitle(kind)` the name
      // the session screen's frame gives each one.
      pane: typeof s.pane === "function" ? s.pane : null,
      paneKinds: typeof s.paneKinds === "function" ? s.paneKinds : null,
      paneTitle: typeof s.paneTitle === "function" ? s.paneTitle : null,
      // A tile's conn chip press (claunch-1ltfz.3, plan c3-conn):
      // `connPanel(session, link)` opens the page's connection panel about
      // the tile's channel, `link()` read when the panel draws.
      connPanel: typeof s.connPanel === "function" ? s.connPanel : null,
      // A tile's HTML view (plan c3-view): `transcript(box, session)` draws
      // the session's conversation into the box and returns a handle with
      // `stop()` (app.js createTranscriptView).
      transcript: typeof s.transcript === "function" ? s.transcript : null,
    };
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
      if (!data || !READABLE.includes(data.v) || typeof data.projects !== "object"
          || data.projects === null) {
        return { v: FORMAT, projects: {} };
      }
      data.v = FORMAT;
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
      font: t.font,
      // Which body the tile shows: its terminal, or its HTML view (plan
      // c3-view). Left out for the terminal, the body every tile starts at.
      ...(t.mode === "html" ? { mode: "html" } : {}),
      z: Number(t.node.style.zIndex) || 0,
      use: t.use,
    }));
    p.panels = [...panels.values()].map((w) => ({
      session: w.session,
      kind: w.kind,
      w: w.box.w,
      h: w.box.h,
      right: w.box.right,
      bottom: w.box.bottom,
      scale: w.scale,
      z: Number(w.node.style.zIndex) || 0,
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
    // A smaller window shrinks the board: each tile is pulled back inside it,
    // as clampFloatWins does for the session windows. The grids follow their
    // boxes through their own observers.
    globalThis.addEventListener("resize", () => {
      if (!active) return;
      for (const [, t] of tiles) clampTile(t);
      for (const [, w] of panels) paintPanelBox(w);
    });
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

  /* A tile's window is the session window's own markup: `#term-session`
     (index.html) is cloned, its ids dropped — an id may appear once per
     document — and its controls and body emptied, so a tile has the
     `.float-win` frame, the `.float-win-head` with its title and control
     group, the `.float-win-body` and the grip, with the session window's own
     CSS. A page without that window (a reduced harness) gets the same
     skeleton built here. */
  function windowFrame(name) {
    const src = doc().getElementById ? doc().getElementById("term-session") : null;
    let root = null;
    if (src && typeof src.cloneNode === "function") {
      root = src.cloneNode(true);
      root.removeAttribute("id");
      root.removeAttribute("data-kind");
      for (const n of root.querySelectorAll("[id]")) n.removeAttribute("id");
      root.classList.remove("hidden");
    } else {
      root = el("div", "float-win");
    }
    const find = (cls) => (typeof root.querySelector === "function"
      ? root.querySelector(`.${cls}`) : null);
    let head = find("float-win-head");
    if (!head) { head = el("div", "float-win-head"); root.append(head); }
    let title = find("split-frame-title");
    if (!title) { title = el("span", "split-frame-title"); head.append(title); }
    let ctl = find("split-frame-ctl");
    if (!ctl) { ctl = el("div", "split-frame-ctl"); head.append(ctl); }
    let body = find("float-win-body");
    if (!body) { body = el("div", "float-win-body"); root.append(body); }
    let grip = find("split-frame-grip");
    if (!grip) { grip = el("div", "split-frame-grip"); root.append(grip); }
    ctl.replaceChildren();
    body.replaceChildren();
    title.textContent = name;
    return { root, head, title, ctl, body, grip };
  }

  /* The text size, as the session window's pill sets it: the page's bounds
     and default (app.js `FONT_MIN`/`FONT_MAX`/`fontSize`, handed over as
     `font`), and the same step of one pixel. */
  function fontRule() {
    const f = hooks.font || {};
    const read = (k, dflt) => (typeof f[k] === "function" ? Number(f[k]()) || dflt : dflt);
    return { min: read("min", 8), max: read("max", 28), size: read("size", 12) };
  }
  function clampFont(px) {
    const r = fontRule();
    return Math.min(r.max, Math.max(r.min, Math.round(px)));
  }
  function tileFont(t) {
    return t.font == null ? fontRule().size : t.font;
  }
  function paintZoom(t) {
    if (!t.zoomLevel) return;
    const px = tileFont(t);
    const r = fontRule();
    t.zoomLevel.textContent = `${px}px`;
    t.zoomOut.disabled = px <= r.min;
    t.zoomIn.disabled = px >= r.max;
  }
  /* The tile's grid re-renders at the new size and refits to its box at
     once — a deliberate press, as `setFontSize` does on the session screen.
     `null` is the way back to the page's size. */
  function setTileFont(t, px) {
    if (!t) return;
    t.font = px == null ? null : clampFont(px);
    paintZoom(t);
    if (t.term && typeof t.term.setFont === "function") t.term.setFont();
    savePreset();
  }

  /* One tile, one pool member. The pool's own furniture is what a tile
     borrows: `raise` for the press, `sync` for the budget, and the suspended
     class for the tile that has given up its slot. Nothing here draws a
     stream — the member's hooks only say so on the tile. */
  function addTile(name, spec) {
    if (!name) return null;
    if (tiles.has(name)) return tiles.get(name);
    const s = spec || {};
    const frame = windowFrame(name);
    const node = frame.root;
    node.classList.add("canvas-tile");
    node.dataset.session = name;
    board.append(node);
    const t = {
      session: name,
      node,
      frame,
      // The tile's own text size, the session window's `− 12px +`; null is
      // "the page's size", which is what a new tile starts at.
      font: Number.isFinite(Number(s.font)) && Number(s.font) > 0
        ? clampFont(Number(s.font)) : null,
      box: { w: Number(s.w) || DEFAULT_W, h: Number(s.h) || DEFAULT_H,
             right: s.right != null ? Number(s.right) : 24,
             bottom: s.bottom != null ? Number(s.bottom) : 24 },
      use: typeof s.use === "number" ? s.use : (order += 1),
      maxed: false,
      before: null,
      // "cli" (the terminal) or "html" (the session's HTML view, plan
      // c3-view): the header's CLI|HTML pair sets it (setTileMode).
      mode: s.mode === "html" ? "html" : "cli",
      transcript: null,
    };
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
    // The head's controls: the text size, ⧉ to the session screen, ⤢ and ×.
    // The canvas is already the floating surface, so a tile has no ⤡ dock;
    // the budget is the canvas's own bar's, not each tile's.
    const ctl = frame.ctl;
    const btn = (cls, text, title, handler) => {
      const b = el("button", cls, text);
      b.type = "button";
      b.title = title;
      b.addEventListener("click", (ev) => {
        if (ev && ev.stopPropagation) ev.stopPropagation();
        handler();
      });
      return b;
    };
    const zoom = el("span", "term-zoom");
    zoom.setAttribute("role", "group");
    zoom.setAttribute("aria-label", "이 타일의 터미널 글자 크기");
    t.zoomOut = btn("term-btn", "−", "글자를 한 단계 줄인다", () => setTileFont(t, tileFont(t) - 1));
    t.zoomLevel = btn("term-btn term-zoom-level", "", "누르면 기본 크기로 돌아간다",
      () => setTileFont(t, null));
    t.zoomIn = btn("term-btn", "+", "글자를 한 단계 키운다", () => setTileFont(t, tileFont(t) + 1));
    zoom.append(t.zoomOut, t.zoomLevel, t.zoomIn);
    const toScreen = btn("split-frame-btn canvas-tile-screen", "⧉", "이 세션을 세션 화면으로 연다",
      () => openInSessionScreen(name));
    toScreen.setAttribute("aria-label", "세션 화면으로 열기");
    const maxBtn = btn("split-frame-btn split-frame-max", "⤢", "이 타일만 캔버스 전체로 / 원래 크기로",
      () => toggleMax(t));
    const closeBtn = btn("split-frame-btn split-frame-close", "×", "이 타일을 닫는다",
      () => closeTile(name));
    ctl.append(zoom, toScreen, maxBtn, closeBtn);
    paintZoom(t);
    // The session's own header, mounted per tile (contract 4절 단계 A/B and
    // the user's decision 「전부 넣고 ⋯ 오버플로에 맡긴다」). It sits UNDER the
    // window's own head: the head is the drag bar and the top line of every
    // window (th-0cdcb8 m-7519da7b 「두 줄 중 위쪽으로」), and the bar below it
    // is the same bar, the same controls, fitted to this tile's column. The session
    // screen's copy keeps the `term-*` ids; this one carries `data-sh`, so the
    // two cannot reach each other's controls. A reduced harness with no
    // SessionHeader simply has none.
    if (globalThis.SessionHeader) {
      t.headerHost = el("div", "canvas-tile-head");
      try {
        t.header = SessionHeader.mount(t.headerHost, { visible: true });
        const title = t.header.find("term-title");
        if (title) title.textContent = name;
      } catch {
        // No template in this page (a reduced harness): the window's own
        // head carries the name and the controls.
        t.header = null;
      }
      if (t.header) {
        node.insertBefore(t.headerHost, frame.head.nextSibling);
        // The bar fits its own column (contract 4절 단계 B): toolbar.js keeps
        // one fitter per mount, and this is the call that makes one for this
        // tile. Without it the copy keeps its full row and overflows a 260px
        // column instead of turning its controls into glyphs and a ⋯.
        if (globalThis.Toolbar && typeof Toolbar.of === "function") {
          try { Toolbar.of(t.headerHost); } catch { /* a reduced harness */ }
        }
        bindTileHeader(t);
      }
    }
    // What the session's program last painted, for a tile that is not
    // attached (2.7 · 4절 3b). Hidden until a read answers, so a tile with no
    // screen looks exactly as it did in 1단계: the state word alone.
    t.screen = el("pre", "canvas-tile-capture");
    t.screen.hidden = true;
    // The live grid (4절 3단계): a real xterm over the tile's own channel,
    // not a rendered capture. Hidden until this tile is attached, and the
    // capture above is what a stopped tile shows instead.
    // The grid's box takes the window body, as `#terminal` does in the session
    // window, and wears `#terminal`'s own rules (style.css names both): the
    // same padding, and the terminal's page colour in both themes, so the
    // rows the fit leaves under the grid are the terminal's colour and not
    // the page's (th-0cdcb8 m-8872ca3c 「하단 흰색 바」).
    t.termHost = el("div", "canvas-tile-term");
    t.termHost.hidden = true;
    // The session's process line (app.js paintProcsLine, claunch-1ltfz.3),
    // under the grid as `#term-procs` is under the session screen's. It is
    // not part of the header's markup, so the header's copy has none; the
    // tile's lookup (tileFind) hands this one over under that name.
    t.procs = el("div", "canvas-tile-procs hidden");
    t.procs.setAttribute("role", "status");
    t.procs.setAttribute("aria-label", "session processes");
    // The tile's HTML view (plan c3-view): the session's conversation, drawn
    // here while the header's CLI|HTML pair is on HTML. The terminal stays
    // attached under it, as the session screen's is parked while its HTML
    // view is up; the tile's class hides the grid and the capture.
    t.log = el("div", "canvas-tile-log");
    t.log.hidden = true;
    frame.body.append(t.screen, t.termHost, t.log, t.procs);
    frame.grip.addEventListener("pointerdown", (ev) => startDrag(ev, t, "size"));
    frame.head.addEventListener("pointerdown", (ev) => startDrag(ev, t, "move"));
    node.addEventListener("pointerdown", () => {
      attn("tile.click", name);
      focusTile(name);
    }, true);
    // Keyboard focus into the tile (its grid's textarea, a header control):
    // the attention log's `tile.focus`. A tile that is only visible files
    // nothing (claunch-5cijd.11).
    node.addEventListener("focusin", () => attn("tile.focus", name));
    // Every way the grid's box can change — the grip, ⤢, a header that grows
    // or folds above it, the window, the capture giving way to the grid —
    // refits it, the way the session window's `#terminal` does (the same
    // observer, TermFit.watch).
    if (globalThis.TermFit && typeof TermFit.watch === "function") {
      t.unwatch = TermFit.watch(t.termHost, () => { if (t.term) t.term.refitSoon(60); });
    }

    // On the stack at once, in front: a preset restore puts every window in
    // its saved order afterwards (`placePreset`). A tile opened by the reader
    // is the most recently used, which is what the press did before.
    if (!(Number.isFinite(Number(s.z)) && Number(s.z) > 0)) pool.touch(name);
    front([tileId(name)]);
    clampTile(t);
    if (t.mode === "html") setTileMode(t, "html", { save: false, paint: false });
    paintState(t, pool.isSuspended(name));
    return t;
  }

  /* What a press on a tile's header does.

     A tile's bar is the session screen's bar (SessionHeader), painted by the
     session screen's own painter about the tile's session (hooks.header →
     app.js paintHeaderState), and it carries every control the session
     screen's bar carries (th-0cdcb8 m-8872ca3c 「헤더 메뉴 전부 그려줘」).

     The verbs that already take a session name (app.js tileSessionAction) —
     the lifecycle group, the 📌 and the title's name copy — act on the
     tile's session in place, on the canvas.

     The other controls act on the tile's session through the page's own
     tables: the pane buttons (HEADER_PANES), the viewer controls and the data
     chips (HEADER_VERBS, claunch-1ltfz.3/.4) and the tile's own grid and
     channel (TILE_OWN). A press is never carried to the session screen: the
     page does not leave the canvas (claunch-1ltfz.4 removed that route,
     forwardHeaderPress). A control none of them names keeps its own default
     action and nothing more.

     `term-hold` is the mesh delivery-hold chip, not the session's hold; the
     lifecycle segment is `term-idle-hold`. */
  /* The header verbs a tile runs on its own session through app.js
     HEADER_VERBS (hooks.verb(id, name, btn), host "canvas") -- the same
     functions the session screen runs on its session (claunch-1ltfz.1). */
  const TILE_VERBS = new Set([
    "term-kill", "term-idle-hold", "term-pause", "term-archive", "term-resume",
    "term-pin", "term-title", "term-details", "term-goto", "term-fork",
    "term-merge", "term-reviewreq", "term-retro", "term-observer", "term-webdebug",
    // The viewer's controls that act the same on both hosts (claunch-1ltfz.3):
    // the page's one text size, and the procs and landing lines' fold.
    "term-zoom-out", "term-zoom-level", "term-zoom-in",
    "term-procsbtn", "term-landingqbtn", "term-blockbar",
    // The data chips, on the tile's session (claunch-1ltfz.4), and the move.
    "term-timer", "term-timer-skip", "term-hold", "term-defupdate", "term-reparent",
  ]);
  /* Controls a tile runs on its own grid rather than through a page verb:
     `take size` takes the session's size for THIS tile's window — forwarded,
     it would press the session screen's button and size the session to the
     session screen instead. */
  const TILE_OWN = {
    "term-size": (t) => { if (t && t.term && t.link) t.term.stealSize(); },
    // `link` is this tile's channel (claunch-1ltfz.3): the press attaches it
    // again, as a press on the tile's body does — the session screen's chip
    // would reconnect the screen's socket instead.
    "term-link": (t) => { if (t && !t.link) attachTile(t, { focused: true, wake: true }); },
    // `conn` is this tile's channel too (plan c3-conn, the user's choice):
    // the page's one connection panel, about the tile's link.
    "term-conn": (t) => {
      if (t && hooks.connPanel) hooks.connPanel(t.session, () => t.link || null);
    },
  };

  /* Which body a tile shows (plan c3-view): "cli" its terminal, "html" the
     session's HTML view in the tile's own box (hooks.transcript). The pair
     in the header is the switch; the session screen's pair is a route and
     stays one. The HTML view reads only while the canvas is on screen, as
     the tile's channel does: `stop()` ends it and `open()` brings it back. */
  function setTileMode(t, mode, opts) {
    if (!t) return;
    const o = opts || {};
    const html = mode === "html" && !!hooks.transcript;
    const was = t.mode;
    t.mode = html ? "html" : "cli";
    if (t.node && t.node.classList) t.node.classList.toggle("canvas-tile-html", html);
    if (t.log) t.log.hidden = !html;
    if (html && !t.transcript && active && t.log) {
      t.transcript = hooks.transcript(t.log, t.session) || null;
    }
    if (!html) stopTileTranscript(t);
    // The pair and the blockbar say the new body now, not on the next tick.
    if (t.header && o.paint !== false) {
      t.headerAt = 0;
      paintState(t, pool.isSuspended(t.session));
    }
    if (!html && was === "html" && t.term && typeof t.term.refitSoon === "function") {
      t.term.refitSoon(60);
    }
    if (o.save !== false && was !== t.mode) savePreset();
  }
  function stopTileTranscript(t) {
    if (!t || !t.transcript) return;
    try { t.transcript.stop(); } catch { /* a stub with no stop */ }
    t.transcript = null;
  }
  /* The header buttons that open one of the session's panes, by the page's
     own table (app.js HEADER_PANES, claunch-1ltfz.2): on the session screen
     each toggles that pane under (or beside) the terminal; on a tile each
     toggles a canvas window of the tile's session (claunch-canvas-
     implement-lntx1.5) — the page does not change. Keyed by the control's
     name (the session screen's id, the tile copy's `data-sh`). */
  function paneTable() {
    const table = hooks.panes ? hooks.panes() : null;
    return table && typeof table === "object" ? table : {};
  }
  function paneOf(id) { return paneTable()[id] || null; }

  function bindTileHeader(t) {
    if (!t.header || t.headerBound) return;
    t.headerBound = true;
    const root = t.header.root;
    if (!root || typeof root.addEventListener !== "function") return;
    const sessionName = t.session;
    // The CLI|HTML pair is a pair of radios: what moves is the checked one,
    // so the tile listens for the change (a click on its label also clicks
    // the radio, and would act twice).
    root.addEventListener("change", (ev) => {
      const input = ev.target;
      if (!input || input.type !== "radio" || !input.checked) return;
      const group = input.closest ? input.closest('[data-sh="term-view"]') : null;
      if (!group) return;
      focusTile(sessionName);
      setTileMode(tiles.get(sessionName), input.value === "html" ? "html" : "cli");
    });
    root.addEventListener("click", (ev) => {
      const el = ev.target && ev.target.closest ? ev.target.closest("[data-sh]") : null;
      if (!el) return;
      const name = el.dataset.sh;
      const run = TILE_VERBS.has(name) && hooks.verb;
      const own = TILE_OWN[name];
      const pane = paneOf(name);
      if (pane && canDraw(pane) && hooks.openPane) {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        hooks.openPane(name, sessionName);
        return;
      }
      if (own) {
        focusTile(sessionName);
        own(tiles.get(sessionName));
        return;
      }
      // The press is the tile's, so the tile comes forward first — the
      // reader's next press should land on what they just acted on.
      if (run) {
        focusTile(sessionName);
        if (hooks.verb) hooks.verb(name, sessionName, el);
      }
      // Anything else keeps its own default action (a disclosure opens, a
      // link follows) and is not carried anywhere.
    });
  }

  function paintState(t, suspended, opts) {
    if (!t || !t.frame) return;
    const o = opts || {};
    const row = record(t.session);
    const word = stateWord(row);
    // A tile the budget took its slot from wears the session window's own
    // badge, drawn by the same function (`paintWinPause`, FloatPool's
    // PAUSE_TEXT, 2.1), and pressing it is that press: the tile comes back
    // into the budget and the one touched longest ago gives its slot up.
    // The badge goes on the window's body, not the window: a tile carries its
    // header bar under the window's head, so a badge laid from the window's
    // top would cover the bar, and its controls must stay pressable while the
    // tile is paused (claunch-canvas-implement-lntx1.3.1.1).
    if (hooks.pause) hooks.pause(t.frame.body, !!suspended, () => focusTile(t.session));
    // The session's word rides on the window's title, where the session
    // window has nothing either: no line under the grid takes its height.
    t.frame.title.dataset.state = row ? (row.archived_at ? "archived" : row.status || "") : "missing";
    t.frame.title.title = row ? `${t.session} — ${word}` : `${t.session} — 이 데몬에 없는 세션`;
    // The tile's header says the same thing the session screen's does: the
    // name, and the state the bar's badge carries. `data-sh` rather than an
    // id, because this is a copy (session-header.js).
    //
    // The focus rule (the user's: the focused tile's header updates as the
    // session screen's does, the others later). A tile that is not the one
    // being read keeps its last values until its own longer floor passes; the
    // caller passes `header: true` when that has, and the dimmed bar is the
    // visible sign that what it shows may be a few seconds old.
    const mine = focused === t.session;
    const since = Date.now() - (t.headerAt || 0);
    const due = o.header !== false
      && (mine ? since >= HEADER_FOCUSED_MS : since >= HEADER_BEHIND_MS);
    if (t.header && due) {
      t.headerAt = Date.now();
      const title = t.header.find("term-title");
      if (title && title.textContent !== t.session) title.textContent = t.session;
      const badge = t.header.find("term-status");
      const status = t.liveStatus || (row ? row.status || "" : "missing");
      if (hooks.header && row) {
        // The session screen's painter, about this tile's session.
        paintTileHeader(t, status);
      } else if (badge) {
        badge.textContent = word;
      }
      if (badge) {
        badge.dataset.state = row ? (row.archived_at ? "archived" : status) : "missing";
      }
      // Whether the row is focusable at all: a held or ended session's tile is
      // a stopped window, and its bar says so the way the session screen's
      // does — the badge carries the word, and the tile's own state line
      // repeats it under the grid.
      const bar = t.header.root;
      if (bar) {
        bar.classList.toggle("tile-held", !!(row && row.held_at));
        bar.classList.toggle("tile-ended", !!(row && row.status === "exited" && !row.held_at));
      }
    }
  }

  /* ---------------------------------------------------------------- */
  /* the live grid (4절 3단계)                                          */
  /* ---------------------------------------------------------------- */

  /* The budget's ceiling, from the daemon's own count (contract 2.1
     「상한 Tmax」): one socket carries `max_channels`, of which the session
     screen's own terminal takes one and two are held back, so a canvas may
     attach at most `Tmax`. The fallback 13 is the page's arithmetic on the
     default 16, kept for a daemon too old to report it. */
  function tmax() {
    let n = 16;
    try {
      const got = hooks.maxChannels ? Number(hooks.maxChannels()) : NaN;
      if (Number.isFinite(got) && got > 0) n = got;
    } catch { /* the page has not read /api/daemon yet */ }
    return Math.max(1, n - 1 - 2);
  }

  /* Is this tile's session something a terminal can be attached to right
     now? A record the daemon does not list is the `missing` of 2.2 (an ended
     window, no retry). A held one is `held` — but only for an AUTOMATIC
     attach: a press on the tile attaches with `wake: true`, and that is the
     wake (2.4 「hold 타일 누름」), so the press path passes `wake` and gets
     through. */
  function attachable(t, wake) {
    const row = record(t.session);
    if (!row) return { ok: false, why: "missing" };
    if (row.held_at && row.status === "exited" && !wake) {
      return { ok: false, why: "held" };
    }
    return { ok: true, why: "" };
  }

  /* Attach this tile's grid to its session over the page's own channel.

     Contract 2.2's three options are what make a canvas of tiles different
     from a tab of terminals: `visit: false` (a tile nobody is reading is not
     a visit), `wake: false` for an automatic attach (opening a canvas must
     not resurrect every held session in it), and `focused` from the tile the
     reader is actually on. `wake: true` is passed only from a press (2.4
     「hold 타일 누름」).

     `openChannel` is app.js's — the ONE channel transport, so a tile does not
     grow a second protocol (contract 3절 「재사용」). With no transport (a
     reduced harness, or a control socket that is down) the tile keeps its
     capture: a stopped window is what 3b already draws. */
  function attachTile(t, opts) {
    if (!t || t.link || !hooks.openChannel || !hooks.terminal) return null;
    const o = opts || {};
    const state = attachable(t, !!o.wake);
    if (!state.ok) {
      t.attachError = state.why;
      paintState(t, pool.isSuspended(t.session));
      return null;
    }
    // A tile that gave its channel up (over the budget, or the page left)
    // kept its grid and the last frame on it; coming back reuses that grid.
    // Building a second one here left the old grid stacked over the new one
    // in the same box (review m-8374a6f6, defect 2).
    const term = t.term || hooks.terminal({
      name: t.session,
      host: t.termHost,
      // Only the tile the reader is on takes keys (contract 2.4).
      focused: () => focused === t.session,
      fontSize: () => tileFont(t),
      presize: () => sizeToSession(t),
      // The grip is held: the grid follows the box, the PTY waits for the
      // release (startDrag's `settle`).
      quiet: () => !!(t.node && t.node.classList.contains("sizing")),
      sizeChip: () => paintTileSize(t),
    });
    if (!term) return null;
    const fresh = term !== t.term;
    t.term = term;
    const link = hooks.openChannel(t.session, {
      focused: !!o.focused,
      wake: !!o.wake,
      visit: false,
      // The tile owns its session's size (th-0cdcb8 m-9bbe2df7): the daemon
      // hands it over at attach when nobody holds it, and when this page's own
      // session screen holds it the tile takes it from there — both are this
      // reader. A size held by another viewer (another tab, a remote daemon,
      // `claunch attach`) is not taken: the tile mirrors that grid and offers
      // the take-size button (paintTileSize).
      steal: !!(hooks.screenHoldsSize && hooks.screenHoldsSize(t.session)),
      // The seed is what the tile's wheel browses (contract 2.4 「시드」), and
      // the daemon sends none on the alternate screen whatever is asked, so
      // asking always is the same rule the session screen follows without a
      // second attach later.
      scrollback: true,
    });
    if (!link) {
      // No transport to carry it (the control socket is down, or this page was
      // given none): the grid that was just built would be a terminal nobody
      // can feed, so a grid built for it goes back rather than sitting idle in
      // the tile. A kept grid stays: it is the tile's last frame.
      if (fresh) {
        try { term.dispose(); } catch { /* a stub with no dispose */ }
        t.term = null;
      }
      return null;
    }
    t.link = link;
    t.attachError = "";
    term.setLink(link);
    const focusedNow = () => focused === t.session;
    // The frame rules are the session screen's (TermView), over this tile's
    // grid. The size ownership is the grid's own state (contract 2.3), which
    // the `init` and `size_owner` frames set: a tile is not the owner until
    // the daemon says so, and while it is not, it mirrors the owner's grid
    // and shrinks the glyphs to show all of it (fitView) instead of
    // resizing a session another viewer sized.
    t.view = TermView.create({
      name: () => t.session,
      term: () => t.term.grid,
      fit: () => t.term.fitView(),
      focused: focusedNow,
      pageFocused: () => !doc().hidden,
      pageHidden: () => doc().hidden === true,
      screen: () => active && !pool.isSuspended(t.session),
      owns: { owner: term.owner, held: term.held },
      sizeChip: () => paintTileSize(t),
      status: (s) => paintTileStatus(t, s),
      onExit: () => { t.attachedPid = null; paintState(t, pool.isSuspended(t.session)); },
      refitSoon: (ms) => t.term.refitSoon(ms),
      resync: () => t.term.resync(),
      repaint: () => {
        if (t.link && t.link.readyState === 1) t.link.send(JSON.stringify({ type: "repaint" }));
      },
      guard: (fn) => t.term.guard(fn),
    });
    link.onmessage = (ev) => {
      if (typeof ev.data !== "string") {
        t.term.writeGrid(new Uint8Array(ev.data));
        return;
      }
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      // The PTY's grid as the daemon has it at this attach: what a tile
      // opened now is sized to (sizeToSession). The poll's records carry no
      // `cols`/`rows` (the session list's field whitelist, daemon/api.py), so
      // this frame is the only place the page learns the size before the
      // tile's own fit claims one.
      if (msg && msg.type === "init" && msg.cols > 0 && msg.rows > 0) {
        t.ptySize = { cols: msg.cols, rows: msg.rows };
      }
      t.view.handleFrame(msg);
      // One chance per open: the `init` fit has run, sized or not, and a
      // later attach (a budget return, a control socket that came back) must
      // not move a box the reader may have dragged since.
      if (msg && msg.type === "init") t.sizeToSession = false;
    };
    link.onopen = () => {
      // The grid shows; its size waits for the daemon's `init`, which says
      // whether this tile holds the size (TermView then fits and claims it, or
      // mirrors the owner's grid). Claiming here, before that frame, sent a
      // resize for a size the tile might not hold (review m-8374a6f6, defect 6).
      t.termHost.hidden = false;
      t.screen.hidden = true;
    };
    link.onclose = (ev) => {
      t.link = null;
      const code = ev && ev.code;
      const why = String((ev && ev.reason) || "");
      if (code === 1011) {
        // `attach_error` reaches this tile as a refused channel
        // (channelFrame's `_ended(1011, reason)`), and 2.2's two reasons are
        // states, not prose: `missing` draws an ended window and never
        // retries, `held` a stopped one a press wakes. Anything else keeps
        // its sentence so the state word says what the daemon said.
        t.attachError = why === "held" || why === "missing" ? why : (why || "refused");
        detachTile(t, { keepTerm: false });
        paintState(t, pool.isSuspended(t.session));
        return;
      }
      if (code === 1006 && active) {
        // The control socket went (2.2): one reattach for the pool, done
        // where the socket's own `onopen` fires — never a per-tile retry.
        t.needsReattach = true;
      }
    };
    return link;
  }

  /* A tile opened from a link or a card starts at the size its session's
     terminal has NOW (th-0cdcb8 m-ed983191 「세션의 '현재' 사이즈로 먼저
     띄워줘. resize로 인한 redraw 일어나지 않을 크기로」): the box is grown or
     shrunk so the fit proposes the record's `cols` × `rows`, and the claim or
     the mirror that follows asks the session for the size it already has —
     the daemon drops a same-size resize (session.py resize), so the program
     repaints nothing. Runs once, from the grid's first fit, because the cell
     it needs exists only once the grid is on screen. A box larger than the
     canvas is cut to the canvas (clampTile), and then the fit does resize. */
  function sizeToSession(t) {
    if (!t || !t.sizeToSession || !t.term || typeof t.term.boxFor !== "function") return;
    // The `init` frame's grid first: the dashboard's poll does not carry the
    // size, so a record is read only where a caller's list does (a harness, a
    // daemon that adds the fields). With neither, this waits for `init` — a
    // fit before it (the grid's first mount) has nothing to size to, and
    // giving up there is what opened every tile at the default box and had
    // its fit shrink the PTY to it (th-0cdcb8 m-115e1410, m-4c3c9e39).
    const row = record(t.session);
    const known = t.ptySize
      || (row && Number(row.cols) > 0 && Number(row.rows) > 0 ? row : null);
    if (!known) return;
    const cols = Number(known.cols);
    const rows = Number(known.rows);
    const need = t.term.boxFor(cols, rows);
    if (!need) return; // no cell yet: the next fit tries again
    t.sizeToSession = false;
    if (t.maxed) return;
    if (typeof globalThis.getComputedStyle !== "function") return;
    const cs = globalThis.getComputedStyle(t.termHost);
    const haveW = parseInt(cs.getPropertyValue("width")) || 0;
    const haveH = parseInt(cs.getPropertyValue("height")) || 0;
    if (!haveW || !haveH) return;
    t.box = { ...t.box, w: t.box.w + need.w - haveW, h: t.box.h + need.h - haveH };
    clampTile(t);
    savePreset();
  }

  /* Take a tile's grid down. `keepTerm` leaves the xterm in place (the tile
     keeps its last frame, the way the session window does when its link is
     closed); otherwise the grid goes with the tile. */
  function detachTile(t, opts) {
    if (!t) return;
    const o = opts || {};
    const link = t.link;
    t.link = null;
    if (link) {
      link.onmessage = null;
      link.onopen = null;
      link.onclose = null;
      // `ChannelLink.close()` sends the `detach` and ends the channel; it
      // does not touch the control socket under it (contract 2.2 「detached」).
      try { link.close(); } catch { /* already gone */ }
    }
    t.view = null;
    t.attachedPid = null;
    if (t.term && typeof t.term.setLink === "function") t.term.setLink(null);
    // No channel, nothing to take: the button goes with the link.
    paintTileSize(t);
    if (!o.keepTerm && t.term) {
      t.term.dispose();
      t.term = null;
    }
    if (t.termHost) t.termHost.hidden = true;
  }

  /* The control socket came back (contract 2.2 「1006」): reattach the live
     members of the pool, once, within the budget. No per-tile retry counter —
     a tile either holds a slot or it does not, and the budget is what decides
     which ones come back. */
  /* Every tile's bar now, instead of on its next header tick: the floor is
     what holds a bar back (paintState's `due`), so it is cleared first. */
  function refreshHeaders() {
    if (!active) return;
    for (const [name, t] of tiles) {
      t.headerAt = 0;
      paintState(t, pool.isSuspended(name));
    }
  }

  /* The page's text size moved. A tile that set no size of its own in its
     window head follows the page's (tileFont), so its grid re-renders at the
     new size and its head's readout says it; then every bar repaints, since
     each carries the page's size in its zoom pill (claunch-1ltfz.3). */
  function fontChanged() {
    for (const [, t] of tiles) {
      if (t.font != null) continue;
      paintZoom(t);
      if (t.term && typeof t.term.setFont === "function") t.term.setFont();
    }
    refreshHeaders();
  }

  function reattachAll() {
    if (!active) return;
    // Every channel is gone when the control socket was, so this is the
    // restore path in full: the budget's members, no wake, no visit.
    for (const [, t] of tiles) t.needsReattach = false;
    restoreAttach();
  }

  /* A live `state` frame for this tile: the same word the session screen's
     badge takes from it, so a tile's bar follows its session as it happens
     rather than on the next dashboard tick. The rail's spelling is not in the
     frame (it carries the bare status), so the badge says the status and the
     record's fuller word lands on the next `paintState`. */
  /* The tile's lookup for the session screen's painter: the header copy's
     controls by their `data-sh` names, and the boxes the tile keeps outside
     its header under the session screen's ids for them. */
  function tileFind(t) {
    return (id) => (id === "term-procs" ? t.procs || null : t.header.find(id));
  }
  /* The session screen's painter about this tile's session (app.js
     paintHeaderState, host "canvas"). A line it opened or folded changes the
     box the grid has, so the grid refits. */
  function paintTileHeader(t, status) {
    const resized = hooks.header(t.session, status, tileFind(t), {
      focused: focused === t.session,
      // The viewer's per-tile values (plan c3-conn, c3-view): the channel the
      // conn chip grades and the body the CLI|HTML pair shows.
      link: t.link || null,
      mode: t.mode === "html" ? "html" : "cli",
    });
    paintTileLink(t);
    if (resized && t.term && typeof t.term.refitSoon === "function") t.term.refitSoon(60);
  }
  /* The tile's link chip, by the session screen's wording (app.js
     syncLinkChip): up while the tile has no channel and a press can give it
     one — not for an ended session (`missing`) or one a hold stopped (the
     tile's own state word says those), not while the budget took the slot,
     and not on a canvas that is not on screen. */
  function paintTileLink(t) {
    if (!t || !t.header) return;
    const chip = t.header.find("term-link");
    if (!chip) return;
    const why = t.attachError || "";
    const down = active && !t.link && !!t.term && !pool.isSuspended(t.session)
      && why !== "missing" && why !== "held";
    chip.classList.toggle("hidden", !down);
    // The screen's colour for a link a press can bring back (`.link-chip.lost`).
    chip.classList.toggle("lost", down);
    if (down) {
      chip.textContent = "disconnected ⟳";
      chip.title = "this tile's channel dropped; press to attach it again";
    }
  }

  /* The tile's take-size button, by the session screen's rule
     (app.js renderSizeChip): up only while another viewer holds the size, so
     this tile mirrors a grid it did not choose. */
  function paintTileSize(t) {
    if (!t || !t.header) return;
    const chip = t.header.find("term-size");
    if (!chip) return;
    const term = t.term;
    const hide = !term || !t.link || !term.owner || term.owner.get() || !term.held.get();
    chip.classList.toggle("hidden", hide);
  }

  function paintTileStatus(t, status) {
    if (!t || !status) return;
    const live = { status };
    const word = stateWord(live) || status;
    if (t.frame) t.frame.title.dataset.live = word;
    t.liveStatus = status;
    if (!t.header) return;
    const badge = t.header.find("term-status");
    if (hooks.header && record(t.session)) {
      paintTileHeader(t, status);
    } else if (badge) {
      badge.textContent = word;
    }
    if (badge) badge.dataset.state = status;
  }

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
      // A tile that is attached draws its own grid: asking the daemon for a
      // capture of the same session would be a second, slower copy of what
      // the channel is already delivering.
      if (t.link) continue;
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
    const was = focused;
    focused = name;
    pool.touch(name);
    frontSession(name);
    if (pool.isSuspended(name)) pool.resume(name);
    // The session tab bar reads a press on a tile the way it reads opening
    // the session's page: that session becomes the most recently used tab
    // (th-0cdcb8 m-e3be14c1). app.js owns the tab list.
    if (hooks.visit) hooks.visit(name);
    for (const [key, other] of tiles) {
      const mine = key === name;
      other.node.classList.toggle("focused", mine);
      // Exactly one tile is focused (contract 2.4), and the daemon is told:
      // a channel that is not the one being read does not count as somebody
      // looking, and a tile that has just become the focused one starts its
      // visit. Two tiles' statuses are enough -- the one that lost focus and
      // the one that gained it -- so the rest are left alone.
      if ((mine || key === was) && other.link && hooks.setLinkFocus) {
        hooks.setLinkFocus(other.link, mine);
      }
    }
    // A tile the reader just pressed has to be showing something: attach it
    // if it is not, and wake a held session because a press is what asks.
    if (!t.link) attachTile(t, { focused: true, wake: true });
    else if (hooks.setLinkFocus) hooks.setLinkFocus(t.link, true);
    syncBudget();
    // Focus moved, so the new tile's header is read at once rather than
    // waiting out its own floor: the reader is looking at it, and the value
    // they see has to be the one the session screen would show. The tile that
    // lost focus keeps what it has until its longer floor passes (`paintState`
    // reads the focus on every call), which is the delay the dimmed bar
    // promises.
    paintState(t, pool.isSuspended(name), { header: true });
    if (was && was !== name) {
      const prev = tiles.get(was);
      if (prev) paintState(prev, pool.isSuspended(was), { header: true });
    }
    savePreset();
  }

  /* One attention event about a tile (attention.js); nothing when the
     module is not on the page. */
  function attn(kind, name, pane) {
    const a = globalThis.ClaunchAttention;
    if (a && typeof a.note === "function") {
      // A tile is the session itself (`pane: "canvas"`); a panel window names
      // its pane, with the same ref shape the session screen's panes file
      // (`<kind>:<session>`).
      a.note(kind, pane
        ? { session: name, pane, ref: pane + ":" + name }
        : { session: name, pane: "canvas", ref: "s:" + name });
    }
  }

  function toggleMax(t) {
    if (!t) return;
    if (!t.maxed) {
      attn("tile.maximize", t.session);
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
    // ⤢ changes the column as much as a drag does, so the header refits and
    // the grid re-measures here too.
    refitTile(t);
    savePreset();
  }

  /* Re-measure one tile after its box changed: the header gives up or takes
     back space in the new column (4절 단계 B), and the grid asks the PTY for
     the new cols/rows (contract 2.3, one frame per settle). */
  function refitTile(t) {
    if (!t) return;
    if (t.header && globalThis.Toolbar && typeof Toolbar.of === "function") {
      try {
        const fit = Toolbar.of(t.headerHost);
        if (fit && typeof fit.refit === "function") fit.refit();
      } catch { /* a reduced harness */ }
    }
    // The grid needs no call here: its box changed, and the box's observer
    // (TermFit.watch in addTile) refits it.
  }
  function closeTile(name) {
    const t = tiles.get(name);
    if (!t) return;
    // A pane window belongs to its tile's session: closing the tile closes
    // them, so no window is left on the canvas for a session that is not.
    for (const w of [...panels.values()]) if (w.session === name) closePanel(w.key);
    // The grid goes before the node: a channel left attached to a tile that
    // is no longer on the canvas is a viewer nobody is looking at, which is
    // exactly what the daemon's viewer count is not supposed to hold.
    detachTile(t, { keepTerm: false });
    stopTileTranscript(t);
    if (t.header) {
      try { t.header.unmount(); } catch { /* the harness has no mounts */ }
      t.header = null;
    }
    // forget() before unregister(): the tile is gone from the canvas, so
    // nothing about it may be resumed by a later sync.
    pool.forget(name);
    pool.unregister(name);
    if (t.unwatch) t.unwatch();
    if (t.node.parentNode) t.node.parentNode.removeChild(t.node);
    tiles.delete(name);
    dropFromStack(tileId(name));
    if (focused === name) focused = "";
    // A tile is removed only when the reader closes it — a session that
    // disappears from the daemon keeps its place (2.6 「사라진 세션」).
    savePreset();
    syncBudget();
    drawHead();
  }

  /* ---------------------------------------------------------------- */
  /* panel windows (contract e6w1s 4절 2단계, claunch-canvas-implement-  */
  /* lntx1.5)                                                           */
  /* ---------------------------------------------------------------- */

  /* A tile's session panes — its threads, its run, its plan, its shell and
     the rest — open on the canvas as windows of their own instead of taking
     the reader to the session screen. Each window is one (session, slot):
     the conversation pane's three modes share the slot "talk", as they share
     one window on the session screen. What a window draws is an instance of
     its own (app.js mountPaneInstance), so two windows of the same kind --
     two sessions' threads, or this canvas's run and the session screen's --
     never stop each other's polls or draw over each other.

     A window is not a member of the pool: the budget counts terminal
     channels, and a pane holds none. It shares the tiles' band of ranks, so a
     press raises it over the tiles the same way. */
  const PANEL_W = 420;
  const PANEL_H = 360;
  const TALK = ["threads", "qa", "both"];

  function slotOf(kind) { return TALK.includes(kind) ? "talk" : kind; }
  function panelKey(session, kind) { return `${session}\u0001${slotOf(kind)}`; }

  function canDraw(kind) {
    if (!hooks.pane) return false;
    const kinds = hooks.paneKinds ? hooks.paneKinds() : [];
    return Array.isArray(kinds) && kinds.includes(kind);
  }

  function panelTitle(session, kind) {
    const name = hooks.paneTitle ? hooks.paneTitle(kind) : kind;
    return `${name} · ${session}`;
  }

  /* The box a window opens in when nothing was saved: beside its tile, on the
     tile's left, so the pane and the session it belongs to are read together. */
  function panelBox(session) {
    const t = tiles.get(session);
    const off = (panels.size % 6) * STEP;
    if (!t) return { w: PANEL_W, h: PANEL_H, right: 24 + off, bottom: 24 + off };
    return { w: PANEL_W, h: Math.max(PANEL_H, t.box.h),
             right: t.box.right + t.box.w + 12 + off, bottom: t.box.bottom + off };
  }

  function paintPanelBox(w) {
    w.box = pool.clampBox(w.box, w.box, boardRect(), 0);
    const n = w.node;
    n.style.width = `${w.box.w}px`;
    n.style.height = `${w.box.h}px`;
    n.style.right = `${w.box.right}px`;
    n.style.bottom = `${w.box.bottom}px`;
  }

  /* Open (or bring forward) one pane of a tile's session. `spec` is a saved
     window: its box, its scale and, for the conversation window, the mode it
     was in. */
  function openPanel(session, kind, spec) {
    if (!board || !session || !canDraw(kind)) return null;
    const key = panelKey(session, kind);
    const had = panels.get(key);
    if (had) {
      if (had.kind !== kind) setPanelMode(had, kind);
      focusPanel(had);
      return had;
    }
    const s = spec || {};
    const node = el("div", "float-win canvas-panel");
    node.dataset.session = session;
    node.dataset.slot = slotOf(kind);
    board.append(node);
    const def = panelBox(session);
    const w = {
      panel: true, key, session, kind, node, frame: null, handle: null,
      scale: Number(s.scale) > 0 ? Number(s.scale) : 1,
      box: { w: Number(s.w) || def.w, h: Number(s.h) || def.h,
             right: s.right != null ? Number(s.right) : def.right,
             bottom: s.bottom != null ? Number(s.bottom) : def.bottom },
    };
    panels.set(key, w);
    const frame = globalThis.SplitFrame ? SplitFrame.mount(node, {
      kind: slotOf(kind),
      title: panelTitle(session, kind),
      float: true,
      scale: w.scale,
      onScale: (z) => { w.scale = z; savePreset(); },
      onClose: () => closePanel(key),
      // The canvas is already the floating surface: a pane window has no
      // column to dock back into, so the float box says nothing here.
      onFloat: () => { if (w.frame) w.frame.setFloat(true); },
    }) : null;
    w.frame = frame || { root: node, head: node, body: node, lead: null, grip: null,
                         setFloat() {}, setScale() {} };
    const floatBox = node.querySelector ? node.querySelector(".split-frame-float") : null;
    if (floatBox) floatBox.hidden = true;
    w.body = w.frame.body;
    if (w.frame.head && w.frame.head !== node) {
      w.frame.head.addEventListener("pointerdown", (ev) => startDrag(ev, w, "move"));
    }
    if (w.frame.grip) w.frame.grip.addEventListener("pointerdown", (ev) => startDrag(ev, w, "size"));
    // A press on the window is a change of the stacking order, so it is saved
    // like a press on a tile is (focusTile): a reload restores the order the
    // reader left, panels included.
    node.addEventListener("pointerdown", () => focusPanel(w), true);
    node.addEventListener("focusin", () => attn("panel.focus", session, w.kind));
    // A window that opens is the pane the reader asked for, so it comes up
    // the way a press on it does; a restore re-orders everything afterwards.
    frontPanel(w);
    paintPanelBox(w);
    drawPanel(w);
    attn("panel.open", session, w.kind);
    paintPaneButtons(session);
    savePreset();
    return w;
  }

  /* Draw the window's content: one instance of that pane, of this session.
     Called when it opens and when the canvas comes back on screen. */
  function drawPanel(w) {
    if (!w || w.handle || !active || !hooks.pane) return;
    try {
      w.handle = hooks.pane(w.kind, w.body, w.session, {
        lead: w.frame.lead || null,
        // A conversation tab press moves this window's mode; it is this
        // window's choice, so the canvas writes it down.
        onMode: (m) => setPanelMode(w, m),
      }) || null;
    } catch {
      w.handle = null;
    }
    if (!w.handle && w.body) {
      w.body.replaceChildren(el("p", "wf-note", "이 패널을 그릴 수 없다"));
    }
  }

  /* Stop what the window draws and keep the window: its poll, its socket. */
  function stopPanel(w) {
    if (!w || !w.handle) return;
    try { w.handle.unmount(); } catch { /* the pane is gone already */ }
    w.handle = null;
  }

  function closePanel(key) {
    const w = panels.get(key);
    if (!w) return;
    stopPanel(w);
    if (globalThis.SplitFrame) SplitFrame.unmount(w.node);
    if (w.node.parentNode) w.node.parentNode.removeChild(w.node);
    panels.delete(key);
    dropFromStack(panelId(key));
    paintPaneButtons(w.session);
    savePreset();
  }

  /* The conversation window's tabs: the same window, another mode. */
  function setPanelMode(w, mode) {
    if (!w || w.kind === mode || !TALK.includes(mode)) return;
    w.kind = mode;
    if (w.handle && typeof w.handle.setMode === "function") w.handle.setMode(mode);
    const title = w.frame && w.frame.root && w.frame.root.querySelector
      ? w.frame.root.querySelector(".split-frame-title") : null;
    if (title) title.textContent = panelTitle(w.session, mode);
    paintPaneButtons(w.session);
    savePreset();
  }

  /* A header button press on a tile: the session screen's toggle, made on
     the canvas. Pressing the lit button closes its window; the two
     conversation buttons share one window, as `splitAfterPress` does on the
     session screen (a press on the one that is on in "both" takes only its
     column away, a press on the other one adds its column). */
  function togglePanel(session, kind) {
    const w = panels.get(panelKey(session, kind));
    if (!w) { openPanel(session, kind); return; }
    if (!TALK.includes(kind) || w.kind === kind) { closePanel(w.key); return; }
    if (w.kind === "both") { setPanelMode(w, kind === "qa" ? "threads" : "qa"); return; }
    setPanelMode(w, "both");
    focusPanel(w);
  }

  function focusPanel(w, opts) {
    if (!w) return;
    frontPanel(w);
    if (!(opts && opts.quiet)) savePreset();
  }

  /* A card or a rail pill that points at one pane of a session (contract
     2.5 「패널 동반」): the session's tile and that pane's window come up
     together. Unlike a header press this never closes anything — a window
     already up comes forward, and a conversation window gains the column it
     was asked for ("both"), as `showPaneChoice` does on the session screen.
     Returns the window, or null when the pane cannot be drawn here. */
  function showPanel(session, kind) {
    if (!active || !session || !canDraw(kind)) return null;
    if (!tiles.has(session)) openTile(session, {});
    if (!tiles.has(session)) return null;
    const w = panels.get(panelKey(session, kind));
    if (!w) return openPanel(session, kind);
    if (TALK.includes(kind) && !panelShows(session, kind)) {
      setPanelMode(w, "both");
    }
    focusPanel(w);
    return w;
  }

  /* Is this pane of this session up on the canvas? (The conversation buttons
     read the window's mode: "both" lights both.) */
  function panelShows(session, kind) {
    const w = panels.get(panelKey(session, kind));
    if (!w) return false;
    if (!TALK.includes(kind)) return true;
    return w.kind === kind || w.kind === "both";
  }

  /* The tile's pane buttons read pressed while their window is up, the way
     the session screen's do while their pane is (`aria-pressed`). */
  function paintPaneButtons(session) {
    const t = tiles.get(session);
    if (!t || !t.header) return;
    for (const [id, kind] of Object.entries(paneTable())) {
      const b = t.header.find(id);
      if (b && b.setAttribute) b.setAttribute("aria-pressed", String(panelShows(session, kind)));
    }
  }

  /* ---- drag and resize ---- */

  function startDrag(ev, t, kind) {
    if (!t || (ev.button != null && ev.button !== 0)) return;
    // A press on a control is the control's, not the tile's.
    const tag = (ev.target && ev.target.tagName) || "";
    if (kind === "move" && /^(BUTTON|INPUT|SELECT|TEXTAREA|A)$/.test(tag)) return;
    const rect = boardRect();
    const start = { x: ev.clientX, y: ev.clientY, ...t.box };
    // A panel window is dragged with the same rules; pressing it raises the
    // panel, not its session's tile.
    if (t.panel) focusPanel(t);
    else focusTile(t.session);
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
      // The box changed, so two things have to be measured again: the header
      // gives up or takes back space in the new column (4절 단계 B), and the
      // grid asks the PTY for the new cols/rows (2.3, one frame per settle).
      if (kind === "size" && !t.panel) {
        refitTile(t);
        if (t.term && typeof t.term.settle === "function") t.term.settle();
      }
      savePreset();
    };
    globalThis.addEventListener("pointermove", move);
    globalThis.addEventListener("pointerup", up);
    if (ev.preventDefault) ev.preventDefault();
  }

  /* ---------------------------------------------------------------- */
  /* budget                                                             */
  /* ---------------------------------------------------------------- */

  /* The budget's slots are the channels (contract 2.1: the LRU decides which
     tiles hold a slot, and a slot is what a terminal costs). So a tile that
     loses its slot gives back its channel — the daemon stops holding a viewer
     nobody is drawing — and a tile that regains one attaches, with
     `wake: false`: coming back into the budget is not a press. */
  function syncBudget() {
    if (!board) return null;
    pool.setActive(active);
    const out = pool.sync({ budget: budget() });
    for (const [key, t] of tiles) {
      const suspended = pool.isSuspended(key);
      paintState(t, suspended);
      if (suspended && t.link) detachTile(t, { keepTerm: true });
    }
    if (active) restoreAttach();
    drawCount();
    return out;
  }

  /* ---------------------------------------------------------------- */
  /* presets                                                            */
  /* ---------------------------------------------------------------- */

  function clearBoard() {
    quiet += 1;
    try {
      for (const key of [...panels.keys()]) closePanel(key);
      for (const name of [...tiles.keys()]) closeTile(name);
    } finally {
      quiet -= 1;
    }
    tiles = new Map();
    panels = new Map();
    stack = [];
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
      // A restored tile opens the way a pressed one does: at its session's
      // PTY grid and the page's text size, with only its saved place kept
      // (plan q2, user decision 2026-11-18). Keeping the saved box had every
      // restored tile resize its session to that box the moment the canvas
      // opened — 460×300 shrank a session to 55×14.
      members.forEach((m, i) => {
        const t = addTile(m.session, { ...m, font: null,
          use: Number.isFinite(Number(m.use)) ? Number(m.use) : i });
        if (t) t.sizeToSession = true;
      });
      // The panel windows, each with its saved box and scale. One whose tile
      // is not on this canvas is not restored: a pane window is a pane of a
      // tile's session (claunch-canvas-implement-lntx1.5).
      const saved = (Array.isArray(p.panels) ? p.panels : [])
        .filter((w) => w && w.session && w.kind && tiles.has(w.session));
      for (const w of saved) openPanel(w.session, w.kind, w);
      // The stack, rebuilt from the saved numbers: back to front by the z each
      // window was saved at. An older preset can carry numbers the stack did
      // not write -- two windows on one value, or values off the old band --
      // so a tie keeps the saved order (tiles as `members` lists them, then
      // panels as `panels` lists them) and the numbers themselves are only
      // read for their order: `paintStack` writes fresh ones from the index.
      const ranks = [
        ...(p.members || []).filter((m) => m && m.session)
          .map((m, i) => ({ id: tileId(m.session), z: Number(m.z) || 0, i })),
        ...saved.map((w, j) => ({ id: panelId(panelKey(w.session, w.kind)),
                                  z: Number(w.z) || 0, i: 100000 + j })),
      ].filter((r) => stackNode(r.id));
      ranks.sort((a, b) => (a.z - b.z) || (a.i - b.i));
      // Two saved entries of one conversation window (its threads and qa
      // modes) are one window: it keeps the place of the later one.
      const seen = new Set();
      const back = [];
      for (let i = ranks.length - 1; i >= 0; i -= 1) {
        if (seen.has(ranks[i].id)) continue;
        seen.add(ranks[i].id);
        back.unshift(ranks[i].id);
      }
      stack = [...stack.filter((id) => !seen.has(id)), ...back];
      paintStack();
    } finally {
      quiet -= 1;
    }
    focused = (current() && current().focus && tiles.has(current().focus))
      ? current().focus : "";
    for (const [key, t] of tiles) {
      t.node.classList.toggle("focused", key === focused);
      // A restored canvas attaches with `wake: false` and `visit: false`
      // (contract 2.2 「복원·프리셋 전환」): opening a canvas is not a reason
      // for every held session in it to run, and a tile nobody has read is not
      // a visit. The budget decides which ones attach at all, so this loop
      // runs after `syncBudget` below.
      t.needsReattach = false;
    }
    syncBudget();
    restoreAttach();
    drawHead();
  }

  /* Attach the tiles that hold a budget slot and are not attached yet. This is
     the restore path (2.2): no wake, no visit, focused only for the one tile
     the preset says was focused. A tile that is over the budget attaches
     nothing until the LRU gives it a slot back, and a held session is left
     held (`held` is drawn as a stopped window a press wakes). */
  function restoreAttach() {
    if (!active) return;
    // The cap counts channels this SOCKET carries, not tiles on the board: a
    // tile that is already attached holds one, and leaving it out of the count
    // would let a board of N attached tiles add Tmax more.
    let used = 0;
    for (const [, t] of tiles) if (t.link) used += 1;
    const cap = tmax();
    // Most recently used first, so the tiles that attach are the ones the
    // preset says the reader touched last (2.1 「순서」).
    const order = pool.order();
    for (const name of order) {
      if (used >= cap) break;
      const t = tiles.get(name);
      if (!t || t.link) continue;
      if (pool.isSuspended(name)) continue;
      if (attachTile(t, { focused: name === focused, wake: false })) used += 1;
    }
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
    if (changed) {
      loadPresets();
      placePreset();
    } else {
      // The same canvas coming back on screen: the tiles kept their frames
      // when `stop()` took their channels away, so the budget is re-applied
      // (which is also what reattaches them) instead of rebuilding the board.
      syncBudget();
      restoreAttach();
      drawHead();
      for (const [, w] of panels) drawPanel(w);
      for (const [, t] of tiles) if (t.mode === "html") setTileMode(t, "html", { save: false });
    }
  }

  function stop() {
    if (!active) return;
    savePreset();
    active = false;
    pool.setActive(false);
    // Leaving the page takes every tile's channel with it (contract 2.1: a
    // surface nobody is looking at keeps no link — the same rule the session
    // screen's parked sockets follow). The tiles keep their DOM and their last
    // frame; coming back attaches them again with `wake: false`.
    for (const [, t] of tiles) detachTile(t, { keepTerm: true });
    // A tile's HTML view stops reading with the page; the tile keeps its
    // mode and `open()` starts the view again.
    for (const [, t] of tiles) stopTileTranscript(t);
    // A pane window keeps its frame and box; what it draws (a poll, a shell
    // socket) stops with the page, as a tile's channel does, and comes back
    // when the canvas is on screen again.
    for (const [, w] of panels) stopPanel(w);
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
    // A tile opened now starts at its session's present grid (sizeToSession);
    // a preset's tile keeps the box the reader left it at.
    if (t) { t.sizeToSession = true; focusTile(name); }
    drawHead();
    return t;
  }

  /* The way out of the canvas for one session: the tile head's ⧉, and what
     an address typed by hand or an external link already does. */
  function openInSessionScreen(name) {
    if (!name) return;
    location.hash = "#/s/" + encodeURIComponent(name);
  }

  /* Repaint from the dashboard's poll, with no request of its own.

     A tile that holds a channel is drawing its own live grid, so it asks for
     no capture: the read exists for a tile that is stopped (over the budget,
     held, exited, or refused), and for those it is still at most once per
     `SCREEN_EVERY_MS`. The read is not awaited: this call is the dashboard's
     tick, and a canvas that made it wait on five screens would hold up
     everything else the tick draws. */
  function refresh() {
    if (!active || doc().hidden === true) return;
    for (const [key, t] of tiles) {
      const suspended = pool.isSuspended(key);
      paintState(t, suspended, { header: true });
      // A tile over the budget is a picture: it asks nothing of the daemon
      // (contract 2.1, and the timers/procs the session rail also skips for a
      // session that is not drawing). What it shows is its last frame.
      if (suspended) t.readAt = Date.now();
    }
    fillAddPick();
    drawCount();
    readScreens();
  }

  return {
    // The one hook app.js calls: the page's request layer (`api`), handed
    // over through a spec rather than read off a global.
    create,
    open, stop, covers, openTile, refresh, closeTile, focusTile, switchTo,
    stackOrder: () => stack.slice(),
    // The panel windows (claunch-canvas-implement-lntx1.5): a header press's
    // toggle, a card's "bring it up", and the reads the checks compare.
    togglePanel, showPanel,
    closePanel: (session, kind) => closePanel(panelKey(session, kind)),
    panelShows,
    panel: (session, kind) => panels.get(panelKey(session, kind)) || null,
    get panels() {
      return [...panels.values()].map((w) => ({ session: w.session, kind: w.kind }));
    },
    // The control socket came back: app.js calls this from its `onopen`
    // (contract 2.2 「1006」), which is the ONE place a canvas reattaches.
    reattach: reattachAll,
    // A header value the page keeps for every mount moved (the procs and
    // landing lines' fold, a tile's procs answer): every tile's bar is
    // repainted now rather than on its next header tick (claunch-1ltfz.3).
    refreshHeaders,
    // The page's text size moved (app.js setFontSize): the tiles that follow
    // it refit, and every tile's readouts repaint.
    fontChanged,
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
