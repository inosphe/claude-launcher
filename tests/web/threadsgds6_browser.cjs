/* The gds6 design decision card in a real browser (claunch-sohgx). The real
   index.html, the real threads-pane.js and the real stylesheet; only the
   daemon is a fixture.

   The card used to be a head line with the question run on beside the kind,
   browser-default buttons whose only recommendation mark was a "(권장)"
   suffix, and the rationale and every consequence at the same weight. What
   has to hold now:
     1. the question is its own line under the head, and the head carries the
        kind, a state chip, the round and the link;
     2. the link is the gds6 delivery address
        (…/plane/#/frames/<frame>?tab=delivery); a card with no link draws no
        anchor;
     3. each option of an open decision is one bordered row as wide as the
        list, and the row is the button: label, badges and consequence inside
        it. Its accessible name is the label alone (aria-labelledby);
     4. recommended, picked and confirmed rows are told apart by their edge:
        the recommended border, the picked blue inner bar, the confirmed green
        border -- three different colours from a plain row's;
     5. a confirmed decision draws the same rows with no button;
     6. while a pick is on its way every row button is disabled, the pressed
        one is aria-busy and a second press posts nothing; a failure gives
        the buttons back and says why, and the next press posts again;
     7. a 403 (an agent's press, no card) says so as an error and gives the
        buttons back; a 409 whose round moved on redraws the card from the
        card it carries and says so (claunch-lmw1x). A recorded pick names
        the previous pick by its label, and a card gds6 could not answer
        shows a question its read carried.
   Every check is an assert, so a wrong DOM or colour fails as an
   AssertionError and is not read as a harness timeout.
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
const DELIVERY = /\/plane\/#\/frames\/[^/?#]+\?tab=delivery$/;

const THREAD = {
  id: "th-0000g6", title: "ed5 결정", status: "open", session: "s1", guests: [], links: [], last_seq: 1,
  created_at: "2026-12-16T00:00:00+00:00", updated_at: "2026-12-16T00:00:00+00:00",
};
const OPEN = {
  gds6: { ws: "ws1", run: "run-1", key: "d1" }, status: "ok", state: "open", round: 3, recommended: "a",
  question: "저장 형식은 무엇으로 할까? 두 안 모두 지금 코드에서 바로 쓸 수 있다", rationale: "두 안이 있다",
  options: [
    { id: "a", label: "JSON", consequence: "사람이 읽는다" },
    { id: "b", label: "SQLite", consequence: "빠르다" },
    { id: "c", label: "CSV", consequence: "표 도구가 연다" },
  ],
  pick: { option: "b", by: "person:kim", at: "2026-11-27T09:00:00+00:00" }, chosen: null,
  link: "https://relay.example/w/ws1/plane/#/frames/fr-1?tab=delivery",
};
const ANSWERED = {
  gds6: { ws: "ws1", run: "run-1", key: "d2" }, status: "ok", state: "answered", round: 1, recommended: "a",
  question: "캐시 위치", options: [{ id: "a", label: "세션별", consequence: "충돌이 없다" }, { id: "b", label: "전역" }],
  pick: { option: "a", by: "person:kim" }, chosen: { option: "a", source: "person" }, link: "",
};
/* A card gds6 could not answer. The daemon's failed_card carries no question
   today; the client draws one when a read does (claunch-lmw1x). */
const FAILED = {
  gds6: { ws: "ws1", run: "run-1", key: "d3" }, status: "missing", why: "gone", question: "남은 질문", link: "",
};
/* A gds6 stop card (claunch-px83d): the scheduler's judgement on stopping a
   run, for the person to press; and one whose run already ended. */
const EV = { run_id: "run.5a1", round: 2, round_stage: "review", scan_id: "sc-9", commit_sha: "0123456789abcdef" };
const STOP = {
  gds6stop: { ws: "ws1", run: "run.5a1" }, status: "ok", state: "open",
  question: "배달 실행 run.5a1(fr-7, review 단계 2회차)를 중단할까요?", why: "선행 범위가 아직 없다",
  reason: "선행 범위가 아직 없다", evidence: EV, live: EV, moved: false, revertible: false,
  scope: "claunch-x1", action_id: "", person: "", at: "",
  link: "https://relay.example/w/ws1/plane/#/frames/fr-7?tab=delivery",
};
const STOP_ENDED = { ...STOP, gds6stop: { ws: "ws1", run: "run.0ld" }, state: "ended", link: "" };
const CONVO = {
  thread: THREAD,
  messages: [{ id: "m-00000001", seq: 1, author: "session", text: "결정 요청", at: "2026-12-16T00:00:00+00:00",
               embed_cards: [OPEN, ANSWERED, FAILED, STOP, STOP_ENDED] }],
};

/* The pick endpoint holds each request until the test releases it. */
const posts = [];
let pending = null;
const server = http.createServer((req, res) => {
  const url = new URL(req.url, "http://fixture");
  if (url.pathname.startsWith("/api/")) {
    res.setHeader("Content-Type", "application/json");
    if (req.method === "POST" && url.pathname.includes("/cards/")) {
      let body = "";
      req.on("data", (d) => { body += d; });
      req.on("end", () => {
        posts.push({ url: url.pathname, body: JSON.parse(body || "{}") });
        pending = (status, doc) => { res.statusCode = status; res.end(JSON.stringify(doc)); };
      });
      return undefined;
    }
    if (url.pathname === "/api/threads") {
      return res.end(JSON.stringify({ open: 1, total: 1, threads: [THREAD], guest_threads: [] }));
    }
    if (url.pathname === `/api/threads/${THREAD.id}`) return res.end(JSON.stringify(CONVO));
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

async function until(fn, what) {
  const end = Date.now() + 5000;
  for (;;) {
    if (await fn()) return;
    if (Date.now() > end) assert.fail(`never happened: ${what}`);
    await new Promise((ok) => setTimeout(ok, 30));
  }
}

/* Everything the assertions read, in one pass over the drawn cards. */
function read(page) {
  return page.evaluate(() => {
    const cards = [...document.querySelectorAll("#probe-host .th-embed-gds6")];
    const box = (el) => el.getBoundingClientRect();
    const cs = (el) => getComputedStyle(el);
    return cards.map((card) => {
      const head = card.querySelector(".th-gds6-head");
      const q = card.querySelector(".th-gds6-question");
      const list = card.querySelector(".th-gds6-options");
      const rows = [...card.querySelectorAll(".th-gds6-option")].map((row) => {
        const block = row.querySelector(".th-gds6-pick, .th-gds6-static");
        const s = cs(block);
        const label = row.querySelector(".th-gds6-label");
        return {
          cls: row.className, tag: block.tagName, width: box(block).width,
          border: s.borderTopColor, borderWidth: parseFloat(s.borderTopWidth), shadow: s.boxShadow,
          label: label.textContent, badges: [...row.querySelectorAll(".th-gds6-badge")].map((b) => b.textContent),
          labelledby: block.getAttribute("aria-labelledby"), labelId: label.id,
          descInside: !!block.querySelector(".th-gds6-desc"),
          disabled: block.disabled === true, busy: block.getAttribute("aria-busy"),
        };
      });
      return {
        headText: head ? head.textContent : "",
        chip: card.querySelector(".th-gds6-state")?.textContent || "",
        round: card.querySelector(".th-gds6-round")?.textContent || "",
        headBottom: head ? box(head).bottom : 0,
        qTop: q ? box(q).top : -1, qText: q ? q.textContent : "", qLines: q ? Math.round(box(q).height / parseFloat(cs(q).lineHeight)) : 0,
        listWidth: list ? box(list).width : 0,
        links: [...card.querySelectorAll("a")].map((a) => a.getAttribute("href")),
        buttons: card.querySelectorAll("button").length,
        rows,
        result: card.querySelector(".th-gds6-result")?.textContent || "",
        resultErr: !!card.querySelector(".th-gds6-result.th-gds6-result-err"),
        foot: card.querySelector(".th-gds6-foot")?.textContent || "",
      };
    });
  });
}

(async () => {
  const port = await safeListen(server);
  const browser = budgeted(await chromium.launch());
  try {
    const page = await browser.newPage({ viewport: { width: 1000, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await page.goto(`http://127.0.0.1:${port}/`);
    await page.waitForFunction(() => !!globalThis.TalkPane, null, { timeout: HARNESS_TIMEOUT });
    await page.evaluate(() => {
      const host = document.createElement("div");
      host.id = "probe-host";
      host.style.cssText = "position:fixed;top:0;left:0;width:640px;height:900px;background:#0d1117;z-index:99999;";
      document.body.append(host);
      globalThis.TalkPane.mount(host, "s1", { mode: "threads", api: (p, o) => fetch(p, o) });
    });
    await until(() => page.evaluate(() => document.querySelectorAll("#probe-host .th-embed-gds6").length === 5),
                "the five gds6 cards drew");

    let [open, answered, failed] = await read(page);

    // 1. Head, then the question on its own line.
    assert.ok(open.headText.includes("gds6 설계 결정"), `the head names the kind: ${open.headText}`);
    assert.equal(open.chip, "답 대기", "the state is a chip");
    assert.equal(open.round, "회차 3", "the round is in the head");
    assert.ok(!open.headText.includes("저장 형식"), "the question is not run on in the head");
    assert.ok(open.qTop >= open.headBottom - 1, `the question sits under the head (${open.qTop} vs ${open.headBottom})`);
    assert.equal(open.qText, OPEN.question);

    // 2. The link is the delivery address; no link, no anchor.
    assert.equal(open.links.length, 1, "the open card has one link");
    assert.match(open.links[0], DELIVERY, "the link is the gds6 delivery address");
    assert.deepEqual(answered.links, [], "a card with no link draws no anchor");

    // 3. One bordered row per option, as wide as the list, the row the button.
    assert.equal(open.buttons, 3, "an open decision draws a button per option");
    for (const r of open.rows) {
      assert.equal(r.tag, "BUTTON", `the row is the button (${r.label})`);
      assert.ok(r.borderWidth >= 1, `the row has a border (${r.label})`);
      assert.ok(Math.abs(r.width - open.listWidth) < 2, `the row is as wide as the list (${r.width} vs ${open.listWidth})`);
      assert.ok(r.descInside, `the consequence is inside the row (${r.label})`);
      assert.equal(r.labelledby, r.labelId, `the row's name is its label (${r.label})`);
      assert.ok(!/[()]/.test(r.label), `the label carries no marks: ${r.label}`);
    }
    for (const name of ["JSON", "SQLite", "CSV"]) {
      const n = await page.getByRole("button", { name, exact: true }).count();
      assert.equal(n, 1, `the accessible name of the ${name} row is its label alone`);
    }

    // 4. Recommended, picked, plain: three different edges.
    const [rec, pick, plain] = open.rows;
    assert.deepEqual(rec.badges, ["권장"], "the recommended row has its badge");
    assert.deepEqual(pick.badges, ["선택됨"], "the picked row has its badge");
    assert.deepEqual(plain.badges, [], "a plain row has none");
    assert.notEqual(rec.border, plain.border, `the recommended border is not a plain row's (${rec.border})`);
    assert.notEqual(pick.shadow, plain.shadow, `the picked row has its own inner bar (${pick.shadow})`);
    assert.ok(pick.shadow.includes("inset"), `the picked bar is an inset edge: ${pick.shadow}`);
    assert.ok(open.foot.includes("SQLite") && open.foot.includes("person:kim"), `the foot says who picked what: ${open.foot}`);

    // 5. A confirmed decision: the same rows, no button, the confirmed edge.
    assert.equal(answered.buttons, 0, "a confirmed decision draws no buttons");
    assert.equal(answered.chip, "확정됨");
    assert.equal(answered.rows.length, 2);
    assert.ok(answered.rows.every((r) => r.tag === "DIV" && r.borderWidth >= 1), "its rows are bordered blocks");
    const [chosen, other] = answered.rows;
    assert.ok(chosen.badges.includes("확정"), `the confirmed row says so: ${chosen.badges}`);
    assert.notEqual(chosen.border, other.border, `the confirmed border is its own (${chosen.border})`);
    assert.notEqual(chosen.shadow, pick.shadow, "confirmed and picked edges differ");

    // A failed card keeps run/key in its head and shows a question it was given.
    assert.ok(failed.headText.includes("run-1 / d3"), `the failed card's head names run/key: ${failed.headText}`);
    assert.equal(failed.qText, "남은 질문", "a failed card shows the question its read carried");
    assert.equal(failed.buttons, 0, "a failed card has no buttons");

    // 6. A pick in flight: everything disabled, the pressed row busy, a second press posts nothing.
    await page.getByRole("button", { name: "CSV", exact: true }).click();
    await until(() => posts.length === 1, "the pick was posted");
    [open] = await read(page);
    assert.ok(open.rows.every((r) => r.disabled), "every row button is disabled while the pick is on its way");
    assert.equal(open.rows[2].busy, "true", "the pressed row is aria-busy");
    await page.evaluate(() => {
      for (const b of document.querySelectorAll("#probe-host .th-embed-gds6")[0].querySelectorAll(".th-gds6-pick")) b.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await new Promise((ok) => setTimeout(ok, 200));
    assert.equal(posts.length, 1, "a second press while busy posts nothing");
    assert.deepEqual(posts[0].body, { action: "pick", option: "c", round: 3 });

    // ... it fails: the buttons come back and the card says why.
    pending(500, { error: "gds6 down" });
    await until(async () => (await read(page))[0].result.includes("gds6 down"), "the failure was shown");
    [open] = await read(page);
    assert.ok(open.rows.every((r) => !r.disabled), "a failure gives the buttons back");
    assert.ok(open.rows.every((r) => r.busy !== "true"), "and nothing stays busy");
    assert.ok(open.resultErr, "the failure is drawn as an error");

    // ... and the next press posts again; the answer redraws the card.
    await page.getByRole("button", { name: "JSON", exact: true }).click();
    await until(() => posts.length === 2, "the second pick was posted");
    pending(200, { card: { ...OPEN, pick: { option: "a", by: "person:lee" } }, previous: { option: "b" } });
    await until(async () => (await read(page))[0].result.includes("기록했습니다: JSON"), "the pick was recorded");
    [open] = await read(page);
    assert.ok(open.rows[0].cls.includes("th-gds6-picked"), "the redrawn card marks the new pick");
    assert.ok(!open.resultErr, "a recorded pick is not drawn as an error");
    assert.ok(open.result.includes("이전 선택 SQLite을 바꿈"), `the previous pick is named by its label: ${open.result}`);

    // 7. An agent's press (403, no card): the card says so and gives the buttons back.
    await page.getByRole("button", { name: "CSV", exact: true }).click();
    await until(() => posts.length === 3, "the third pick was posted");
    pending(403, { error: "forbidden" });
    await until(async () => (await read(page))[0].result.includes("에이전트 세션은 이 카드를 누를 수 없습니다."),
                "the 403 was shown");
    [open] = await read(page);
    assert.ok(open.resultErr, "the 403 is drawn as an error");
    assert.ok(open.rows.every((r) => !r.disabled && r.busy !== "true"), "the 403 gives the buttons back");

    // 8. A round that moved on (409 with the fresh card): redrawn on the new round, asked again.
    await page.getByRole("button", { name: "CSV", exact: true }).click();
    await until(() => posts.length === 4, "the fourth pick was posted");
    pending(409, { state: "open", round: 4, card: { ...OPEN, round: 4, pick: null } });
    await until(async () => (await read(page))[0].round === "회차 4", "the card was redrawn on the new round");
    [open] = await read(page);
    assert.ok(open.result.includes("회차가 바뀌었습니다 (지금 회차 4)"), `the 409 says the round moved: ${open.result}`);
    assert.ok(open.resultErr, "the 409 is drawn as an error");
    assert.equal(open.buttons, 3, "the redrawn open decision can be pressed again");
    assert.ok(open.rows.every((r) => !r.disabled && !r.cls.includes("th-gds6-picked")),
              "the redrawn card has no pick and nothing disabled");

    // 9. The stop card (claunch-px83d): the decision card's rows, the evidence,
    //    an irreversible badge, a two-step press; ended draws no button.
    let [, , , stop, ended] = await read(page);
    assert.equal(stop.chip, "확인 대기", "an open stop waits on the person");
    assert.equal(stop.round, "회차 2");
    assert.match(stop.links[0], DELIVERY, "the stop card links the delivery screen");
    assert.equal(stop.buttons, 1, "one stop button");
    assert.equal(stop.rows[0].tag, "BUTTON");
    assert.deepEqual(stop.rows[0].badges, ["되돌릴 수 없음"], "the stop says it cannot be undone");
    const evidence = await page.evaluate(() =>
      document.querySelectorAll("#probe-host .th-embed-gds6stop")[0].querySelector(".th-gds6-evidence").textContent);
    for (const part of ["run.5a1", "review 단계", "2회차", "scan sc-9", "commit 0123456789ab"]) {
      assert.ok(evidence.includes(part), `the evidence names ${part}: ${evidence}`);
    }
    assert.equal(ended.chip, "이미 끝남");
    assert.equal(ended.buttons, 0, "an ended run draws no button");
    assert.deepEqual(ended.links, [], "no link, no anchor");

    const stopBtn = () => page.getByRole("button", { name: /중단합니다/ });
    await stopBtn().click();
    await new Promise((ok) => setTimeout(ok, 150));
    assert.equal(posts.length, 4, `the first press only arms the row: ${JSON.stringify(posts.slice(4))}`);
    [, , , stop] = await read(page);
    assert.ok(stop.rows[0].cls.includes("th-gds6-armed"), "the armed row is marked");
    await stopBtn().click();
    await until(() => posts.length === 5, "the second press sends the stop");
    assert.match(posts[4].url, /\/cards\/3$/, `the stop goes to card 3: ${posts[4].url}`);
    assert.deepEqual(posts[4].body, { action: "stop" });
    [, , , stop] = await read(page);
    assert.ok(stop.rows[0].disabled && stop.rows[0].busy === "true", "the row is busy while the stop is on its way");

    // ... the run moved on (409 stale): redrawn from the new judgement.
    const EV3 = { ...EV, round: 3, scan_id: "sc-10" };
    pending(409, { result: "stale", card: { ...STOP, evidence: EV3, live: EV3,
      question: "배달 실행 run.5a1(fr-7, review 단계 3회차)를 중단할까요?" } });
    await until(async () => (await read(page))[3].round === "회차 3", "the stale answer redrew the card");
    [, , , stop] = await read(page);
    assert.ok(stop.result.includes("판정 뒤 실행이 바뀌었습니다") && stop.resultErr, `stale is an error: ${stop.result}`);
    assert.equal(stop.buttons, 1, "the new judgement can be pressed");
    assert.ok(!stop.rows[0].cls.includes("th-gds6-armed"), "and starts unarmed again");

    // ... pressed twice again: stopped.
    await stopBtn().click();
    await stopBtn().click();
    await until(() => posts.length === 6, "the stop was sent again");
    pending(200, { result: "stopped", answer: { action_id: "act-77" },
      card: { ...STOP, evidence: EV3, state: "stopped", action_id: "act-77", person: "person:kim",
              at: "2026-12-16T04:00:00+00:00" } });
    await until(async () => (await read(page))[3].chip === "중단됨", "the card shows the stop");
    [, , , stop] = await read(page);
    assert.equal(stop.buttons, 0, "a stopped run draws no button");
    assert.ok(stop.rows[0].cls.includes("th-gds6-chosen"), "the stopped row has the confirmed edge");
    assert.ok(stop.foot.includes("act-77") && stop.foot.includes("person:kim"), `the foot names the action: ${stop.foot}`);
    assert.ok(stop.result.includes("중단했습니다 (act-77)") && !stop.resultErr, `the stop is reported: ${stop.result}`);

    assert.deepEqual(errors, [], `no page errors: ${errors.join("; ")}`);
    console.log("ok");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
