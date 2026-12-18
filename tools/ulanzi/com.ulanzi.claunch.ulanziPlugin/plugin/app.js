// claunch for Ulanzi Deck: the main service (claunch-h2fou).
//
// Keys show what is waiting in claunch and drive the dashboard in a browser
// through the daemon (POST /api/ui/command, daemon/ui_remote.py). The active
// daemon and the target browser are plugin-wide and kept in Ulanzi's global
// settings; each key's own choice (which figure, which pane) is its settings.
"use strict";

const { UlanziHost } = require("./host");
const claunch = require("./claunch");
const keys = require("./keys");
const render = require("./render");

const MAIN_UUID = "com.ulanzi.ulanzistudio.claunch";
const POLL_MS = 3000;
const DISCOVER_MS = 30000;

const host = new UlanziHost(MAIN_UUID);
const contexts = new Map();   // context -> {action, settings, shown}
const prefs = { daemon: "default", target: "auto" };
let daemons = [];
let discoveredAt = 0;
let view = { daemon: null, figures: null, clients: null, row: null, target: "auto" };
let timer = null;
let busy = false;

function activeDaemon() {
  return daemons.find((d) => d.id === prefs.daemon) || daemons[0] || null;
}

function saveGlobal() {
  host.setGlobalSettings({ daemon: prefs.daemon, target: prefs.target });
}

function needs(kind) {
  for (const c of contexts.values()) {
    if (kind === "figures" && c.action === "status") return true;
    if (kind === "clients" && c.action !== "status" && c.action !== "daemon") return true;
  }
  return false;
}

async function refresh() {
  if (busy) return;
  busy = true;
  try {
    if (Date.now() - discoveredAt > DISCOVER_MS || !daemons.length) {
      daemons = await claunch.discover();
      discoveredAt = Date.now();
    }
    const d = activeDaemon();
    const next = { daemon: d ? { id: d.id, label: d.label } : null, figures: null,
                   clients: null, row: null, target: prefs.target };
    if (d) {
      const reads = [];
      if (needs("figures")) {
        reads.push(Promise.all([
          d.get("/api/spawn-requests"), d.get("/api/qa/rail"),
          d.get("/api/sessions?limit=1&fields=picker"),
        ]).then(([sr, qa, ss]) => {
          next.figures = keys.figures({
            spawnRequests: sr.ok ? sr.json : null, qaRail: qa.ok ? qa.json : null,
            sessions: ss.ok ? ss.json : null });
        }));
      }
      if (needs("clients") || needs("figures")) {
        reads.push(d.get("/api/ui/clients").then((r) => { next.clients = r.ok ? r.json : null; }));
      }
      await Promise.all(reads);
      next.row = keys.targetRow(next.clients, prefs.target);
    }
    view = next;
    paint();
  } catch (err) {
    host.log(`refresh failed: ${err && err.stack || err}`, "warn");
  } finally {
    busy = false;
  }
}

function paint(force = false) {
  for (const [context, c] of contexts) {
    const text = keys.render(c.action, c.settings, view);
    if (force || text !== c.shown) {
      c.shown = text;
      // Ulanzi Studio 3.4.16 drew no textData on the keys: the text goes
      // into the image instead.
      host.setImage(context, render.keyImage(text, keys.colourOf(c.action)));
    }
  }
}

function schedule() {
  if (timer) clearInterval(timer);
  timer = contexts.size ? setInterval(refresh, POLL_MS) : null;
  if (contexts.size) refresh();
}

async function run(context) {
  const c = contexts.get(context);
  if (!c) return;
  if (c.action === "daemon") {
    daemons = await claunch.discover();
    discoveredAt = Date.now();
    const ids = daemons.map((d) => d.id);
    prefs.daemon = keys.cycle(ids, prefs.daemon) || "default";
    prefs.target = "auto";
    saveGlobal();
    return refresh();
  }
  if (c.action === "browser") {
    const rows = (view.clients && view.clients.clients) || [];
    prefs.target = keys.cycle(["auto", ...rows.map((r) => r.client_id)], prefs.target) || "auto";
    saveGlobal();
    return refresh();
  }
  const d = activeDaemon();
  const ask = keys.press(c.action, c.settings, view);
  if (!d || !ask) { host.showAlert(context); return; }
  const r = await d.post("/api/ui/command", { target: prefs.target, action: ask.action, args: ask.args });
  const delivered = r.ok && r.json && r.json.delivered;
  if (!delivered) {
    // No browser took it. With the dashboard closed on this machine, open
    // it where it can be opened; a step through recent sessions has no
    // meaning in a new tab.
    if (ask.fallback && (prefs.target === "auto")) host.openUrl(d.webUrl(ask.fallback));
    else host.showAlert(context);
  }
  setTimeout(refresh, 300);
}

function settingsOf(m) {
  const p = m && m.param;
  return p && typeof p === "object" && !Array.isArray(p) ? p : {};
}

host.on("connected", () => { host.getGlobalSettings(); });
host.on("add", (m) => {
  const action = keys.actionOf(m.uuid);
  if (!action) return;
  contexts.set(m.context, { action, settings: settingsOf(m), shown: null });
  paint(true);
  schedule();
});
host.on("paramfromplugin", (m) => {
  const c = contexts.get(m.context);
  if (c) { c.settings = settingsOf(m); paint(true); refresh(); }
});
host.on("paramfromapp", (m) => {
  const c = contexts.get(m.context);
  if (c) { c.settings = settingsOf(m); paint(true); }
});
host.on("clear", (m) => {
  for (const item of m.param || []) contexts.delete(item.context);
  schedule();
});
// The SDK's main entry is `run`, but Ulanzi Studio 3.1.9 was seen logging
// only keydown/keyup for a press. Take whichever of run/keyup comes first
// and drop the other one of the same press.
/* One press acts once. Ulanzi Studio 3.4.16 sends run and then keyup for a
   press; 3.1.9 sent keyup alone. A run acts and marks the key: the keyup
   that follows is that press's release, however long the key was held,
   and is dropped. A keyup with no run before it acts. A keyup that came
   first (PRESS_MS) drops the run of the same press. */
const PRESS_MS = 600;
const heldByRun = new Set();
const keyupAt = new Map();
function act(context) {
  run(context).catch((err) => host.log(String(err && err.stack || err), "error"));
}
host.on("run", (m) => {
  if (Date.now() - (keyupAt.get(m.context) || -Infinity) < PRESS_MS) {
    keyupAt.delete(m.context);
    return;
  }
  heldByRun.add(m.context);
  act(m.context);
});
host.on("keyup", (m) => {
  if (heldByRun.delete(m.context)) return;
  keyupAt.set(m.context, Date.now());
  act(m.context);
});
host.on("didReceiveGlobalSettings", (m) => {
  const s = (m && (m.settings || m.param)) || {};
  if (typeof s.daemon === "string" && s.daemon) prefs.daemon = s.daemon;
  if (typeof s.target === "string" && s.target) prefs.target = s.target;
  refresh();
});

host.connect();
