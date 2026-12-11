/* A focused <select> in the guests row keeps its focus through a poll, in a
   real browser (claunch-w5i49). The real index.html, the real
   threads-pane.js and the real stylesheet; only the daemon is a fixture.

   Why a browser and not the fake DOM: a browser drops the focus the moment a
   node leaves the document, and the fake DOM has no focus loss at all. A
   redraw that detaches the row and re-inserts it therefore looks correct
   there and loses the focus here. That is exactly the defect this file
   exists for (review, claunch-w5i49): the row was held as "the same node"
   and still went through a remove/insert pair on every poll.

   What has to hold:
     1. with the role editor's <select> focused, a poll that brings a new
        message keeps document.activeElement on that same select node;
     2. the new message draws -- holding the row must not freeze the panel;
     3. the row is never taken out of the document during that poll
        (a MutationObserver sees no removal of it), because the focus would
        not survive one;
     4. the head still sits directly above the row, so holding it did not
        move it out of place.
*/
const assert = require("node:assert/strict");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { chromium } = require("playwright");
const { safeListen } = require("./safe_listen.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const TYPES = { ".js": "application/javascript", ".css": "text/css", ".html": "text/html" };

const state = { lastSeq: 3, extra: null };

const PRESETS = [
  { id: "reviewer", label: "리뷰·조언", text: "Review only; {owner} does the work." },
  { id: "investigator", label: "조사·측정", text: "Investigate for {owner}." },
  { id: "collaborator", label: "협업(직접 작업)", text: "Work in your own worktree, never in {owner}'s checkout." },
  { id: "custom", label: "직접 입력", text: "" }];

function thread() {
  return {
    id: "th-focus1", title: "포커스 확인", status: "open", session: "s1",
    links: [{kind: "qa", id: "qa-abc12345", label: "QA 질문"}],
    last_seq: state.lastSeq, agent_read: state.lastSeq, user_read: state.lastSeq,
    user_unread: 0, agent_unread: 0, typed_seq: state.lastSeq, typed_skipped_to: null,
    guests: [{ session: "s2", invited_by: "user", invited_at: "2026-12-11T10:00:00+00:00",
               brief: "", preset: "reviewer", role: "리뷰어" }],
    created_at: "2026-12-11T10:00:00+00:00", updated_at: "2026-12-11T10:05:00+00:00",
  };
}

function convo() {
  const at = (n) => `2026-12-11T10:0${n}:00+00:00`;
  const seqs = [1, 2, 3];
  if (state.extra) seqs.push(state.extra);
  return {
    thread: thread(),
    messages: seqs.map((seq) => ({
      seq, id: `m-${seq}`, thread: "th-focus1", kind: "message", images: [],
      author: seq % 2 ? "user" : "agent", body: seq === state.extra ? "NEWMSG" : `메시지 ${seq}`, at: at(seq),
    })),
    more: false, has_older: false,
  };
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/threads") {
      return res.end(JSON.stringify({ open: 1, total: 1, threads: [thread()], guest_threads: [], carry_max: 10 }));
    }
    if (url.pathname === "/api/threads/guest-presets") {
      return res.end(JSON.stringify({ presets: PRESETS, default: "reviewer" }));
    }
    if (url.pathname === "/api/threads/th-focus1") return res.end(JSON.stringify(convo()));
    return res.end("{}");
  }
  const rel = url.pathname === "/" ? "index.html" : url.pathname.replace(/^\/static\//, "");
  const file = path.join(root, rel);
  try {
    const data = fs.readFileSync(file);
    res.setHeader("Content-Type", TYPES[path.extname(file)] || "application/octet-stream");
    res.end(data);
  } catch { res.statusCode = 404; res.end(); }
});

/* Open the invite box, wait for the presets, focus its <select>, and count
   the row's removals while a poll brings one more message. */
async function focusSelectAndPoll(page) {
  return page.evaluate(async () => {
    const until = async (what, fn, ms = 5000) => {
      const end = Date.now() + ms;
      while (!fn()) {
        if (Date.now() > end) {
          throw new Error(`timed out waiting for ${what}: ` + document.querySelector("#probe-host")?.textContent?.slice(0, 200));
        }
        await new Promise((ok) => setTimeout(ok, 20));
      }
    };
    const host = document.querySelector("#probe-host");
    await until("the invite button", () => host.querySelector(".th-invite"));
    host.querySelector(".th-invite").click();
    await until("the invite box's role select", () => host.querySelector(".th-brief-preset"));
    // The node is queried fresh each time: the presets' arrival triggers one
    // more render, so a reference taken before it lands can be detached.
    await until("the presets to land in the select", () => {
      const a = host.querySelector(".th-brief-preset");
      return !!a && !a.disabled && a.options.length > 1;
    });
    const sel = host.querySelector(".th-brief-preset");
    sel.focus();
    const focusedBefore = document.activeElement === sel;

    // Watch the row: a removal of it (or of the select inside it) while the
    // focus is on the select is what the fix must prevent.
    const row = host.querySelector(".th-guests");
    let removed = 0;
    const obs = new MutationObserver((records) => {
      for (const r of records) {
        for (const n of r.removedNodes) {
          if (n === row || (n.nodeType === 1 && n.contains(sel))) removed += 1;
        }
      }
    });
    obs.observe(host, { childList: true, subtree: true });

    // The next poll brings a message (the daemon's list answer moves).
    const marker = document.querySelector("#probe-host .th-messages");
    const before = marker ? marker.children.length : 0;
    window.__pollNow();
    await until("the polled message", () => {
      const list = document.querySelector("#probe-host .th-messages");
      return !!list && list.children.length > before;
    });
    obs.disconnect();

    const active = document.activeElement;
    const sameSelect = active === sel;
    const rowNow = document.querySelector("#probe-host .th-guests");
    const column = rowNow && rowNow.parentNode;
    const kids = column ? Array.from(column.children) : [];
    const head = column ? column.querySelector(".th-convo-head") : null;
    const linksBox = column ? column.querySelector(".th-links") : null;
    const list = column ? column.querySelector(".th-messages") : null;
    return {
      // The links stay above the list while the row is held (review,
      // claunch-w5i49: appending the kept list first put them under it).
      linksAboveList: !!linksBox && !!list && kids.indexOf(linksBox) < kids.indexOf(list),
      order: kids.map((c) => c.className),
      focusedBefore,
      sameSelect,
      activeTag: active && active.tagName,
      activeClass: active && active.className,
      rowDetached: rowNow !== row,
      removed,
      headRightAbove: !!head && kids.indexOf(head) + 1 === kids.indexOf(rowNow),
      newMsg: !!document.querySelector("#probe-host .th-messages")
        && document.querySelector("#probe-host .th-messages").textContent.includes("NEWMSG"),
    };
  });
}

(async () => {
  const port = await safeListen(server);
  const browser = budgeted(await chromium.launch());
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${port}/`);
    await page.waitForFunction(() => !!globalThis.TalkPane && !!globalThis.ThreadsPane,
      null, { timeout: HARNESS_TIMEOUT });

    await page.evaluate(async () => {
      document.getElementById("probe-host")?.remove();
      const host = document.createElement("div");
      host.id = "probe-host";
      host.style.cssText = "position:fixed;top:0;left:0;width:900px;height:700px;background:#0d1117;z-index:99999;";
      document.body.append(host);
      globalThis.TalkPane.mount(host, "s1", { mode: "threads", api: (p, o) => fetch(p, o) });
      const until = Date.now() + 5000;
      while (!host.querySelector(".th-messages .th-msg") && Date.now() < until) {
        await new Promise((ok) => setTimeout(ok, 20));
      }
    });

    // Run the pane's own read on demand (`ThreadsPane.refresh` is the
    // mounted pane's reload) instead of waiting three seconds for its poll.
    await page.evaluate(() => {
      window.__pollNow = () => globalThis.ThreadsPane.refresh();
    });

    state.lastSeq = 4;
    state.extra = 4;
    const r = await focusSelectAndPoll(page);

    assert.equal(r.focusedBefore, true, "the select could be focused before the poll");
    assert.equal(r.newMsg, true, "the poll brought its message onto the screen");
    assert.equal(r.sameSelect, true,
      `the focused select keeps the focus through a poll (active was ${r.activeTag}.${r.activeClass})`);
    assert.equal(r.rowDetached, false, "the row is the same node after the poll");
    assert.equal(r.removed, 0, "the row was never taken out of the document");
    assert.equal(r.headRightAbove, true, "the head still sits directly above the row");
    assert.equal(r.linksAboveList, true,
      `the thread's links stay above the message list while the row is held: ${r.order.join(", ")}`);

    assert.deepEqual(errors, [], "the page raised no errors");
    console.log("threads guest focus checks passed");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
