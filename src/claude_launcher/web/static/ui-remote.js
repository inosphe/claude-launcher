/* A desk controller drives this tab (claunch-h2fou, daemon/ui_remote.py).

   The tab tells the daemon, on its control socket, which browser it belongs
   to (`ui_hello`: a client id kept in localStorage, so every tab of one
   browser shares it, and a label the person can change) and what it shows
   (`ui_state`: focused or not, the session on screen, the sessions a
   prev/next key would go to, and the panes a pane key may name). The daemon
   hands a key's request back as a `ui_command` frame, and `command()` below
   is the only place one is acted on: the daemon does not interpret it.

   The recent sessions are this tab's own: every session the address opens
   moves to the end of the list, and prev/next move a cursor inside it
   without reordering it, so pressing prev twice goes two sessions back
   instead of bouncing between the last two. */
(function () {
  "use strict";

  const ID_KEY = "claunch.ui.client_id";
  const LABEL_KEY = "claunch.ui.label";
  const RECENT_KEY = "claunch.ui.recent";
  const RECENT_MAX = 20;

  function storage(kind) {
    try { return kind === "local" ? globalThis.localStorage : globalThis.sessionStorage; }
    catch { return null; }
  }

  function clientId() {
    const ls = storage("local");
    let id = ls && ls.getItem(ID_KEY);
    if (!id || !/^[A-Za-z0-9_-]{1,64}$/.test(id)) {
      const bytes = new Uint8Array(9);
      (globalThis.crypto || { getRandomValues: (a) => a.map(() => Math.random() * 256) })
        .getRandomValues(bytes);
      id = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
      try { ls && ls.setItem(ID_KEY, id); } catch { /* private mode: per page */ }
    }
    return id;
  }

  function defaultLabel() {
    const ua = (globalThis.navigator && navigator.userAgent) || "";
    const browser = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox"
      : /Chrome\//.test(ua) ? "Chrome" : /Safari\//.test(ua) ? "Safari" : "Browser";
    const os = /Windows/.test(ua) ? "Windows" : /Mac OS X/.test(ua) ? "macOS"
      : /Android/.test(ua) ? "Android" : /Linux/.test(ua) ? "Linux" : "";
    return os ? `${browser} · ${os}` : browser;
  }

  function label() {
    const ls = storage("local");
    const named = ls && ls.getItem(LABEL_KEY);
    return (named && named.trim()) || defaultLabel();
  }

  /* --- recent sessions ------------------------------------------------- */
  function readRecent() {
    const ss = storage("session");
    try {
      const held = JSON.parse((ss && ss.getItem(RECENT_KEY)) || "null");
      if (held && Array.isArray(held.list)) {
        const list = held.list.filter((n) => typeof n === "string" && n).slice(-RECENT_MAX);
        const cursor = Number.isInteger(held.cursor) ? held.cursor : list.length - 1;
        return { list, cursor: Math.max(-1, Math.min(cursor, list.length - 1)) };
      }
    } catch { /* a corrupt entry starts over */ }
    return { list: [], cursor: -1 };
  }
  let recent = readRecent();
  function saveRecent() {
    const ss = storage("session");
    try { ss && ss.setItem(RECENT_KEY, JSON.stringify(recent)); } catch { /* full */ }
  }

  /* The session an address names, or "". */
  function sessionOf(hash) {
    if (typeof parseHash !== "function") return "";
    const r = parseHash(hash || "");
    return r && r.page === "terminal" && r.name ? r.name : "";
  }

  /* A session the person (or a key) opened. A step's own landing keeps the
     order: it is already in the list where the cursor points. */
  function visited(name) {
    if (!name) return;
    if (recent.list[recent.cursor] === name) return;
    recent.list = recent.list.filter((n) => n !== name);
    recent.list.push(name);
    if (recent.list.length > RECENT_MAX) recent.list = recent.list.slice(-RECENT_MAX);
    recent.cursor = recent.list.length - 1;
    saveRecent();
  }

  function neighbour(step) {
    const at = recent.cursor + step;
    return at >= 0 && at < recent.list.length ? recent.list[at] : "";
  }

  /* --- telling the daemon ----------------------------------------------- */
  function say(frame) {
    return typeof controlSay === "function" ? controlSay(frame) : false;
  }

  function panes() {
    return typeof ADDRESS_PANES !== "undefined" && Array.isArray(ADDRESS_PANES)
      ? ADDRESS_PANES.slice() : [];
  }

  function focused() {
    try {
      return document.visibilityState === "visible" && document.hasFocus();
    } catch { return false; }
  }

  function state() {
    return {
      type: "ui_state",
      focused: focused(),
      session: sessionOf(location.hash),
      prev: neighbour(-1),
      next: neighbour(1),
      panes: panes(),
    };
  }

  let helloOn = null;          // the socket the last hello went out on
  function hello() {
    if (typeof controlSock === "undefined" || !controlSock) return;
    if (say({ type: "ui_hello", client_id: clientId(), label: label() })) {
      helloOn = controlSock;
      say(state());
    }
  }

  function report() {
    if (typeof controlSock !== "undefined" && controlSock && controlSock !== helloOn) hello();
    else say(state());
  }

  /* --- acting on a key ---------------------------------------------------- */
  function go(name) {
    if (!name) return false;
    if (typeof openSession === "function") openSession(name, {});
    else location.hash = "#/s/" + encodeURIComponent(name);
    return true;
  }

  function step(by) {
    const name = neighbour(by);
    if (!name) return false;
    recent.cursor += by;
    saveRecent();
    go(name);
    report();
    return true;
  }

  /* Close `pane` on `name` if the session screen shows it; false when it is
     not showing (or the layout helpers are absent, as on the canvas), so the
     caller opens it instead. threads and qa share one "both" pane: closing
     one of them leaves the other. */
  function hidePane(name, pane) {
    if (typeof sessLayoutFor !== "function" || typeof setSessLayout !== "function") return false;
    if (globalThis.CanvasPage) return false;
    const talk = pane === "threads" || pane === "qa";
    const other = pane === "qa" ? "threads" : "qa";
    const lay = sessLayoutFor(name) || {};
    if (lay.float) {
      const shown = Array.isArray(lay.floatPanes) ? lay.floatPanes : [];
      if (shown.includes(pane)) {
        setSessLayout(name, { floatPanes: shown.filter((k) => k !== pane) });
        return true;
      }
      if (talk && shown.includes("both")) {
        setSessLayout(name, { floatPanes: shown.map((k) => (k === "both" ? other : k)) });
        return true;
      }
      return false;
    }
    if (!lay.split) return false;
    if (lay.pane === pane) { setSessLayout(name, { split: false }); return true; }
    if (talk && lay.pane === "both") { setSessLayout(name, { pane: other }); return true; }
    return false;
  }

  const ACTIONS = {
    open_session(args) { return go(String(args.session || "")); },
    session_prev() { return step(-1); },
    session_next() { return step(1); },
    open_pane(args) {
      const pane = String(args.pane || "");
      const session = String(args.session || "") || sessionOf(location.hash);
      if (!pane || !session || !panes().includes(pane)) return false;
      // `item` names the question or thread to land on (a QA key's oldest
      // waiting question); openSessionPane opens the pane alone without one.
      const item = String(args.item || "");
      // A pane key toggles: the pane already showing on the session on
      // screen is closed. A press that names an item always opens.
      if (!item && args.toggle !== false && session === sessionOf(location.hash) && hidePane(session, pane)) return true;
      if (typeof openSessionPane === "function") openSessionPane(session, pane, item, String(args.mid || ""));
      else location.hash = `#/s/${encodeURIComponent(session)}?pane=${encodeURIComponent(pane)}`;
      return true;
    },
    /* Open the session a gate request came from and put that request's
       card up: a card hidden by hand, by Remind or kept quiet at page load
       comes back (the dashboard's own "Show card"), then scrolls into view.
       The card lives in the notice stack, not on the session screen. */
    show_gate(args) {
      const type = String(args.type || "");
      const rid = String(args.rid || "");
      const session = String(args.session || "");
      if (!type || !rid) return false;
      if (session) go(session);
      if (typeof gateUnhide === "function") gateUnhide(type, rid);
      const key = `${type}-gate-${rid}`;
      const reveal = () => {
        const card = typeof notices !== "undefined" && notices.get ? notices.get(key) : null;
        if (card && card.node && card.node.scrollIntoView) card.node.scrollIntoView({ block: "nearest" });
        return !!card;
      };
      // the card is (re)built by the gate refresh gateUnhide starts
      if (!reveal()) setTimeout(reveal, 400);
      return true;
    },
    open_hash(args) {
      const hash = String(args.hash || "");
      if (!hash.startsWith("#/")) return false;
      location.hash = hash;
      return true;
    },
  };

  function command(msg) {
    const fn = msg && Object.prototype.hasOwnProperty.call(ACTIONS, msg.action)
      ? ACTIONS[msg.action] : null;
    if (!fn) return false;
    try { return fn(msg.args && typeof msg.args === "object" ? msg.args : {}); }
    catch (err) { console.warn("ui_command failed", msg.action, err); return false; }
  }

  function setLabel(name) {
    const ls = storage("local");
    try {
      if (name && String(name).trim()) ls && ls.setItem(LABEL_KEY, String(name).trim().slice(0, 80));
      else ls && ls.removeItem(LABEL_KEY);
    } catch { /* not kept */ }
    helloOn = null;
    report();
    return label();
  }

  function start() {
    visited(sessionOf(location.hash));
    globalThis.addEventListener("hashchange", () => {
      visited(sessionOf(location.hash));
      report();
    });
    for (const ev of ["focus", "blur"]) globalThis.addEventListener(ev, report);
    document.addEventListener("visibilitychange", report);
    // The control socket is replaced on reconnect and when the page moves it
    // onto a P2P channel; a new socket needs its own hello.
    setInterval(() => {
      if (typeof controlSock !== "undefined" && controlSock && controlSock !== helloOn) hello();
    }, 2000);
  }

  globalThis.UiRemote = {
    connected: hello, command, setLabel, label, clientId,
    // for the harness and the console
    _recent: () => ({ list: recent.list.slice(), cursor: recent.cursor }),
    _visited: visited,
  };
  if (typeof document !== "undefined") {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
    else start();
  }
})();
