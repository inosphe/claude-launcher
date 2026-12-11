/* The delivery cursors of a thread, drawn between its messages in a real
   browser (claunch-lzqdw.1). The real index.html, the real threads-pane.js and
   the real stylesheet; only the daemon is a fixture.

   The store keeps one position per session: `typed_seq`, how far messages
   were typed into it, and `typed_skipped_to`, the newest message the carry
   window left out when it was last typed. The thread's answer carries both
   for the owner and for each guest. The pane draws a marker per session, not
   a state per message.

   What has to hold:
     1. a session's marker sits under the newest message at or before its
        `typed_seq`, and nothing else on that message is a marker of it;
     2. a session whose cursor passed over a skipped stretch gets a second,
        amber marker under the newest message at or before `typed_skipped_to`
        that says it was skipped, so the cursor alone is not read as delivered;
     3. a session with no recorded cursor (`typed_seq` null, a thread from
        before the column) draws no marker;
     4. the markers sit in the gap between a message and the next one: below
        its row, above the next, and they are not rows of the list (the list
        holds exactly one row per message);
     5. a changed cursor moves the marker: drawn again with a later cursor, the
        session's marker is under the later message and no longer under the
        earlier one;
     6. the "skipped" marker's tooltip quotes the carry window the daemon
        states (`carry_max` in the list answer, claunch-lzqdw.1.1): ten when
        the daemon says ten, seven when it says seven, and no number at all
        from a daemon that says nothing -- the pane keeps no copy of it.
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

const state = { s2typed: 4, carryMax: 10 };

function thread() {
  return {
    id: "th-cursor1", title: "전달 위치 확인", status: "open", session: "s1", links: [],
    last_seq: 6, agent_read: 6, user_read: 6, user_unread: 0, agent_unread: 0,
    typed_seq: 6, typed_skipped_to: null,
    guests: [
      { session: "s2", invited_by: "s1", invited_at: "2026-12-11T10:00:00+00:00",
        typed_seq: state.s2typed, typed_skipped_to: 2, brief: "", preset: "reviewer", role: "리뷰어" },
      { session: "s3", invited_by: "s1", invited_at: "2026-12-11T10:00:00+00:00",
        typed_seq: 5, typed_skipped_to: null, brief: "", preset: "reviewer", role: "리뷰어" },
      { session: "s4", invited_by: "s1", invited_at: "2026-12-11T10:00:00+00:00",
        typed_seq: null, typed_skipped_to: null, brief: "", preset: "reviewer", role: "리뷰어" },
    ],
    created_at: "2026-12-11T10:00:00+00:00", updated_at: "2026-12-11T10:05:00+00:00",
  };
}

function convo() {
  const at = (n) => `2026-12-11T10:0${n}:00+00:00`;
  return {
    thread: thread(),
    messages: [1, 2, 3, 4, 5, 6].map((seq) => ({
      seq, id: `m-${seq}`, thread: "th-cursor1", kind: "message", images: [],
      author: seq % 2 ? "user" : "agent", body: `메시지 ${seq}`, at: at(seq),
    })),
    more: false, has_older: false,
  };
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (url.pathname === "/api/threads") {
      const answer = { open: 1, total: 1, threads: [thread()], guest_threads: [] };
      // an older daemon states no carry window: the field is absent then
      if (state.carryMax !== null) answer.carry_max = state.carryMax;
      return res.end(JSON.stringify(answer));
    }
    if (url.pathname === "/api/threads/th-cursor1") return res.end(JSON.stringify(convo()));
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

/* Mount the real threads pane and read back where the markers sit. */
async function mountAndRead(page) {
  return page.evaluate(async () => {
    document.getElementById("probe-host")?.remove();
    const host = document.createElement("div");
    host.id = "probe-host";
    host.style.cssText = "position:fixed;top:0;left:0;width:900px;height:700px;background:#0d1117;z-index:99999;";
    document.body.append(host);
    globalThis.TalkPane.mount(host, "s1", { mode: "threads", api: (p, o) => fetch(p, o) });
    const until = Date.now() + 5000;
    while (host.querySelectorAll(".th-messages .th-msg").length < 6 && Date.now() < until) {
      await new Promise((ok) => setTimeout(ok, 20));
    }
    const list = host.querySelector(".th-messages");
    if (!list) throw new Error("the message list never drew");
    const rect = (el) => { const r = el.getBoundingClientRect(); return { top: r.top, bottom: r.bottom }; };
    const rows = [...list.querySelectorAll(":scope > .th-msg")];
    const bySeq = {};
    for (const row of rows) {
      const strip = row.querySelector(".th-cursors");
      bySeq[row.dataset.seq] = {
        marks: [...row.querySelectorAll(".th-cursor")].map((c) => ({
          text: c.textContent, skipped: c.classList.contains("th-cursor-skipped"),
          colour: getComputedStyle(c).color, title: c.title,
        })),
        row: rect(row),
        strip: strip ? rect(strip) : null,
      };
    }
    return { childCount: list.children.length, rowCount: rows.length, bySeq };
  });
}

const names = (entry) => entry.marks.map((m) => m.text);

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

    const first = await mountAndRead(page);

    // 4. one row per message: the markers are inside the rows, not rows
    assert.equal(first.childCount, 6, "the list holds one row per message and nothing else");
    assert.equal(first.rowCount, 6);

    // 1. the cursors: s2 typed up to 4, s3 up to 5, the owner s1 up to 6
    assert.deepEqual(names(first.bySeq["4"]).filter((t) => t.includes("s2")), ["▸ s2"],
      "s2's marker sits under message 4");
    assert.ok(names(first.bySeq["5"]).includes("▸ s3"), "s3's marker sits under message 5");
    assert.ok(names(first.bySeq["6"]).includes("▸ s1"), "the owner's marker sits under the last message");
    for (const seq of ["1", "3", "5", "6"]) {
      assert.ok(!names(first.bySeq[seq]).includes("▸ s2"), `s2's marker is not under message ${seq}`);
    }

    // 2. the skipped stretch: s2's cursor passed over messages up to 2
    const skipped = first.bySeq["2"].marks.filter((m) => m.skipped);
    assert.deepEqual(skipped.map((m) => m.text), ["s2 건너뜀"], "s2's skipped stretch ends under message 2");
    assert.equal(skipped[0].colour, "rgb(210, 153, 34)", `the skipped marker is amber: ${skipped[0].colour}`);
    assert.ok(first.bySeq["4"].marks.every((m) => !m.skipped), "the delivered marker is not the skipped one");

    // 3. no recorded cursor, no marker
    for (const entry of Object.values(first.bySeq)) {
      assert.ok(!entry.marks.some((m) => m.text.includes("s4")), "a session with no cursor draws nothing");
    }

    // 4. between the message and the next one
    for (const seq of ["2", "4", "5"]) {
      const here = first.bySeq[seq];
      const next = first.bySeq[String(Number(seq) + 1)];
      assert.ok(here.strip, `message ${seq} carries a strip`);
      assert.ok(here.strip.top >= here.row.bottom - 1, `the strip is below message ${seq}`);
      assert.ok(here.strip.bottom <= next.row.top + 1,
        `the strip is above message ${Number(seq) + 1}: ${here.strip.bottom} <= ${next.row.top}`);
    }

    // 5. a later cursor moves the marker
    state.s2typed = 6;
    await mountAndRead(page);
    // The pane keeps the conversation it drew before and takes the thread row
    // the next list read brings; wait for that read instead of the first draw.
    await page.waitForFunction(() => {
      const row = document.querySelector('#probe-host .th-messages .th-msg[data-seq="6"]');
      return !!row && [...row.querySelectorAll(".th-cursor")].some((c) => c.textContent === "▸ s2");
    }, null, { timeout: HARNESS_TIMEOUT });
    const second = await mountAndRead(page);
    assert.ok(names(second.bySeq["6"]).includes("▸ s2"), "s2's marker moved under message 6");
    assert.ok(!names(second.bySeq["4"]).includes("▸ s2"), "and left message 4");
    assert.equal(second.childCount, 6, "still one row per message");

    // 6. the tooltip's number is the daemon's: read each time the list is read
    const skippedTitle = (view) => view.bySeq["2"].marks.find((m) => m.skipped).title;
    assert.ok(skippedTitle(second).includes("최신 10건 제한"),
      `the tooltip quotes the stated window: ${skippedTitle(second)}`);
    const titleOf = (needle) => page.waitForFunction((n) => {
      const row = document.querySelector('#probe-host .th-messages .th-msg[data-seq="2"]');
      const chip = row && row.querySelector(".th-cursor-skipped");
      return !!chip && chip.title.includes(n);
    }, needle, { timeout: HARNESS_TIMEOUT });
    state.carryMax = 7;
    await mountAndRead(page);
    await titleOf("최신 7건 제한");
    state.carryMax = null;
    await mountAndRead(page);
    await titleOf("최신 건수 제한");
    const bare = await mountAndRead(page);
    assert.ok(!/\d+건/.test(skippedTitle(bare)),
      `a daemon that states no window leaves the number out: ${skippedTitle(bare)}`);

    assert.deepEqual(errors, [], "the page raised no errors");
    console.log("threads delivery cursor checks passed");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
