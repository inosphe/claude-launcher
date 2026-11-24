/* The login screen's expiry rule and the Settings card that sets it
   (claunch-vagw7), run against the shipped app.js.

   The daemon puts a lifetime on the login cookie and enforces the same
   lifetime on every request; it publishes the rule on /api/health, which is
   the one route a browser can read before logging in. What is checked:

     - loginExpiryText says what the daemon's answer says -- "Logins do not
       expire" for days 0, the period otherwise -- and, when the page knows
       when this browser signed in, when the token will be asked for again;
     - a login with no stored moment still states the rule;
     - a stored moment older than the period reads as expired rather than as
       a negative time left;
     - authExpiryRender reads the rule from /api/health (the unauthenticated
       probe), writes it under the token box, and hides the line when the
       daemon answers with no rule at all; it reads the rule again on every
       render (a lifetime changed in another tab is not stale here) and keeps
       the last value when a read fails -- both when the daemon answers with
       an error status and when the fetch itself rejects;
     - the Settings card's select offers exactly the choices the daemon
       offers (0 = never expires, then the periods), shows the saved value, a
       change PUTs {days}, and Reset sends the built-in default;
     - the card's note says that lowering the lifetime also ends logins
       already handed out (claunch-vagw7.1);
     - style.css keeps the card's own class and its narrow-media rule, so it
       does not inherit another card's layout. */
// Settings renderers call tx(); load the catalog with English chosen (claunch-2ybw3.13).
require("./i18n_en.cjs");
const fs = require("node:fs");
const path = require("node:path");

const STATIC = path.join(__dirname, "..", "..", "src", "claude_launcher",
                          "web", "static");
const src = fs.readFileSync(path.join(STATIC, "app.js"), "utf8");
const css = fs.readFileSync(path.join(STATIC, "style.css"), "utf8");

const assert = require("node:assert/strict");

function slice(from, to) {
  const a = src.indexOf(from);
  const b = src.indexOf(to, a + 1);
  if (a < 0 || b < 0 || b <= a) throw new Error(`cannot slice ${from} .. ${to}`);
  return src.slice(a, b);
}

function node(tag, cls, text) {
  return {
    tag, cls: cls || "", text: text === undefined ? "" : String(text),
    children: [], on: {}, disabled: false, id: "", value: "", textContent: "",
    title: "", type: "", hidden: false,
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); }, remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); },
      toggle(c, on) { if (on === undefined) { this.contains(c) ? this.remove(c) : this.add(c); }
                      else if (on) this.add(c); else this.remove(c); },
    },
    appendChild(c) { this.children.push(c); return c; },
    append(...cs) { for (const c of cs) this.children.push(c); },
    addEventListener(ev, fn) { (this.on[ev] = this.on[ev] || []).push(fn); },
    focus() {},
  };
}

/* The pieces of app.js this file needs: the pure text helpers and the
   renderer, with a stub DOM, localStorage and fetch. */
function build(opts = {}) {
  const calls = [];
  const elements = {};
  const storage = new Map(Object.entries(opts.storage || {}));
  const answers = (opts.health || []).slice();
  const api = async (url, o) => {
    calls.push({ url, method: (o && o.method) || "GET",
                 body: o && o.body ? JSON.parse(o.body) : null });
    const next = answers.shift() || { status: 200, body: {} };
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  // A fetch that never reaches the daemon (offline, DNS, a dropped
  // connection) rejects rather than answering with a status. `reject` in an
  // answer reproduces that: the call goes out, nothing comes back.
  const fetchHealth = async (url) => {
    calls.push({ url, method: "GET" });
    const next = answers.shift() || { status: 200, body: {} };
    if (next.reject) throw next.reject === true
      ? new TypeError("Failed to fetch")
      : next.reject;
    return { ok: next.status === 200, status: next.status, json: async () => next.body };
  };
  const document = {
    createElement: (t) => node(t),
    getElementById: (id) => (elements[id] = elements[id] || node("div")),
  };
  const el = (tag, cls, text) => node(tag, cls, text);
  const code = slice("/* How long a login lasts, on the login screen itself",
                     "$(\"auth-submit\").addEventListener")
    + "\n" + slice("/* Browser login lifetime (claunch-vagw7)",
                   "/* Post-merge sweep batching");
  const w = new Function(
    "el", "document", "api", "fetch", "url", "localStorage", "renderWorkspaces",
    "wsOpen", "Date", "BASE", "$",
    code + "\nreturn { loginExpiryText, loginElapsedText, authExpiryRender, " +
    "loginLifetimeCard, refreshLoginLifetime, saveLoginLifetime, " +
    "loginLifetimeSetting, loginLifetimeLabel, takeLoginLifetimeSetting };")(
    el, document, api, fetchHealth, (p) => p,
    { getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)), removeItem: (k) => storage.delete(k) },
    () => {}, true, Date, "",
    (id) => document.getElementById(id));
  return { w, calls, elements, storage, answers };
}

(async () => {
  /* ---- the line says what the daemon says ---------------------------- */
  {
    const { w } = build();
    const never = w.loginExpiryText({ days: 0, max_age: null }, 0);
    assert.match(never, /do not expire/);
    assert.match(never, /daemon restarts/);
    const week = w.loginExpiryText({ days: 7, max_age: 604800 }, 0);
    assert.match(week, /last 7 days/);
    const day = w.loginExpiryText({ days: 1, max_age: 86400 }, 0);
    assert.match(day, /last 1 day\./, "one day is singular");
    assert.equal(w.loginExpiryText(null, 0), "", "no answer yet draws nothing");
  }

  /* ---- the countdown counts from the browser's own sign-in ----------- */
  {
    const { w } = build();
    const now = Date.now();
    const signedIn = now - 3 * 3600 * 1000;             // three hours ago
    const text = w.loginExpiryText({ days: 7, max_age: 604800 }, signedIn);
    assert.match(text, /signed in 3 hours ago/);
    assert.match(text, /will ask for the token/, "the deadline is named");
    const expired = w.loginExpiryText({ days: 1, max_age: 86400 },
                                      now - 2 * 86400000);
    assert.match(expired, /has expired/);
    assert.doesNotMatch(expired, /-/ , "an expired login has no negative time left");
  }

  /* ---- the renderer reads /api/health and fills the line ------------- */
  {
    const { w, calls, elements } = build({
      storage: { "claunch_login_at:": String(Date.now() - 60 * 1000) },
      health: [{ status: 200, body: { login: { days: 30, max_age: 2592000 } } }],
    });
    await w.authExpiryRender();
    assert.equal(calls[0].url, "/api/health", "the unauthenticated probe");
    const box = elements["auth-expiry"];
    assert.match(box.textContent, /last 30 days/);
    assert.equal(box.classList.contains("hidden"), false, "a rule is shown");
  }

  /* ---- each render reads the rule again (claunch-vagw7.1) ------------ */
  /* The login screen has no polling behind it. Reading the rule once and
     keeping it meant a lifetime changed in another tab stayed stale here
     until the page was reloaded. */
  {
    const { w, calls, elements } = build({
      health: [{ status: 200, body: { login: { days: 30, max_age: 2592000 } } },
               { status: 200, body: { login: { days: 1, max_age: 86400 } } }],
    });
    await w.authExpiryRender();
    assert.match(elements["auth-expiry"].textContent, /last 30 days/);
    await w.authExpiryRender();
    assert.equal(calls.length, 2, "the second render probes /api/health again");
    assert.match(elements["auth-expiry"].textContent, /last 1 day/,
                 "the line follows the rule the daemon now reports");
  }

  /* ---- a failed read keeps the rule the page already showed ---------- */
  {
    const { w, calls, elements } = build({
      health: [{ status: 200, body: { login: { days: 30, max_age: 2592000 } } },
               { status: 500, body: {} }],
    });
    await w.authExpiryRender();
    await w.authExpiryRender();
    assert.equal(calls.length, 2, "the retry really went out");
    assert.match(elements["auth-expiry"].textContent, /last 30 days/,
                 "an unresponsive daemon does not blank the line");
    assert.equal(elements["auth-expiry"].classList.contains("hidden"), false);
  }

  /* ---- a read that never reaches the daemon keeps the rule too -------- */
  /* The 500 above is answered by the daemon: fetch resolves, `json()` hands
     back an empty body and the renderer simply finds no rule in it. A fetch
     that rejects never gets that far -- it lands in the `catch`, which is a
     different branch. Both must leave the line alone (claunch-vagw7.1.1). */
  {
    const { w, calls, elements } = build({
      health: [{ status: 200, body: { login: { days: 30, max_age: 2592000 } } },
               { reject: true }],
    });
    await w.authExpiryRender();
    assert.match(elements["auth-expiry"].textContent, /last 30 days/);
    await w.authExpiryRender();
    assert.equal(calls.length, 2, "the retry really went out");
    assert.match(elements["auth-expiry"].textContent, /last 30 days/,
                 "a fetch that rejects does not blank the line");
    assert.equal(elements["auth-expiry"].classList.contains("hidden"), false,
                 "the line stays drawn when the daemon cannot be reached");
  }

  /* A rejection on the very first render has no earlier value to keep, so
     the line stays hidden rather than drawing something made up. */
  {
    const { w, elements } = build({ health: [{ reject: new Error("offline") }] });
    await w.authExpiryRender();
    assert.equal(elements["auth-expiry"].textContent, "",
                 "nothing invented when the first read rejects");
    assert.equal(elements["auth-expiry"].classList.contains("hidden"), true);
  }

  {
    const { w, elements } = build({ health: [{ status: 200, body: {} }] });
    await w.authExpiryRender();
    assert.equal(elements["auth-expiry"].classList.contains("hidden"), true,
                 "no rule from the daemon draws no line");
  }

  /* ---- the Settings card -------------------------------------------- */
  {
    const { w, calls, elements } = build({
      health: [{ status: 200, body: { days: 7, default: 0,
                                      choices: [0, 1, 7, 30, 90],
                                      policy: { days: 7 } } }],
    });
    await w.refreshLoginLifetime();
    assert.equal(calls[0].url, "/api/login-lifetime");
    const card = w.loginLifetimeCard();
    assert.equal(card.cls, "ws-add login-lifetime-settings");
    assert.equal(card.children.filter((c) => c.tag === "h3").length, 1);
    const select = (function find(n) {
      if (String(n.tag).toLowerCase() === "select") return n;
      for (const c of n.children) { const hit = find(c); if (hit) return hit; }
      return null;
    })(card);
    assert.ok(select, "the card draws its select");
    assert.deepEqual(select.children.map((o) => o.value).join(","), "0,1,7,30,90");
    assert.deepEqual(select.children.map((o) => o.textContent),
                     ["never expires", "1 day", "7 days", "30 days", "90 days"]);
    assert.equal(select.value, "7", "the saved value is chosen");
    assert.equal(w.loginLifetimeLabel(0), "never expires");
    // The card's note says what lowering the value does to live logins
    // (claunch-vagw7.1): the daemon measures every request against the
    // setting, so a shorter lifetime also ends logins already handed out.
    const note = card.children.find((c) => c.cls === "wf-note");
    assert.ok(note, "the card carries its note");
    assert.match(note.text, /lowering it also ends/i);
    assert.match(note.text, /already handed out/i);
  }

  /* ---- a change PUTs the day count; Reset sends the default ---------- */
  {
    const { w, calls } = build({
      health: [{ status: 200, body: { days: 0, default: 0,
                                      choices: [0, 1, 7, 30, 90], policy: { days: 0 } } },
               { status: 200, body: { days: 30, default: 0,
                                      choices: [0, 1, 7, 30, 90],
                                      policy: { days: 30, max_age: 2592000 } } },
               { status: 200, body: { days: 0, default: 0,
                                      choices: [0, 1, 7, 30, 90], policy: { days: 0 } } }],
    });
    await w.refreshLoginLifetime();
    await w.saveLoginLifetime(30);
    assert.equal(calls[1].method, "PUT");
    assert.deepEqual(calls[1].body, { days: 30 });
    assert.equal(w.loginLifetimeSetting.days, 30);
    await w.saveLoginLifetime(0);
    assert.deepEqual(calls[2].body, { days: 0 });
    assert.equal(w.loginLifetimeSetting.days, 0);
  }

  /* ---- a refused save keeps the saved value and shows why ------------ */
  {
    const { w } = build({
      health: [{ status: 200, body: { days: 7, default: 0,
                                      choices: [0, 1, 7, 30, 90], policy: { days: 7 } } },
               { status: 400, body: { error: "'days' must be a number" } }],
    });
    await w.refreshLoginLifetime();
    await w.saveLoginLifetime(999);
    assert.equal(w.loginLifetimeSetting.days, 7, "the saved value is kept");
    assert.match(w.loginLifetimeSetting.error, /must be a number/);
  }

  /* ---- style.css: its own class, its own narrow rule ----------------- */
  assert.ok(css.includes(".login-lifetime-settings .sweep-batch-label select"),
            "the card's select has a rule of its own");
  assert.ok(/\.login-lifetime-settings \.sweep-batch-row,[\s\S]*?border-top: none/
              .test(css), "the first row follows the prose without a divider");
  const narrowAt = css.indexOf("@media (max-width: 820px)",
                               css.indexOf(".routing-slots {"));
  let depth = 0, narrowEnd = narrowAt;
  for (let i = css.indexOf("{", narrowAt); i < css.length; i++) {
    if (css[i] === "{") depth++;
    else if (css[i] === "}" && !--depth) { narrowEnd = i + 1; break; }
  }
  assert.match(css.slice(narrowAt, narrowEnd),
               /\.login-lifetime-settings \.sweep-batch-label select \{ font-size: 16px; \}/,
               "the select keeps the phone's 16px floor");

  console.log("login lifetime check passed");
})();
