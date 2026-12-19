/* Session threads pane (threads-pane.js) and its header button (app.js),
   claunch-doj98.

   What has to hold:
     helpers   -- excerpt takes the first non-empty line and shortens it;
                  unseen marks threads whose last message is the agent's and
                  newer than this browser's read position; Enter sends,
                  Shift+Enter and IME composition do not; Ctrl+J is a new
                  line (claunch-e7z8z); pick keeps the
                  remembered thread, else the first open one.
     ctrl+j    -- Ctrl+J in a composer puts a newline at the caret and
                  posts nothing; the window capture listener claims the key
                  only while a pane composer holds the focus (claunch-e7z8z).
     pane      -- mounting lists the session's threads, opens the first open
                  one, renders both authors' text through mdInto (HTML stays
                  text), and a send posts the text to that thread; Enter
                  empties the composer at once and shows a pending bubble
                  until the answer, and a failed send marks the bubble and
                  puts the text back (claunch-5usj6); a new thread posts {to, title, text}; close
                  posts to /close; reading a thread moves its read position;
                  unmount stops the poll; ◂ 목록 folds the list away while a
                  conversation is open and the fold is remembered
                  (claunch-1n081); dragging .th-split sets the list's width
                  (held between its floor and what leaves the conversation
                  room), the width is kept at release and comes back at the
                  next mount, a double click forgets it, and the bar is hidden
                  for a one-half pane and on a phone (claunch-46lbf);
                  a click on the title (or ✎, or a double click in the
                  list) opens a box: Enter posts {title} to /title, Esc
                  and a blank or unchanged title post nothing, a failed
                  rename keeps the box and its text, and a poll keeps
                  what is typed (claunch-6st9p).
     quote     -- 「인용해서 새 쓰레드로 시작」 stands beside 답장, opens the
                  new-thread form with the origin chip and posts nothing (the
                  thread is written when the user presses 시작, which sends
                  `from`), and a thread the daemon says came from a message
                  draws that box above the conversation (claunch-vkkmp.1.1.1).
     fork      -- the new-thread form asks /api/threads/forkable when it
                  opens, its box is enabled only for a session that can be
                  copied (a disabled one carries the reason), ticking it
                  sends {fork: true} and renames 시작 to 포크하고 시작, and a
                  fork answer (res.fork.session) hands the thread to app.js's
                  claunchOpenThread instead of selecting it here
                  (claunch-uaxp8); ticked, it unfolds two cards for who owns
                  the fork -- A the copy (default, the pane follows it), B
                  this session with the copy as guest (the pane stays) -- and
                  the post carries fork_owner (claunch-x0q1f).
     guests    -- the threads this session is a guest in are listed apart
                  under 초대된 쓰레드 with their owner; a guest's message
                  shows under its name; with two or more guests each one's
                  message and chip carry a numbered, differently coloured
                  mark (claunch-br084); 게스트 초대 posts {guest} to
                  /guests and a chip's × posts to /guests/<name>/remove;
                  답글 N counts the owner's messages the guest has not read
                  (claunch-p9wes, claunch-p9wes.1).
     rail      -- 🗪 threads lights while the session has an open thread, and
                  carries has-news when the session wrote past what this
                  browser saw; a session never seen here starts caught up;
                  a poll whose nudge read failed keeps its cards and the next
                  successful poll settles them even with identical rows
                  (claunch-7fad0).
     wired     -- the button and script in index.html (before app.js), the
                  split pane opens/closes ThreadsPane, the poll and boot read
                  the rail, and threads-pane.js never assigns HTML. */
const assert = require("assert/strict");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const root = path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static");
const src = fs.readFileSync(path.join(root, "threads-pane.js"), "utf8");
const app = fs.readFileSync(path.join(root, "app.js"), "utf8");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const css = fs.readFileSync(path.join(root, "style.css"), "utf8");

/* ---- a small DOM: enough for the pane's own calls ---- */
function makeDoc() {
  const doc = {activeElement: null};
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
      // The real DOM's `parentNode` (threads-pane.js decides whether a node
      // is attached with it, claunch-w5i49): without it the pane read
      // `undefined` here and the check never engaged.
      get parentNode() { return n.parent; },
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
      fire(k, e = {}) { (n.handlers[k] || []).forEach((fn) => fn({preventDefault() {}, ...e})); },
      focus() { doc.activeElement = n; },
      // A textarea reports and takes a caret (claunch-4jub5); a node that was
      // never given one has no selection, as a box that never had the focus.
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
    Object.defineProperty(n, "innerHTML", {set() { throw new Error("threads-pane.js assigned innerHTML"); }});
    // A failed assert.equal on two nodes prints both at depth 1000 with
    // getters run and custom inspectors ignored, then diffs the two texts:
    // through the links between nodes that is the whole page twice, and the
    // diff took 37 GB and the machine down four times on 2026-12-11. The links
    // are kept out of the listing, so a node prints as itself.
    for (const key of ["parent", "children", "childNodes", "firstChild", "lastChild"]) {
      Object.defineProperty(n, key, {enumerable: false});
    }
    return n;
  }
  doc.createElement = el;
  doc.hidden = false;
  return doc;
}

const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };

/* `fire` calls one node's own handler. The real DOM also runs the handlers of
   its ancestors unless something calls stopPropagation, and a control inside a
   clickable row is answered by that difference (claunch-6djkn.2 rework: the
   ask tab's card jumped to its thread on a press in its own text box). This
   walks the parent chain the browser walks. */
const bubbleFire = (node, type = "click") => {
  const ev = {preventDefault() {}, stopPropagation() { ev.stopped = true; }};
  for (let x = node; x && !ev.stopped; x = x.parent) {
    for (const fn of (x.handlers[type] || []).slice()) fn(ev);
  }
  return ev;
};

(async () => {
  const document = makeDoc();
  const store = new Map();
  const localStorage = {getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)),
                        removeItem: (k) => store.delete(k)};
  const timers = [];
  const rendered = [];   // [class of the bubble, text] for each mdInto call
  const mdInto = (n, text) => { rendered.push(text); n.textContent = text; return n; };
  const winKeys = [];    // [type, listener, capture] mounted on the window
  const childGuests = [];
  const kinOf = {};   // owner -> {parent, children} the threadGuestKin hook answers
  const opened = [];   // [session, thread] the fork path asked app.js to open
  const defer = [];
  const runDeferred = () => { for (const fn of defer.splice(0)) fn(); };
  const ctx = vm.createContext({
    addEventListener: (type, fn, capture) => winKeys.push([type, fn, capture]),
    // app.js's hook (app.js claunchOpenThread): refresh the rail, then route
    // to the session with its threads pane on the thread.
    claunchOpenThread: (session, tid) => { opened.push([session, tid]); return Promise.resolve(); },
    openThreadChildGuest: (thread) => childGuests.push(thread),
    // app.js's hook (app.js threadGuestKin, claunch-y8fxa): the owner's
    // parent and children from the sessions list.
    threadGuestKin: (owner) => kinOf[owner] || {parent: null, children: []},
    document, localStorage, console, JSON, Date, Map, Set, Error, Promise, mdInto,
    setInterval: (fn, ms) => { timers.push(fn); return timers.length; },
    clearInterval: (id) => { timers[id - 1] = null; },
    // Deferred calls are queued, not dropped: the invite box puts its focus
    // back with setTimeout, and whether that focus blocks a redraw is what
    // the guests tests below watch (claunch-w5i49).
    setTimeout: (fn) => { defer.push(fn); return defer.length; },
  });
  vm.runInContext(src, ctx);
  const P = vm.runInContext("ThreadsPane", ctx);

  /* helpers */
  assert.equal(P.excerpt("\n  \nfirst line\nsecond"), "first line");
  assert.equal(P.excerpt("x".repeat(100), 10), "xxxxxxxxx…");
  const ts = [
    {id: "th-a", status: "closed", last_seq: 9, last: {author: "agent"}},
    {id: "th-b", status: "open", last_seq: 5, last: {author: "agent"}},
    {id: "th-c", status: "open", last_seq: 7, last: {author: "user"}},
  ];
  assert.deepEqual([...P.unseen(ts, {"th-a": 9, "th-b": 4})], ["th-b"]);
  assert.equal(P.sendKey({key: "Enter"}), true);
  assert.equal(P.sendKey({key: "Enter", shiftKey: true}), false);
  assert.equal(P.sendKey({key: "Enter", isComposing: true}), false);
  assert.equal(P.sendKey({key: "Enter", keyCode: 229}), false);
  assert.equal(P.newlineKey({key: "j", ctrlKey: true}), true);
  assert.equal(P.newlineKey({key: "J", ctrlKey: true, shiftKey: true}), true);
  assert.equal(P.newlineKey({key: "\n", ctrlKey: true}), true);
  assert.equal(P.newlineKey({key: "ㅓ", ctrlKey: true, keyCode: 74}), true, "the physical J key on another layout");
  assert.equal(P.newlineKey({key: "j"}), false);
  assert.equal(P.newlineKey({key: "j", ctrlKey: true, altKey: true}), false);
  assert.equal(P.newlineKey({key: "j", ctrlKey: true, metaKey: true}), false);
  assert.equal(P.newlineKey({key: "j", ctrlKey: true, isComposing: true}), false);
  assert.equal(P.sendKey({key: "j", ctrlKey: true}), false, "Ctrl+J never sends");
  assert.equal(P.pick(ts, "th-c"), "th-c");
  assert.equal(P.pick(ts, "th-gone"), "th-b");
  assert.equal(P.pick([], ""), "");
  assert.equal(P.speaker({author: "agent"}, "s1"), "s1");
  assert.equal(P.speaker({author: "guest", guest: "s2"}, "s1"), "s2 (게스트)");
  assert.equal(P.speaker({author: "user"}, "s1"), "나");
  assert.equal(P.speaker({author: "system"}, "s1"), "알림", "a daemon notice is not the user's");
  // claunch-br084: two guests are told apart by a numbered, differently
  // coloured mark; one guest (or none) gets none.
  assert.equal(P.guestTags({guests: []}).size, 0);
  assert.equal(P.guestTags({guests: [{session: "s2"}]}).size, 0, "one guest needs no mark");
  assert.equal(P.guestTags(null).size, 0);
  assert.deepEqual([...P.guestTags({guests: [{session: "s2"}, {session: "s3"}, {session: "s4"}]}).values()]
                     .map((t) => [t.n, t.name, t.cls]),
                   [[1, "s2", "th-guest-mark-1"], [2, "s3", "th-guest-mark-2"], [3, "s4", "th-guest-mark-3"]]);
  assert.deepEqual(P.allThreads({threads: [{id: "a"}], guest_threads: [{id: "b"}]}).map((t) => t.id), ["a", "b"]);
  assert.deepEqual([...P.unseen([{id: "g", last_seq: 3, last: {author: "guest"}}], {})], ["g"],
                   "a guest's message is news too");
  // claunch-v8plo: a thread this session is a guest in, by its guest.unread.
  const gts = [
    {id: "g1", last_seq: 4, last: {author: "agent"}, guest: {unread: 2}},
    {id: "g2", last_seq: 4, last: {author: "agent"}, guest: {unread: 0}},
    {id: "g3", last_seq: 4, last: {author: "user"}, guest: {unread: 1}},
    {id: "g4", last_seq: 4, last: {author: "agent"}, guest: {unread: 1}},
  ];
  assert.deepEqual([...P.unseen(gts, {g4: 4})], ["g1"],
                   "unread by the guest, not the user's own, not yet seen here");

  /* the pane against a fake daemon */
  const threads = [
    {id: "th-1", title: "Log format", status: "open", opened_by: "user", last_seq: 2,
     last: {author: "agent", body: "because tools"},
     // what the session says the thread is about now (claunch-f9q9z): a field
     // of its own, so the title above it stays "Log format" until the user
     // renames it. Written over two lines, the way an agent summarizes a
     // thread that moved (claunch-6kemz).
     topic_summary: "로그 형식 결정을 기다리는 중\n둘째 줄은 대기 이유", topic_by: "agent",
     topic_at: "2026-10-13T00:00:02+00:00"},
    {id: "th-2", title: "Old topic", status: "closed", opened_by: "agent", last_seq: 1, last: null,
     // a known zero: the daemon counted and there is nothing new
     // (claunch-8aw16.16). An *unknown* count is null and folds nothing
     // (claunch-b4myo, the block near the end of this harness).
     new_posts: 0},
  ];
  const messages = {"th-1": [
    {seq: 1, author: "user", body: "<b>why json?</b>", at: "2026-10-13T00:00:00+00:00"},
    {seq: 2, author: "agent", body: "because tools", at: "2026-10-13T00:00:01+00:00"},
  ]};
  const calls = [];
  // The pane's page size (threads-pane.js PAGE_MSGS): a read with no cursor
  // brings this many messages from the conversation's end (claunch-jfb6u).
  const PAGE = 30;
  let failCreate = false;
  let forkCapDoc = {session: "s1", ok: true, why: ""};   // GET /api/threads/forkable
  let forkReply = null;                                  // POST /api/threads in fork mode
  let postHold = null;
  // the session's hold on a list read (claunch-pb2gk); undefined = a daemon
  // that does not answer the field yet
  let liveHold;
  let postUnknown = [];      // names the thread does not have (claunch-p9wes.1.1)
  let postGuestHold = null;  // a guest that cannot take the message yet
  let failPost = false;
  let failRename = false;
  // POST /api/threads/<id>/topic-refresh (claunch-f9q9z.1): what the daemon
  // answers -- `delivered` says the request reached the owner's terminal and
  // `again` that the same request was typed a moment ago.
  let topicRefreshDoc = {ok: true, session: "s1", delivered: true, again: false};
  const api = async (p, opts = {}) => {
    calls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
    if (failCreate && p === "/api/threads") return {ok: false, status: 500, json: async () => ({error: "boom"})};
    if (failPost && p === "/api/threads/th-1/messages") return {ok: false, status: 500, json: async () => ({error: "lost"})};
    if (failRename && p.endsWith("/title")) return {ok: false, status: 400, json: async () => ({error: "title too long"})};
    let doc = {};
    if (p.startsWith("/api/threads/forkable?session=")) doc = forkCapDoc;
    else if (p.startsWith("/api/threads?session=")) {
      doc = {session: "s1", threads: threads.slice(), open: 1, agent_seq: 2};
      if (liveHold !== undefined) doc.hold = liveHold;
    }
    else if (p.startsWith("/api/threads/th-1?")) {
      // the pane reads with mark_read=1 (th-e526d4), and pages from the end
      // of the conversation (claunch-jfb6u): `limit` with no cursor, or
      // `before=<seq>` for the page under what it holds
      const after = Number((/after=(\d+)/.exec(p) || [0, 0])[1]);
      const before = (/before=(\d+)/.exec(p) || [])[1];
      const limit = Number((/limit=(\d+)/.exec(p) || [0, PAGE])[1]);
      const all = messages["th-1"];
      if (before !== undefined) {
        // `before=0` is the end of the conversation (the route's own
        // spelling, claunch-jfb6u); any other value is the page under it.
        const at = Number(before);
        const older = at ? all.filter((m) => m.seq < at) : all;
        doc = {thread: threads[0], messages: older.slice(-limit),
               has_older: older.length > limit, before: true};
      } else if (!after && new RegExp(`limit=${limit}`).test(p)) {
        doc = {thread: threads[0], messages: all.slice(-limit),
               has_older: all.length > limit};
      } else {
        doc = {thread: threads[0], messages: all.filter((m) => m.seq > after)};
      }
    } else if (p.startsWith("/api/threads/th-2?")) {
      doc = {thread: threads[1], messages: []};
    } else if (p.startsWith("/api/threads/th-new?")) {
      doc = {thread: threads.find((t) => t.id === "th-new"), messages: []};
    } else if (p === "/api/threads/th-1/messages") {
      doc = {message: {seq: 3}, delivered: true, hold: postHold};
      if (postUnknown.length) doc.unknown_mentions = postUnknown;
      if (postGuestHold) {          // mentioned guests only: no owner delivery
        delete doc.delivered;
        doc.guests_delivered = {"s9": true};
        doc.guests_hold = postGuestHold;
      }
    }
    else if (p === "/api/threads") doc = forkReply || {thread: {id: "th-9"}, delivered: false};
    else if (p.endsWith("/close")) doc = {thread: threads[0]};
    else if (/^\/api\/threads\/th-\d\/(un)?mute$/.test(p)) {
      // claunch-1a6ol: the daemon flips the thread and answers it
      const t = threads.find((x) => p.startsWith(`/api/threads/${x.id}/`));
      t.muted = p.endsWith("/mute");
      doc = {thread: t};
    }
    else if (/^\/api\/threads\/th-\d\/(un)?favorite$/.test(p)) {
      // claunch-8aw16.12: the person's mark; the next list read carries it
      const t = threads.find((x) => p.startsWith(`/api/threads/${x.id}/`));
      t.favorite = p.endsWith("/favorite");
      doc = {thread: t};
    }
    else if (/^\/api\/threads\/th-\d\/topic-refresh$/.test(p)) doc = {...topicRefreshDoc};
    else if (/^\/api\/threads\/th-\d\/title$/.test(p)) {
      const t = threads.find((x) => p === `/api/threads/${x.id}/title`);
      t.title = JSON.parse(opts.body).title;
      doc = {thread: t};
    }
    return {ok: true, status: 200, json: async () => doc};
  };
  let changed = 0;
  const host = document.createElement("div");
  P.mount(host, "s1", {api, storageKey: "k", onChange: () => changed++});
  await settle();
  assert.equal(calls[0][1], "/api/threads?session=s1");
  const items = host.querySelectorAll(".th-item");
  // A closed thread with nothing said since the close waits under the list
  // behind one toggle (claunch-8aw16.16); the row is the same row when the
  // section is opened.
  assert.deepEqual(items.map((i) => i.dataset.id), ["th-1"], "the list holds the open thread");
  assert.ok(items[0].classList.contains("on"), "the first open thread is shown");
  const closedToggle = host.querySelector(".th-closed-toggle");
  assert.ok(closedToggle, "the quiet closed thread waits behind a toggle");
  closedToggle.fire("click");
  await settle();
  const folded = host.querySelectorAll(".th-item");
  assert.deepEqual(folded.map((i) => i.dataset.id), ["th-1", "th-2"], "opening the section draws the closed thread");
  assert.ok(folded[1].classList.contains("closed"));
  closedToggle.fire("click");
  await settle();   // and back shut: the rest of this harness reads the list as it was
  assert.deepEqual(host.querySelectorAll(".th-item").map((i) => i.dataset.id), ["th-1"]);
  const msgs = host.querySelectorAll(".th-msg");
  assert.equal(msgs.length, 2);
  assert.equal(msgs[0].querySelector(".th-msg-body").textContent, "<b>why json?</b>", "user text stays text");
  assert.deepEqual(rendered, ["<b>why json?</b>", "because tools"], "both authors go through the markdown renderer");
  assert.ok(msgs.every((m) => m.querySelector(".th-msg-body").classList.contains("md")));
  assert.deepEqual(JSON.parse(store.get("k")), {"th-1": 2}, "showing a thread reads it");
  assert.match(calls.find((c) => c[0] === "GET" && c[1].startsWith("/api/threads/th-1?"))[1],
               /mark_read=1/, "the pane's read marks the thread read for the timeline (th-e526d4)");

  // ctrl+j: a newline at the caret, nothing posted (claunch-e7z8z)
  const box = host.querySelector(".th-compose .th-text");
  const postsBefore = calls.filter((c) => c[0] === "POST").length;
  box.value = "ab";
  box.selectionStart = box.selectionEnd = 1;
  let stopped = 0, prevented = 0;
  const chord = (extra = {}) => ({key: "j", ctrlKey: true, preventDefault() { prevented++; }, stopPropagation() { stopped++; }, ...extra});
  box.fire("keydown", chord());
  assert.equal(box.value, "a\nb", "Ctrl+J breaks the line at the caret");
  assert.equal(prevented, 1, "the browser's Ctrl+J is cancelled");
  await settle();
  assert.equal(calls.filter((c) => c[0] === "POST").length, postsBefore, "Ctrl+J posts nothing");
  const capture = winKeys.filter(([type, , cap]) => type === "keydown" && cap === true);
  assert.equal(capture.length, 1, "one capture-phase keydown listener on the window");
  const fresh = host.querySelector(".th-compose .th-text");
  fresh.value = "x";
  document.activeElement = null;
  prevented = stopped = 0;
  capture[0][1](chord());
  assert.equal(fresh.value, "x", "a Ctrl+J outside the pane's composers stays the browser's");
  assert.equal(prevented, 0);
  fresh.focus();
  capture[0][1](chord());
  assert.equal(fresh.value, "x\n", "the window listener claims Ctrl+J in a focused composer");
  assert.equal(prevented, 1);
  assert.equal(stopped, 1, "the key goes no further, so the box's own listener does not add a second newline");
  capture[0][1](chord({ctrlKey: false}));
  assert.equal(fresh.value, "x\n", "a bare J is typed by the browser");
  fresh.value = "";
  document.activeElement = null;

  // composer fit (claunch-xi94z.1): the box grows with what is typed, up to a
  // cap, then scrolls -- and typing must not measure by clearing the height
  // first. That height:"auto" write recalculated style for the whole document
  // once per character (Trace-20261114T124213: 6,880ms over 69 keystrokes at
  // threads-pane.js:810, max 302.5ms). What this pins is the count of those
  // writes and of the scrollHeight reads behind them; the box has to look the
  // same either way.
  {
    const tbox = host.querySelector(".th-compose .th-text");
    const writes = [];        // every value assigned to tbox.style.height since the last reset
    let height = "";         // what the box holds now
    let contentH = 30;
    let reads = 0;
    // A textarea's scrollHeight never reports less than the box's own height,
    // and that is exactly what makes the reset necessary: without it a box we
    // made too tall keeps reporting the height we gave it. Modelling the
    // content height alone would hide that (claunch-xi94z.1.1).
    Object.defineProperty(tbox, "scrollHeight", {
      configurable: true,
      get() {
        reads++;
        return Math.max(contentH, parseFloat(height) || 0);
      },
    });
    Object.defineProperty(tbox.style, "height", {
      configurable: true,
      get() { return height; },
      set(v) { height = v; writes.push(v); },
    });
    const type = (text) => {
      tbox.value = text;
      contentH = 30 + (text.split("\n").length - 1) * 20;
      tbox.fire("input");
    };
    const reset = () => { writes.length = 0; reads = 0; };

    // Settle on an empty box, then count only what typing costs.
    type("");
    reset();
    for (let i = 1; i <= 5; i++) type("x".repeat(i) + "\n".repeat(i - 1));
    assert.equal(writes.filter((v) => v === "auto").length, 0,
                 "typing never clears the height to measure it");
    assert.equal(reads, 5, "one scrollHeight read per keystroke below the cap");
    assert.equal(tbox.style.height, "110px", "the box takes the content height");
    assert.equal(writes.length, 4, "a height is written only when it changes");

    // At the cap more text cannot shorten the box, so it is not measured at all.
    type("가".repeat(40) + "\n".repeat(20));
    assert.equal(tbox.style.height, "220px", "the box stops at 220px and scrolls");
    reset();
    for (let i = 1; i <= 5; i++) type("가".repeat(40) + "\n".repeat(20) + "더".repeat(i));
    assert.equal(reads, 0, "typing past the cap reads no height");
    assert.equal(writes.length, 0, "typing past the cap writes no height");
    assert.equal(tbox.style.height, "220px", "and the box stays at the cap");

    // Deleting is the one case that has to clear the height: scrollHeight
    // never reports less than the box's own height.
    type("짧게");
    assert.deepEqual(writes, ["auto", "30px"], "a shorter text clears the height, then takes the new one");
    assert.equal(contentH <= 220, true);

    // A same-length edit can drop a line -- "a\nb" replaced by "ab " -- and
    // the box then has to shrink even though nothing got shorter. Watching
    // the length alone leaves the two-line height in place (claunch-xi94z.1.1).
    type("a\nb");
    assert.equal(tbox.style.height, "50px", "two lines take the two-line height");
    reset();
    type("ab ");
    assert.deepEqual(writes, ["auto", "30px"],
                     "one line fewer clears the height, then takes the new one");
    assert.equal(reads, 1, "and it is measured once, not per keystroke");
    assert.equal(tbox.style.height, "30px", "the box follows the content down");

    // The cap is written twice -- BOX_MAX_H here and max-height there -- and
    // the two have to agree or the box scrolls at one height and stops growing
    // at another (claunch-xi94z.1).
    assert.match(css, /\.th-compose \.th-text \{[^}]*max-height: 220px/,
                 "style.css caps the composer at the same 220px BOX_MAX_H does");
  }

  // fit on a box drawn the way the browser draws it (claunch-762gl): border-box
  // with a 1px border, three rows high before fit() touches it, and a
  // scrollHeight that leaves the border out and never reports less than the
  // box's own inner height. Fallback glyphs add a pixel or two to the content.
  {
    const LINE = 18.85, PAD = 10, BORDER = 2, ROWS = 3;
    const fresh = Math.round(PAD + ROWS * LINE + BORDER);      // what the stylesheet draws: 69
    let height = "";
    let contentH = PAD + LINE;
    let reads = 0;
    const writes = [];
    const outer = () => (height && height !== "auto" ? parseFloat(height) : fresh);
    const fbox = {
      value: "",
      get offsetHeight() { return Math.round(outer()); },
      get clientHeight() { return Math.round(outer()) - BORDER; },
      get scrollHeight() { reads++; return Math.max(Math.round(contentH), Math.round(outer()) - BORDER); },
      style: {},
    };
    Object.defineProperty(fbox.style, "height", {
      get() { return height; },
      set(v) { height = v; writes.push(v); },
    });
    let styleReads = 0;
    ctx.getComputedStyle = () => {
      styleReads++;
      return {lineHeight: `${LINE}px`, paddingTop: "5px", paddingBottom: "5px"};
    };
    const type = (text, lines, jitter = 0) => {
      fbox.value = text;
      contentH = PAD + lines * LINE + jitter;
      P.fit(fbox);
    };

    // Typing one line, character by character, with glyph heights wobbling:
    // the box keeps the height it was drawn with -- no 2px loss per keystroke.
    const jitters = [0, 1.5, 0.4, 2.2, 0, 1.1, 2.6, 0.3];
    jitters.forEach((j, i) => type("가".repeat(i + 1), 1, j));
    assert.equal(outer(), fresh, "a one-line text keeps the three-row height it was drawn with");
    assert.ok(writes.every((v) => parseFloat(v) === fresh || v === "auto"),
              `the box never goes below its drawn height: ${writes.join(",")}`);
    assert.equal(styleReads, 1, "the box's metrics are read once, on its first fit");
    assert.equal(reads, jitters.length, "still one scrollHeight read per keystroke");

    // Past the floor the height follows whole lines; a glyph's pixel or two
    // does not move it.
    type("x\nx\nx\nx", 4, 0);
    assert.equal(outer(), Math.ceil(PAD + 4 * LINE + BORDER), "four lines take four lines' height plus the border");
    writes.length = 0;
    [1, 2.5, 0.2, 3, 1.7].forEach((j, k) => type("x\nx\nx\nx" + "y".repeat(k + 1), 4, j));
    assert.equal(writes.length, 0, `glyph heights inside a line write no height: ${writes.join(",")}`);
    type("x\nx\nx\nx\nx", 5, 1.3);
    assert.equal(outer(), Math.ceil(PAD + 5 * LINE + BORDER), "a fifth line grows the box by one line");

    // Deleting back to one line returns the box to its drawn height, not below.
    type("x", 1, 0.8);
    assert.equal(outer(), fresh, "deleting stops at the drawn height");

    // The stylesheet gives the new-thread box a fixed line height to round to.
    assert.match(css, /\.th-text \{ resize: vertical; line-height: 1\.45; \}/,
                 "style.css fixes the line height fit() rounds to");
    delete ctx.getComputedStyle;
  }

  // send: Enter in the composer posts to the thread
  const box1 = host.querySelector(".th-compose .th-text");
  box1.value = "and yaml?";
  box1.fire("keydown", {key: "Enter"});
  await settle();
  assert.deepEqual(calls.find((c) => c[0] === "POST"), ["POST", "/api/threads/th-1/messages", {text: "and yaml?"}]);
  assert.ok(changed >= 1, "a send refreshes the header light");

  // a second Enter before the first answer is not a second message (claunch-7xp0f)
  const posts = () => calls.filter((c) => c[0] === "POST" && c[1] === "/api/threads/th-1/messages").length;
  const sent = posts();
  const box2 = host.querySelector(".th-compose .th-text");
  box2.value = "twice?";
  box2.fire("keydown", {key: "Enter"});
  assert.ok(host.querySelector(".th-compose .th-send").disabled, "보내기 is disabled while the post is out");
  assert.equal(host.querySelector(".th-compose .th-text").value, "", "Enter empties the composer before the answer");
  const out = host.querySelectorAll(".th-sending");
  assert.equal(out.length, 1, "the message being sent shows as a pending bubble");
  assert.equal(out[0].querySelector(".th-msg-body").textContent, "twice?");
  host.querySelector(".th-compose .th-text").fire("keydown", {key: "Enter"});
  host.querySelector(".th-compose .th-send").fire("click");
  await settle();
  assert.equal(posts(), sent + 1, "one message for a double send");
  assert.equal(host.querySelectorAll(".th-sending").length, 0, "the pending bubble goes once answered");
  assert.ok(!host.querySelector(".th-compose .th-send").disabled, "보내기 comes back after the answer");
  assert.equal(host.querySelectorAll(".wf-warning").length, 0, "a message that went straight in says nothing");

  // a message the session accepted but is holding says why (claunch-a41i5)
  for (const [hold, words] of [["draft", "보내지 않은 입력"], ["typing", "키보드 입력"], ["asleep", "깨우는 중"]]) {
    postHold = hold;
    host.querySelector(".th-compose .th-text").value = `held ${hold}?`;
    host.querySelector(".th-compose .th-text").fire("keydown", {key: "Enter"});
    await settle();
    const warn = host.querySelectorAll(".wf-warning");
    assert.equal(warn.length, 1, `a ${hold} hold is shown`);
    assert.ok(warn[0].textContent.includes(words) && warn[0].textContent.includes("s1"), warn[0].textContent);
  }
  postHold = null;

  // the hold note follows the session's live state (claunch-pb2gk): a post's
  // answer is a snapshot at accept time, so the note about a waking session
  // stayed after it woke and took the message. A list read answers `hold`
  // again, and the note goes when nothing is in the way any more.
  const poll = async () => { timers.filter(Boolean).forEach((fn) => fn()); await settle(); };
  const say = async (text) => {
    host.querySelector(".th-compose .th-text").value = text;
    host.querySelector(".th-compose .th-text").fire("keydown", {key: "Enter"});
    await settle();
  };
  const holdNotes = () => host.querySelectorAll(".th-hold");
  postHold = "asleep";
  await say("wake up");
  assert.equal(holdNotes().length, 1, "a waking session's message says why");
  assert.ok(holdNotes()[0].textContent.includes("깨우는 중"));
  await poll();
  assert.equal(holdNotes().length, 1, "a daemon that does not answer hold leaves the note as the post wrote it");
  liveHold = "asleep";
  await poll();
  assert.equal(holdNotes().length, 1, "still asleep on the next read: the note stays");
  liveHold = "draft";
  await poll();
  assert.ok(holdNotes()[0].textContent.includes("보내지 않은 입력"),
            "the note follows the reason the session holds it now (draft)");
  liveHold = null;
  await poll();
  assert.equal(host.querySelectorAll(".wf-warning").length, 0,
               "the note goes once the session takes the message");
  // a message the queue could not take says so in its own words: the live
  // hold cannot tell that state from a queued one, so it is left alone
  liveHold = "exited";
  postHold = "exited-unqueued";
  await say("queued?");
  assert.ok(holdNotes()[0].textContent.includes("대기열에도 들어가지 못했습니다"));
  await poll();
  assert.ok(holdNotes()[0].textContent.includes("대기열에도 들어가지 못했습니다"),
            "exited-unqueued is not reworded into a queued exited");
  // and the session coming back does not take that instruction away
  // (claunch-pb2gk.2): the message never entered a queue, so a resume cannot
  // deliver it, and the note is the only place the person is told to resend.
  liveHold = null;
  await poll();
  assert.ok(holdNotes().length === 1 && holdNotes()[0].textContent.includes("다시 보내기를"),
            "a resumed session keeps the exited-unqueued note and its resend instruction");
  postHold = null;
  liveHold = undefined;

  // a name the thread does not have reaches nobody and says so (claunch-p9wes.1.1)
  postUnknown = ["s9"];
  host.querySelector(".th-compose .th-text").value = "@s9 봐 주세요";
  host.querySelector(".th-compose .th-text").fire("keydown", {key: "Enter"});
  await settle();
  const unknownWarn = host.querySelectorAll(".wf-warning");
  assert.equal(unknownWarn.length, 1, "an unknown mention is reported");
  assert.ok(unknownWarn[0].textContent.includes("@s9"), unknownWarn[0].textContent);
  postUnknown = [];

  // a message its mention routed to a guest alone says when that guest cannot
  // take it yet -- there is no owner hold to show it (claunch-p9wes.1.1)
  postGuestHold = {s9: "exited"};
  host.querySelector(".th-compose .th-text").value = "@s9 확인 부탁";
  host.querySelector(".th-compose .th-text").fire("keydown", {key: "Enter"});
  await settle();
  const guestWarn = host.querySelectorAll(".wf-warning");
  assert.equal(guestWarn.length, 1, "a held guest is reported");
  assert.match(guestWarn[0].textContent, /@s9/);
  assert.match(guestWarn[0].textContent, /종료/);
  postGuestHold = null;

  // a failed send keeps the message: the bubble says so and the text is back in the composer
  host.querySelector(".th-compose .th-text").value = "lost one";
  failPost = true;
  host.querySelector(".th-compose .th-text").fire("keydown", {key: "Enter"});
  await settle();
  failPost = false;
  const failed = host.querySelectorAll(".th-failed");
  assert.equal(failed.length, 1, "a failed send is marked");
  assert.match(failed[0].text(), /전송 실패/);
  assert.equal(host.querySelector(".th-compose .th-text").value, "lost one", "the failed text is back in the composer");
  assert.match(host.querySelector(".th-head").text(), /lost/);
  assert.ok(!store.has("k:pending"), "a refused post leaves no cached draft behind");
  host.querySelector(".th-compose .th-send").fire("click");
  await settle();
  assert.equal(host.querySelectorAll(".th-failed").length, 0, "a retry clears the failure");

  // fold: the list goes, the conversation keeps the pane; the fold is remembered
  const pane = host.querySelector(".th-pane");
  const foldBtn = () => host.querySelector(".th-head .th-fold");
  assert.ok(!pane.classList.contains("th-folded"), "the list starts unfolded");
  assert.equal(foldBtn().attrs["aria-pressed"], "false");
  assert.ok(!foldBtn().disabled, "a shown conversation can fold the list");
  foldBtn().fire("click");
  assert.ok(pane.classList.contains("th-folded"), "◂ 목록 folds the list");
  assert.equal(store.get(P.FOLD_KEY), "1", "the fold is kept for this browser");
  assert.equal(foldBtn().attrs["aria-pressed"], "true");
  assert.ok(host.querySelector(".th-compose"), "the conversation stays on screen");
  foldBtn().fire("click");
  assert.ok(!pane.classList.contains("th-folded"), "▸ 목록 brings the list back");
  assert.equal(store.get(P.FOLD_KEY), "0");
  assert.ok(/\.th-pane\.th-folded \.th-side \{ display: none; \}/.test(css), "a folded pane hides the list column");
  assert.ok(!/\.th-msg \{[^}]*760px/.test(css), "a bubble has no fixed width cap");
  // claunch-dxodu: the loading skeletons are styled, animate with a shimmer,
  // and stop that animation when the reader asked for reduced motion.
  assert.ok(/\.th-skel \{[^}]*animation: th-skel-shimmer/.test(css), "the skeleton bars shimmer");
  assert.ok(/@keyframes th-skel-shimmer/.test(css), "the shimmer keyframes exist");
  assert.ok(/@media \(prefers-reduced-motion: reduce\) \{ \.th-skel \{ animation: none; \} \}/.test(css),
            "reduced motion stops the shimmer");

  // width (claunch-46lbf): the bar between the halves moves the list's edge
  assert.equal(P.clampSideW(NaN), NaN, "nothing stored: the stylesheet's width");
  assert.equal(P.clampSideW(50), 140, "the list keeps a floor");
  assert.equal(P.clampSideW(900, 800), 560, "the conversation keeps 240px of the body");
  assert.equal(P.clampSideW(300.4, 800), 300);
  const bar = host.querySelector(".th-body .th-split");
  assert.ok(bar, "a split bar sits between the halves");
  const bodyKids = host.querySelector(".th-body").children.map((c) => c.className);
  assert.deepEqual(bodyKids, ["th-side", "th-split", "th-main"], "list | bar | conversation");
  assert.equal(pane.style.props["--th-side-w"], undefined, "no width until someone moves it");
  host.querySelector(".th-side").rect = {left: 100, width: 220};
  host.querySelector(".th-body").rect = {left: 100, width: 800};
  bar.fire("pointerdown", {pointerId: 1, clientX: 320});
  assert.ok(bar.classList.contains("dragging"));
  bar.fire("pointermove", {clientX: 400});
  assert.equal(pane.style.props["--th-side-w"], "300px", "the width follows the hand");
  assert.equal(store.get(P.SIDE_W_KEY), undefined, "nothing is written mid-drag");
  bar.fire("pointermove", {clientX: 2000});
  assert.equal(pane.style.props["--th-side-w"], "560px", "the conversation keeps its floor");
  bar.fire("pointermove", {clientX: 450});
  bar.fire("pointerup", {});
  assert.ok(!bar.classList.contains("dragging"));
  assert.equal(store.get(P.SIDE_W_KEY), "350", "the width is kept at release");
  bar.fire("pointermove", {clientX: 600});
  assert.equal(pane.style.props["--th-side-w"], "350px", "a move without a press does nothing");
  P.refresh();
  await settle();
  assert.equal(host.querySelector(".th-pane").style.props["--th-side-w"], "350px", "a redraw keeps the width");
  bar.fire("dblclick", {});
  assert.equal(store.get(P.SIDE_W_KEY), undefined, "a double click forgets the width");
  assert.equal(pane.style.props["--th-side-w"], undefined, "...and the stylesheet's width is back");
  store.set(P.SIDE_W_KEY, "280");
  assert.ok(/\.th-side \{ flex: 0 0 var\(--th-side-w, 220px\)/.test(css), "the list reads the width, 220px by default");
  assert.ok(/\.talk-body\[data-mode="both"\] \.th-side \{ flex-basis: var\(--th-side-w, 170px\); \}/.test(css),
            "beside the QA column the default stays 170px");
  assert.ok(/\.th-pane\.th-solo \.th-split, \.th-pane\.th-folded \.th-split \{ display: none; \}/.test(css),
            "a one-half pane has no bar");
  const phone = css.slice(css.indexOf(".th-pane.th-solo .th-split"));
  assert.ok(/@media \(max-width: 820px\) \{\s*\.th-split \{ display: none; \}/.test(phone),
            "the phone hides the bar, after the rule that shows it");
  assert.ok(/\.th-split \{[^}]*width: 8px;[^}]*cursor: col-resize/.test(css), "#rail-split's shape");

  // rename (claunch-6st9p): the title turns into a box, Enter posts it
  const renames = () => calls.filter((c) => c[0] === "POST" && c[1].endsWith("/title"));
  host.querySelector(".th-convo-title").fire("click");
  let rbox = host.querySelector(".th-convo-head .th-rename-input");
  assert.ok(rbox, "a click on the title opens the box");
  assert.equal(rbox.value, "Log format", "the box starts with the title");
  assert.ok(document.activeElement === rbox, "the box takes the focus");
  rbox.fire("keydown", {key: "Escape"});
  assert.ok(!host.querySelector(".th-rename-input"), "Esc closes the box");
  assert.equal(host.querySelector(".th-convo-title").textContent, "Log format");
  host.querySelector(".th-rename-btn").fire("click");
  rbox = host.querySelector(".th-rename-input");
  assert.ok(rbox, "✎ opens the box");
  rbox.fire("keydown", {key: "Enter"});
  await settle();
  assert.equal(renames().length, 0, "an unchanged title posts nothing");
  assert.ok(!host.querySelector(".th-rename-input"));
  host.querySelector(".th-rename-btn").fire("click");
  rbox = host.querySelector(".th-rename-input");
  rbox.value = "   ";
  rbox.fire("input");
  rbox.fire("keydown", {key: "Enter"});
  await settle();
  assert.equal(renames().length, 0, "a blank title posts nothing");
  // what is typed survives a poll's redraw
  host.querySelector(".th-rename-btn").fire("click");
  rbox = host.querySelector(".th-rename-input");
  rbox.value = "Log format v2";
  rbox.fire("input");
  const listBefore = host.querySelector(".th-messages");
  const bubblesBefore = host.querySelectorAll(".th-msg");
  const renderedBefore = rendered.length;
  messages["th-1"].push({seq: 3, author: "agent", body: "more", at: "2026-10-13T00:00:02+00:00"});
  threads[0].last_seq = 3;
  timers.filter(Boolean).forEach((fn) => fn());
  await settle();
  // a new message is appended to the list on screen (claunch-a69sl)
  // identity by ===: a failed assert.equal would print the whole node graph
  assert.ok(host.querySelector(".th-messages") === listBefore, "the message list stays in the page");
  const bubblesAfter = host.querySelectorAll(".th-msg");
  assert.equal(bubblesAfter.length, bubblesBefore.length + 1);
  assert.ok(bubblesBefore.every((b, i) => bubblesAfter[i] === b), "the drawn bubbles are kept, not rebuilt");
  assert.deepEqual(rendered.slice(renderedBefore), ["more"], "only the new message goes through the markdown renderer");
  assert.deepEqual(host.querySelector(".th-main").children.map((c) => c.className),
                   ["th-convo-head", "th-guests", "th-messages", "th-compose"], "head, guest row, list, composer in order");
  rbox = host.querySelector(".th-rename-input");
  assert.equal(rbox.value, "Log format v2", "a poll keeps what is typed");
  assert.ok(document.activeElement === rbox, "and the focus");
  // a poll does not pull the focus from the composer into the title box
  const composer = host.querySelector(".th-compose .th-text");
  composer.focus();
  messages["th-1"].push({seq: 4, author: "agent", body: "even more", at: "2026-10-13T00:00:03+00:00"});
  threads[0].last_seq = 4;
  timers.filter(Boolean).forEach((fn) => fn());
  await settle();
  assert.ok(host.querySelector(".th-rename-input"), "the box stays open");
  assert.ok(document.activeElement.classList.contains("th-text"), "the composer keeps the focus through a poll");
  rbox = host.querySelector(".th-rename-input");
  rbox.focus();
  // a failed rename keeps the box and says why
  failRename = true;
  rbox.fire("keydown", {key: "Enter"});
  await settle();
  failRename = false;
  assert.equal(host.querySelector(".th-rename-input").value, "Log format v2", "a failed rename keeps the text");
  assert.match(host.querySelector(".th-head").text(), /title too long/);
  host.querySelector(".th-rename-save").fire("click");
  await settle();
  assert.deepEqual(renames().pop(), ["POST", "/api/threads/th-1/title", {title: "Log format v2"}]);
  assert.ok(!host.querySelector(".th-rename-input"), "a saved title closes the box");
  assert.equal(host.querySelector(".th-convo-title").textContent, "Log format v2", "the head shows the new title");
  assert.equal(host.querySelector(".th-item .th-item-title").textContent, "Log format v2", "and so does the list");
  // moving to another thread drops an open box and its draft
  host.querySelector(".th-rename-btn").fire("click");
  rbox = host.querySelector(".th-rename-input");
  rbox.value = "abandoned";
  rbox.fire("input");
  // The other thread is a closed one, so it stands under the fold
  // (claunch-8aw16.16): open the section to reach it, then shut it again.
  host.querySelector(".th-closed-toggle").fire("click");
  await settle();
  host.querySelectorAll(".th-item")[1].fire("click");
  await settle();
  host.querySelector(".th-closed-toggle").fire("click");
  await settle();
  assert.ok(!host.querySelector(".th-rename-input"), "another thread opens without a box");
  host.querySelectorAll(".th-item")[0].fire("click");
  await settle();
  assert.ok(!host.querySelector(".th-rename-input"), "coming back does not reopen it");
  host.querySelector(".th-rename-btn").fire("click");
  assert.equal(host.querySelector(".th-rename-input").value, "Log format v2", "the abandoned draft is gone");
  host.querySelector(".th-rename-cancel").fire("click");
  // a double click in the list opens that thread with its title in a box
  host.querySelector(".th-closed-toggle").fire("click");   // the closed row lives under the fold
  await settle();
  host.querySelectorAll(".th-item")[1].fire("dblclick");
  await settle();
  rbox = host.querySelector(".th-rename-input");
  assert.ok(rbox, "a double click on a thread opens its box");
  assert.equal(rbox.value, "Old topic");
  rbox.value = "New topic";
  rbox.fire("input");
  rbox.fire("keydown", {key: "Enter"});
  await settle();
  assert.deepEqual(renames().pop(), ["POST", "/api/threads/th-2/title", {title: "New topic"}]);
  assert.match(css, /\.th-rename-input \{/, "the box is styled");
  host.querySelectorAll(".th-item")[0].fire("click");
  await settle();

  // The session's summary of the thread's subject (claunch-f9q9z): drawn in
  // the head under the title and labelled as the session's, and in the list
  // row under the title. The title is a field of its own and keeps what the
  // person set ("Log format v2" from the rename above).
  const topic = host.querySelector(".th-convo-head .th-topic");
  assert.ok(topic, "a thread with a summary draws it in the head");
  assert.match(topic.text(), /세션 요약/, "the label says whose words these are");
  assert.match(topic.text(), /로그 형식 결정을 기다리는 중/);
  assert.equal(host.querySelector(".th-convo-title").textContent, "Log format v2",
               "the title is a separate field and the summary does not overwrite it");
  assert.match(host.querySelectorAll(".th-item")[0].querySelector(".th-item-topic").text(),
               /로그 형식 결정을 기다리는 중/, "the list row carries the summary too");
  assert.ok(!host.querySelectorAll(".th-item")[1].querySelector(".th-item-topic"),
            "a thread without a summary draws no line");
  assert.match(css, /\.th-topic \{[^}]*flex: 1 1 100%/, "the summary takes its own line in the head");
  // A summary the agent wrote over two lines stays two lines (claunch-6kemz):
  // the break reaches the head, and `white-space: pre-line` is what keeps it
  // from collapsing there. Without that rule the two-line summary drew as one
  // wrapped line -- this assertion is the one that fails on the base tree.
  assert.ok(topic.text().includes("\n"),
            "the line break of a two-line summary reaches the head");
  assert.match(css, /\.th-topic \{[^}]*white-space: pre-line/,
               "the head keeps the agent's line breaks (`pre-line`)");
  assert.match(css, /\.th-item-topic \{[^}]*white-space: nowrap/,
               "the list row stays one line with its ellipsis");

  // The person's own refresh of that summary (claunch-f9q9z.1): ↻ beside ✎
  // asks the thread's session to write it again. The daemon types the request
  // into the owner, so the pane only posts it and says it went out.
  const refreshBtn = host.querySelector(".th-convo-head .th-topic-refresh");
  assert.ok(refreshBtn, "the head carries the refresh button");
  assert.equal(refreshBtn.textContent, "↻", "and it reads as the refresh mark");
  refreshBtn.fire("click");
  await settle();
  assert.deepEqual(calls.filter((c) => c[0] === "POST").pop(),
                   ["POST", "/api/threads/th-1/topic-refresh", {}],
                   "the press asks the daemon for a refresh of this thread");
  assert.match(host.querySelector(".th-convo-head").text(), /요청 보냄/,
               "the head says the request went out");
  assert.match(css, /\.th-topic-refresh \{/, "the button is styled");
  assert.match(css, /\.th-pane\.th-remote :is\([^)]*\.th-topic-refresh/,
               "another daemon's thread hides it with the rest");
  // A request the daemon could not type into the session says that instead.
  topicRefreshDoc = {ok: true, session: "s1", delivered: false, again: false};
  host.querySelector(".th-convo-head .th-topic-refresh").fire("click");
  await settle();
  assert.match(host.querySelector(".th-convo-head").text(), /요청을 전달하지 못했습니다/);
  // A second press inside the daemon's window types nothing: the answer says
  // so and the head repeats it rather than looking like a fresh request.
  topicRefreshDoc = {ok: true, session: "s1", delivered: false, again: true};
  host.querySelector(".th-convo-head .th-topic-refresh").fire("click");
  await settle();
  assert.match(host.querySelector(".th-convo-head").text(), /이미 요청했습니다/,
               "a repeated press inside the cooldown says the request is already out");
  topicRefreshDoc = {ok: true, session: "s1", delivered: true, again: false};
  // The threads that need it most have no summary yet, so the button is not
  // tied to the summary's own line.
  host.querySelectorAll(".th-item")[1].fire("click");
  await settle();
  assert.ok(!host.querySelector(".th-convo-head .th-topic"), "this thread has no summary");
  assert.ok(host.querySelector(".th-convo-head .th-topic-refresh"),
            "the button is there with no summary to refresh");
  host.querySelector(".th-convo-head .th-topic-refresh").fire("click");
  await settle();
  assert.deepEqual(calls.filter((c) => c[0] === "POST").pop(),
                   ["POST", "/api/threads/th-2/topic-refresh", {}],
                   "it asks for the thread on screen");
  host.querySelectorAll(".th-item")[0].fire("click");
  await settle();

  // close -- selected by its own class, and its name is what says which
  // button it is (claunch-8aw16.12.1.1: the actions are glyphs now, so
  // 「the first .term-btn in the head」 would silently measure some other
  // button the moment one is put in front of it).
  const toggle = host.querySelector(".th-convo-head .th-status-toggle");
  assert.equal(toggle.attrs["aria-label"], "쓰레드 닫기");
  toggle.fire("click");
  await settle();
  assert.ok(calls.some((c) => c[0] === "POST" && c[1] === "/api/threads/th-1/close"));

  // The head's actions are one group and its row wraps (claunch-tcofp).
  // Without the wrap the title was the only shrinkable item in the row and
  // collapsed to a one-character column (threadshead_browser.cjs measures
  // that in a real browser).
  const acts = host.querySelector(".th-convo-head .th-convo-acts");
  assert.ok(acts, "the head's actions are one group");
  // The labels became glyphs (claunch-8aw16.12.1.1); the accessible names
  // are the labels now, so this asserts the names and their order.
  assert.deepEqual([...acts.querySelectorAll(".term-btn")].map((b) => b.attrs["aria-label"]),
    ["쓰레드 알림", "즐겨찾기", "QA로 정리 요청", "게스트 초대", "child guest 생성", "재전송", "쓰레드 닫기"]);
  // Every action carries a name of its own: a glyph-only button with no
  // aria-label would still pass the list above if the list were the only
  // check (a swap could keep the count), so it is asserted separately.
  assert.deepEqual([...acts.querySelectorAll(".term-btn")].filter((b) => !(b.attrs["aria-label"] || "").trim()),
    [], "every action in the group has an accessible name");
  // Resend (↪) and the topic refresh (↻) sit on the same row and are
  // different requests: their names must not collapse into one.
  const resendName = host.querySelector(".th-convo-head .th-resend").attrs["aria-label"];
  const refreshName = host.querySelector(".th-convo-head .th-topic-refresh").attrs["aria-label"];
  assert.ok(resendName && refreshName && resendName !== refreshName,
    `resend and the topic refresh keep different names: ${resendName} / ${refreshName}`);
  assert.match(css, /\.th-convo-head \{[^}]*flex-wrap: wrap/, "the head row wraps");
  assert.match(css, /\.th-convo-acts \{[^}]*margin-left: auto/, "the group sits at the right end");
  assert.match(css, /\.th-convo-acts \.term-btn \{[^}]*border: 0/,
    "the glyphs drop the button box, like the ✎ and ↻ marks beside the title");

  // mute (claunch-1a6ol): one press on the head's 🔔 posts /mute, the thread
  // comes back muted, the bell reads 🔕 with aria-pressed and the list row
  // carries the chip; a second press posts /unmute.
  calls.length = 0;
  acts.querySelector(".th-mute-toggle").fire("click");
  await settle();
  assert.ok(calls.some((c) => c[0] === "POST" && c[1] === "/api/threads/th-1/mute"), "one press mutes");
  let mbtn = host.querySelector(".th-convo-head .th-mute-toggle");
  assert.equal(mbtn.textContent, "🔕");
  assert.equal(mbtn.attrs["aria-label"], "쓰레드 알림");
  assert.equal(mbtn.attrs["aria-pressed"], "true");
  assert.ok(host.querySelector(".th-item .th-chip-muted"), "the list row says the thread is muted");
  mbtn.fire("click");
  await settle();
  assert.ok(calls.some((c) => c[0] === "POST" && c[1] === "/api/threads/th-1/unmute"), "a second press unmutes");
  mbtn = host.querySelector(".th-convo-head .th-mute-toggle");
  assert.equal(mbtn.textContent, "🔔");
  assert.ok(!host.querySelector(".th-item .th-chip-muted"), "the chip goes");
  assert.match(css, /\.th-mute \{/, "the form's mute row is styled");

  // favorite (claunch-8aw16.12): the head's ☆ posts /favorite to this
  // daemon, the list read after it brings the mark back -- the star fills
  // with aria-pressed -- and a second press posts /unfavorite.
  calls.length = 0;
  host.querySelector(".th-convo-head .th-fav-toggle").fire("click");
  await settle();
  assert.ok(calls.some((c) => c[0] === "POST" && c[1] === "/api/threads/th-1/favorite"), "one press marks");
  assert.ok(calls.some((c) => c[0] === "GET" && c[1].startsWith("/api/threads?session=s1")),
            "and the list is read again for the mark");
  let fbtn = host.querySelector(".th-convo-head .th-fav-toggle");
  assert.equal(fbtn.textContent, "★");
  assert.equal(fbtn.attrs["aria-label"], "즐겨찾기");
  assert.equal(fbtn.attrs["aria-pressed"], "true");
  assert.ok(host.querySelectorAll(".th-item").find((i) => i.dataset.id === "th-1").querySelector(".th-fav-mark"),
            "the list row carries the mark");
  fbtn.fire("click");
  await settle();
  assert.ok(calls.some((c) => c[0] === "POST" && c[1] === "/api/threads/th-1/unfavorite"), "a second press clears");
  fbtn = host.querySelector(".th-convo-head .th-fav-toggle");
  assert.equal(fbtn.textContent, "☆");
  assert.ok(!host.querySelector(".th-item .th-fav-mark"), "the mark goes");
  assert.match(css, /\.th-pane\.th-remote :is\([^)]*\.th-fav-toggle/,
               "the remote-shadow view hides the toggle: the mark is this daemon's");

  // new thread: + opens the form, 시작 posts {to, title, text}; a failed delivery is said
  host.querySelector(".th-new").fire("click");
  await settle();
  // a failed create keeps what was typed and frees 시작 for a retry
  failCreate = true;
  const typed = host.querySelector(".th-newform .th-title-input");
  typed.value = "Deploy";
  typed.fire("input");
  host.querySelector(".th-newform .th-send").fire("click");
  await settle();
  assert.equal(host.querySelector(".th-newform .th-title-input").value, "Deploy", "a failed create keeps the title");
  assert.ok(!host.querySelector(".th-newform .th-send").disabled, "시작 comes back after a failure");
  assert.match(host.querySelector(".th-head").text(), /boom/);
  failCreate = false;
  calls.length = 0;
  const form = host.querySelector(".th-newform");
  // its three buttons are one row, two on the left and 시작 on the right
  // (claunch-o1wg6)
  const row = form.querySelector(".th-newform-foot");
  assert.ok(row, "the form has a button row");
  assert.deepEqual(row.querySelectorAll(".th-pick").map((b) => b.textContent), ["🖼", "📎"],
    "the two attach buttons lead the row, images first");
  assert.equal(row.querySelectorAll(".th-send").length, 1, "시작 closes the row");
  assert.equal(form.children[form.children.length - 1], row, "the row is the form's last block");
  assert.ok(!form.children.some((c) => c.classList.contains("term-btn")),
            "no button is a loose block of the column");
  assert.match(css, /\.th-newform-foot \{[^}]*display: flex/, "the row lays its buttons out inline");
  assert.match(css, /\.th-newform-foot \.th-send \{[^}]*margin-left: auto/, "시작 is pushed right");
  form.querySelector(".th-title-input").value = "Deploy";
  form.querySelector(".th-text").value = "when?";
  const startBtn = form.querySelector(".th-send");
  startBtn.fire("click");
  startBtn.fire("click");   // a double click before the first answer (claunch-7xp0f)
  assert.ok(startBtn.disabled, "시작 is disabled while the post is out");
  await settle();
  assert.equal(calls.filter((c) => c[1] === "/api/threads").length, 1, "one thread for a double click");
  assert.deepEqual(calls.filter((c) => c[1] === "/api/threads").pop(), ["POST", "/api/threads", {to: "s1", title: "Deploy", text: "when?"}]);
  assert.match(host.querySelector(".th-head").text(), /전달하지 못했습니다/);

  // the form's first-message box takes the composer's keys too
  // (claunch-3y0px): Enter starts the thread, Shift+Enter and Ctrl+J post
  // nothing and break the line instead.
  host.querySelector(".th-new").fire("click");
  await settle();
  const nbox = host.querySelector(".th-newform .th-text");
  nbox.value = "line one";
  nbox.fire("keydown", {key: "Enter", shiftKey: true});
  nbox.fire("keydown", {key: "j", ctrlKey: true});
  await settle();
  assert.equal(calls.filter((c) => c[1] === "/api/threads").length, 1,
               "Shift+Enter and Ctrl+J in the form post nothing");
  assert.equal(nbox.value, "line one\n", "Ctrl+J breaks the line in the form");
  calls.length = 0;
  host.querySelector(".th-newform .th-title-input").value = "Keys";
  const nbox2 = host.querySelector(".th-newform .th-text");
  nbox2.value = "안녕";
  nbox2.fire("keydown", {key: "Enter"});
  await settle();
  assert.deepEqual(calls.filter((c) => c[1] === "/api/threads"),
                   [["POST", "/api/threads", {to: "s1", title: "Keys", text: "안녕"}]],
                   "Enter in the form starts the thread");

  // the form's mute box (claunch-1a6ol): ticked, the post carries muted: true,
  // and the next form starts unticked again.
  calls.length = 0;
  host.querySelector(".th-new").fire("click");
  await settle();
  const mbox = host.querySelector(".th-newform .th-mute-box");
  assert.ok(mbox, "the form carries a mute box");
  assert.equal(mbox.type, "checkbox");
  assert.equal(mbox.checked, false, "a new thread is not muted unless asked");
  mbox.checked = true;
  mbox.fire("change");
  host.querySelector(".th-newform .th-title-input").value = "Quiet";
  host.querySelector(".th-newform .th-send").fire("click");
  await settle();
  assert.deepEqual(calls.filter((c) => c[1] === "/api/threads").pop(),
                   ["POST", "/api/threads", {to: "s1", title: "Quiet", muted: true}]);
  host.querySelector(".th-new").fire("click");
  await settle();
  assert.equal(host.querySelector(".th-newform .th-mute-box").checked, false, "the next form starts unticked");
  host.querySelector(".th-new").fire("click");   // fold it away again
  await settle();

  // fork mode (claunch-uaxp8): the form asks whether a copy can be made, the
  // box is enabled only when it can, the post carries fork: true, and the pane
  // leaves for the copy that now owns the thread.
  calls.length = 0;
  host.querySelector(".th-new").fire("click");
  await settle();
  assert.ok(calls.some((c) => c[1] === "/api/threads/forkable?session=s1"),
            "the form asks before offering a fork");
  let fbox = host.querySelector(".th-newform .th-fork-box");
  assert.ok(fbox, "the form carries a fork box");
  assert.equal(fbox.type, "checkbox");
  assert.equal(fbox.disabled, false, "a forkable session can tick it");
  assert.match(css, /\.th-fork \{/, "the row is styled");
  fbox.checked = true;
  fbox.fire("change");
  await settle();
  fbox = host.querySelector(".th-newform .th-fork-box");
  assert.equal(fbox.checked, true, "the box stays ticked through the redraw");
  assert.equal(host.querySelector(".th-newform .th-send").textContent, "포크하고 시작");
  forkReply = {thread: {id: "th-f"}, delivered: true,
               fork: {session: "s1-qf1", origin: "s1", thread: "th-f"}};
  const ftitle = host.querySelector(".th-newform .th-title-input");
  ftitle.value = "Side topic";
  ftitle.fire("input");
  host.querySelector(".th-newform .th-send").fire("click");
  await settle();
  assert.deepEqual(calls.filter((c) => c[1] === "/api/threads").pop(),
                   ["POST", "/api/threads", {to: "s1", title: "Side topic", fork: true, fork_owner: "copy"}]);
  assert.deepEqual(opened, [["s1-qf1", "th-f"]], "the pane follows the copy that owns the thread");
  assert.ok(!host.querySelector(".th-newform"), "the form closes on success");
  forkReply = null;

  // claunch-x0q1f: who owns the fork is picked on two cards that unfold with
  // the box. A (copy) is the default; B (origin) keeps the thread here with
  // the copy as its guest, and the pane stays instead of following the copy.
  host.querySelector(".th-new").fire("click");
  await settle();
  let owners = host.querySelector(".th-newform .th-fork-owners");
  assert.ok(owners && owners.classList.contains("th-fork-folded"), "the cards stay folded until the box is ticked");
  fbox = host.querySelector(".th-newform .th-fork-box");
  fbox.checked = true;
  fbox.fire("change");
  await settle();
  owners = host.querySelector(".th-newform .th-fork-owners");
  assert.ok(!owners.classList.contains("th-fork-folded"), "ticking unfolds the two cards");
  let cards = host.querySelectorAll(".th-newform .th-fork-owner");
  assert.deepEqual(cards.map((c) => c.dataset.side), ["copy", "origin"]);
  assert.deepEqual(cards.map((c) => c.classList.contains("on")), [true, false], "A is picked by default");
  assert.match(cards[0].text(), /사본 세션 화면으로 이동/, "A says the pane follows the copy");
  assert.match(cards[1].text(), /패널은 이 세션에 머무릅니다/, "B says the pane stays");
  assert.match(cards[1].text(), /조사·리뷰/, "B says what the copy is for");
  assert.ok(cards.every((c) => c.querySelector(".th-fork-effects-cap")), "each card heads its list 기대 효과");
  assert.match(css, /\.th-fork-owner\.on \{/, "the picked card is styled");
  cards[1].fire("click");
  cards = host.querySelectorAll(".th-newform .th-fork-owner");
  assert.deepEqual(cards.map((c) => c.classList.contains("on")), [false, true], "a click picks B in place");
  assert.equal(cards[1].attrs["aria-checked"], "true");
  assert.equal(host.querySelector(".th-newform .th-send").textContent, "사본을 게스트로 두고 시작",
               "the button names what B starts");
  forkReply = {thread: {id: "th-b", session: "s1"}, delivered: true,
               fork: {session: "s1-qf2", origin: "s1", thread: "th-b", owner: "origin"}};
  opened.length = 0;
  host.querySelector(".th-newform .th-send").fire("click");
  await settle();
  assert.deepEqual(calls.filter((c) => c[1] === "/api/threads").pop()[2],
                   {to: "s1", title: "", fork: true, fork_owner: "origin"}, "the post carries B");
  assert.deepEqual(opened, [], "B does not leave the pane");
  assert.ok(!host.querySelector(".th-newform"), "the form closes on success");
  assert.match(host.text(), /사본 s1-qf2이\(가\) 이 쓰레드에 게스트로 합류했습니다/, "and says who joined");
  forkReply = null;

  // a session that cannot be copied says why, and the box is off
  forkCapDoc = {session: "s1", ok: false, why: "대화가 없어 복사할 수 없습니다"};
  host.querySelector(".th-new").fire("click");
  await settle();
  fbox = host.querySelector(".th-newform .th-fork-box");
  assert.equal(fbox.disabled, true, "an un-forkable session cannot tick it");
  assert.match(host.querySelector(".th-newform").text(), /대화가 없어 복사할 수 없습니다/,
               "the reason is on the form");
  assert.equal(host.querySelector(".th-newform .th-send").textContent, "시작", "the plain label stays");
  // claunch-x5n0r: the answer arrives while the focus is still in the form.
  // The title takes the focus as the form opens (renderList's
  // `setTimeout(() => title.focus())`) and render() leaves the whole side
  // alone under a focused field (typingIn), so the fork row repaints itself
  // in place -- without that it said 확인 중… until the focus left the form,
  // which is the next poll at the earliest (POLL_MS = 3s).
  forkCapDoc = {session: "s1", ok: true, why: ""};
  document.activeElement = null;
  host.querySelector(".th-new").fire("click");   // close the form left open
  await settle();
  host.querySelector(".th-new").fire("click");   // a fresh form, its answer due
  host.querySelector(".th-newform .th-title-input").focus();
  await settle();
  assert.equal(host.querySelector(".th-newform .th-fork-box").disabled, false,
               "the box opens while the title still holds the focus");
  assert.ok(!host.querySelector(".th-newform .th-fork").text().includes("확인 중"),
            "and the 확인 중… hint clears without redrawing the side");
  fbox = host.querySelector(".th-newform .th-fork-box");
  fbox.checked = true;
  fbox.focus();                 // a click leaves the focus on the box
  fbox.fire("change");
  assert.equal(host.querySelector(".th-newform .th-send").textContent, "포크하고 시작",
               "ticking renames the button in place too");
  document.activeElement = null;
  host.querySelector(".th-new").fire("click");   // close the form
  await settle();

  // claunch-x5n0r.1: a refused create used to leave the start button off for
  // good. submit() writes go.disabled = true itself and create() only clears
  // composing on success, so the form stays -- but the repaint that would put
  // the button back is the one typingIn() skips while the title holds the
  // focus. syncForkRow is the only repaint that runs in that state, and it
  // must write the button's disabled state, not just its label.
  document.activeElement = null;
  host.querySelector(".th-new").fire("click");   // a fresh form
  await settle();
  host.querySelector(".th-newform .th-title-input").focus();
  failCreate = true;
  host.querySelector(".th-newform .th-send").fire("click");
  assert.equal(host.querySelector(".th-newform .th-send").disabled, true,
               "the button is off while the post is out");
  await settle();
  failCreate = false;
  const stuck = host.querySelector(".th-newform .th-send");
  assert.equal(stuck.textContent, "시작",
               "the refusal leaves the same form, its notice set, the label back");
  assert.equal(stuck.disabled, false,
               "and the button must be usable again without the focus leaving the form");
  fbox = host.querySelector(".th-newform .th-fork-box");
  fbox.checked = true;
  fbox.fire("change");
  assert.equal(host.querySelector(".th-newform .th-send").textContent, "포크하고 시작",
               "the in-place repaint writes the label");
  assert.equal(host.querySelector(".th-newform .th-send").disabled, false,
               "and the disabled state with it, not the label alone");

  document.activeElement = null;
  host.querySelector(".th-new").fire("click");   // close the form
  await settle();

  assert.ok(!host.querySelector(".th-pane").classList.contains("th-solo"), "a shown thread keeps the two halves");

  // unmount stops the poll and empties the host
  P.unmount();
  assert.equal(host.children.length, 0);
  assert.ok(timers.every((t) => t === null), "no poll outlives the pane");

  // reopening the pane on a session shown before in this page load draws
  // its last list and thread at once, before any answer (claunch-m793w); the
  // thread is read again only past what is held, and that read goes out
  // beside the list rather than after it (claunch-az31y)
  assert.deepEqual(JSON.parse(store.get("k:open")), {s1: "th-1"}, "the shown thread is remembered per session");
  calls.length = 0;
  P.mount(host, "s1", {api, storageKey: "k"});
  const heldSeq = messages["th-1"][messages["th-1"].length - 1].seq;
  assert.deepEqual(calls.map((c) => c[1]).sort(),
    [`/api/threads/th-1?after=${heldSeq}&mark_read=1`, "/api/threads?session=s1"].sort(),
    "the list and the read past the kept messages go out together");
  assert.deepEqual(host.querySelectorAll(".th-item").map((i) => i.dataset.id), ["th-1", "th-2"],
    "the kept list is drawn before the read answers");
  const keptMsgs = host.querySelectorAll(".th-msg").length;
  assert.ok(keptMsgs >= 2, "the kept conversation is drawn before the read answers");
  await settle();
  assert.ok(calls.filter((c) => c[1].startsWith("/api/threads/th-1?")).every((c) => !c[1].startsWith("/api/threads/th-1?after=0")),
    "the conversation is not read from the start again");
  assert.equal(host.querySelectorAll(".th-msg").length, keptMsgs, "nothing is drawn twice");
  P.unmount();
  // a reply that came while the pane was away: the kept conversation is
  // drawn first, then only the messages after it are read and appended
  const lastSeq = messages["th-1"][messages["th-1"].length - 1].seq;
  messages["th-1"].push({seq: lastSeq + 1, author: "agent", body: "while away", at: "2026-10-13T00:00:09+00:00"});
  threads[0].last_seq = lastSeq + 1;
  calls.length = 0;
  P.mount(host, "s1", {api, storageKey: "k"});
  assert.equal(host.querySelectorAll(".th-msg").length, keptMsgs, "the kept conversation first");
  await settle();
  assert.deepEqual(calls.map((c) => c[1]).filter((u) => u.startsWith("/api/threads/th-1?")),
    [`/api/threads/th-1?after=${lastSeq}&mark_read=1`], "only what came after the kept messages is read");
  assert.equal(host.querySelectorAll(".th-msg").length, keptMsgs + 1, "the new reply is appended");
  P.unmount();
  // a session this page load has not shown reads its remembered thread
  // beside the list, in the same turn -- one batch, one round trip
  // (claunch-8utpv)
  store.set("k:open", JSON.stringify({s1: "th-1", s3: "th-1"}));
  calls.length = 0;
  P.mount(host, "s3", {api, storageKey: "k"});
  assert.equal(host.querySelectorAll(".th-item").length, 0, "nothing kept: no list before the answer");
  assert.deepEqual(calls.map((c) => c[1]).sort(), ["/api/threads/th-1?before=0&limit=30&mark_read=1", "/api/threads?session=s3"],
    "list and conversation go out before either answers");
  await settle();
  assert.equal(calls.filter((c) => c[1].startsWith("/api/threads/th-1?")).length, 1, "the early read is used, not repeated");
  assert.equal(host.querySelectorAll(".th-msg").length >= 2, true);
  P.unmount();
  // a session never shown here still starts with the list alone
  calls.length = 0;
  P.mount(host, "s2", {api, storageKey: "k"});
  assert.deepEqual(calls.map((c) => c[1]), ["/api/threads?session=s2"]);
  await settle();
  P.unmount();
  // a reply's notice card asks for its thread before the pane is mounted
  // there (claunch-gfv7l): a mount on another session leaves the wish alone,
  // the mount on that session opens the thread instead of the remembered one
  P.focus("s1", "th-2");
  calls.length = 0;
  P.mount(host, "s2", {api, storageKey: "k"});
  assert.ok(!calls.some((c) => c[1].startsWith("/api/threads/th-2?")), "another session ignores the wish");
  await settle();
  P.unmount();
  calls.length = 0;
  P.mount(host, "s1", {api, storageKey: "k"});
  await settle();
  assert.equal(host.querySelectorAll(".th-item").find((i) => i.classList.contains("on")).dataset.id, "th-2", "the wished thread is shown, not th-1");
  P.unmount();
  // a wish for a thread newer than the kept list is not replaced by a pick
  // from that list: the fresh list has it
  threads.push({id: "th-new", title: "Opened while away", status: "open", opened_by: "agent", last_seq: 0, last: null});
  P.focus("s1", "th-new");
  calls.length = 0;
  P.mount(host, "s1", {api, storageKey: "k"});
  await settle();
  assert.equal(host.querySelectorAll(".th-item").find((i) => i.classList.contains("on")).dataset.id, "th-new",
    "the wished thread survives a kept list that lacks it");
  threads.pop();
  P.unmount();
  calls.length = 0;
  P.mount(host, "s1", {api, storageKey: "k"});
  assert.ok(P.focus.length === 3, "focus(session, tid, mid)");
  await settle();
  assert.equal(host.querySelector(".th-pane").style.props["--th-side-w"], "280px", "a kept width comes back at mount");
  // a click on a thread read before, and select() of one (a QA card's
  // link), start from its kept conversation: it is not read from the start
  // again (claunch-m793w.1)
  {
    // th-1, which has messages to start from; th-2 has none, so even a kept
    // copy of it is read from the start
    const onNow = () => host.querySelectorAll(".th-item").find((i) => i.classList.contains("on")).dataset.id;
    if (onNow() === "th-1") { P.select("th-2"); await settle(); }
    calls.length = 0;
    host.querySelectorAll(".th-item").find((i) => i.dataset.id === "th-1").fire("click");
    await settle();
    assert.ok(!calls.some((c) => c[1].startsWith("/api/threads/th-1?after=0")),
      "a click on a kept thread does not read it from the start");
    P.select("th-2");
    await settle();
    calls.length = 0;
    P.select("th-1");
    await settle();
    assert.ok(!calls.some((c) => c[1].startsWith("/api/threads/th-1?after=0")),
      "select() of a kept thread does not read it from the start");
    assert.equal(onNow(), "th-1");
  }
  P.unmount();

  /* claunch-bvbmi: with no thread the list takes the whole width, and a
     thread opens with neither a title nor a first message */
  const none = [];
  const calls2 = [];
  const api2 = async (p, opts = {}) => {
    calls2.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
    let doc = {};
    if (p.startsWith("/api/threads?session=")) doc = {session: "s2", threads: none, open: none.length, agent_seq: 0};
    else if (p === "/api/threads") {
      none.push({id: "th-7", title: "Thread #1", status: "open", opened_by: "user", last_seq: 0, last: null});
      doc = {thread: none[0], message: null};
    } else if (/^\/api\/threads\/th-7\?/.test(p)) doc = {thread: none[0], messages: []};
    return {ok: true, status: 200, json: async () => doc};
  };
  const host2 = document.createElement("div");
  P.mount(host2, "s2", {api: api2, storageKey: "k2"});
  await settle();
  assert.ok(host2.querySelector(".th-pane").classList.contains("th-solo"), "no thread: the list fills the pane");
  host2.querySelector(".th-new").fire("click");
  await settle();
  host2.querySelector(".th-newform .th-send").fire("click");
  await settle();
  assert.deepEqual(calls2.filter((c) => c[1] === "/api/threads").pop(), ["POST", "/api/threads", {to: "s2", title: ""}],
                   "시작 with nothing typed opens an untitled, empty thread");
  assert.ok(!host2.querySelector(".th-pane").classList.contains("th-solo"), "the new thread takes the right half");
  assert.equal(host2.querySelector(".th-convo-title").textContent, "Thread #1");
  assert.ok(document.activeElement === host2.querySelector(".th-compose .th-text"), "its composer has the focus");
  P.unmount();

  /* images on a message (claunch-shl2r) */
  assert.equal(P.imageKind({type: "image/png"}), "image/png");
  assert.equal(P.imageKind({type: "image/svg+xml"}), "", "a type the daemon does not keep is not an image here");
  assert.equal(P.imageKind({type: "", name: "shot.JPG"}), "image/jpeg");
  assert.equal(P.imageKind({type: "", name: "notes.txt"}), "");
  const png = {type: "image/png", name: "a.png"};
  const txt = {type: "text/plain", name: "a.txt"};
  assert.deepEqual([...P.imageFiles({items: [{kind: "string", type: "text/plain"}, {kind: "file", type: "image/png", getAsFile: () => png}],
                                 files: [png]})], [png], "items first, never the same file twice");
  assert.deepEqual([...P.imageFiles({items: [], files: [txt, png]})], [png], "a drop's files, images only");
  assert.deepEqual([...P.imageFiles(null)], []);
  assert.equal(P.imageSrc("th-1", "ab.png"), "api/threads/th-1/images/ab.png");
  assert.equal(P.lastLine({body: "", images: [{}, {}]}), "🖼 이미지 2장");
  assert.equal(P.lastLine({body: "look\nmore", images: [{}]}), "look 🖼1");
  assert.equal(P.lastLine({body: "plain"}), "plain");

  ctx.URL = {createObjectURL: (f) => `blob:${f.name}`, revokeObjectURL: () => {}};
  const imgThread = {id: "th-5", title: "Pictures", status: "open", opened_by: "user", last_seq: 1,
                     last: {author: "user", body: "", images: [{name: "aa.png"}]}};
  const imgMessages = [{seq: 1, author: "user", body: "", images: [{name: "aa.png", type: "image/png"}],
                        at: "2026-10-13T00:00:00+00:00"}];
  const calls3 = [];
  let failStage = false;
  let staged = 0;
  const api3 = async (p, opts = {}) => {
    const isStage = p === "/api/threads/images";
    const isUpload = p.startsWith("/api/uploads?");
    calls3.push([opts.method || "GET", p, isStage || isUpload ? opts.headers["Content-Type"]
                 : (opts.body ? JSON.parse(opts.body) : undefined)]);
    let doc = {};
    if (isUpload) doc = {id: "f".repeat(20)};
    else if (isStage) {
      if (failStage) return {ok: false, status: 413, json: async () => ({error: "too big"})};
      doc = {id: `img${++staged}.png`};
    } else if (p.startsWith("/api/threads?session=")) doc = {session: "s3", threads: [imgThread], open: 1, agent_seq: 0};
    else if (p.startsWith("/api/threads/th-5?")) {
      const after = Number((/after=(\d+)/.exec(p) || [0, 0])[1]);
      doc = {thread: imgThread, messages: imgMessages.filter((m) => m.seq > after)};
    } else if (p === "/api/threads/th-5/messages") doc = {message: {seq: 2}, delivered: true};
    else if (p === "/api/threads") doc = {thread: {id: "th-5"}, delivered: true};
    return {ok: true, status: 200, json: async () => doc};
  };
  const host3 = document.createElement("div");
  P.mount(host3, "s3", {api: api3, storageKey: "k3"});
  await settle();
  const pics = host3.querySelectorAll(".th-images img");
  assert.equal(pics.length, 1, "a message shows its images");
  assert.equal(pics[0].src, "api/threads/th-5/images/aa.png");
  assert.equal(host3.querySelectorAll(".th-msg .th-msg-body").length, 0, "an images-only message draws no empty text");
  assert.match(host3.querySelector(".th-item-last").text(), /🖼 이미지 1장/);

  // paste an image: it waits under the composer; text of the paste is not taken
  const cbox = host3.querySelector(".th-compose .th-text");
  cbox.fire("paste", {clipboardData: {items: [{kind: "file", type: "image/png", getAsFile: () => ({type: "image/png", name: "shot.png"})}]}});
  await settle();
  let thumbs = host3.querySelectorAll(".th-attach-item img");
  assert.equal(thumbs.length, 1, "the pasted image waits as a thumbnail");
  assert.equal(thumbs[0].src, "blob:shot.png");
  cbox.fire("paste", {clipboardData: {items: [{kind: "string", type: "text/plain"}]}});
  assert.equal(host3.querySelectorAll(".th-compose .th-attach-item").length, 1, "a text paste attaches nothing");

  // a failed upload keeps the image for the next try and posts nothing
  failStage = true;
  host3.querySelector(".th-compose .th-send").fire("click");
  await settle();
  assert.ok(!calls3.some((c) => c[1] === "/api/threads/th-5/messages"), "no post when an image did not upload");
  assert.match(host3.querySelector(".th-head").text(), /too big/);
  assert.equal(host3.querySelectorAll(".th-compose .th-attach-item").length, 1, "the image stays attached");
  failStage = false;

  // Enter with no text sends the image alone: staged first, then named in the post
  calls3.length = 0;
  host3.querySelector(".th-compose .th-text").fire("keydown", {key: "Enter"});
  await settle();
  assert.deepEqual(calls3.filter((c) => c[0] === "POST").map((c) => [c[1], c[2]]),
                   [["/api/threads/images", "image/png"], ["/api/threads/th-5/messages", {text: "", images: ["img1.png"]}]]);
  assert.equal(host3.querySelectorAll(".th-compose .th-attach-item").length, 0, "sent images leave the composer");

  // the × takes an attached image back out
  host3.querySelector(".th-compose .th-text").fire("paste", {clipboardData: {files: [{type: "image/webp", name: "w.webp"}]}});
  await settle();
  host3.querySelector(".th-attach-drop").fire("click");
  await settle();
  assert.equal(host3.querySelectorAll(".th-compose .th-attach-item").length, 0);

  // a new thread carries the images dropped on its form
  host3.querySelector(".th-new").fire("click");
  await settle();
  const nform = host3.querySelector(".th-newform");
  nform.fire("drop", {dataTransfer: {files: [{type: "image/png", name: "d.png"}, {type: "text/plain", name: "x.txt"}]}});
  await settle();
  // claunch-5gpcf: the file that is not an image is attached as a file
  assert.equal(nform.querySelectorAll(".th-attach-item").length, 2, "the image and the file are attached");
  assert.equal(nform.querySelectorAll(".th-attach-file").length, 1, "the text file waits as a file chip");
  calls3.length = 0;
  host3.querySelector(".th-newform .th-send").fire("click");
  await settle();
  assert.deepEqual(calls3.filter((c) => c[0] === "POST").map((c) => [c[1], c[2]]),
                   [["/api/threads/images", "image/png"], ["/api/uploads?name=x.txt", "application/octet-stream"],
                    ["/api/threads", {to: "s3", title: "", images: ["img2.png"], files: ["f".repeat(20)]}]]);
  P.unmount();

  /* the header button's rail (app.js) */
  const start = app.indexOf("function syncSessionResourceButtons(");
  const end = app.indexOf("async function refreshCflow2Rail(");
  assert.ok(start > 0 && end > start);
  const btn = document.createElement("button");
  const rail = {sessions: {}};
  const appStore = new Map();
  const noticed = [], cleared = [];
  // What each sync was told about the nudge read (claunch-7fad0): `false`
  // means the poll's nudge query failed, so it takes no card down.
  const settled = [];
  const actx = vm.createContext({
    BASE: "/", currentPage: "terminal", currentName: "s1", sessionSimCache: [], cflow2RailCache: {},
    sessionsCache: [], sessCflowRun: () => null, isPiDurable: () => false,
    // Not an operator session here: this file holds the threads rail, and
    // sessionresources_check holds the operator mark itself.
    isOperatorSession: () => false,
    $: (id) => (id === "term-threadsbtn" ? btn : null),
    sessLayoutFor: () => ({split: false, pane: "run"}),
    talkShows: (pane, what) => pane === what || pane === "both",
    localStorage: {getItem: (k) => (appStore.has(k) ? appStore.get(k) : null), setItem: (k, v) => appStore.set(k, String(v))},
    api: async () => ({ok: true, json: async () => rail}),
    threadNoticeSync: (rows, o) => { noticed.push(Object.keys(rows)); settled.push(o && o.nudgeSettled); },
    threadNoticeClear: (name) => cleared.push(name),
    JSON,
  });
  vm.runInContext(app.slice(start, end), actx);
  rail.sessions = {s1: {open: 1, agent_seq: 5}};
  await actx.refreshThreadsRail();
  assert.ok(btn.classList.contains("has-resource"), "an open thread lights 🗪");
  assert.ok(!btn.classList.contains("has-news"), "a session never seen here starts caught up");
  rail.sessions = {s1: {open: 1, agent_seq: 8}};
  await actx.refreshThreadsRail();
  assert.ok(btn.classList.contains("has-news"), "a newer agent message is news");
  assert.deepEqual(noticed, [["s1"], ["s1"]], "each changed rail goes to the reply notices");
  actx.markThreadsSeen("s1");
  actx.syncSessionResourceButtons();
  assert.ok(!btn.classList.contains("has-news"), "seen is caught up");
  assert.deepEqual(cleared, [], "the button's news alone leaves the reply cards up");
  actx.sessLayoutFor = () => ({split: true, pane: "threads"});
  rail.sessions = {s1: {open: 1, agent_seq: 9}};
  await actx.refreshThreadsRail();
  assert.deepEqual(cleared, ["s1"], "a threads pane on the session takes its reply cards down");
  actx.sessLayoutFor = () => ({split: false, pane: "run"});
  rail.sessions = {s1: {open: 0, agent_seq: 8}};
  await actx.refreshThreadsRail();
  assert.ok(!btn.classList.contains("has-resource"), "all closed: dark");

  /* a failed nudge read does not silence the next successful poll
     (claunch-7fad0): the rail answers `nudges_error: true` with no `nudges`
     key at all, so those rows are not the shape a settled ask leaves — and
     they must not become the signature the next poll compares equal to. An
     ask settling in between changes nothing else in the row, so a poll that
     skipped the sync there would leave its card up until the session's rail
     row changed for some other reason. */
  noticed.length = 0; settled.length = 0;
  rail.sessions = {s1: {open: 2, agent_seq: 9}};
  rail.nudges_error = true;
  await actx.refreshThreadsRail();
  assert.ok(!settled.includes(true), "a poll whose nudge read failed takes no card down");
  noticed.length = 0; settled.length = 0;
  delete rail.nudges_error;
  await actx.refreshThreadsRail();
  assert.deepEqual(settled, [true], "the next successful poll settles, identical rows or not");
  assert.deepEqual(noticed, [["s1"]], "and it is still the same rows that reach the sync");

  /* guests (claunch-p9wes) */
  const GUEST_PRESETS = [
    {id: "reviewer", label: "리뷰·조언", text: "Review only; {owner} does the work."},
    {id: "investigator", label: "조사·측정", text: "Investigate for {owner}."},
    {id: "collaborator", label: "협업(직접 작업)", text: "Work in your own worktree, never in {owner}'s checkout."},
    {id: "custom", label: "직접 입력", text: ""}];
  {
    const own = {id: "th-o", session: "s2", title: "Own", status: "open", last_seq: 1, guests: [],
                 last: {author: "user", body: "mine"}};
    const guestT = {id: "th-g", session: "s1", title: "Review me", status: "open", last_seq: 3,
                    guests: [{session: "s2", invited_by: "user"}],
                    guest: {invited_by: "user", unread: 1, owner_unread: 2},
                    last: {author: "guest", guest: "s2", body: "try B"}};
    // The conversation the fake daemon serves; the select-holds cases below
    // add a message to it (claunch-w5i49 review).
    const guestMsgs = [
      {seq: 2, author: "agent", body: "plan A", at: "2026-10-20T00:00:00+00:00"},
      {seq: 3, author: "guest", guest: "s2", body: "try B", at: "2026-10-20T00:00:01+00:00"}];
    const gcalls = [];
    // What the next invite answers; null keeps the plain {added: true}.
    let dupGuest = null;
    // The guests the daemon holds after the next invite (null: unchanged).
    let seat = null;
    // GET /api/threads/guest-presets waits on this until the harness lets it
    // through: the first role editor of the page is built without the list
    // (claunch-w5i49).
    let openPresets = null;
    const gapi = async (p, opts = {}) => {
      gcalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s2", threads: [own], guest_threads: [guestT], open: 1, agent_seq: 0};
      else if (p === "/api/threads/guest-presets") {
        if (openPresets) { const hold = openPresets; openPresets = null; await hold; }
        doc = {presets: GUEST_PRESETS, default: "reviewer"};
      }
      else if (p.endsWith("/brief")) doc = {thread: guestT, guest: "s2", changed: true, delivered: true};
      else if (p.startsWith("/api/threads/th-g?")) doc = {thread: guestT, messages: guestMsgs};
      else if (p.startsWith("/api/threads/th-o?")) doc = {thread: own, messages: []};
      else if (p.endsWith("/guests")) {
        const guest = JSON.parse(opts.body || "{}").guest;
        doc = dupGuest || {thread: guestT, guest, added: true, delivered: true};
        // `seat`: the guests the daemon holds after this invite, for the one
        // invite whose answer is drawn without a reread (claunch-w5i49).
        if (seat) doc = {thread: {...guestT, guests: seat}, guest, added: true, delivered: true};
      }
      else if (p.endsWith("/remove")) doc = {thread: guestT, guest: "s2", removed: true};
      else if (p === "/api/shadows") doc = {shadows: [
        {machine: "pcB", session: "s29", meshes: [{mesh: "m", linked: true}]},
        {machine: "pcC", session: "s40", meshes: [{mesh: "m", linked: false}]}]};
      return {ok: true, status: 200, json: async () => doc};
    };
    const gh = document.createElement("div");
    P.mount(gh, "s2", {api: gapi, storageKey: "gk"});
    await settle();
    const sec = gh.querySelector(".th-guest-sec");
    assert.ok(sec, "the guest threads have their own section");
    assert.ok(sec.text().includes("초대된 쓰레드 1"));
    assert.deepEqual(sec.querySelectorAll(".th-item").map((i) => i.dataset.id), ["th-g"]);
    assert.ok(sec.querySelector(".th-chip-owner").textContent === "s1", "a guest thread names its owner");
    // claunch-p9wes.1: how many of the owner's messages the guest has not read.
    assert.equal(sec.querySelector(".th-chip-unread").textContent, "답글 2");
    assert.ok(sec.querySelector(".th-chip-unread").title.includes("s1"), "the chip says whose replies");
    assert.deepEqual(gh.querySelectorAll(".th-list").length, 2);
    assert.ok(sec.querySelector(".th-dot"), "an unread guest thread carries the new-message dot");
    sec.querySelector(".th-item").fire("click");
    await settle();
    const whos = gh.querySelectorAll(".th-msg-who").map((n) => n.textContent);
    assert.deepEqual(whos, ["s1", "s2 (게스트)"], "the owner and the guest under their own names");
    assert.ok(gh.querySelector(".th-guest"), "a guest bubble has its own class");
    assert.ok(gh.querySelector(".th-guest-role").textContent.includes("s1의 쓰레드"));
    const childGuest = gh.querySelector(".th-child-guest");
    assert.ok(childGuest && !childGuest.disabled);
    childGuest.fire("click");
    assert.equal(childGuests.at(-1).id, "th-g");
    assert.equal(childGuests.at(-1).session, "s1", "spawn under the thread owner even in a guest pane");
    // The presets read is held from here on: the editor opened next is the
    // first of the page, drawn before the list is in -- and the invite box
    // takes the focus right after, which used to keep every redraw out
    // (claunch-w5i49).
    let letPresets = null;
    openPresets = new Promise((r) => { letPresets = r; });
    gh.querySelector(".th-invite").fire("click");
    let ibox = gh.querySelector(".th-invite-input");
    assert.ok(ibox, "게스트 초대 opens a box");
    await settle();
    ibox = gh.querySelector(".th-invite-input");
    assert.ok(gcalls.some((c) => c[1] === "/api/threads/guest-presets"), "the box asks for the presets");
    // The select says it is loading rather than standing empty, and is not
    // offered for picking; the brief is still empty because its words are
    // the presets'.
    let sel0 = gh.querySelector(".th-brief-preset");
    assert.deepEqual(sel0.querySelectorAll("option").map((o) => o.textContent), ["불러오는 중…"],
                     "a select built without the presets says it is loading");
    assert.ok(sel0.disabled, "and is not offered for picking");
    runDeferred();   // the box's own focus, as a browser would run it
    // The list lands while the box holds the focus: both the select and the
    // brief fill in place, without the redraw render() would otherwise defer.
    letPresets();
    await settle();
    const selFilled = gh.querySelector(".th-brief-preset");
    assert.ok(!selFilled.disabled, "the select is live once the presets are read");
    assert.deepEqual(selFilled.querySelectorAll("option").map((o) => o.value),
                     ["reviewer", "investigator", "collaborator", "custom"],
                     "the open editor's select is filled in place while the box has the focus");
    assert.equal(gh.querySelector(".th-brief-text").value, "Review only; s1 does the work.",
                 "the first editor of the page fills its brief when the presets arrive");
    assert.ok(gcalls.some((c) => c[1] === "/api/shadows"), "the box asks for the other daemons' members");
    ibox = gh.querySelector(".th-invite-input");
    assert.equal(ibox.attrs.list, "th-invite-cands");
    assert.deepEqual(gh.querySelectorAll(".th-invite-cands option").map((o) => o.value), ["s29@pcB"],
                     "only a member of a linked daemon is offered");
    ibox.value = " s3 ";
    ibox.fire("input");
    ibox.fire("keydown", {key: "Enter"});
    await settle();
    assert.deepEqual(gcalls.find((c) => c[1].endsWith("/guests")), ["POST", "/api/threads/th-g/guests", {guest: "s3"}]);
    // claunch-8aw16.13: the box also carries the guest's first request, and
    // an empty one sends no field (the typed invite above had none).
    gh.querySelector(".th-invite").fire("click");
    await settle();
    const iask = gh.querySelector(".th-invite-request");
    assert.ok(iask, "the invite box offers the guest's first request");
    assert.ok(iask.placeholder.includes("첫 요청"), "and says what it is for");
    iask.value = "  review the plan  ";
    iask.fire("input");
    const iname = gh.querySelector(".th-invite-input");
    iname.value = "s5";
    iname.fire("input");
    iname.fire("keydown", {key: "Enter"});
    await settle();
    assert.deepEqual(gcalls.filter((c) => c[1].endsWith("/guests")).at(-1),
                     ["POST", "/api/threads/th-g/guests", {guest: "s5", first_request: "review the plan"}],
                     "the first request rides the invite, trimmed");
    // ...and an invite that seats nobody posts no text: the box says so
    // rather than dropping the typed words in silence.
    gh.querySelector(".th-invite").fire("click");
    await settle();
    const dask = gh.querySelector(".th-invite-request");
    dask.value = "do it now";
    dask.fire("input");
    const dname = gh.querySelector(".th-invite-input");
    dname.value = "s2";
    dname.fire("input");
    dupGuest = {thread: guestT, guest: "s2", added: false, first_request_skipped: "already a guest"};
    dname.fire("keydown", {key: "Enter"});
    await settle();
    dupGuest = null;
    const dwarn = gh.querySelector(".wf-warning");
    assert.ok(dwarn && dwarn.textContent.includes("첫 요청은 보내지 않았습니다"),
              "an invite that seats nobody says the first request was not sent");
    // claunch-y8fxa: the owner's parent and children are one click each;
    // the owner and a current guest are not offered again.
    kinOf.s1 = {parent: "s0", children: ["s2", "s4", "s1"]};
    gh.querySelector(".th-invite").fire("click");
    await settle();
    const kin = gh.querySelectorAll(".th-kin-invite");
    assert.deepEqual(kin.map((k) => k.textContent), ["부모 · s0", "자식 · s4"],
                     "the owner's parent and children, without the owner or a guest");
    assert.ok(kin[0].title.includes("s1의 부모"), "the button says whose parent");
    kin[1].fire("click");
    await settle();
    assert.deepEqual(gcalls.filter((c) => c[1].endsWith("/guests")).at(-1),
                     ["POST", "/api/threads/th-g/guests", {guest: "s4"}], "a kin button invites that session");
    assert.ok(!gh.querySelector(".th-invite-input"), "the invite closes the box like a typed one");
    kinOf.s1 = {parent: null, children: []};
    gh.querySelector(".th-invite").fire("click");
    await settle();
    assert.equal(gh.querySelectorAll(".th-kin-invite").length, 0, "no kin, no buttons");
    gh.querySelector(".th-invite").fire("click");
    await settle();
    gh.querySelector(".th-guest-x").fire("click");
    await settle();
    assert.deepEqual(gcalls.find((c) => c[1].endsWith("/remove")), ["POST", "/api/threads/th-g/guests/s2/remove", {}]);

    /* claunch-c6uni: the guest's role. The pure helpers first: the reviewer
       preset in its own words posts nothing (the stored default), another
       preset posts its id, changed words post `custom` with the words. */
    assert.equal(P.presetText("collaborator", "s1", GUEST_PRESETS), "Work in your own worktree, never in s1's checkout.");
    assert.equal(JSON.stringify(P.briefBody({preset: "reviewer", text: "Review only; s1 does the work."}, "s1", GUEST_PRESETS)),
                 JSON.stringify({}));
    assert.equal(JSON.stringify(P.briefBody({preset: "investigator", text: "Investigate for s1."}, "s1", GUEST_PRESETS)),
                 JSON.stringify({preset: "investigator"}));
    assert.equal(JSON.stringify(P.briefBody({preset: "investigator", text: " Fix it too. "}, "s1", GUEST_PRESETS)),
                 JSON.stringify({preset: "custom", brief: "Fix it too."}));
    assert.equal(JSON.stringify(P.briefBody({preset: "custom", text: ""}, "s1", GUEST_PRESETS)),
                 JSON.stringify({}));
    // A stored custom brief shown with {owner} filled in posts its stored
    // words when saved unchanged, so the daemon sees no change.
    const storedDraft = {preset: "custom", text: "Help s1 here.", stored: "Help {owner} here.",
                         storedPreset: "custom", shown: "Help s1 here."};
    assert.equal(JSON.stringify(P.briefBody(storedDraft, "s1", GUEST_PRESETS)),
                 JSON.stringify({preset: "custom", brief: "Help {owner} here."}));
    assert.equal(JSON.stringify(P.briefBody({...storedDraft, text: "Help s1 there."}, "s1", GUEST_PRESETS)),
                 JSON.stringify({preset: "custom", brief: "Help s1 there."}));
    // The invite box offers the presets and posts the one picked.
    gh.querySelector(".th-invite").fire("click");
    await settle();
    assert.ok(gcalls.some((c) => c[1] === "/api/threads/guest-presets"), "the box reads the daemon's presets");
    let sel = gh.querySelector(".th-brief-preset");
    assert.deepEqual(sel.querySelectorAll("option").map((o) => o.value),
                     ["reviewer", "investigator", "collaborator", "custom"]);
    assert.equal(gh.querySelector(".th-brief-text").value, "Review only; s1 does the work.",
                 "the default is the reviewer's words, the owner named");
    sel.value = "collaborator";
    sel.fire("change");
    assert.equal(gh.querySelector(".th-brief-text").value, "Work in your own worktree, never in s1's checkout.");
    let box = gh.querySelector(".th-invite-input");
    seat = [{session: "s2", invited_by: "user"}, {session: "s5", invited_by: "user", role: "협업(직접 작업)"}];
    // The write is slow and a redraw (a poll tick's) runs while it is out:
    // the box keeps what it holds and the focus.
    let openInvite = null;
    inviteGate = new Promise((r) => { openInvite = r; });
    box.value = "s5";
    box.fire("input");
    box.focus();
    box.fire("keydown", {key: "Enter"});
    await settle();
    const typing = box;
    runDeferred();
    assert.equal(box.value, "s5", "a redraw mid-write keeps what the box holds");
    assert.ok(document.activeElement === typing, "and the focus stays in it");
    openInvite();
    inviteGate = null;
    await settle();
    seat = null;
    // claunch-w5i49: the answer drew the new guest at once. The box held the
    // focus and puts it back after its own redraw (its deferred focus), and
    // a redraw of the guests row while a field in it is focused used to be
    // skipped whole -- the new chip stayed invisible until the person
    // clicked another thread and came back.
    runDeferred();
    assert.deepEqual(gh.querySelectorAll(".th-guest-chip .th-guest-name").map((g) => g.textContent),
                     ["s2", "s5"], "an invited guest is drawn while the invite box still has the focus");
    assert.equal(gh.querySelector(".th-brief-text"), null, "and the box it answered closes");
    // With the pane left alone, a poll tick and another redraw still show it.
    runDeferred();
    await settle();
    assert.deepEqual(gh.querySelectorAll(".th-guest-chip .th-guest-name").map((g) => g.textContent),
                     ["s2", "s5"], "the chip is still there after further redraws");
    assert.deepEqual(gcalls.filter((c) => c[1].endsWith("/guests")).at(-1),
                     ["POST", "/api/threads/th-g/guests", {guest: "s5", preset: "collaborator"}]);
    // Rewritten words go as the guest's own brief.
    gh.querySelector(".th-invite").fire("click");
    await settle();
    const area = gh.querySelector(".th-brief-text");
    area.value = "Fix the parser and commit on your branch.";
    area.fire("input");
    box = gh.querySelector(".th-invite-input");
    box.value = "s6";
    box.fire("input");
    box.fire("keydown", {key: "Enter"});
    await settle();
    assert.deepEqual(gcalls.filter((c) => c[1].endsWith("/guests")).at(-1),
                     ["POST", "/api/threads/th-g/guests",
                      {guest: "s6", preset: "custom", brief: "Fix the parser and commit on your branch."}]);
    // A guest's chip shows its role and opens the editor; 역할 저장 posts it.
    const rb = gh.querySelector(".th-guest-role-btn");
    assert.equal(rb.textContent, "리뷰·조언", "a guest with no brief shows the default role");
    rb.fire("click");
    await settle();
    sel = gh.querySelector(".th-brief-row .th-brief-preset");
    assert.ok(sel, "the chip opens the role editor");
    sel.value = "investigator";
    sel.fire("change");
    gh.querySelector(".th-brief-save").fire("click");
    await settle();
    assert.deepEqual(gcalls.filter((c) => c[1].endsWith("/brief")).at(-1),
                     ["POST", "/api/threads/th-g/guests/s2/brief", {preset: "investigator"}]);
    assert.ok(!gh.querySelector(".th-brief-row"), "saving closes the editor");

    /* The redraw's focus bookkeeping under the invite box (claunch-w5i49
       review: three guards the first round added did not run as written).
       The repaint here is synchronous -- the chip's role button moves
       `briefing`, which is in the main signature, so the row is rebuilt
       while the invite box stays open. The box's deferred focus is measured
       by the queue it appends to, not by running the queue (an earlier
       block's deferred calls are still in it). */
    const deferMark = () => defer.length;
    gh.querySelector(".th-invite").fire("click");
    await settle();

    // (1) A focused <select> is the one field a repaint leaves alone: its
    // native popup belongs to the node, and rebuilding it would close the
    // list mid-pick. The guard is `selectInGuests` alone -- the first round
    // ANDed it with typingIn(), which reads TEXTAREA|INPUT, so the row was
    // rebuilt under a focused select instead (:4336). The repaint trigger is
    // the chip's role button, which moves `briefing` and so the main
    // signature; the select node must come through it untouched.
    const sel9 = gh.querySelector(".th-brief-preset");
    assert.ok(sel9, "the invite box's role editor is open");
    assert.ok(!sel9.disabled, "and its presets are loaded");
    sel9.focus();
    const qSel = deferMark();
    // A poll repaints the panel without touching what the row shows: the
    // chip's role button would toggle `briefing`, which IS a change of the
    // row (and the held row is dropped for exactly that reason).
    guestT.last_seq = 7;
    guestMsgs.push({seq: 7, author: "agent", body: "while picking", at: "2026-10-20T00:00:07+00:00"});
    await poll();
    // Booleans, not the nodes: assert's failure message inspects both sides,
    // and inspecting a node walks the whole fake DOM.
    assert.equal(gh.querySelector(".th-brief-preset") === sel9, true,
                 "a repaint leaves the focused select node in place");
    assert.equal(document.activeElement === sel9, true,
                 "and the select keeps the focus, so its popup stays open");
    assert.equal(deferMark(), qSel,
                 "and no deferred focus is queued over it");
    // (1b) ...and only the row is held: the rest of the panel still draws
    // (review, claunch-w5i49). A select keeps the focus after its popup
    // closes, so a guard that returned from render() whole left the panel
    // frozen for everyone who had just picked a role -- new messages stopped
    // appearing until the focus moved. The message list is the witness: a
    // poll that brings a new message must grow it while the select holds.
    const listBefore9 = gh.querySelector(".th-messages");
    const drawnBefore9 = listBefore9.children.length;
    guestT.last_seq = 5;
    guestMsgs.push({seq: 5, author: "agent", body: "late line", at: "2026-10-20T00:00:05+00:00"});
    await poll();
    assert.equal(document.activeElement === sel9, true,
                 "the select still holds the focus through the poll");
    assert.equal(gh.querySelector(".th-brief-preset") === sel9, true,
                 "and is still the same node");
    assert.equal(gh.querySelector(".th-messages").children.length > drawnBefore9, true,
                 "a new message draws while the select holds the focus");
    // (1b2) The held row is never taken out of the page: a browser drops
    // the focus when a node leaves the document, so a redraw that detaches
    // and re-inserts it loses the focus the hold exists for (review,
    // claunch-w5i49 -- found with playwright, invisible to a DOM without
    // focus loss). Counted on the row itself, so the check does not depend
    // on the fake DOM modelling focus at all.
    let detaches = 0;
    const onDetach = () => { detaches += 1; };
    const rowNow = gh.querySelector(".th-guests");
    rowNow.addEventListener("detach", onDetach);
    const realRemove = rowNow.parent.removeChild.bind(rowNow.parent);
    rowNow.parent.removeChild = (k) => {
      if (k === rowNow) rowNow.fire("detach");
      return realRemove(k);
    };
    guestT.last_seq = 8;
    guestMsgs.push({seq: 8, author: "agent", body: "kept attached", at: "2026-10-20T00:00:08+00:00"});
    await poll();
    assert.equal(detaches, 0, "a held row is never taken out of the page");
    assert.equal(gh.querySelector(".th-guests") === rowNow, true,
                 "and it is still the same row");
    // The order is read from the row's own parent: the row lives under the
    // conversation column, not under the pane host.
    const column1b2 = rowNow.parentNode;
    const kids1b2 = Array.from(column1b2.childNodes);
    assert.equal(kids1b2.indexOf(column1b2.querySelector(".th-convo-head")) + 1,
                 kids1b2.indexOf(rowNow),
                 "and the head still sits directly above it");

    // (1c) ...but the held row is let go the moment it would be stale: a
    // guest arriving while the select is focused must still appear. Holding
    // the row for the focus's sake would otherwise reproduce the same
    // staleness one node down.
    const before1c = gh.querySelectorAll(".th-guest-chip").length;
    guestT.guests = [...(guestT.guests || []), {session: "s8", invited_by: "user"}];
    await poll();
    assert.equal(gh.querySelectorAll(".th-guest-chip").length > before1c, true,
                 "a guest who arrives while the select is focused is drawn");

    // (2) A text field in the row keeps the focus through a repaint. Before
    // the fix that check read `guests.contains(activeElement)` on the row
    // being built, which is not attached yet, so it was always false and the
    // box's deferred focus took the caret on every repaint (:4045-4047).
    // Measured by RUNNING the deferred call, not by the queue's length: the
    // queue alone did not tell the two panes apart (review, claunch-w5i49 --
    // the length check passed on a copy with the old guard restored).
    const boxArea = gh.querySelector(".th-guests .th-brief-text");
    assert.ok(boxArea, "the invite box's brief editor is open");
    // The name box must be EMPTY for this case to mean anything: the deferred
    // focus is only queued when it is (`!box.value.trim() && !someoneIn`), so
    // a name left in it makes the two guards agree and the case vacuous
    // (review, claunch-w5i49: the queue-length check passed on the mutated
    // pane for exactly this reason).
    const nameBox = gh.querySelector(".th-invite-input");
    nameBox.value = "";
    nameBox.fire("input");
    boxArea.focus();
    const q0 = deferMark();
    // A poll repaints the panel without closing either editor -- the chip's
    // role button would toggle `briefing` and close one of them, which is not
    // the repaint this case is about.
    guestT.last_seq = 4;
    guestMsgs.push({seq: 4, author: "agent", body: "another line", at: "2026-10-20T00:00:04+00:00"});
    await poll();
    assert.equal(deferMark(), q0,
                 "no deferred focus is queued while a field in the row has it");
    // Only what this repaint queued: the shared queue still holds calls from
    // earlier blocks in this fixture, and running those would move the focus
    // for reasons that have nothing to do with the guard.
    for (const fn of defer.splice(q0)) fn();
    // By key, not by class: the chip's editor is open beside the box's, and
    // `querySelector` returns whichever comes first in the row.
    assert.equal(document.activeElement, gh.querySelectorAll(".th-brief-text")
                   .find((e) => e.dataset.key === "\u0000invite"),
                 "the invite box's text field still has the focus after the deferred calls run");

    // (3) Each role field carries its own key, so the focus can be returned to
    // the one that had it even with two editors open; a class-name lookup
    // returns the first in the document (:4384-4395).
    // One more click on the chip's role button opens its editor beside the
    // box's (the two repaints above toggled it).
    if (!gh.querySelector(".th-brief-row")) {
      gh.querySelector(".th-guest-role-btn").fire("click");
      await settle();
    }
    const eds = gh.querySelectorAll(".th-brief-text");
    assert.ok(eds.length >= 2, "the chip's editor is open beside the box's");
    assert.ok(eds.every((e) => e.dataset.key), "every role field carries its key");
    const keys = eds.map((e) => e.dataset.key);
    assert.equal(new Set(keys).size, keys.length, "the keys are distinct");
    // ...and the key is what the restore uses. Mere presence did not catch a
    // disabled lookup (review, claunch-w5i49: `if (false && was.key)` still
    // passed), so the focus is watched through a repaint with BOTH editors
    // open: the invite box's field has it, and it must still have it after.
    const inviteEd = eds.find((e) => e.dataset.key === "\u0000invite");
    assert.ok(inviteEd, "the invite box's editor has its own key");
    inviteEd.focus();
    // A poll that brings a message repaints without closing either editor
    // (the invite box is `inviting`, the chip's is `briefing`; neither moves).
    guestT.last_seq = 6;
    guestMsgs.push({seq: 6, author: "agent", body: "one more", at: "2026-10-20T00:00:06+00:00"});
    await poll();
    const afterKeys = gh.querySelectorAll(".th-brief-text").map((e) => e.dataset.key);
    assert.ok(afterKeys.length >= 2, "both editors survive the repaint");
    assert.equal(document.activeElement && document.activeElement.dataset
                 && document.activeElement.dataset.key, "\u0000invite",
                 "the focus comes back to the editor that had it, not the first in the document");
    P.unmount();
  }

  /* remote mode (claunch-zh0l8): a member of another daemon, read and
     answered through /api/shadows/<machine>/<session>/threads. The person's
     read mark is not sent, a reply carries only its text, and what does not
     cross (new thread, title, guests, close, resend/revert) is hidden. */
  {
    const where = {machine: "pcA", session: "sa"};
    assert.equal(P.remotePath("/api/threads?session=sa", undefined, where), "/api/shadows/pcA/sa/threads");
    assert.equal(P.remotePath("/api/threads/th-r?before=0&limit=50&mark_read=1", undefined, where),
                 "/api/shadows/pcA/sa/threads/th-r?before=0&limit=50");
    assert.equal(P.remotePath("/api/threads/th-r/messages", {text: "x"}, where),
                 "/api/shadows/pcA/sa/threads/th-r/messages");
    for (const [path, body] of [["/api/threads", {to: "sa"}], ["/api/threads/th-r/close", {}],
                                ["/api/threads/th-r/guests", {guest: "x"}], ["/api/threads/th-r/title", {title: "t"}],
                                ["/api/threads/images", {}], ["/api/threads/forkable?session=sa", undefined]]) {
      assert.equal(P.remotePath(path, body, where), null, `${path} does not cross`);
    }
    const rt = {id: "th-r", session: "sa", title: "Remote", status: "open", last_seq: 1, guests: [],
                last: {author: "agent", body: "hi"}};
    const rcalls = [];
    const rapi = async (p, opts = {}) => {
      rcalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {};
      if (p === "/api/shadows/pcA/sa/threads") doc = {session: "sa", threads: [rt], guest_threads: [], open: 1, agent_seq: 1};
      else if (p.startsWith("/api/shadows/pcA/sa/threads/th-r?")) doc = {thread: rt, messages: [
        {seq: 1, author: "agent", body: "hi", at: "2026-11-17T00:00:00+00:00"}]};
      else if (p === "/api/shadows/pcA/sa/threads/th-r/messages") doc = {thread: rt, message:
        {seq: 2, author: "user", body: "answer", at: "2026-11-17T00:00:01+00:00"}, delivered: true};
      return {ok: true, status: 200, json: async () => doc};
    };
    const rh = document.createElement("div");
    P.mount(rh, "sa", {api: rapi, storageKey: "rk", remote: {machine: "pcA"}});
    await settle();
    assert.equal(rcalls[0][1], "/api/shadows/pcA/sa/threads", "the list comes from the host through this daemon");
    assert.ok(rcalls.every((c) => c[1].startsWith("/api/shadows/pcA/sa/")), "nothing asks the local threads routes");
    assert.ok(rcalls.every((c) => !c[1].includes("mark_read")), "the person's read mark stays here");
    assert.ok(rh.querySelector(".th-pane").classList.contains("th-remote"), "the remote pane hides what does not cross");
    const rbox = rh.querySelector(".th-compose .th-text");
    rbox.value = "answer";
    rbox.fire("input");
    rbox.fire("keydown", {key: "Enter"});
    await settle();
    assert.deepEqual(rcalls.find((c) => c[0] === "POST"),
                     ["POST", "/api/shadows/pcA/sa/threads/th-r/messages", {text: "answer"}]);
    P.unmount();
    // the same name mounted locally is a different list, and asks the local routes
    const lcalls = [];
    const lapi = async (p, opts = {}) => {
      lcalls.push(p);
      return {ok: true, status: 200, json: async () => ({session: "sa", threads: [], guest_threads: [], open: 0, agent_seq: 0})};
    };
    const lh = document.createElement("div");
    P.mount(lh, "sa", {api: lapi, storageKey: "lk"});
    await settle();
    assert.equal(lcalls[0], "/api/threads?session=sa");
    assert.ok(!lh.querySelector(".th-pane").classList.contains("th-remote"));
    assert.equal(lh.querySelectorAll(".th-item").length, 0, "the remote list is not drawn for the local session");
    P.unmount();
  }

  /* guest marks (claunch-br084): with two guests in one thread each guest's
     message and chip carries a numbered mark, and the two differ; a thread
     with a single guest keeps the plain bubble. */
  {
    const two = {id: "th-m2", session: "s1", title: "Two guests", status: "open", last_seq: 3,
                 guests: [{session: "s2", invited_by: "user"}, {session: "s3", invited_by: "s2"}],
                 last: {author: "guest", guest: "s3", body: "from s3"}};
    const one = {id: "th-m1", session: "s1", title: "One guest", status: "open", last_seq: 1,
                 guests: [{session: "s2", invited_by: "user"}],
                 last: {author: "guest", guest: "s2", body: "only me"}};
    const at = "2026-10-22T00:00:00+00:00";
    const mapi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [two, one], open: 2, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-m2?")) doc = {thread: two, messages: [
        {seq: 1, author: "agent", body: "plan", at},
        {seq: 2, author: "guest", guest: "s2", body: "from s2", at},
        {seq: 3, author: "guest", guest: "s3", body: "from s3", at}]};
      else if (p.startsWith("/api/threads/th-m1?")) doc = {thread: one, messages: [
        {seq: 1, author: "guest", guest: "s2", body: "only me", at}]};
      return {ok: true, status: 200, json: async () => doc};
    };
    const mh = document.createElement("div");
    P.mount(mh, "s1", {api: mapi, storageKey: "mk"});
    await settle();
    const marks = mh.querySelectorAll(".th-msg .th-guest-mark");
    assert.deepEqual(marks.map((n) => n.textContent), ["1", "2"], "each guest message carries its own number");
    assert.ok(marks[0].classList.contains("th-guest-mark-1"));
    assert.ok(marks[1].classList.contains("th-guest-mark-2"), "the second guest's mark differs in colour");
    assert.ok(marks[0].title.includes("s2") && marks[1].title.includes("s3"), "the mark names its guest");
    assert.equal(mh.querySelectorAll(".th-msg.th-agent .th-guest-mark").length, 0, "the owner's message carries none");
    assert.deepEqual(mh.querySelectorAll(".th-guest-chip .th-guest-mark").map((n) => n.textContent), ["1", "2"],
                     "the guest chips carry the same marks as their messages");
    // the same thread with one guest: no marks at all
    mh.querySelectorAll(".th-item").find((i) => i.dataset.id === "th-m1").fire("click");
    await settle();
    assert.equal(mh.querySelectorAll(".th-guest-mark").length, 0, "one guest is already unambiguous");
    assert.equal(mh.querySelector(".th-msg-who").textContent, "s2 (게스트)", "the name alone stays");
    P.unmount();
  }

  /* participants (claunch-4jub5): the owner is named before its guests, and a
     click on any participant's name writes its mention into the composer --
     the point of the feature is that a handle is never typed by hand. */
  {
    const party = {id: "th-p", session: "s1", title: "Party", status: "open", last_seq: 2,
                   guests: [{session: "s2", invited_by: "user"}, {session: "s3", invited_by: "s1"}],
                   last: {author: "guest", guest: "s2", body: "hello"}};
    const papi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [party], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-p?")) doc = {thread: party, messages: [
        {seq: 1, author: "agent", body: "open", at: "2026-10-24T00:00:00+00:00"},
        {seq: 2, author: "guest", guest: "s2", body: "hello", at: "2026-10-24T00:00:01+00:00"}]};
      return {ok: true, status: 200, json: async () => doc};
    };
    const ph = document.createElement("div");
    P.mount(ph, "s1", {api: papi, storageKey: "pk"});
    await settle();
    const row = ph.querySelector(".th-guests");
    const names = row.querySelectorAll(".th-party-name").map((n) => n.textContent);
    assert.deepEqual(names, ["s1", "s2", "s3"], "the owner is named first, then the guests in order");
    assert.ok(row.querySelector(".th-owner-chip"), "the owner's name is its own chip");
    assert.equal(row.children[0].classList.contains("th-owner-chip"), true,
                 "the owner's chip is the first thing in the participants row");
    assert.equal(row.querySelectorAll(".th-guest-chip .th-party-name").length, 2,
                 "each guest keeps its name inside its chip");
    // a click writes the mention at the caret and leaves the caret after it
    const box = ph.querySelector(".th-compose textarea");
    box.value = "abc def";
    box.selectionStart = 4;
    box.selectionEnd = 4;
    row.querySelectorAll(".th-party-name")[1].fire("click");
    assert.equal(box.value, "abc @s2 def", "the mention lands at the caret");
    assert.equal(box.selectionStart, 8, "the caret sits after the mention and its space");
    assert.equal(ph.querySelector(".th-compose textarea"), box, "the box keeps its focus target");
    assert.equal(typeof box.focus, "function", "the composer can take the focus back");
    // the owner can be named the same way, and a name already there is not written twice
    row.querySelectorAll(".th-party-name")[0].fire("click");
    assert.equal(box.value, "abc @s2 @s1 def", "the owner's mention lands at the caret too");
    const once = box.value;
    box.selectionStart = box.selectionEnd = once.length;
    row.querySelectorAll(".th-party-name")[1].fire("click");
    assert.equal(box.value, once, "an existing mention of that session is not repeated");
    P.unmount();
  }

  /* hasMention: a handle ends where a handle can no longer go, so s2 is not
     read out of s22, and an email's @ is not a mention (claunch-4jub5). */
  {
    assert.equal(P.hasMention("@s2 hello", "s2"), true);
    assert.equal(P.hasMention("hi @s2", "s2"), true);
    assert.equal(P.hasMention("(@s2)", "s2"), true);
    assert.equal(P.hasMention("@s22", "s2"), false, "a longer handle is another session");
    assert.equal(P.hasMention("@s2-rev", "s2"), false, "the suffix belongs to the handle");
    assert.equal(P.hasMention("mail@s2.com", "s2"), false, "the @ of an address is not a mention");
    assert.equal(P.hasMention("", "s2"), false);
    assert.equal(P.hasMention("@all", "s2"), false);
  }


  {
    const st = {id: "th-sc", session: "s1", title: "Scroll", status: "open", last_seq: 1,
                last: {author: "agent", body: "one"}};
    const at = "2026-10-23T00:00:00+00:00";
    let messages = [{seq: 1, author: "agent", body: "one", at}];
    const sapi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?session=")) {
        doc = {session: "s1", open: 1, agent_seq: 0,
               threads: [{...st, last_seq: messages.length, last: messages[messages.length - 1]}]};
      } else if (p.startsWith("/api/threads/th-sc?")) {
        doc = {thread: {...st, last_seq: messages.length}, messages};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const sh = document.createElement("div");
    P.mount(sh, "s1", {api: sapi, storageKey: "sk"});
    await settle();
    const first = sh.querySelector(".th-messages");
    assert.ok(first, "the conversation is drawn");
    // scrolled up: the new message must not pull the reader down
    first.clientHeight = 100;
    first.scrollHeight = 500;
    first.scrollTop = 120;
    messages = messages.concat([{seq: 2, author: "guest", guest: "s2", body: "new", at}]);
    timers.filter(Boolean).forEach((fn) => fn());
    await settle();
    assert.equal(sh.querySelector(".th-messages").scrollTop, 120, "a reader above the end keeps their place");
    // at the bottom: it follows the message
    const box = sh.querySelector(".th-messages");
    box.clientHeight = 100;
    box.scrollHeight = 520;
    box.scrollTop = 420;
    messages = messages.concat([{seq: 3, author: "agent", body: "again", at}]);
    timers.filter(Boolean).forEach((fn) => fn());
    await settle();
    assert.equal(sh.querySelector(".th-messages").scrollTop, 520, "a reader at the end follows the new message");
    P.unmount();
  }

  /* A settlement updates an old proposal and appends a result in one poll. */
  {
    const t = {id: "th-fleet", session: "s1", title: "Fleet", status: "open", last_seq: 1, updated_at: "1"};
    let status = "pending";
    const fpapi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?")) doc = {session: "s1", threads: [{...t}]};
      else if (p.startsWith("/api/threads/th-fleet?")) {
        const proposal = {seq: 1, author: "system", body: "제안", data: {fleet_proposal: "fp-1", status}};
        const result = {seq: 2, author: "system", body: "실행됨", data: {fleet_proposal_result: "fp-1", status}};
        doc = {thread: {...t}, messages: p.includes("after=1") ? [result] : [proposal]};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const fh = document.createElement("div");
    P.mount(fh, "s1", {api: fpapi, storageKey: "fleet-test"});
    await settle();
    assert.ok(fh.querySelector(".th-fleet-open"));
    assert.ok(fh.querySelector(".th-fleet-decline"));
    status = "launched"; t.last_seq = 2; t.updated_at = "2"; t.status = "closed";
    timers.filter(Boolean).forEach((fn) => fn());
    await settle();
    assert.equal(fh.querySelector(".th-fleet-open"), null);
    assert.equal(fh.querySelector(".th-fleet-decline"), null);
    assert.ok(fh.querySelector(".th-fleet-proposal").text().includes("실행됨"));
    P.unmount();
  }

  /* asks (claunch-etw0s): an agent's thread_ask renders with its answer
     state; the owner answers from the pane and the answer is recorded on
     the entry (a fresh read redraws the bubble). */
  {
    let answered = null;
    const askT = {id: "th-q", session: "s1", title: "Landing?", status: "open", last_seq: 3,
                  last: {author: "agent", body: "이대로 진행할까요?"}};
    const askMsgs = () => [
      {seq: 1, author: "user", body: "준비됐습니다", at: "2026-10-21T00:00:00+00:00"},
      {seq: 3, author: "agent", kind: "ask", body: "이대로 진행할까요?",
       at: "2026-10-21T00:00:01+00:00",
       data: answered ? {type: "approve", choices: [], answer: answered}
                      : {type: "approve", choices: [], answer: null}},
    ];
    const qcalls = [];
    let listDown = false;
    let releaseAnswer;
    let answerWait = new Promise((resolve) => { releaseAnswer = resolve; });
    const qapi = async (p, opts = {}) => {
      qcalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      if (listDown && p.startsWith("/api/threads?session=")) return {ok: false, status: 503, json: async () => ({error: "down"})};
      let doc = {};
      // copies, as a JSON answer is: a kept conversation must not see the
      // list's row change under it
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...askT}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-q?")) doc = {thread: {...askT}, messages: askMsgs()};
      else if (p.endsWith("/answer")) {
        if (answerWait) await answerWait;
        answered = {decision: "approve", text: "go", at: "2026-10-21T00:00:02+00:00"};
        askT.updated_at = `answered ${qcalls.length}`;   // an entry changed in place
        doc = {message: askMsgs()[1]};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const qh = document.createElement("div");
    P.mount(qh, "s1", {api: qapi, storageKey: "qk"});
    await settle();
    const ask = qh.querySelector(".th-ask");
    assert.ok(ask, "the ask renders as its own bubble");
    assert.ok(ask.querySelector(".th-ask-type").textContent === "승인 요청");
    assert.ok(ask.querySelector(".th-ask-waiting").text().includes("답변 대기"));
    const note = ask.querySelector(".th-ask-note");
    assert.ok(note, "an approve ask carries the optional note field");
    note.value = "go";
    note.fire("input");
    const btns = ask.querySelectorAll(".th-ask-btn");
    assert.deepEqual(btns.map((b) => b.textContent), ["승인", "거절"]);
    btns[0].fire("click");
    // Only the pressed button says 「전송 중…」; the others stay disabled under
    // their own names, so the press reads as one choice taken (claunch-5pyem.1).
    assert.deepEqual(qh.querySelectorAll(".th-ask-btn").map((b) => [b.textContent, b.disabled]),
                     [["전송 중…", true], ["거절", true]],
                     "the pressed button shows the pending state and the others are disabled");
    assert.ok(qh.querySelector(".th-ask-btn-pressed"), "the pressed button is marked");
    assert.ok(qh.querySelectorAll(".th-ask-withdraw").every((b) => b.disabled),
              "withdrawal controls are disabled while answering");
    releaseAnswer();
    answerWait = null;
    await settle();
    assert.deepEqual(qcalls.find((c) => c[1].endsWith("/answer")),
                     ["POST", "/api/threads/th-q/asks/3/answer", {decision: "approve", text: "go"}]);
    const said = qh.querySelector(".th-ask-said");
    assert.ok(said && said.text().includes("사용자 답변 · 승인"), "the answer shows on the entry");
    P.unmount();
    // an answer whose re-read did not land leaves no kept copy of the
    // unanswered ask: the next mount does not draw "답변 대기" from it
    // (claunch-m793w.1)
    answered = null;
    askT.updated_at = "asked again";
    P.mount(qh, "s1", {api: qapi, storageKey: "qk"});
    await settle();
    qh.querySelector(".th-ask-note").value = "again";
    qh.querySelector(".th-ask-note").fire("input");
    listDown = true;
    qh.querySelector(".th-ask").querySelectorAll(".th-ask-btn")[0].fire("click");
    await settle();
    P.unmount();
    listDown = false;
    P.mount(qh, "s1", {api: qapi, storageKey: "qk"});
    assert.ok(!qh.querySelector(".th-ask-waiting"), "the answered ask's kept copy is dropped");
    await settle();
    P.unmount();
    // the all-threads page and a guest's view read the thread without
    // answer controls (only the owner's pane answers).
    assert.ok(src.includes("답변 대기 — 소유 세션의 창에서 답합니다"));
  }

  /* withdrawing an ask (claunch-c6wtt): an unanswered ask carries 질문 취소 and
     재논의 요청 beside its answer buttons. 취소 posts {kind: "cancel"}; 재논의
     요청 posts {kind: "rediscuss", text} and stays disabled until the note box
     has something to send, because the session needs the reason. Either one
     redraws the entry as withdrawn -- no answer buttons left. */
  {
    let withdrawal = null;
    let askType = "approve";
    const wT = {id: "th-w", session: "s1", title: "Withdraw?", status: "open", last_seq: 2,
                last: {author: "agent", body: "이대로 할까요?"}};
    const wMsgs = () => [
      {seq: 1, author: "user", body: "준비됐습니다", at: "2026-11-01T00:00:00+00:00"},
      {seq: 2, author: "agent", kind: "ask", body: "이대로 할까요?",
       at: "2026-11-01T00:00:01+00:00",
       data: {type: askType, choices: [], answer: null, withdrawal}},
    ];
    const wcalls = [];
    let releaseWithdrawal;
    let withdrawalWait = new Promise((resolve) => { releaseWithdrawal = resolve; });
    const wapi = async (p, opts = {}) => {
      wcalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...wT}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-w?")) doc = {thread: {...wT}, messages: wMsgs()};
      else if (p.endsWith("/withdraw")) {
        if (withdrawalWait) await withdrawalWait;
        const body = JSON.parse(opts.body);
        withdrawal = {kind: body.kind, text: body.text || null, at: "2026-11-01T00:00:02+00:00"};
        wT.updated_at = `withdrawn ${wcalls.length}`;
        doc = {message: wMsgs()[1]};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const wh = document.createElement("div");
    P.mount(wh, "s1", {api: wapi, storageKey: "wk"});
    await settle();
    const bubble = wh.querySelector(".th-ask");
    const cancel = bubble.querySelector(".th-ask-cancel");
    const rediscuss = bubble.querySelector(".th-ask-rediscuss");
    assert.ok(cancel && cancel.textContent === "질문 취소", "the ask offers 취소");
    assert.ok(rediscuss && rediscuss.textContent === "재논의 요청", "and 재논의 요청");
    assert.ok(rediscuss.disabled, "재논의 needs a comment first");
    bubble.querySelector(".th-ask-note").value = "   ";
    bubble.querySelector(".th-ask-note").fire("input");
    assert.ok(rediscuss.disabled, "whitespace does not enable 재논의");
    bubble.querySelector(".th-ask-note").value = "다시 설계해 주세요";
    bubble.querySelector(".th-ask-note").fire("input");
    assert.ok(!rediscuss.disabled, "typing a reason immediately enables 재논의");
    bubble.querySelector(".th-ask-note").value = "";
    bubble.querySelector(".th-ask-note").fire("input");
    assert.ok(rediscuss.disabled, "clearing the reason disables 재논의 again");
    bubble.querySelector(".th-ask-note").value = "다시 설계해 주세요";
    bubble.querySelector(".th-ask-note").fire("input");
    wh.querySelector(".th-ask-rediscuss").fire("click");
    assert.deepEqual(wh.querySelectorAll(".th-ask-withdraw").map((b) => [b.textContent, b.disabled]),
                     [["질문 취소", true], ["전송 중…", true]],
                     "withdrawal shows the pending state on the pressed button only");
    releaseWithdrawal();
    withdrawalWait = null;
    await settle();
    assert.deepEqual(wcalls.find((c) => c[1].endsWith("/withdraw")),
                     ["POST", "/api/threads/th-w/asks/2/withdraw",
                      {kind: "rediscuss", text: "다시 설계해 주세요"}]);
    const said = wh.querySelector(".th-ask-withdrawn");
    assert.ok(said && said.text().includes("재논의 요청"), "the entry says the user asked to rework it");
    assert.ok(!wh.querySelector(".th-ask-btn"), "a withdrawn ask offers no answer buttons");
    P.unmount();

    // 취소 sends no text and leaves its own mark
    withdrawal = null;
    wT.updated_at = "asked again";
    P.mount(wh, "s1", {api: wapi, storageKey: "wk2"});
    await settle();
    wh.querySelector(".th-ask-cancel").fire("click");
    await settle();
    assert.deepEqual(wcalls.filter((c) => c[1].endsWith("/withdraw")).pop(),
                     ["POST", "/api/threads/th-w/asks/2/withdraw", {kind: "cancel"}]);
    assert.ok(wh.querySelector(".th-ask-withdrawn").text().includes("질문 취소"));
    P.unmount();

    // The asking session's own cancel (claunch-8aw16.14): the card names the
    // agent, shows its reason, and offers nothing to press.
    withdrawal = {kind: "cancel", text: "다른 경로로 답을 얻음", at: "2026-11-01T00:00:03+00:00", by: "agent"};
    wT.updated_at = "agent withdrew";
    P.mount(wh, "s1", {api: wapi, storageKey: "wk-agent"});
    await settle();
    assert.ok(wh.querySelector(".th-ask-withdrawn").text().includes("에이전트 질문 취소"),
              "an agent cancel names the agent");
    assert.ok(!wh.querySelector(".th-ask-withdrawn").text().includes("사용자"),
              "and does not say the user did it");
    assert.ok(wh.text().includes("다른 경로로 답을 얻음"), "its reason shows on the card");
    assert.ok(!wh.querySelector(".th-ask-cancel") && !wh.querySelector(".th-ask-btn"),
              "an agent-withdrawn ask offers no buttons");
    P.unmount();

    // A free-text answer has the same live empty/non-empty rule.
    withdrawal = null;
    askType = "text";
    wT.updated_at = "text question";
    P.mount(wh, "s1", {api: wapi, storageKey: "wk-text"});
    await settle();
    const textField = wh.querySelector(".th-ask-note");
    const send = wh.querySelector(".th-ask-btn");
    assert.ok(send.disabled, "empty text answer is disabled");
    textField.value = "답변";
    textField.fire("input");
    assert.ok(!send.disabled, "typing immediately enables text answer");
    textField.value = "  ";
    textField.fire("input");
    assert.ok(send.disabled, "whitespace disables text answer");
    P.unmount();
  }

  /* stopping an ask's nudges (claunch-8aw16.2): an unanswered ask is
     re-announced on a fibonacci schedule, and the card carries 「nudge 끄기」.
     The press posts to the ask's nudge-stop route and the entry redraws with
     「nudge 꺼짐」 -- the question keeps waiting, it just stops being repeated. */
  {
    let nudged = {count: 2, next_at: 12, last_at: 11, stopped_at: null};
    const nT = {id: "th-n", session: "s1", title: "Nudge?", status: "open", last_seq: 2,
                last: {author: "agent", body: "이대로 할까요?"}};
    const nMsgs = () => [
      {seq: 1, author: "user", body: "준비됐습니다", at: "2026-11-01T00:00:00+00:00"},
      {seq: 2, author: "agent", kind: "ask", body: "이대로 할까요?",
       at: "2026-11-01T00:00:01+00:00",
       data: {type: "approve", choices: [], answer: null, nudge: nudged}},
    ];
    const ncalls = [];
    const napi = async (p, opts = {}) => {
      ncalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...nT}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-n?")) doc = {thread: {...nT}, messages: nMsgs()};
      else if (p.endsWith("/nudge-stop")) {
        nudged = {...nudged, stopped_at: 99, next_at: null};
        nT.updated_at = `nudged ${ncalls.length}`;
        doc = {message: nMsgs()[1]};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const nh = document.createElement("div");
    P.mount(nh, "s1", {api: napi, storageKey: "nk"});
    await settle();
    const stop = nh.querySelector(".th-ask-nudge-stop");
    assert.ok(stop && stop.textContent === "nudge 끄기", "the ask offers 「nudge 끄기」");
    assert.ok(!stop.disabled, "it is pressable while the ask waits");
    stop.fire("click");
    await settle();
    assert.deepEqual(ncalls.find((c) => c[1].endsWith("/nudge-stop")),
                     ["POST", "/api/threads/th-n/asks/2/nudge-stop", {}]);
    const off = nh.querySelector(".th-ask-nudge-off");
    assert.ok(off && off.text().includes("nudge 꺼짐"), "a stopped ask says so");
    assert.ok(!nh.querySelector(".th-ask-nudge-stop"), "and offers no second press");
    assert.ok(nh.querySelector(".th-ask-waiting").text().includes("답변 대기"),
              "the question itself keeps waiting");
    P.unmount();
  }

  /* a held press on 「nudge 끄기」 (claunch-5pyem.1 rework): the stop goes out
     on its own `nudge:` route, which the answer buttons know nothing about --
     so the ask's `busy` counts both routes and the pressed button is the one
     marked. Only that button reads 「전송 중…」 and the answers beside it are
     disabled, exactly as a held answer press does. */
  {
    let releaseNudge = null;
    let stopDone = false;
    const nT = {id: "th-hn", session: "s1", title: "Held nudge", status: "open", last_seq: 2,
                last: {author: "agent", body: "이대로 할까요?"}};
    const hMsgs = () => [
      {seq: 1, author: "user", body: "준비됐습니다", at: "2026-11-01T00:00:00+00:00"},
      {seq: 2, author: "agent", kind: "ask", body: "이대로 할까요?",
       at: "2026-11-01T00:00:01+00:00",
       data: {type: "approve", choices: [], answer: null,
              nudge: stopDone ? {count: 1, next_at: null, stopped_at: 9} : {count: 1, next_at: 12}}},
    ];
    const hapi = async (p, opts = {}) => {
      if (opts && opts.method === "POST" && p.endsWith("/nudge-stop")) {
        await new Promise((r) => { releaseNudge = r; });
        stopDone = true;
        return {ok: true, status: 200, json: async () => ({message: hMsgs()[1]})};
      }
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...nT}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-hn?")) doc = {thread: {...nT}, messages: hMsgs()};
      return {ok: true, status: 200, json: async () => doc};
    };
    const hh = document.createElement("div");
    P.mount(hh, "s1", {api: hapi, storageKey: "hnk"});
    await settle();
    hh.querySelector(".th-ask-nudge-stop").fire("click");
    await settle();
    const heldStop = hh.querySelector(".th-ask-nudge-stop");
    assert.ok(heldStop && heldStop.textContent === "전송 중…", "the pressed stop reads 「전송 중…」");
    assert.ok(heldStop.classList.contains("th-ask-btn-pressed"),
              "and carries the pressed mark");
    assert.ok(heldStop.disabled, "the stop is disabled while it is out");
    assert.deepEqual(hh.querySelectorAll(".th-ask-btn").map((b) => [b.textContent, b.disabled]),
                     [["승인", true], ["거절", true]],
                     "the answers beside a held stop are disabled under their names");
    releaseNudge();
    releaseNudge = null;
    await settle();
    assert.ok(hh.querySelector(".th-ask-nudge-off"), "a landed stop says 「nudge 꺼짐」");
    P.unmount();
  }

  /* a held press on the 답변 대기 gate card's 「nudge 끄기」 (claunch-5pyem.1
     rework): the gate card's stop went out unmarked, so the shared
     `:disabled { opacity: .55 }` left it greyed -- which reads as unavailable
     rather than as sent. It carries the same pressed mark as the bubble's,
     and the jump to the card stays offered while the stop is out. */
  {
    let releaseGate = null;
    let gateStopped = false;
    const gateAsks = () => [{thread: "th-g", title: "Gate", status: "open", seq: 7,
                             id: "m-00000007", at: "2026-10-13T00:00:07+00:00", type: "approve",
                             gate: {kind: "approve", scope: "s7443@main", child: null},
                             text: "gate?",
                             nudge: gateStopped ? {count: 1, next_at: null, stopped_at: 9}
                                                : {count: 1, next_at: 12}}];
    const gapi = async (p, opts = {}) => {
      if (opts && opts.method === "POST" && p.endsWith("/nudge-stop")) {
        await new Promise((r) => { releaseGate = r; });
        gateStopped = true;
        return {ok: true, status: 200, json: async () => ({})};
      }
      let doc = {};
      if (p.startsWith("/api/threads?session=")) {
        doc = {session: "s1", open: 1, agent_seq: 7, guest_threads: [], asks: gateAsks(),
               threads: [{id: "th-g", title: "Gate", status: "open", opened_by: "agent",
                          last_seq: 7, last: {author: "agent", body: "m7"}}]};
      } else if (p.startsWith("/api/threads/th-g?")) {
        doc = {thread: {id: "th-g", title: "Gate", status: "open", session: "s1"}, messages: []};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const gh = document.createElement("div");
    P.mount(gh, "s1", {api: gapi, storageKey: "gk"});
    await settle();
    gh.querySelectorAll(".th-side-tab")[1].fire("click");
    await settle();
    const gstop = gh.querySelector(".th-askitem").querySelector(".th-ask-nudge-stop");
    assert.ok(gstop && gstop.textContent === "nudge 끄기", "the gate card offers 「nudge 끄기」");
    gstop.fire("click");
    await settle();
    const gcard = gh.querySelector(".th-askitem");
    const gheld = gcard.querySelector(".th-ask-nudge-stop");
    assert.ok(gheld && gheld.textContent === "전송 중…",
              "the pressed gate stop reads 「전송 중…」");
    assert.ok(gheld.classList.contains("th-ask-btn-pressed"),
              "and carries the pressed mark");
    assert.ok(gheld.disabled, "and is disabled while it is out");
    assert.ok(gcard.querySelector(".th-askitem-go"),
              "the jump to the gate's card stays offered while the stop is out");
    releaseGate();
    releaseGate = null;
    await settle();
    assert.ok(gh.querySelector(".th-askitem").querySelector(".th-ask-nudge-off"),
              "a landed stop says 「nudge 꺼짐」");
    P.unmount();
  }

  /* a cflow run gate (claunch-1kd6q): the entry the daemon wrote for a run's
     ask draws the gate chip and the run's own buttons; pressing one posts the
     run's option name as the decision. A gate the run no longer waits on
     (state closed) offers no buttons. */
  {
    let answered = null;
    let state = "open";
    const gateT = {id: "th-g", session: "s1", title: "Gate", status: "open", last_seq: 3,
                   last: {author: "agent", body: "**a** — approve?"}};
    const gateMsgs = () => [
      {seq: 3, author: "agent", kind: "ask", body: "**a** — approve?",
       at: "2026-11-10T00:00:00+00:00",
       data: answered
         ? {type: "approve", choices: [], answer: answered, gate: {kind: "ask", scope: "s1@d",
            label: "a", prompt: "approve?", options: [{name: "approve", description: ""},
            {name: "decline", description: "do not enter"}], unavailable: [], state: "answered",
            result: {kind: "ask", decision: "approve", run_status: "running"}}}
         : {type: "approve", choices: [], answer: null, gate: {kind: "ask", scope: "s1@d",
            label: "a", prompt: "approve?", options: [{name: "approve", description: ""},
            {name: "decline", description: "do not enter"}], unavailable: [], state, result: null}}},
    ];
    const gcalls = [];
    let releaseAnswer;
    let answerWait = new Promise((resolve) => { releaseAnswer = resolve; });
    let failAnswer = false;
    const gapi = async (p, opts = {}) => {
      gcalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...gateT}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-g?")) doc = {thread: {...gateT}, messages: gateMsgs()};
      else if (p.endsWith("/answer")) {
        if (answerWait) await answerWait;
        if (failAnswer) return {ok: false, status: 500, json: async () => ({error: "answer failed"})};
        answered = {decision: "approve", text: null, at: "2026-11-10T00:00:02+00:00"};
        gateT.updated_at = `answered ${gcalls.length}`;
        doc = {message: gateMsgs()[0]};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const gh = document.createElement("div");
    P.mount(gh, "s1", {api: gapi, storageKey: "gk"});
    await settle();
    const bubble = gh.querySelector(".th-ask");
    assert.ok(bubble.querySelector(".th-ask-gate"), "the gate entry carries the 게이트 chip");
    assert.deepEqual([...bubble.querySelectorAll(".th-ask-btn")].map((b) => b.textContent),
                     ["승인", "거절"], "the run's options are the buttons");
    assert.ok(bubble.querySelectorAll(".th-ask-btn")[1].title.includes("do not enter"),
              "an option's description is its tooltip");
    // a gate's question is the run's: the card offers no withdrawal
    // (claunch-c6wtt; the daemon refuses it there too)
    assert.ok(!bubble.querySelector(".th-ask-cancel") && !bubble.querySelector(".th-ask-rediscuss"),
              "a gate card cannot be withdrawn from the thread");
    bubble.querySelectorAll(".th-ask-btn")[0].fire("click");
    const sending = gh.querySelectorAll(".th-ask-btn");
    assert.deepEqual([...sending].map((b) => [b.textContent, b.disabled]), [["전송 중…", true], ["거절", true]],
                     "the pressed gate button shows the pending request and the others cannot be pressed");
    sending[1].fire("click");
    assert.equal(gcalls.filter((c) => c[1].endsWith("/answer")).length, 1);
    releaseAnswer();
    await settle();
    assert.deepEqual(gcalls.find((c) => c[1].endsWith("/answer")),
                     ["POST", "/api/threads/th-g/asks/3/answer", {decision: "approve"}]);
    assert.ok([...gh.querySelectorAll(".th-ask-said")].some((n) => n.text().includes("런 반영됨")),
              "the run's receipt shows on the answered gate");
    P.unmount();

    // A failed request restores the controls so the user can retry.
    answered = null;
    answerWait = null;
    failAnswer = true;
    gateT.updated_at = "failure";
    P.mount(gh, "s1", {api: gapi, storageKey: "gk-fail"});
    await settle();
    gh.querySelectorAll(".th-ask-btn")[0].fire("click");
    await settle();
    assert.ok([...gh.querySelectorAll(".th-ask-btn")].every((b) => !b.disabled),
              "a failed answer restores the gate buttons");
    assert.ok(gh.text().includes("answer failed"), "the failure is visible");
    P.unmount();
    failAnswer = false;

    // 거절 is the run's "decline" option; the thread ask's reject decision is
    // "deny", which is what the answer route validates against.
    answered = null;
    gateT.updated_at = "asked again";
    P.mount(gh, "s1", {api: gapi, storageKey: "gk3"});
    await settle();
    gh.querySelectorAll(".th-ask-btn")[1].fire("click");
    await settle();
    assert.deepEqual(gcalls.filter((c) => c[1].endsWith("/answer")).pop(),
                     ["POST", "/api/threads/th-g/asks/3/answer", {decision: "deny"}]);
    P.unmount();

    // the run moved on elsewhere: the annotation says closed, no buttons
    answered = null;
    state = "closed";
    gateT.updated_at = "closed elsewhere";
    P.mount(gh, "s1", {api: gapi, storageKey: "gk2"});
    await settle();
    const closed = gh.querySelector(".th-ask");
    assert.ok(!closed.querySelector(".th-ask-btn"), "a closed gate offers no buttons");
    assert.ok(closed.querySelector(".th-ask-waiting").text().includes("이미 처리되었습니다"));
    P.unmount();
  }

  /* a gate card folds (claunch-jljmw): a settled gate (answered, withdrawn,
     or a run that moved past it) arrives folded, a waiting one opens whole,
     and the reader's press is kept in localStorage under the entry's own id
     so the next mount -- and #/threads, which writes the same key -- draws it
     the same way. The question body is what folds; the chip, the receipt and
     the presses stay up. */
  {
    const foldStore = new Map();
    const foldLocal = {
      getItem: (k) => (foldStore.has(k) ? foldStore.get(k) : null),
      setItem: (k, v) => foldStore.set(k, String(v)),
      removeItem: (k) => foldStore.delete(k),
    };
    // the module reads localStorage from its own context; a second context
    // with its own store is the only way to see a kept choice come back.
    const fctx = vm.createContext({
      addEventListener: () => {},
      claunchOpenThread: () => Promise.resolve(),
      document, localStorage: foldLocal, console, JSON, Date, Map, Set, Error, Promise, mdInto,
      setInterval: () => 0, clearInterval: () => {}, setTimeout: () => 0,
    });
    vm.runInContext(src, fctx);
    const F = vm.runInContext("ThreadsPane", fctx);

    const gateOf = (settled) => ({
      kind: "ask", scope: "s1@d", label: "a", prompt: "approve?",
      options: [{name: "approve", description: ""}, {name: "decline", description: ""}],
      unavailable: [], state: settled ? "answered" : "open", result: null,
    });
    const ft = {id: "th-f", session: "s1", title: "Fold", status: "open", last_seq: 1,
                last: {author: "agent", body: "이대로 진행할까요?"}};
    let fmode = "answered";
    const fm = () => {
      const settled = fmode !== "open";
      return [{seq: 1, id: "m-aaaa1111", author: "agent", kind: "ask",
               body: "이대로 진행할까요? 자세한 브리프가 여기 이어집니다.",
               at: "2026-11-16T00:00:00+00:00",
               data: {type: "approve", choices: [],
                      answer: settled ? {decision: "approve", text: null,
                                         at: "2026-11-16T00:00:02+00:00"} : null,
                      gate: gateOf(settled)}}];
    };
    let fmounts = 0;
    const fapi = async (p) => {
      // `updated_at` moves with each mount: the pane keeps a conversation it
      // already read, and an unchanged stamp would hand back the previous
      // mount's messages instead of the ones this case set up.
      ft.updated_at = `mount ${++fmounts}`;
      const doc = p.startsWith("/api/threads?session=")
        ? {session: "s1", threads: [{...ft}], open: 1, agent_seq: 0}
        : {thread: {...ft}, messages: fm()};
      return {ok: true, status: 200, json: async () => doc};
    };

    const fh = document.createElement("div");
    F.mount(fh, "s1", {api: fapi, storageKey: "fk1"});
    await settle();
    const done = fh.querySelector(".th-ask");
    assert.ok(done.classList.contains("folded"),
              "an answered gate arrives folded");
    assert.ok(done.querySelector(".th-ask-foldtoggle"),
              "a gate card carries its fold toggle");
    assert.ok(done.querySelector(".th-ask-gate") && done.querySelector(".th-ask-said"),
              "the chip and the answer receipt stay up while folded");
    const ftoggle = done.querySelector(".th-ask-foldtoggle");
    assert.equal(ftoggle.textContent, "▸ 자세히", "the label names the next press");
    assert.equal(ftoggle.attrs["aria-expanded"], "false");
    ftoggle.fire("click");
    assert.ok(!done.classList.contains("folded"), "the press opens the card");
    assert.equal(ftoggle.textContent, "▾ 접기");
    assert.equal(foldStore.get("claunch_gatefold"), '{"m-aaaa1111":"open"}',
                 "the reader's press is kept under the entry's id");
    F.unmount();

    // the kept press outlives the mount: the same store, drawn again
    F.mount(fh, "s1", {api: fapi, storageKey: "fk2"});
    await settle();
    assert.ok(!fh.querySelector(".th-ask").classList.contains("folded"),
              "a card the reader opened comes back open");
    F.unmount();

    // a gate the run still waits on opens whole, and folding it is kept too.
    // The reader's earlier press is dropped first: a kept "open" would answer
    // for this card and the assertion below would never reach the default.
    fmode = "open";
    fm()[0].data.answer = null;
    foldStore.delete("claunch_gatefold");
    F.mount(fh, "s1", {api: fapi, storageKey: "fk3"});
    await settle();
    const waiting = fh.querySelector(".th-ask");
    assert.ok(!waiting.classList.contains("folded"),
              "a waiting gate is not folded away from the reader");
    assert.ok(waiting.querySelectorAll(".th-ask-btn").length === 2,
              "its presses are there to read");
    waiting.querySelector(".th-ask-foldtoggle").fire("click");
    assert.ok(waiting.classList.contains("folded"), "the reader may fold it");
    assert.equal(JSON.parse(foldStore.get("claunch_gatefold"))["m-aaaa1111"], "folded",
                 "that press is kept under the same id");
    assert.ok(waiting.querySelectorAll(".th-ask-btn").length === 2,
              "a folded waiting card keeps its presses");
    F.unmount();

    // a plain ask (no gate) has no fold: nothing to fold it to
    const plainT = {id: "th-p", session: "s1", title: "Plain", status: "open", last_seq: 1,
                    last: {author: "agent", body: "질문"}};
    const papi = async (p) => {
      const doc = p.startsWith("/api/threads?session=")
        ? {session: "s1", threads: [{...plainT}], open: 1, agent_seq: 0}
        : {thread: {...plainT}, messages: [{seq: 1, id: "m-bbbb2222", author: "agent",
                                            kind: "ask", body: "질문", at: "2026-11-16T00:00:00+00:00",
                                            data: {type: "text", answer: null, gate: null}}]};
      return {ok: true, status: 200, json: async () => doc};
    };
    F.mount(fh, "s1", {api: papi, storageKey: "fk4"});
    await settle();
    assert.ok(!fh.querySelector(".th-ask").querySelector(".th-ask-foldtoggle"),
              "an ask that is not a gate carries no fold toggle");
    F.unmount();

    // the settled test itself: an answer, a withdrawal, or a run that moved on
    assert.equal(F.gateSettled({state: "open"}, null, null), false);
    assert.equal(F.gateSettled({state: "open"}, {at: "x"}, null), true);
    assert.equal(F.gateSettled({state: "open"}, null, {kind: "cancel"}), true);
    assert.equal(F.gateSettled({state: "closed"}, null, null), true);
    assert.equal(F.gateSettled({state: "answered"}, null, null), true);
  }

  /* a child's gate (claunch-sfyz8): the parent posted its waiting child's
     gate, so the card's chip names the child -- the person needs to know which
     session is waiting before they pick. */
  {
    const ct = {id: "th-c", session: "boss", title: "Team", status: "open", last_seq: 1,
                last: {author: "agent", body: "**kid** · **pickme** — which?"}};
    const cMsgs = [{seq: 1, author: "agent", kind: "ask", body: "**kid** · **pickme** — which?",
                    at: "2026-11-15T00:00:00+00:00",
                    data: {type: "choice", choices: ["a", "b"], answer: null,
                           gate: {kind: "choice", scope: "kid@d", child: "kid",
                                  instance: "pickme", label: "pickme", prompt: "which?",
                                  options: [{name: "a", description: "", unavailable: false},
                                            {name: "b", description: "", unavailable: false}],
                                  unavailable: [], state: "open", result: null}}}];
    const capi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "boss", threads: [{...ct}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-c?")) doc = {thread: {...ct}, messages: cMsgs};
      return {ok: true, status: 200, json: async () => doc};
    };
    const ch = document.createElement("div");
    P.mount(ch, "boss", {api: capi, storageKey: "ck"});
    await settle();
    const chip = ch.querySelector(".th-ask").querySelector(".th-ask-gate");
    assert.ok(chip.text().includes("kid"), "a child's gate names the waiting child on its chip");
    P.unmount();
  }

  /* resend & revert (claunch-tpbqz): a user message carries hover actions
     that re-type it into the sessions its mentions name -- for a message
     the daemon accepted but a hung or restarted harness never got. A
     revert is that resend with the message marked "reverted by the user";
     the header's top-right 재전송 does it for the latest user message, and
     the marks render on the entries. */
  {
    const rt = {id: "th-r", session: "s1", title: "Lost on the way", status: "open",
                last_seq: 2, last: {author: "user", body: "살아있나?"}};
    const rMsgs = [
      {seq: 1, author: "user", body: "살아있나?", at: "2026-10-29T00:00:00+00:00",
       data: {resent_at: ["2026-10-29T00:01:00+00:00"]}},
      {seq: 2, author: "agent", body: "여기 있어요", at: "2026-10-29T00:00:01+00:00"},
    ];
    const rcalls = [];
    const rapi = async (p, opts = {}) => {
      rcalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...rt}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-r?")) doc = {thread: {...rt}, messages: rMsgs.slice()};
      else if (p.endsWith("/messages/1/resend")) doc = {message: rMsgs[0], delivered: true, hold: null};
      else if (p.endsWith("/messages/1/revert")) {
        doc = {message: {...rMsgs[0], data: {resent_at: [...(rMsgs[0].data.resent_at || [])],
                                             reverted_at: "2026-10-29T00:02:00+00:00"}},
               delivered: true, hold: null};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const rh = document.createElement("div");
    P.mount(rh, "s1", {api: rapi, storageKey: "rk"});
    await settle();
    const rows = rh.querySelectorAll(".th-msg");
    const acts = rows[0].querySelectorAll(".th-msg-actions .th-act");
    assert.deepEqual(acts.map((a) => a.textContent), ["재전송", "revert"], "a user message carries both actions");
    assert.ok(!rows[1].querySelector(".th-msg-actions"), "an agent message has none");
    assert.ok(rows[0].querySelector(".th-msg-flag").textContent.includes("재전송"),
              "the resend count shows on the entry");
    acts[0].fire("click");
    await settle();
    assert.deepEqual(rcalls.find((c) => c[1].endsWith("/messages/1/resend")),
                     ["POST", "/api/threads/th-r/messages/1/resend", {}]);
    rh.querySelectorAll(".th-msg")[0].querySelectorAll(".th-act")[1].fire("click");
    await settle();
    assert.deepEqual(rcalls.find((c) => c[1].endsWith("/messages/1/revert")),
                     ["POST", "/api/threads/th-r/messages/1/revert", {}]);
    // the header's top-right button resends the latest user message
    const headBtn = rh.querySelector(".th-convo-head .th-resend");
    assert.ok(headBtn, "the header has the resend button");
    headBtn.fire("click");
    await settle();
    assert.equal(rcalls.filter((c) => c[1].endsWith("/messages/1/resend")).length, 2,
                 "the header resend hits the latest user message");
    P.unmount();
    // a reverted message cannot be reverted again and shows its mark
    rMsgs[0].data = {resent_at: ["2026-10-29T00:01:00+00:00"], reverted_at: "2026-10-29T00:02:00+00:00"};
    P.mount(rh, "s1", {api: rapi, storageKey: "rk"});
    await settle();
    const revertedRow = rh.querySelector(".th-msg");
    assert.equal(revertedRow.querySelector(".th-msg-flag").textContent, "reverted");
    assert.ok(revertedRow.querySelector(".th-act-revert").disabled, "a reverted message cannot be reverted again");
    P.unmount();
  }

  /* draft cache (claunch-gosgd): the text of a message that was sent is
     written to localStorage before the request goes out, so a reload or a
     pane unmount between the send and the daemon's answer still shows it as
     a draft bubble. The answer clears the entry, and a read that brings the
     message back from the server clears it even when the answer was lost. */
  {
    P.mount(host, "s1", {api, storageKey: "k"});
    await settle();
    store.delete("k:pending");
    host.querySelector(".th-compose .th-text").value = "draft while out";
    host.querySelector(".th-compose .th-text").fire("keydown", {key: "Enter"});
    let cached = JSON.parse(store.get("k:pending"));
    assert.equal(cached["th-1"].text, "draft while out",
                 "the sent text is cached before the answer arrives");
    assert.equal(cached["th-1"].base, messages["th-1"][messages["th-1"].length - 1].seq,
                 "the cache records the last seq the client held");
    await settle();
    assert.ok(!store.has("k:pending"), "the daemon's answer clears the cached draft");
    assert.equal(host.querySelectorAll(".th-draft").length, 0, "and no draft bubble is left");

    // a page that reloads mid-flight draws the cached message again
    store.set("k:pending", JSON.stringify({"th-1": {text: "mid flight", files: [], imageCount: 0,
                                                   at: Date.now(), base: 2}}));
    P.unmount();
    P.mount(host, "s1", {api, storageKey: "k"});
    await settle();
    const draft = host.querySelectorAll(".th-draft");
    assert.equal(draft.length, 1, "an unanswered send comes back as a draft bubble");
    assert.equal(draft[0].querySelector(".th-msg-body").textContent, "mid flight");
    assert.match(draft[0].text(), /임시 보관/, "the bubble says the text is kept client-side");
    assert.ok(store.has("k:pending"), "the entry stays until the answer or the read settles it");

    // the read that shows the message come back settles it, even with the
    // answer lost (the entry's body matches a user message after its base)
    store.set("k:pending", JSON.stringify({"th-1": {text: "<b>why json?</b>", files: [], imageCount: 0,
                                                   at: Date.now(), base: 0}}));
    P.unmount();
    P.mount(host, "s1", {api, storageKey: "k"});
    await settle();
    assert.equal(host.querySelectorAll(".th-draft").length, 0, "a delivered message draws no draft");
    assert.ok(!store.has("k:pending"), "and its cache entry is dropped");

    // an image-only draft, whose object URLs died with the page, still shows
    store.set("k:pending", JSON.stringify({"th-1": {text: "", files: [], imageCount: 2,
                                                   at: Date.now(), base: 2}}));
    P.unmount();
    P.mount(host, "s1", {api, storageKey: "k"});
    await settle();
    assert.equal(host.querySelector(".th-draft .th-msg-body").textContent, "이미지 2장",
                 "the image count stands in for pictures the cache cannot hold");

    // an entry past the cache's life is forgotten at the next mount
    store.set("k:pending", JSON.stringify({"th-1": {text: "too old", files: [], imageCount: 0,
                                                   at: Date.now() - 11 * 60 * 1000, base: 2}}));
    P.unmount();
    P.mount(host, "s1", {api, storageKey: "k"});
    await settle();
    assert.equal(host.querySelectorAll(".th-draft").length, 0, "an expired draft is not drawn");
    assert.ok(!store.has("k:pending"), "and the expired entry is removed");
    P.unmount();
    store.delete("k:pending");
  }

  /* message ids and replies (claunch-vkkmp): every bubble shows its id, a
     reply action puts the message it answers in the composer's chip, and
     the send carries reply_to -- while a message that answers another draws
     the quoted line above its own text. */
  {
    const mt = {id: "th-m", session: "s1", title: "무게중심", status: "open",
                last_seq: 2, last: {author: "agent", body: "B로 갑니다"}};
    const mMsgs = [
      {seq: 1, id: "m-1111aaaa", author: "user", body: "어디에 두죠?", at: "2026-10-29T00:00:00+00:00"},
      {seq: 2, id: "m-2222bbbb", author: "agent", body: "B로 갑니다", at: "2026-10-29T00:00:01+00:00",
       reply_to: "m-1111aaaa",
       reply_to_message: {seq: 1, id: "m-1111aaaa", author: "user", body: "어디에 두죠?"}},
    ];
    const mcalls = [];
    const mapi = async (p, opts = {}) => {
      mcalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...mt}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-m?")) doc = {thread: {...mt}, messages: mMsgs.slice()};
      else if (p.endsWith("/messages")) doc = {thread: {...mt}, message: {seq: 3, id: "m-3333cccc", author: "user",
                                                                         body: "그럼 B로", reply_to: "m-2222bbbb"}};
      else doc = {thread: {...mt}};
      return {ok: true, status: 200, json: async () => doc};
    };
    const mh = document.createElement("div");
    P.mount(mh, "s1", {api: mapi, storageKey: "mk"});
    await settle();
    const rows = mh.querySelectorAll(".th-msg");
    assert.deepEqual(rows.map((r) => (r.querySelector(".th-msg-id") || {}).textContent),
                     ["m-1111aaaa", "m-2222bbbb"], "every bubble shows its message id");
    const quoted = rows[1].querySelector(".th-quote");
    assert.ok(quoted, "a reply draws the quoted message");
    assert.ok(quoted.text().includes("m-1111aaaa") && quoted.text().includes("어디에 두죠?"),
              "the quote names the id and what it said");
    const reply = rows[1].querySelector(".th-reply-actions .th-act");
    assert.equal(reply.textContent, "답장");
    reply.fire("click");
    await settle();
    const chip = mh.querySelector(".th-reply-chip");
    assert.ok(chip, "the composer says what the next message answers");
    assert.ok(chip.text().includes("m-2222bbbb"), "the chip carries the target id");
    mh.querySelector(".th-text").value = "그럼 B로";
    mh.querySelector(".th-text").fire("input");
    mh.querySelector(".th-send").fire("click");
    await settle();
    const sent = mcalls.find((c) => c[0] === "POST" && c[1].endsWith("/messages"));
    assert.deepEqual(sent && sent[2], {text: "그럼 B로", reply_to: "m-2222bbbb"},
                     "the reply carries the id it answers");
    assert.ok(!mh.querySelector(".th-reply-chip"), "the chip goes once the reply is in");
    P.unmount();
  }

  /* starting a new thread FROM a message (claunch-vkkmp.1.1.1): the button
     sits beside 답장, it opens the new-thread form about that message and
     posts nothing, and 시작 is what sends `from` -- so a click on the button
     alone never writes a thread. A thread the daemon says was started from
     a message draws that message above its conversation. */
  {
    const qt = {id: "th-q", session: "s1", title: "무게중심", status: "open",
                last_seq: 1, last: {author: "agent", body: "B로 갑니다"}};
    const qMsgs = [{seq: 1, id: "m-2222bbbb", author: "agent", body: "B로 갑니다", at: "2026-10-29T00:00:01+00:00"}];
    const qcalls = [];
    const qapi = async (p, opts = {}) => {
      qcalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {thread: {...qt}};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...qt}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-q?")) doc = {thread: {...qt}, messages: qMsgs.slice()};
      else if (p === "/api/threads") doc = {thread: {...qt, quote: {id: "m-2222bbbb", thread: "th-q"}}};
      return {ok: true, status: 200, json: async () => doc};
    };
    const qh = document.createElement("div");
    P.mount(qh, "s1", {api: qapi, storageKey: "qk"});
    await settle();
    const acts = qh.querySelectorAll(".th-reply-actions .th-act").map((b) => b.textContent);
    assert.deepEqual(acts, ["답장", "인용해서 새 쓰레드로 시작"], "the quote button stands beside 답장");
    const quoteBtn = qh.querySelectorAll(".th-reply-actions .th-act-quote")[0];
    assert.ok(quoteBtn, "the quote button carries its own class");
    qcalls.length = 0;
    quoteBtn.fire("click");
    // Read synchronously: the click itself must draw the form, not the poll
    // that follows it -- a reader who clicks waits for no poll to see it.
    assert.ok(qh.querySelector(".th-about-from"), "the click itself opens the form with the origin chip");
    await settle();
    assert.deepEqual(qcalls.filter((c) => c[0] === "POST"), [],
                     "the button posts nothing -- the thread waits for 시작");
    const chip = qh.querySelector(".th-about-from");
    assert.ok(chip, "the new-thread form opens with the origin chip");
    assert.ok(chip.text().includes("m-2222bbbb") && chip.text().includes("B로 갑니다"),
              "the chip names the message and what it said");
    // 「연결 해제」 takes the quote off without closing the form
    const drop = qh.querySelectorAll(".th-about-from .th-about-drop")[0];
    drop.fire("click");
    await settle();
    assert.ok(!qh.querySelector(".th-about-from"), "연결 해제 takes the quote off");
    assert.ok(qh.querySelector(".th-newform"), "and leaves the form open");
    // again, and this time 시작 sends `from` with the thread
    qh.querySelectorAll(".th-act-quote")[0].fire("click");
    await settle();
    qh.querySelector(".th-newform .th-send").fire("click");
    await settle();
    const created = qcalls.find((c) => c[0] === "POST" && c[1] === "/api/threads");
    assert.deepEqual(created && created[2].from, {thread: "th-q", message: "m-2222bbbb"},
                     "시작 sends the message the thread is started from");
    assert.ok(!qh.querySelector(".th-about-from"), "the chip goes once the thread is created");
    P.unmount();

    // a thread the daemon says came from a message draws it above the conversation
    const fromMsgs = [{seq: 2, id: "m-4444dddd", author: "user", body: "새 쓰레드의 첫 말", at: "2026-10-29T00:00:02+00:00"}];
    const fromThread = {...qt, title: "이어서", quote: {thread: "th-q", id: "m-2222bbbb", author: "agent",
                                                       who: "s1", at: "2026-10-29T00:00:01+00:00",
                                                       text: "B로 갑니다"}};
    const fapi = async (p) => {
      let doc = {thread: {...fromThread}};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...fromThread}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-q?")) doc = {thread: {...fromThread}, messages: fromMsgs.slice()};
      return {ok: true, status: 200, json: async () => doc};
    };
    const fh = document.createElement("div");
    P.mount(fh, "s1", {api: fapi, storageKey: "fk"});
    await settle();
    const from = fh.querySelector(".th-quote-from");
    assert.ok(from, "a thread started from a message draws where it came from");
    assert.ok(from.text().includes("이 메시지에서 시작됨") && from.text().includes("m-2222bbbb")
              && from.text().includes("B로 갑니다"), "the box names the id and what it said");
    P.unmount();

    // The all-threads page draws no form of its own, so its 「인용해서 새 쓰레드로
    // 시작」 hands the quote to a pane that is not mounted yet and moves the
    // address to #/s/<session>. What the user arrives at is the form, open,
    // about that message -- so the handoff is what this measures, not the
    // button on a pane already standing.
    const handed = P.composeQuote({session: "s1", thread: "th-q", id: "m-2222bbbb",
                                   who: "s1", excerpt: "B로 갑니다"});
    assert.equal(handed, true, "the archive page's button hands the quote over");
    const hcalls = [];
    const hapi = async (p, opts = {}) => {
      hcalls.push([opts.method || "GET", p]);
      let doc = {thread: {...qt}};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...qt}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-q?")) doc = {thread: {...qt}, messages: qMsgs.slice()};
      return {ok: true, status: 200, json: async () => doc};
    };
    const hh = document.createElement("div");
    P.mount(hh, "s1", {api: hapi, storageKey: "hk"});
    await settle();
    const arrived = hh.querySelector(".th-about-from");
    assert.ok(arrived, "the form is open, about the message, as soon as the pane is mounted there");
    assert.ok(arrived.text().includes("m-2222bbbb") && arrived.text().includes("B로 갑니다"),
              "the chip that greets the arrival names the message and what it said");
    assert.deepEqual(hcalls.filter((c) => c[0] === "POST"), [],
                     "arriving posts nothing -- the user presses 시작");
    P.unmount();
  }

  /* paging (claunch-jfb6u): a long conversation is read a page at a time
     from its end and walked back, the list is drawn a page at a time, and
     what was read is kept in localStorage so the next visit draws at once. */
  {
    const long = [];
    for (let i = 1; i <= 80; i++) long.push({seq: i, author: i % 2 ? "user" : "agent", body: `m${i}`,
                                             at: "2026-11-01T00:00:00+00:00"});
    const lt = {id: "th-long", title: "Long", status: "open", opened_by: "user", last_seq: 80, last: long[79]};
    const lcalls = [];
    const listStore = {get: (k) => (store.has(k) ? store.get(k) : null), set: (k, v) => store.set(k, String(v)),
                       removeItem: (k) => store.delete(k)};
    const lapi = async (p, opts = {}) => {
      lcalls.push([opts.method || "GET", p]);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [lt], open: 1, agent_seq: 80};
      else if (p.startsWith("/api/threads/th-long?")) {
        const before = Number((/before=(\d+)/.exec(p) || [0, 0])[1]);
        const limit = Number((/limit=(\d+)/.exec(p) || [0, 30])[1]);
        const pool = before ? long.filter((m) => m.seq < before) : long;
        doc = {thread: lt, messages: pool.slice(-limit), has_older: pool.length > limit};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const lh = document.createElement("div");
    P.mount(lh, "s1", {api: lapi, storageKey: "lk"});
    await settle();
    // The first read is the last page, not the whole conversation.
    const first = lcalls.find((c) => c[1].startsWith("/api/threads/th-long?"));
    assert.match(first[1], /before=0&limit=30/, "the first read asks for the end, a page of it");
    assert.ok(!/after=0/.test(first[1]), "it is not the whole conversation from the start");
    assert.equal(lh.querySelectorAll(".th-msg").length, 30, "only the page is drawn, not all 80");
    assert.ok(lh.querySelector(".th-older"), "the bar above the list offers the page before it");
    const drawnFirst = lh.querySelectorAll(".th-msg")[0].querySelector(".th-msg-body").textContent;
    assert.equal(drawnFirst, "m51", "the page drawn is the newest 30");
    // Clicking it reads the page before the oldest held, and draws it above.
    lcalls.length = 0;
    lh.querySelector(".th-older").fire("click");
    await settle();
    assert.deepEqual(lcalls.filter((c) => c[1].startsWith("/api/threads/th-long?")).map((c) => c[1]),
                     ["/api/threads/th-long?before=51&limit=30&mark_read=1"], "the page before the top is read");
    assert.equal(lh.querySelectorAll(".th-msg").length, 60, "the older page is added, none is lost");
    assert.equal(lh.querySelectorAll(".th-msg")[0].querySelector(".th-msg-body").textContent, "m21",
                 "the older page sits above what was held (newest stays at the bottom)");
    // The kept copy is in localStorage: a reload draws it with no read at all.
    assert.ok(listStore.get("lk:convo") && listStore.get("lk:convo").includes("th-long"),
              "the conversation is kept past this page load");
    P.unmount();
    lcalls.length = 0;
    P.mount(lh, "s1", {api: lapi, storageKey: "lk"});
    assert.equal(lh.querySelectorAll(".th-msg").length, 60, "a remount draws the kept conversation at once");
    await settle();
    assert.ok(!lcalls.some((c) => /^\/api\/threads\/th-long\?before=0/.test(c[1])),
              "and does not read the page again from the end");
    P.unmount();
  }

  /* the list is drawn a page at a time (claunch-jfb6u): twenty rows first,
     the rest as the column is scrolled */
  {
    const many = [];
    for (let i = 0; i < 45; i++) {
      many.push({id: `th-n${i}`, title: `T${i}`, status: "open", opened_by: "user", last_seq: 0, last: null});
    }
    const napi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: many.slice(), open: 45, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-n")) doc = {thread: many[0], messages: []};
      return {ok: true, status: 200, json: async () => doc};
    };
    const nh = document.createElement("div");
    P.mount(nh, "s1", {api: napi, storageKey: "nk"});
    await settle();
    assert.equal(nh.querySelectorAll(".th-item").length, 20, "twenty rows first");
    const more = nh.querySelector(".th-more");
    assert.ok(more && more.textContent.includes("25"), "the rest are one button away, counted");
    more.fire("click");
    await settle();
    assert.equal(nh.querySelectorAll(".th-item").length, 40, "the next page is drawn");
    P.unmount();
  }

  /* the 「쓰레드 더 보기」 count is the live list's (claunch-8aw16.16 review):
     the page is drawn from `live`, so the rows left out of it are live's
     remainder. Counting the whole `threads` array added the folded closed
     threads to a button that cannot draw them. Fixture: 25 open + 1 closed
     with new posts (in the list) + 5 quiet closed (folded under it) -- 31
     rows, 26 live, 20 drawn, so the button says 6; counting all of them
     would say 11. */
  {
    const rows = [];
    for (let i = 0; i < 25; i++) {
      rows.push({id: `th-o${i}`, title: `O${i}`, status: "open", opened_by: "user", last_seq: 0, last: null});
    }
    rows.push({id: "th-cn", title: "C with posts", status: "closed", new_posts: 2,
               opened_by: "user", last_seq: 3, last: null});
    for (let i = 0; i < 5; i++) {
      rows.push({id: `th-c${i}`, title: `C${i}`, status: "closed", new_posts: 0,
                 opened_by: "user", last_seq: 0, last: null});
    }
    const capi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: rows.slice(), open: 26, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-")) doc = {thread: rows[0], messages: []};
      return {ok: true, status: 200, json: async () => doc};
    };
    const ch = document.createElement("div");
    P.mount(ch, "s1", {api: capi, storageKey: "ck"});
    await settle();
    // An earlier block may have left the folded section open; this block
    // counts the list's own rows, so it starts shut.
    if (ch.querySelectorAll(".th-closed-sec").length) {
      ch.querySelector(".th-closed-toggle").fire("click");
      await settle();
    }
    assert.equal(ch.querySelectorAll(".th-item").length, 20, "twenty live rows first");
    const more = ch.querySelector(".th-more");
    assert.ok(more && more.textContent.includes("6개"),
              "the button counts the live rows left (26 - 20), not the folded ones");
    assert.ok(!more.textContent.includes("11개"),
              "the five quiet closed threads are folded, so they are not in this count");
    more.fire("click");
    await settle();
    assert.equal(ch.querySelectorAll(".th-item").length, 26, "the rest of the live rows are drawn");
    P.unmount();
  }

  /* claunch-b4myo: a closed remote thread whose host never sent its seqs has
     new_posts null. Unknown is not zero -- folding it would hide posts nobody
     counted -- so it stays in the live list with a plain 「닫힘」, while a row
     with a known zero still waits under the toggle. The two rows differ only
     in that field, so the fold rule is what is measured. */
  {
    const rows = [
      {id: "th-u", title: "Unknown count", status: "closed", new_posts: null,
       opened_by: "agent", last_seq: 4, last: null},
      {id: "th-z", title: "Known zero", status: "closed", new_posts: 0,
       opened_by: "agent", last_seq: 2, last: null},
    ];
    const uapi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: rows.slice(), open: 0, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-")) doc = {thread: rows[0], messages: []};
      return {ok: true, status: 200, json: async () => doc};
    };
    const uh = document.createElement("div");
    P.mount(uh, "s1", {api: uapi, storageKey: "uk"});
    await settle();
    assert.deepEqual(uh.querySelectorAll(".th-item").map((i) => i.dataset.id), ["th-u"],
                     "a closed row whose count is unknown is not folded away");
    const uItem = uh.querySelectorAll(".th-item").find((i) => i.dataset.id === "th-u");
    const uChip = uItem.all().find((x) => x.classList.contains("th-chip"));
    assert.equal(uChip.textContent, "닫힘", "no count is drawn for an unknown one");
    assert.ok(uh.querySelector(".th-closed-toggle"), "the known-zero row still waits under the toggle");
    uh.querySelector(".th-closed-toggle").fire("click");
    await settle();
    assert.deepEqual(uh.querySelectorAll(".th-item").map((i) => i.dataset.id), ["th-u", "th-z"]);
    P.unmount();
  }

  /* claunch-98u4y: a remote guest thread opened from the session's own
     threads pane. The row is a pointer in this daemon's `remote_guests`, so
     the store has no row for it: a read that names no reader falls back to
     the person and answers `no thread`, and the pane sat at 「불러오는 중…」.
     The pane reads such a row as the guest session, which lets the route
     resolve the pointer and relay to the host -- and every other row keeps
     reading as the person. */
  {
    const remoteRow = {id: "th-rg", session: "s9", title: "invited", status: "open",
                       last_seq: 2, remote: "pcA", favorite: false,
                       guest: {remote: true, unread: null, owner_unread: null},
                       guests: [], last: {author: "agent", body: "hello"}};
    const ownRow = {id: "th-own", session: "s1", title: "mine", status: "open",
                    last_seq: 1, favorite: false, guests: [],
                    last: {author: "agent", body: "note"}};
    const reads = [];
    const gapi = async (p) => {
      reads.push(p);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) {
        doc = {session: "s1", threads: [ownRow], guest_threads: [remoteRow], open: 2, agent_seq: 0};
      } else if (p.startsWith("/api/threads/th-own?")) {
        doc = {thread: ownRow, messages: [{seq: 1, author: "agent", body: "note",
                                           at: "2026-12-08T00:00:00+00:00"}]};
      } else if (p.startsWith("/api/threads/th-rg?")) {
        // The route resolves `reader=<session>` into the remote pointer and
        // relays; without it the store answers `no thread`.
        if (!/[?&]reader=.s1&?/.test(p) && !/[?&]reader=s1(&|$)/.test(p)) {
          return {ok: false, status: 404, json: async () => ({error: "no thread 'th-rg'"})};
        }
        doc = {thread: remoteRow, messages: [{seq: 2, author: "agent", body: "hello",
                                              at: "2026-12-08T00:00:01+00:00"}]};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const gh = document.createElement("div");
    P.mount(gh, "s1", {api: gapi, storageKey: "gk"});
    await settle();
    // the pane opens the session's own thread first; nothing of the remote
    // guest row is drawn in its conversation
    assert.ok(reads.some((p) => p.startsWith("/api/threads/th-own?")), "the own thread is read");
    assert.ok(reads.every((p) => !p.includes("reader=")),
              "the session's own threads read as the person");
    // open the guest row: this is the read that used to 404
    const items = gh.querySelectorAll(".th-item");
    const guest = items.find((i) => i.dataset.id === "th-rg");
    assert.ok(guest, "the invited thread is listed");
    guest.fire("click");
    await settle();
    const rgReads = reads.filter((p) => p.startsWith("/api/threads/th-rg?"));
    assert.ok(rgReads.length, "opening the guest row reads it");
    assert.ok(rgReads.every((p) => /[?&]reader=s1(&|$)/.test(p)),
              `a remote guest row is read as the guest session (got ${JSON.stringify(rgReads)})`);
    assert.ok(!gh.querySelector(".th-convo-loading"), "the conversation is drawn, not left loading");
    const drawn = gh.querySelectorAll(".th-msg").map((m) => [m.className, m.textContent]);
    assert.ok(gh.querySelector(".th-convo-title") &&
              gh.querySelector(".th-convo-title").textContent === "invited",
              `the guest thread's conversation is on screen (drew ${JSON.stringify(drawn)})`);
    P.unmount();
  }

  /* claunch-b4myo, the screen the issue names: a remote (another daemon's)
     closed thread drawn in the guest section. The row carries the host's count
     now, so its chip says how many arrived after the close; a host that sent
     no seqs leaves the count unknown and the chip draws no number. */
  {
    const remoteRow = (id, extra) => ({
      id, session: "s9", title: `remote ${id}`, status: "closed", last_seq: 5,
      guests: [{session: "s1", invited_by: "user"}],
      guest: {invited_by: "user", unread: 0, owner_unread: 0},
      remote: "pcA", favorite: false, last: {author: "user", body: "new"},
      ...extra,
    });
    const rows = [remoteRow("th-r1", {new_posts: 2}), remoteRow("th-r2", {new_posts: null})];
    const rapi = async (p) => {
      let doc = {};
      if (p.startsWith("/api/threads?session=")) {
        doc = {session: "s1", threads: [], guest_threads: rows.slice(), open: 0, agent_seq: 0};
      } else if (p.startsWith("/api/threads/th-")) {
        const t = rows.find((r) => p.startsWith(`/api/threads/${r.id}?`)) || rows[0];
        doc = {thread: t, messages: []};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const rh = document.createElement("div");
    P.mount(rh, "s1", {api: rapi, storageKey: "rk"});
    await settle();
    const items = rh.querySelectorAll(".th-item");
    const chips = (id) => items.find((i) => i.dataset.id === id).all()
      .filter((x) => x.classList.contains("th-chip") && !x.classList.contains("th-chip-owner"));
    assert.equal(chips("th-r1")[0].textContent, "닫힘 · 새 글 2",
                 "a remote closed thread says how many came after the close");
    assert.equal(chips("th-r2")[0].textContent, "닫힘", "an unknown count draws no number");
    P.unmount();
  }

  /* ask cards (claunch-6djkn): the left column's ask tab lists the session's
     unanswered asks, and a card's click shows its thread and lands on the ask
     message -- reading the pages above the first one when the ask is older
     than what the conversation opens with. */
  {
    const many = [];
    for (let i = 1; i <= 40; i++) {
      many.push({seq: i, author: "agent", body: `m${i}`, at: "2026-10-13T00:00:00+00:00"});
    }
    many[1] = {seq: 2, author: "agent", kind: "ask", body: "old question",
               at: "2026-10-13T00:00:00+00:00", id: "m-00000002",
               data: {type: "approve", choices: [], answer: null}};
    many[39] = {seq: 40, author: "agent", kind: "ask", body: "new question",
                at: "2026-10-13T00:00:01+00:00", id: "m-00000040",
                data: {type: "text", choices: [], answer: null}};
    const askDoc = [
      {thread: "th-a", title: "Ship it", status: "open", seq: 2, id: "m-00000002",
       at: "2026-10-13T00:00:00+00:00", type: "approve", gate: null, text: "old question"},
      {thread: "th-a", title: "Ship it", status: "open", seq: 40, id: "m-00000040",
       at: "2026-10-13T00:00:01+00:00", type: "text", gate: null, text: "new question"},
      // A choice card carries its own options (claunch-6djkn.2): the store's
      // list hands them over, so the card can answer without a read.
      {thread: "th-a", title: "Ship it", status: "open", seq: 41, id: "m-00000041",
       at: "2026-10-13T00:00:02+00:00", type: "choice", gate: null, choices: ["A", "B"],
       text: "pick one"},
      // A gate's options come from the run and are not on this list; the card
      // offers the jump to the message that carries them.
      {thread: "th-a", title: "Ship it", status: "open", seq: 42, id: "m-00000042",
       at: "2026-10-13T00:00:03+00:00", type: "approve",
       gate: {kind: "approve", scope: "s7443@main", child: null}, text: "gate question"},
    ];
    const posts = [];
    const gets = [];
    const aapi = async (p, opts = {}) => {
      if (opts && opts.method === "POST") posts.push([p, opts.body ? JSON.parse(opts.body) : null]);
      else gets.push(p);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) {
        doc = {session: "s1", open: 1, agent_seq: 40, guest_threads: [], asks: askDoc.slice(),
               threads: [{id: "th-a", title: "Ship it", status: "open", opened_by: "user",
                          last_seq: 40, last: {author: "agent", body: "m40"}}]};
      } else if (p.startsWith("/api/threads/th-a?")) {
        const before = (/before=(\d+)/.exec(p) || [])[1];
        const limit = Number((/limit=(\d+)/.exec(p) || [0, PAGE])[1]);
        const at = Number(before || 0);
        const older = at ? many.filter((m) => m.seq < at) : many;
        doc = {thread: {id: "th-a", title: "Ship it", status: "open", session: "s1"},
               messages: older.slice(-limit), has_older: older.length > limit};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const ah = document.createElement("div");
    P.mount(ah, "s1", {api: aapi, storageKey: "ak"});
    await settle();
    const tabs = ah.querySelectorAll(".th-side-tab");
    assert.equal(tabs.length, 2, "the ask tab is offered beside the thread list");
    assert.ok(/답변 대기 4/.test(tabs[1].textContent), "and carries the count the bound counts");
    assert.equal(ah.querySelectorAll(".th-askitem").length, 0, "the ask cards are not drawn yet");
    tabs[1].fire("click");
    await settle();
    const cards = ah.querySelectorAll(".th-askitem");
    assert.equal(cards.length, 4);
    assert.equal(cards[0].dataset.thread, "th-a");
    assert.equal(cards[0].querySelector(".th-askitem-thread").textContent, "Ship it",
                 "the card names the thread it belongs to");
    assert.equal(cards[0].querySelector(".th-askitem-type").textContent, "승인 요청");
    assert.equal(cards[0].querySelector(".th-askitem-body").textContent, "old question");
    assert.equal(cards[0].dataset.seq, "2");

    /* The card carries the buttons its message bubble has (claunch-6djkn.2):
       the ask is answered where it is read. */
    assert.deepStrictEqual(cards[0].querySelectorAll(".th-ask-btn").map((b) => b.textContent),
                           ["승인", "거절"], "an approve card offers both answers");
    assert.ok(cards[0].querySelector(".th-ask-withdraw"), "and the way to call the ask off");
    assert.ok(cards[1].querySelector(".th-ask-note"), "a text card has its box");
    assert.deepStrictEqual(cards[1].querySelectorAll(".th-ask-btn").map((b) => b.textContent),
                           ["답변 전송"], "and one send button");
    const choiceBtns = cards[2].querySelectorAll(".th-ask-btn");
    assert.deepStrictEqual(choiceBtns.map((b) => b.textContent), ["A", "B"],
                           "a choice card offers the ask's own choices");
    choiceBtns[1].fire("click");
    await settle();
    await settle();
    assert.deepStrictEqual(posts[0], ["/api/threads/th-a/asks/41/answer", {decision: "B"}],
                           "the card's choice is posted to the answer route");
    // A gate's options belong to the run: the card points at the message.
    assert.equal(cards[3].querySelectorAll(".th-ask-btn").length, 0,
                 "a gate card draws no answer button of its own");
    assert.ok(cards[3].querySelector(".th-askitem-go"), "it offers the jump to the card instead");

    // A press inside the card's own controls answers the ask; it must not
    // reach the card's jump handler (claunch-6djkn.2 rework). The card's press
    // is a click on the list item, so without stopPropagation the text box is
    // replaced by a re-render before a character can be typed.
    const noteBox = cards[1].querySelector(".th-ask-note");
    gets.length = 0;
    bubbleFire(noteBox);
    await settle();
    assert.deepStrictEqual(gets, [],
                           "a click in the card's controls does not jump to the thread");

    cards[0].fire("click");            // an ask older than the first page read
    await settle();
    await settle();
    const hit = ah.querySelectorAll(".th-msg").find((m) => m.dataset.seq === "2");
    assert.ok(hit, "the ask bubble is on screen after the older pages were read");
    assert.ok(hit.classList.contains("th-jump-hit"), "and is marked as the landing");
    assert.ok(ah.querySelectorAll(".th-askitem")[0].classList.contains("on"),
              "the card it came from is the active one");
    P.unmount();

    /* A per-message link lands on the message (claunch-8aw16.8): the
       All-threads page opens `#/s/<session>?pane=threads&item=<th>&mid=<m>`,
       app.js hands the message down to focus(), and the pane reads the pages
       above until that message is drawn and marks it -- the ask card's walk,
       reached by an id instead of a card.  The row is found by its seq: this
       harness's element stub keeps `setAttribute` in `attrs`, not in
       `dataset`, so `data-mid` is not on `dataset` here. */
    const lh = document.createElement("div");
    P.mount(lh, "s1", {api: aapi, storageKey: "lk"});
    await settle();
    P.focus("s1", "th-a", "m-00000002");
    for (let i = 0; i < 8; i++) await settle();
    const landed = lh.querySelectorAll(".th-msg").find((m) => m.dataset.seq === "2");
    assert.ok(landed, "the pages above are read until the linked message is drawn");
    assert.ok(landed.classList.contains("th-jump-hit"), "and it is marked as the landing");
    P.unmount();
  }

  /* A press on a 답변 대기 card (claunch-5pyem.1): while the answer is out only
     the pressed button reads 「전송 중…」 and the others are disabled under their
     names; a failed answer restores the buttons, keeps the note box's text,
     and says why on the card. The answer is held until the test releases it. */
  {
    let failAnswer = true;
    let releaseAnswer = null;
    const cardAsks = [{thread: "th-c", title: "Card", status: "open", seq: 5, id: "m-00000005",
                       at: "2026-10-13T00:00:05+00:00", type: "approve", gate: null, text: "approve?"}];
    const capi = async (p, opts = {}) => {
      if (opts && opts.method === "POST") {
        await new Promise((r) => { releaseAnswer = r; });
        if (failAnswer) return {ok: false, status: 500, json: async () => ({error: "answer refused"})};
        return {ok: true, status: 200, json: async () => ({})};
      }
      let doc = {};
      if (p.startsWith("/api/threads?session=")) {
        doc = {session: "s1", open: 1, agent_seq: 5, guest_threads: [], asks: cardAsks.slice(),
               threads: [{id: "th-c", title: "Card", status: "open", opened_by: "user",
                          last_seq: 5, last: {author: "agent", body: "m5"}}]};
      } else if (p.startsWith("/api/threads/th-c?")) {
        doc = {thread: {id: "th-c", title: "Card", status: "open", session: "s1"}, messages: []};
      }
      return {ok: true, status: 200, json: async () => doc};
    };
    const ch = document.createElement("div");
    P.mount(ch, "s1", {api: capi, storageKey: "ck"});
    await settle();
    ch.querySelectorAll(".th-side-tab")[1].fire("click");
    await settle();
    const card = ch.querySelector(".th-askitem");
    assert.ok(card, "the card is drawn in the 답변 대기 list");
    card.querySelector(".th-ask-note").value = "덧붙일 말";
    card.querySelector(".th-ask-note").fire("input");
    card.querySelectorAll(".th-ask-btn")[0].fire("click");
    await settle();
    const sending = ch.querySelector(".th-askitem").querySelectorAll(".th-ask-btn");
    assert.deepEqual(sending.map((b) => [b.textContent, b.disabled]), [["전송 중…", true], ["거절", true]],
                     "the card shows the pressed button as sending and disables the other");
    releaseAnswer();
    releaseAnswer = null;
    await settle();
    const failed = ch.querySelector(".th-askitem");
    assert.ok(failed, "the card stays after a failed answer");
    assert.deepEqual(failed.querySelectorAll(".th-ask-btn").map((b) => [b.textContent, b.disabled]),
                     [["승인", false], ["거절", false]], "a failed answer restores both buttons");
    assert.ok(failed.text().includes("answer refused"), "the reason is on the card");
    assert.equal(failed.querySelector(".th-ask-note").value, "덧붙일 말",
                 "the note box keeps what was typed after a failed answer");
    P.unmount();
  }

  /* A press on a bubble ask that fails (claunch-5pyem.1 rework): the bubble
     says why under its buttons, the buttons come back under their own names,
     and the note typed before the press is still in the box. */
  {
    let failBubble = true;
    let releaseBubble = null;
    const bT = {id: "th-b", session: "s1", title: "Bubble", status: "open", last_seq: 3,
                last: {author: "agent", body: "go?"}};
    const bMsgs = () => [
      {seq: 1, author: "user", body: "hi", at: "2026-10-21T00:00:00+00:00"},
      {seq: 3, author: "agent", kind: "ask", body: "go?", at: "2026-10-21T00:00:01+00:00",
       data: {type: "approve", choices: [], answer: null}},
    ];
    const bapi = async (p, opts = {}) => {
      if (opts && opts.method === "POST") {
        await new Promise((r) => { releaseBubble = r; });
        if (failBubble) return {ok: false, status: 500, json: async () => ({error: "bubble refused"})};
        return {ok: true, status: 200, json: async () => ({})};
      }
      let doc = {};
      if (p.startsWith("/api/threads?session=")) doc = {session: "s1", threads: [{...bT}], open: 1, agent_seq: 0};
      else if (p.startsWith("/api/threads/th-b?")) doc = {thread: {...bT}, messages: bMsgs()};
      return {ok: true, status: 200, json: async () => doc};
    };
    const bh = document.createElement("div");
    P.mount(bh, "s1", {api: bapi, storageKey: "bk"});
    await settle();
    const bub = bh.querySelector(".th-ask");
    assert.ok(bub, "the bubble ask renders");
    bub.querySelector(".th-ask-note").value = "keep me";
    bub.querySelector(".th-ask-note").fire("input");
    bub.querySelectorAll(".th-ask-btn")[0].fire("click");
    await settle();
    assert.ok(bh.querySelector(".th-ask-btn-pressed"), "the bubble marks the pressed button");
    assert.deepEqual(bh.querySelectorAll(".th-ask-btn").map((b) => [b.textContent, b.disabled]),
                     [["전송 중…", true], ["거절", true]], "the bubble shows only the pressed button as sending");
    releaseBubble();
    releaseBubble = null;
    await settle();
    assert.ok(bh.querySelector(".th-ask-error") && bh.querySelector(".th-ask-error").text().includes("bubble refused"),
              "the bubble says why the answer failed, under its buttons");
    assert.deepEqual(bh.querySelectorAll(".th-ask-btn").map((b) => [b.textContent, b.disabled]),
                     [["승인", false], ["거절", false]], "a failed bubble answer restores the buttons");
    assert.equal(bh.querySelector(".th-ask-note").value, "keep me",
                 "the bubble keeps the note after a failed answer");
    P.unmount();
  }

  /* 답장·인용 on an ask card (claunch-xo3bu): the user asked that the ask
     card take the same two actions a plain message bubble carries. The ask's
     own bubble draws the strip in its meta line -- 답장 and 인용해서 새 쓰레드로
     시작 -- and the ask tab's card offers both too: each jumps to the bubble
     first (the card may be on a page the first read did not bring) and then
     sets what the next step is about. Nothing new is posted. */
  {
    const at = {id: "th-ask", session: "s1", title: "진행?", status: "open", last_seq: 2,
                last: {author: "agent", body: "이대로 갈까요?"}};
    const aMsgs = () => [
      {seq: 1, id: "m-00000001", author: "user", body: "준비됐습니다", at: "2026-10-21T00:00:00+00:00"},
      {seq: 2, id: "m-00000002", author: "agent", kind: "ask", body: "이대로 갈까요?",
       at: "2026-10-21T00:00:01+00:00",
       data: {type: "approve", choices: [], answer: null}},
    ];
    const aCalls = [];
    const aapi = async (p, opts = {}) => {
      aCalls.push([opts.method || "GET", p, opts.body ? JSON.parse(opts.body) : undefined]);
      let doc = {};
      if (p.startsWith("/api/threads?session=")) {
        doc = {session: "s1", threads: [{...at}], open: 1, agent_seq: 0, guest_threads: [],
               asks: [{thread: "th-ask", title: "진행?", status: "open", seq: 2, id: "m-00000002",
                       at: "2026-10-21T00:00:01+00:00", type: "approve", gate: null, text: "이대로 갈까요?"}]};
      } else if (p.startsWith("/api/threads/th-ask?")) doc = {thread: {...at}, messages: aMsgs()};
      else if (p.startsWith("/api/threads/forkable")) doc = {session: "s1", ok: false, why: "이 세션은 포크할 수 없습니다."};
      else if (p === "/api/threads") doc = {thread: {id: "th-new", session: "s1", title: "새 주제"}};
      return {ok: true, status: 200, json: async () => doc};
    };
    const host = document.createElement("div");
    P.mount(host, "s1", {api: aapi, storageKey: "xk"});
    await settle();
    const bubble = host.querySelector(".th-ask");
    assert.ok(bubble, "the ask bubble renders");
    const strip = bubble.querySelector(".th-reply-actions");
    assert.ok(strip, "the ask bubble carries the same reply strip a plain bubble has");
    assert.deepEqual(strip.querySelectorAll(".th-act").map((b) => b.textContent),
                     ["답장", "인용해서 새 쓰레드로 시작"],
                     "both actions stand on it, in the words the pane already uses");
    // 답장 on the bubble puts the ask's own id in the composer's chip
    strip.querySelectorAll(".th-act")[0].fire("click");
    await settle();
    const chip = host.querySelector(".th-reply-chip");
    assert.ok(chip, "답장 on the ask sets the reply target");
    assert.ok(chip.text().includes("m-00000002"), "the chip carries the ask message's id");
    // ... and the send posts it as reply_to, through the route a plain reply uses
    host.querySelector(".th-text").value = "그렇게 합시다";
    host.querySelector(".th-text").fire("input");
    host.querySelector(".th-send").fire("click");
    await settle();
    const sent = aCalls.find((c) => c[0] === "POST" && c[1].endsWith("/messages"));
    assert.deepEqual(sent && sent[2], {text: "그렇게 합시다", reply_to: "m-00000002"},
                     "the reply answers the ask message by its id");
    // 인용 on the bubble opens the new-thread form about the ask
    aCalls.length = 0;
    // (the harness's selector stub handles two-part selectors; scope the
    // lookup to the ask bubble rather than through a three-part path)
    bubble.querySelectorAll(".th-reply-actions .th-act-quote")[0].fire("click");
    await settle();
    const about = host.querySelector(".th-about-from");
    assert.ok(about, "인용 on the ask opens the form with the origin chip");
    assert.ok(about.text().includes("m-00000002") && about.text().includes("이대로 갈까요?"),
              "the chip names the ask message and its question");
    assert.deepEqual(aCalls.filter((c) => c[0] === "POST"), [],
                     "opening the form posts nothing -- 시작 is what writes the thread");
    host.querySelector(".th-newform .th-send").fire("click");
    await settle();
    const made = aCalls.find((c) => c[0] === "POST" && c[1] === "/api/threads");
    assert.deepEqual(made && made[2].from, {thread: "th-ask", message: "m-00000002"},
                     "시작 sends the ask message as the thread's origin");

    // The ask tab's card carries the same two actions, and each lands on the
    // bubble first (the card's own jump) and then sets what the next step is.
    aCalls.length = 0;
    host.querySelectorAll(".th-side-tab")[1].fire("click");
    await settle();
    const card = host.querySelector(".th-askitem");
    assert.ok(card, "the ask card is drawn");
    const cardActs = card.querySelectorAll(".th-askitem-reply .th-askitem-reply-btn");
    assert.deepEqual(cardActs.map((b) => b.textContent), ["답장", "인용해서 새 쓰레드로 시작"],
                     "the ask card offers 답장 and 인용");
    cardActs[0].fire("click");
    for (let i = 0; i < 6; i++) await settle();
    const landed = host.querySelectorAll(".th-msg").find((m) => m.dataset.seq === "2");
    assert.ok(landed && landed.classList.contains("th-jump-hit"),
              "the card's 답장 lands on the ask's bubble (marked as the landing)");
    assert.ok(host.querySelector(".th-reply-chip").text().includes("m-00000002"),
              "the target is the ask message the card named");
    // the card's 인용 opens the form about the same message
    host.querySelectorAll(".th-side-tab")[1].fire("click");
    await settle();
    host.querySelectorAll(".th-askitem-reply .th-askitem-quote-btn")[0].fire("click");
    for (let i = 0; i < 6; i++) await settle();
    const cardQuote = host.querySelector(".th-about-from");
    assert.ok(cardQuote, "the card's 인용 opens the new-thread form");
    assert.ok(cardQuote.text().includes("m-00000002"), "about the ask message the card named");
    P.unmount();
  }

  /* wiring */
  assert.ok(html.includes('id="term-threadsbtn"'));
  assert.ok(html.indexOf('src="static/threads-pane.js"') > 0
            && html.indexOf('src="static/threads-pane.js"') < html.indexOf('src="static/app.js"'));
  // The threads pane is placed by the conversation pane (talk-pane.js,
  // claunch-78dpm): openSplit mounts TalkPane for threads, qa and both.
  assert.ok(/isTalkPane\(kind\)[\s\S]{0,200}TalkPane\?\.mount/.test(app), "openSplit mounts the pane");
  assert.ok(app.includes('if (isTalkPane(kind)) globalThis.TalkPane?.unmount();'));
  // Through the header's pane table (claunch-1ltfz.2).
  assert.ok(app.includes('$("term-threadsbtn").addEventListener("click", () => openHeaderPane("term-threadsbtn", currentName));'));
  assert.ok(app.includes('"term-threadsbtn": "threads"'));
  assert.equal(app.split("refreshThreadsRail(),").length - 1, 2, "boot and the poll both read the rail");
  // The remote-shadow view's thread panel (claunch-zh0l8).
  assert.ok(html.includes('id="shadow-threads-toggle"') && html.includes('id="shadow-threads"'));
  assert.ok(/ThreadsPane\?\.mount\(box, shadowOpen\.name, \{[\s\S]{0,120}remote: \{ machine: shadowOpen\.machine \}/.test(app),
            "the shadow view mounts the pane in its remote mode");
  assert.ok(!/innerHTML/.test(src), "threads-pane.js never assigns HTML");
  console.log("threads pane checks passed");
})().catch((e) => { console.error(e); process.exitCode = 1; });
