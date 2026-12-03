/* The threads pane answers a write at once (claunch-u03er).

   After a write (close, reopen, mute, unmute, rename, guest invite, guest
   remove) the pane read the list again through the page's read batch
   (app.js batchQueue): the batch is answered whole, path after path, so the
   reread waited for every other read of the session page -- measured on the
   live daemon at 0.5-38 s while the write itself took 5-252 ms and the list
   alone 37-82 ms (claunch-u03er MEASURE). What has to hold:
     unbatched -- the reread after a write goes out on its own (`noBatch`).
     instant   -- while the daemon is slow to answer reads, the head shows
                  what the write's own answer says (status, mute, title,
                  guests) as soon as that answer is in.
     stale     -- a read that left before the write and answers after it
                  with the state from before does not put the head back
                  (s7496's review, th-931fae m-45166657).
     overlap   -- a poll tick that starts before the last one's read
                  answered does not drop that answer: only a write does
                  (s7496-c's review, th-b9635a m-ebb231f2).
     settled   -- once the reread answers, the pane shows what it says.
*/
const assert = require("assert/strict");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const src = fs.readFileSync(path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static", "threads-pane.js"), "utf8");

function makeDoc() {
  const doc = {activeElement: null, hidden: false, addEventListener() {}, removeEventListener() {}};
  function el(tag) {
    const classes = new Set();
    const n = {
      tagName: tag.toUpperCase(), children: [], parent: null, handlers: {}, dataset: {},
      textContent: "", value: "", title: "", placeholder: "", rows: 0, type: "", scrollTop: 0, scrollHeight: 0,
      get className() { return [...classes].join(" "); },
      set className(v) { classes.clear(); String(v).split(/\s+/).filter(Boolean).forEach((c) => classes.add(c)); },
      classList: {
        add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c),
        toggle: (c, on) => { const want = on === undefined ? !classes.has(c) : !!on; want ? classes.add(c) : classes.delete(c); },
      },
      get firstChild() { return n.children[0] || null; },
      get lastChild() { return n.children[n.children.length - 1] || null; },
      append(...kids) { for (const k of kids) { k.parent = n; n.children.push(k); } },
      replaceChildren(...kids) { n.children = []; n.append(...kids); },
      get childNodes() { return n.children; },
      removeChild(k) { n.children.splice(n.children.indexOf(k), 1); k.parent = null; return k; },
      insertBefore(k, ref) {
        if (k.parent) k.parent.removeChild(k);
        const at = ref ? n.children.indexOf(ref) : -1;
        k.parent = n;
        n.children.splice(at < 0 ? n.children.length : at, 0, k);
        return k;
      },
      attrs: {}, rect: {left: 0, width: 0},
      style: {props: {}, setProperty(k, v) { n.style.props[k] = v; }, removeProperty(k) { delete n.style.props[k]; }},
      getBoundingClientRect() { return n.rect; },
      setAttribute(k, v) { n.attrs[k] = String(v); },
      addEventListener(k, fn) { (n.handlers[k] ||= []).push(fn); },
      fire(k, e = {}) { (n.handlers[k] || []).forEach((fn) => fn({preventDefault() {}, stopPropagation() {}, ...e})); },
      focus() { doc.activeElement = n; },
      blur() { if (doc.activeElement === n) doc.activeElement = null; },
      setSelectionRange(a, b = a) { n.selectionStart = a; n.selectionEnd = b; },
      contains(o) { for (let x = o; x; x = x.parent) if (x === n) return true; return false; },
      all() { return n.children.flatMap((c) => [c, ...c.all()]); },
      querySelector(sel) { return n.querySelectorAll(sel)[0] || null; },
      querySelectorAll(sel) {
        const parts = sel.trim().split(/\s+/);
        const match = (x, p) => p.startsWith(".") ? x.classList.contains(p.slice(1)) : x.tagName === p.toUpperCase();
        let found = n.all().filter((x) => match(x, parts[parts.length - 1]));
        if (parts.length === 2) found = found.filter((x) => { for (let y = x.parent; y; y = y.parent) if (match(y, parts[0])) return true; return false; });
        return found;
      },
      text() { return n.textContent + n.children.map((c) => c.text()).join(""); },
    };
    return n;
  }
  doc.createElement = el;
  return doc;
}

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };

(async () => {
  const document = makeDoc();
  const timers = [];
  // The daemon's state: one thread, one guest.
  const thread = {
    id: "th-a", session: "s1", title: "Alpha", status: "open", muted: false,
    updated_at: "2026-12-03T10:00:00+00:00", last_seq: 1, agent_read: 1, user_read: 1,
    user_unread: 0, agent_unread: 0, open_asks: 0, messages: 1, excerpt: "hello", last: null,
    guests: [{session: "s2"}],
  };
  const messages = [{seq: 1, id: "m-1", thread: "th-a", body: "hello", author: "agent", at: "2026-12-03T10:00:00+00:00"}];
  let stamp = 0;
  const touch = () => { stamp += 1; thread.updated_at = `2026-12-03T10:00:${String(stamp).padStart(2, "0")}+00:00`; };
  const view = () => JSON.parse(JSON.stringify({...thread, links: []}));

  const calls = [];          // [method, url, opts]
  // Reads a predicate holds wait for release(); each answers with what the
  // daemon held when the read was sent -- a slow daemon's old answer.
  let holdIf = () => false;
  const held = [];
  const release = (n = held.length) => { for (const r of held.splice(0, n)) r(); };

  const api = async (url, opts = {}) => {
    const u = String(url);
    const method = opts.method || "GET";
    calls.push([method, u, opts]);
    if (method === "POST") {
      const body = JSON.parse(opts.body || "{}");
      const p = u.replace(/^\/api\/threads\/th-a/, "");
      if (p === "/close") thread.status = "closed";
      else if (p === "/reopen") thread.status = "open";
      else if (p === "/mute") thread.muted = true;
      else if (p === "/unmute") thread.muted = false;
      else if (p === "/title") thread.title = body.title;
      else if (p === "/guests") thread.guests = [...thread.guests, {session: body.guest}];
      else if (/^\/guests\/[^/]+\/remove$/.test(p)) thread.guests = thread.guests.filter((g) => p !== `/guests/${g.session}/remove`);
      else throw new Error(`unexpected post ${u}`);
      touch();
      const res = {thread: view(), added: true, delivered: true};
      return {ok: true, status: 200, json: async () => res};
    }
    let answer;
    if (u.startsWith("/api/threads?")) {
      answer = {session: "s1", threads: [view()], guest_threads: [], asks: [], open: thread.status === "open" ? 1 : 0,
                agent_seq: 1, hold: null, rev: `r${stamp}`};
    } else {
      const q = u.split("?")[1] || "";
      const after = /(?:^|&)after=(\d+)/.exec(q);
      const out = messages.filter((m) => !after || m.seq > Number(after[1]));
      answer = {thread: view(), messages: JSON.parse(JSON.stringify(out)), has_older: false};
    }
    if (holdIf(u)) await new Promise((r) => held.push(r));
    return {ok: true, status: 200, json: async () => answer};
  };

  const ctx = vm.createContext({
    document, console, JSON, Date, Map, Set, Error, Promise, Math, Number, String, Object, Array, URLSearchParams,
    localStorage: {getItem: () => null, setItem() {}, removeItem() {}},
    addEventListener() {},
    threadGuestKin: () => ({parent: "s0", children: []}),
    mdInto: (n, text) => { n.textContent = text; return n; },
    setInterval: (fn) => { timers.push(fn); return timers.length; },
    clearInterval() {},
    setTimeout: () => 0,
    CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
    dispatchEvent: () => true,
    api,
  });
  ctx.globalThis = ctx;
  vm.runInContext(src, ctx);
  const pane = ctx.ThreadsPane;
  const host = document.createElement("div");
  pane.mount(host, "s1", {api});
  await settle();

  const head = () => host.querySelector(".th-convo-head");
  const toggle = () => host.querySelector(".th-status-toggle");
  const bell = () => host.querySelector(".th-mute-toggle");
  const guestNames = () => host.querySelectorAll(".th-guest-name").map((g) => g.textContent);
  assert.ok(head(), "the conversation is on screen");
  assert.equal(toggle().textContent, "✕");

  // Each write: the reads sent after its answer skip the batch.
  const readsAfterPost = () => {
    const at = calls.findIndex((c) => c[0] === "POST");
    return calls.slice(at + 1).filter((c) => c[0] === "GET");
  };
  const write = async (label, press) => {
    calls.length = 0;
    await press();
    await settle();
    assert.ok(calls.some((c) => c[0] === "POST"), `${label}: posted`);
    const reads = readsAfterPost();
    assert.ok(reads.some((c) => c[1].startsWith("/api/threads?")), `${label}: the list is read again`);
    assert.deepEqual(reads.filter((c) => !(c[2] && c[2].noBatch)).map((c) => c[1]), [],
                     `${label}: the reread after the write skips the batch`);
  };

  /* ---- unbatched ---- */
  await write("close", () => toggle().fire("click"));
  assert.equal(toggle().textContent, "↺");
  await write("reopen", () => toggle().fire("click"));
  assert.equal(toggle().textContent, "✕");
  await write("mute", () => bell().fire("click"));
  assert.equal(bell().textContent, "🔕");
  await write("unmute", () => bell().fire("click"));
  assert.equal(bell().textContent, "🔔");
  await write("rename", async () => {
    host.querySelector(".th-rename-btn").fire("click");
    const box = host.querySelector(".th-rename-input");
    box.value = "Beta";
    box.fire("input");
    box.fire("keydown", {key: "Enter"});
  });
  assert.equal(host.querySelector(".th-convo-title").textContent, "Beta");
  await write("invite", async () => {
    host.querySelector(".th-invite").fire("click");
    await settle();
    host.querySelector(".th-kin-invite").fire("click");
  });
  assert.deepEqual(guestNames().filter((g) => /s0|s2/.test(g)).length, 2, "both guests are drawn");
  await write("remove guest", () => host.querySelector(".th-guest-x").fire("click"));

  /* ---- instant: every read waits; the write's answer alone redraws ---- */
  holdIf = () => true;
  bell().fire("click");
  await settle();
  assert.ok(held.length >= 1, "the reread is out and unanswered");
  assert.equal(bell().textContent, "🔕", "the bell turns as soon as the post answers, before any read does");
  toggle().fire("click");
  await settle();
  assert.equal(toggle().textContent, "↺", "close shows at once while the reads are still out");
  host.querySelector(".th-rename-btn").fire("click");
  const box = host.querySelector(".th-rename-input");
  box.value = "Gamma";
  box.fire("input");
  box.fire("keydown", {key: "Enter"});
  await settle();
  assert.equal(host.querySelector(".th-convo-title").textContent, "Gamma", "the new title shows at once");
  assert.ok(guestNames().some((g) => g.includes("s0")), "s0 is the guest left from above");
  host.querySelector(".th-guest-x").fire("click");
  await settle();
  assert.ok(!guestNames().some((g) => g.includes("s0")), "a removed guest leaves at once");
  host.querySelector(".th-invite").fire("click");
  await settle();
  host.querySelector(".th-kin-invite").fire("click");
  await settle();
  assert.ok(guestNames().some((g) => g.includes("s0")), "an invited guest shows at once");
  holdIf = () => false;
  release();
  await settle();
  assert.equal(toggle().textContent, "↺", "settled: the reread agrees");
  assert.equal(bell().textContent, "🔕");

  /* ---- stale: a poll's read that left before the write answers after it ---- */
  // A new message makes the poll read the conversation; that read is held
  // and answers with the thread as it was then (closed).
  messages.push({seq: 2, id: "m-2", thread: "th-a", body: "new", author: "agent", at: "2026-12-03T10:01:00+00:00"});
  thread.last_seq = 2;
  touch();
  holdIf = (u) => /^\/api\/threads\/th-a\?/.test(u);
  timers[timers.length - 1]();
  await settle();
  assert.equal(held.length, 1, "the poll's conversation read is out");
  toggle().fire("click");   // reopen
  await settle();
  assert.equal(toggle().textContent, "✕", "reopen shows at once");
  release(1);               // the poll's old answer: closed
  await settle();
  // Anything that redraws meanwhile (here the person folds the list away
  // and back) draws what the pane holds: it must not hold the old answer.
  host.querySelector(".th-fold").fire("click");
  host.querySelector(".th-fold").fire("click");
  assert.equal(toggle().textContent, "✕", "a read sent before the write does not put the head back");
  holdIf = () => false;
  release();
  await settle();
  assert.equal(toggle().textContent, "✕", "settled: open, as the daemon holds it");
  assert.equal(thread.status, "open");

  /* ---- overlap: a poll tick that starts while the last one's read is out ---- */
  // The poll does not wait for its answer (setInterval). When the list and
  // the conversation read together take longer than a tick, the next tick
  // starts first; the earlier tick's messages must still be kept -- only a
  // write makes a read stale (s7496-c's review, th-b9635a m-ebb231f2).
  messages.push({seq: 3, id: "m-3", thread: "th-a", body: "third", author: "agent", at: "2026-12-03T10:02:00+00:00"});
  thread.last_seq = 3;
  touch();
  holdIf = (u) => /^\/api\/threads\/th-a\?/.test(u);
  timers[timers.length - 1]();
  await settle();
  assert.equal(held.length, 1, "the first tick's conversation read is out");
  timers[timers.length - 1]();
  await settle();
  assert.equal(held.length, 2, "the next tick started before the first answered");
  release(1);               // the first tick's answer arrives late
  await settle();
  host.querySelector(".th-fold").fire("click");
  host.querySelector(".th-fold").fire("click");
  const bodies = () => host.querySelectorAll(".th-msg-body").map((b) => b.textContent);
  assert.ok(bodies().includes("third"), "a late poll answer is kept when no write came between");
  holdIf = () => false;
  release();
  await settle();
  assert.equal(bodies().filter((b) => b === "third").length, 1, "settled: the message shows once");

  pane.unmount();
  console.log("threadswrite_check: ok");
})().catch((e) => { console.error(e); process.exit(1); });
