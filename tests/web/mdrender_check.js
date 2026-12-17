/* cflow step reports are written in markdown and rendered as markdown on the
   dashboard. Before this, `.wf-report-summary` was a <p> with no pre-wrap:
   every newline an agent wrote collapsed, and a report came out as one wall
   of prose. So the checks here hold three lines at once — the grammar does
   what markdown says (lists, fences, tables, emphasis), the line breaks an
   agent typed SURVIVE, and nothing in a report can turn into an element the
   report did not write (no innerHTML anywhere on this path). The renderer is
   sliced out of app.js and driven against a stub DOM, and wfReports is
   sliced with it so the wiring is checked and not just the parser. */
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(
  path.join(__dirname, "..", "..", "src", "claude_launcher", "web", "static",
            "app.js"),
  "utf8"
);

function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const body = src.indexOf(") {", start) + 2;
  let depth = 0;
  for (let j = body; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (!depth) return src.slice(start, j + 1); }
  }
  throw new Error("unbalanced " + name);
}
/* The constants come from the source too: a grammar rule tightened in app.js
   and not here would leave these checks testing a copy nobody runs. */
function sliceTo(decl, end) {
  const start = src.indexOf(decl);
  if (start < 0) throw new Error("missing " + decl);
  const stop = src.indexOf(end, start);
  if (stop < 0) throw new Error("unterminated " + decl);
  return src.slice(start, stop + end.length);
}

/* ---- stub DOM ---------------------------------------------------------- */
function node(tag) {
  const n = {
    tag, attrs: {}, kids: [], text: "", classes: new Set(), handlers: {}, dataset: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    appendChild(c) { this.kids.push(c); return c; },
    addEventListener(k, fn) { (this.handlers[k] ||= []).push(fn); },
    get textContent() { return this.text; },
    set textContent(v) { this.text = String(v); },
  };
  n.classList = { add: (...cs) => cs.forEach((c) => n.classes.add(c)) };
  return n;
}
function textNode(v) {
  return { tag: "#text", kids: [], text: String(v), classes: new Set(), attrs: {} };
}
const document = {
  createElement: (t) => node(t),
  createTextNode: (v) => textNode(v),
};

const scope = { document };
new Function("document", "exports", `
  ${slice("el")}
  ${sliceTo("const MD_BULLET", ";")}
  ${sliceTo("const MD_RULE", ";")}
  ${sliceTo("const MD_FENCE", ";")}
  ${sliceTo("const MD_BLOCK_START", ";")}
  ${sliceTo("const MD_SAFE_HREF", ";")}
  ${sliceTo("const MD_SAFE_SRC", ";")}
  ${sliceTo("const MD_URL", ";")}
  ${sliceTo("const MD_REF_KINDS = [", "\n];")}
  ${sliceTo("const MD_THREAD_M_JOIN", ";")}
  ${sliceTo("const MD_BEADS_ID =", ";")}
  ${sliceTo("const MD_INTERNAL_ID_PREFIXES = new Set([", "]);")}
  ${sliceTo("let beadsIdPrefixes", ";")}
  ${sliceTo("let mdRefThread", ";")}
  ${sliceTo("let mdLinkDepth", ";")}
  ${sliceTo("const MD_INLINE = [", "\n];")}
  ${sliceTo("const mdCells =", ";")}
  ${slice("mdWrap")}
  ${slice("mdLink")}
  ${slice("mdImage")}
  ${slice("mdUrl")}
  ${slice("mdUrlEnd")}
  ${slice("mdInline")}
  ${slice("mdList")}
  ${slice("mdTable")}
  ${slice("mdTableStart")}
  ${slice("mdBlocks")}
  ${slice("mdInto")}
  ${slice("mdText")}
  ${slice("mdPlain")}
  ${slice("localStamp")}
  ${slice("wfReports")}
  ${slice("cflow2CallHref")}
  ${slice("cflow2CallReportsView")}
  Object.assign(exports, {
    el, mdBlocks, mdInto, mdText, mdPlain, wfReports, beadsIdPrefixes, cflow2CallReportsView,
  });
`)(document, scope);
const { el, mdBlocks, mdInto, mdText, mdPlain, wfReports, beadsIdPrefixes,
        cflow2CallReportsView } = scope;

/* ---- helpers ----------------------------------------------------------- */
let failures = 0;
function ok(cond, what) {
  if (!cond) { failures++; console.error("FAIL:", what); }
}
function eq(got, want, what) {
  const same = JSON.stringify(got) === JSON.stringify(want);
  if (!same) {
    failures++;
    console.error("FAIL:", what, "\n  got  ", JSON.stringify(got),
                  "\n  want ", JSON.stringify(want));
  }
}
/* A <br> is a line break, which is the whole point of the paragraph rule —
   so the readback has to turn one back into "\n" or the checks below could
   not tell "a\nb" from "ab". */
function textOf(n) {
  if (n.tag === "#text") return n.text;
  if (n.tag === "br") return "\n";
  return (n.text || "") + n.kids.map(textOf).join("");
}
const walk = (n, out = []) => {
  for (const k of n.kids) { out.push(k); walk(k, out); }
  return out;
};
const tags = (n) => walk(n).map((k) => k.tag);
const hasClass = (n, c) => String(n.className || "").split(" ").includes(c);
const find = (n, c) => walk(n).filter((k) => hasClass(k, c));
const box = (blocks) => { const b = node("div"); blocks.forEach((x) => b.appendChild(x)); return b; };

/* ---- 1. the bug that started this: newlines survive ---------------------- */
{
  const blocks = mdBlocks("첫 줄\n둘째 줄\n셋째 줄");
  eq(blocks.length, 1, "three lines with no blank between them are ONE paragraph");
  ok(hasClass(blocks[0], "md-p"), "and it is a md-p");
  eq(tags(blocks[0]).filter((t) => t === "br").length, 2,
     "two <br> for the two newlines — a report's line breaks are not prose");
  eq(textOf(blocks[0]), "첫 줄\n둘째 줄\n셋째 줄", "and the text reads back as typed");
}
{
  const blocks = mdBlocks("one\n\ntwo");
  eq(blocks.length, 2, "a blank line starts a new paragraph");
  eq(blocks.map(textOf), ["one", "two"], "…and neither swallows the other");
}
{
  // Pasted output that nobody fenced still keeps its columns: the renderer
  // does not trim leading whitespace, and .md-p is pre-wrap in the stylesheet.
  const p = mdBlocks("head\n    aligned    value")[0];
  ok(textOf(p).includes("    aligned    value"),
     "leading and inner spacing of an unfenced line is kept");
}

/* ---- 2. lists ----------------------------------------------------------- */
{
  const [list] = mdBlocks("- one\n- two\n- three");
  eq(list.tag, "ul", "a '- ' run is a <ul>");
  eq(walk(list).filter((k) => k.tag === "li").map(textOf), ["one", "two", "three"],
     "one <li> per bullet");
}
{
  const [list] = mdBlocks("* star\n+ plus");
  eq(walk(list).filter((k) => k.tag === "li").length, 2, "'*' and '+' bullet too");
}
{
  const [list] = mdBlocks("3. third\n4. fourth");
  eq(list.tag, "ol", "a numbered run is an <ol>");
  eq(list.getAttribute("start"), "3", "…starting where the report started it");
}
{
  const [list] = mdBlocks("- outer\n  - inner a\n  - inner b\n- outer two");
  const items = list.kids.filter((k) => k.tag === "li");
  eq(items.length, 2, "the deeper bullets do not become siblings");
  const sub = items[0].kids.filter((k) => k.tag === "ul");
  eq(sub.length, 1, "they nest under the item above them");
  eq(sub[0].kids.filter((k) => k.tag === "li").map(textOf), ["inner a", "inner b"],
     "…both of them");
}
{
  const [list] = mdBlocks("- item\n  continued here\n- next");
  const items = list.kids.filter((k) => k.tag === "li");
  eq(items.length, 2, "an indented non-bullet line is not a new item");
  eq(textOf(items[0]), "item\ncontinued here", "…it continues the item above");
}
{
  const blocks = mdBlocks("- a\n\nafter");
  eq(blocks.length, 2, "a blank line then prose ends the list");
  eq(blocks[1].tag, "p", "…and what follows is a paragraph");
}

/* ---- 3. fenced code: exact, and inert -------------------------------- */
{
  const [pre] = mdBlocks("```\n  keep   me\n**not bold**\n```");
  eq(pre.tag, "pre", "a fence is a <pre>");
  eq(pre.kids[0].tag, "code", "…wrapping a <code>");
  eq(textOf(pre), "  keep   me\n**not bold**",
     "everything inside a fence is literal — spacing kept, markdown NOT parsed");
}
{
  const [pre] = mdBlocks("```python\nx = 1\n```");
  eq(pre.kids[0].getAttribute("data-lang"), "python", "the info string is kept");
}
{
  const [pre] = mdBlocks("```\nunclosed at end of report");
  eq(textOf(pre), "unclosed at end of report",
     "a fence nobody closed still renders, rather than eating the rest");
}

/* ---- 4. inline ---------------------------------------------------------- */
const inline = (s) => mdBlocks(s)[0];
{
  const p = inline("a **bold** and *em* and `code` and ~~gone~~");
  eq(walk(p).filter((k) => k.tag === "strong").map(textOf), ["bold"], "**bold**");
  eq(walk(p).filter((k) => k.tag === "em").map(textOf), ["em"], "*em*");
  eq(walk(p).filter((k) => k.tag === "code").map(textOf), ["code"], "`code`");
  eq(walk(p).filter((k) => k.tag === "s").map(textOf), ["gone"], "~~strike~~");
  eq(textOf(p), "a bold and em and code and gone", "…and the text is the text");
}
{
  // The reason `_` is guarded: these reports are FULL of snake_case.
  const p = inline("tests/test_web_topology.py and run_the_thing()");
  eq(walk(p).filter((k) => k.tag === "em").length, 0,
     "mid-word underscores are part of the name, not emphasis");
  eq(textOf(p), "tests/test_web_topology.py and run_the_thing()", "…verbatim");
}
{
  const p = inline("_really_ and __both__");
  eq(walk(p).filter((k) => k.tag === "em").map(textOf), ["really"],
     "a standalone _em_ still works");
  eq(walk(p).filter((k) => k.tag === "strong").map(textOf), ["both"], "__strong__ too");
}
{
  const p = inline("`**not bold**`");
  eq(walk(p).filter((k) => k.tag === "strong").length, 0,
     "a code span swallows the markers inside it");
  eq(textOf(p), "**not bold**", "…and shows them");
}
{
  const p = inline("2 \\* 3 \\*not em\\*");
  eq(walk(p).filter((k) => k.tag === "em").length, 0, "a backslash escapes the marker");
  eq(textOf(p), "2 * 3 *not em*", "…and the backslash itself is gone");
}

/* ---- 5. links: only where the page may go ------------------------------- */
{
  const a = walk(inline("see [the run](https://example.test/run)"))
    .find((k) => k.tag === "a");
  ok(a, "an http link is an <a>");
  eq(a.getAttribute("href"), "https://example.test/run", "…with its href");
  eq(a.getAttribute("rel"), "noreferrer noopener", "…and not leaking the referrer");
  eq(textOf(a), "the run", "…labelled as written");
}
{
  const p = inline("[go](#/wf/x)");
  const a = walk(p).find((k) => k.tag === "a");
  eq(a.getAttribute("href"), "#/wf/x", "an in-page hash link is allowed");
  eq(a.getAttribute("target"), null, "…and is not shoved into a new tab");
}
{
  const p = inline("[click](javascript:alert(1))");
  eq(walk(p).filter((k) => k.tag === "a").length, 0,
     "a javascript: url never becomes a link");
  ok(textOf(p).includes("click"),
     "…but its text is still shown, so nothing is silently dropped");
}

/* ---- 5c. images, bare URLs, task lists (claunch-ok72g) ------------------- */
{
  const [p] = mdBlocks("![스크린샷](/api/threads/th-1/images/a.png)");
  const img = walk(p).find((k) => k.tag === "img");
  ok(img, "![alt](src) is an <img>");
  eq(img.getAttribute("src"), "/api/threads/th-1/images/a.png", "…with its src");
  eq(img.getAttribute("alt"), "스크린샷", "…showing the alt text as the description");
  eq(img.getAttribute("referrerpolicy"), "no-referrer",
     "…and carrying no referrer to the host it fetches from");
  eq(walk(p).filter((k) => k.tag === "a").length, 0,
     "…and is not also drawn as a link labelled '!'");
}
{
  const [p] = mdBlocks("![x](javascript:alert(1))");
  eq(walk(p).filter((k) => k.tag === "img").length, 0,
     "a src with an unfetchable scheme is never an <img>");
  ok(textOf(p).includes("x"), "…its alt text is shown instead, not dropped");
}
{
  const [p] = mdBlocks("![badge](https://example.test/b.svg)");
  eq(walk(p).find((k) => k.tag === "img").getAttribute("src"),
     "https://example.test/b.svg", "an https image is allowed");
}
{
  const p = inline("see https://example.test/run and go");
  const a = walk(p).find((k) => k.tag === "a");
  ok(a, "a URL written as itself is a link");
  eq(a.getAttribute("href"), "https://example.test/run", "…to the URL as written");
  eq(a.getAttribute("rel"), "noreferrer noopener", "…opened without a referrer");
  eq(textOf(p), "see https://example.test/run and go", "…and the text reads as typed");
}
{
  const p = inline("read https://example.test/run.");
  const a = walk(p).find((k) => k.tag === "a");
  eq(a.getAttribute("href"), "https://example.test/run",
     "a sentence's full stop is not part of the URL");
  eq(textOf(p), "read https://example.test/run.", "…and it stays in the text");
}
{
  const p = inline("(see https://example.test/run)");
  eq(walk(p).find((k) => k.tag === "a").getAttribute("href"),
     "https://example.test/run", "a bracket the URL did not open is not part of it");
}
{
  eq(walk(inline("`https://example.test/x`")).filter((k) => k.tag === "a").length, 0,
     "a URL inside a code span stays code");
  eq(walk(inline("[https://example.test/x](https://other.test/)")).filter((k) => k.tag === "a").length, 1,
     "a URL inside a link's label does not add a second link");
  eq(walk(inline("xhttps://example.test/x")).filter((k) => k.tag === "a").length, 0,
     "a URL glued to a word is one token and stays text");
}
{
  const [ul] = mdBlocks("- [ ] 미완\n- [x] 완료");
  const boxes = walk(ul).filter((k) => k.tag === "input");
  eq(boxes.length, 2, "each task item draws a checkbox");
  eq(boxes.map((b) => b.checked), [false, true], "…checked from its marker");
  eq(boxes.map((b) => b.getAttribute("type")), ["checkbox", "checkbox"],
     "…of the checkbox type");
  eq(boxes.map((b) => b.getAttribute("disabled")), ["", ""],
     "…and disabled: the renderer takes no input");
  ok(textOf(ul).includes("미완") && textOf(ul).includes("완료"),
     "…with the words kept");
  ok(!textOf(ul).includes("[ ]") && !textOf(ul).includes("[x]"),
     "…and the markers gone");
}
{
  // A bullet that only looks like a task keeps its brackets.
  const [ul] = mdBlocks("- [draft] note");
  eq(walk(ul).filter((k) => k.tag === "input").length, 0,
     "a bracketed word that is not [ ]/[x] draws no checkbox");
  ok(textOf(ul).includes("[draft] note"), "…and reads as typed");
}

/* ---- 5b. beads issue ids: a mention is a link to its board page ---------- */
{
  // claunch-dvg6c carries a digit, so it links with no prefix list at all —
  // the state a fresh page (beads payload never received) is in.
  const p = inline("see claunch-dvg6c for the request");
  const a = walk(p).find((k) => k.tag === "a");
  ok(a, "a digit-bearing issue id mention is a link");
  eq(a.getAttribute("href"), "#/beads/claunch-dvg6c", "…to its board page");
  eq(textOf(a), "claunch-dvg6c", "…labelled with the id itself");
  ok(hasClass(a, "md-beads-link"), "…marked as a beads link");
}
{
  // gds6-bfu7.1 names a comment: the whole mention shows, the link drops
  // the .N ordinal and opens the base issue (the board has no per-comment
  // page to point at).
  const p = inline("(gds6-bfu7.1 같은 이슈)");
  const a = walk(p).find((k) => k.tag === "a");
  ok(a, "a .N comment ordinal still links");
  eq(a.getAttribute("href"), "#/beads/gds6-bfu7", "…to the base issue");
  eq(textOf(a), "gds6-bfu7.1", "…with the ordinal still in the label");
}
{
  // A reference is classified by its KIND, not guessed as a beads id
  // (claunch-6t2m1). A thread message id is the bug that started this: the
  // beads heuristic read `m-3a240cbb` as an issue because `m` was not in the
  // internal-prefix blocklist, and opened a board page for an issue that
  // never existed.
  const p = inline("답장은 m-3a240cbb 로 단다");
  const a = walk(p).find((k) => k.tag === "a");
  ok(a, "a thread message id is a link");
  ok(hasClass(a, "md-ref-tmsg"), "…marked as a thread-message link");
  ok(!hasClass(a, "md-beads-link"), "…and never as a beads link");
  eq(a.getAttribute("href"), "#/threads", "…to the thread index when no thread is in context");
  eq(a.title, "쓰레드 메시지 m-3a240cbb", "…with a tooltip naming the kind");
}
{
  // A thread id opens that thread.
  const p = inline("자세한 것은 th-6b1831 참고");
  const a = walk(p).find((k) => k.tag === "a");
  ok(a && hasClass(a, "md-ref-thread"), "a thread id is a thread link");
  eq(a.getAttribute("href"), "#/threads/tree/th-6b1831", "…to its thread page");
  eq(a.title, "쓰레드 th-6b1831", "…with a tooltip naming the kind");
}
{
  // A session name opens the session. `@` is the mention spelling; a bare
  // `s7438` links too, since that is how sessions write each other here.
  // Exact hrefs, not `startsWith` (peer review, claunch-6t2m1): a wrong
  // href `#/s/s29@pcB` passed a prefix check before.
  const cases = [
    ["@s7438", "#/s/s7438", "세션 "],
    ["s7438", "#/s/s7438", "세션 "],
    ["@s29", "#/s/s29", "세션 "],
    ["s29@main", "#/s/s29", "세션 "],       // run scope: the session is s29
    ["s29@pcB", "#/r/pcB/s29", "원격 세션 "], // a remote session opens on its host
  ];
  for (const [mention, href, tip] of cases) {
    const a = walk(inline(`see ${mention} x`)).find((k) => k.tag === "a");
    ok(a && hasClass(a, "md-ref-session"), `${mention} is a session link`);
    eq(a && a.getAttribute("href"), href, `${mention} opens ${href}`);
    ok(String(a && a.title).startsWith(tip), `${mention} has a ${tip}tooltip`);
  }
}
{
  // The period that closes the sentence sits right after the name, and it is
  // NOT part of the machine: `s29@pcB.` used to open `#/r/pcB./s29` and
  // `s29@main.` did not even read as the local scope (machine `main.`), so a
  // sentence that ended on a mention produced a dead link (claunch-6t2m1.1).
  // A dot may join the segments of a name, never end one.
  const cases = [
    ["s29@pcB.", "#/r/pcB/s29", "원격 세션 "],
    ["s29@main.", "#/s/s29", "세션 "],
    ["s29@pcB,", "#/r/pcB/s29", "원격 세션 "],  // any sentence punctuation
    ["s29@pcB —", "#/r/pcB/s29", "원격 세션 "],
    ["s29@pc.a.b", "#/r/pc.a.b/s29", "원격 세션 "], // dots inside still join
  ];
  for (const [mention, href, tip] of cases) {
    const a = walk(inline(`see ${mention} x`)).find((k) => k.tag === "a");
    ok(a && hasClass(a, "md-ref-session"), `${mention} is a session link`);
    eq(a && a.getAttribute("href"), href, `${mention} opens ${href}`);
    ok(String(a && a.title).startsWith(tip), `${mention} has a ${tip}tooltip`);
  }
  // …and the period stays outside the token, so it reads as typed.
  const p = inline("자세한 것은 s29@pcB. 참고");
  eq(textOf(p), "자세한 것은 s29@pcB. 참고", "the sentence period survives the link");
}
{
  // A suffixed name is a child/guest session, a handle, or a round branch —
  // the renderer cannot tell which, so it stays text and NEVER becomes a
  // beads link (peer review: s7097-qf1 opened #/beads/s7097-qf1).
  for (const mention of ["s7097-qf1", "s6551-rev", "s1404-ensure",
                         "s7438-20261124-131107"]) {
    const p = inline(`see ${mention} x`);
    eq(walk(p).filter((k) => k.tag === "a").length, 0,
       `${mention} is text, not a link`);
    ok(textOf(p).includes(mention), `${mention} reads as typed`);
  }
}
{
  // Inside a thread conversation, a thread message id opens THAT thread at
  // THAT message (claunch-6t2m1.1.1): the address carries the message id, so
  // the page scrolls to it instead of landing at the top of the conversation.
  // The context does not leak into the next render.
  const box = node("div");
  mdInto(box, "m-3a240cbb", {thread: "th-6b1831"});
  const a = walk(box).find((k) => k.tag === "a");
  eq(a && a.getAttribute("href"), "#/threads/tree/th-6b1831/m-3a240cbb",
     "m-… in a thread conversation opens that thread AT that message");
  const after = walk(inline("m-3a240cbb")).find((k) => k.tag === "a");
  eq(after && after.getAttribute("href"), "#/threads",
     "…and the thread context does not leak into the next render");
  // An id written in caps still names the same message: hrefs spell it lower.
  const caps = node("div");
  mdInto(caps, "M-3A240CBB", {thread: "th-6b1831"});
  const ca = walk(caps).find((k) => k.tag === "a");
  eq(ca && ca.getAttribute("href"), "#/threads/tree/th-6b1831/m-3a240cbb",
     "…and an upper-case id is spelled lower in the address");
}
{
  // A message written next to its thread id belongs to THAT thread, even when
  // the reader is looking at another conversation (claunch-702bv): agents
  // write `(th-fb4789 m-f0912e79)` in a message of a different thread. The
  // link used to take the page's own thread, point at a thread that holds no
  // such message, and the jump said the message was outside the read range.
  const box = node("div");
  mdInto(box, "재기동 세부안 (th-fb4789 m-f0912e79) 참고", {thread: "th-230fe2"});
  const links = walk(box).filter((k) => k.tag === "a");
  const th = links.find((k) => textOf(k) === "th-fb4789");
  const tm = links.find((k) => textOf(k) === "m-f0912e79");
  eq(th && th.getAttribute("href"), "#/threads/tree/th-fb4789",
     "the thread id still opens its own thread");
  eq(tm && tm.getAttribute("href"), "#/threads/tree/th-fb4789/m-f0912e79",
     "m-… right after th-… opens that thread AT that message");
  // The other connectors agents use: slash, opening bracket, possessive,
  // multiple ids under one thread id.
  const forms = [
    ["th-636741/m-6ac93cb0", "#/threads/tree/th-636741/m-6ac93cb0"],
    ["th-dfd89f(m-e15bdc27·m-d62050df)", "#/threads/tree/th-dfd89f/m-e15bdc27"],
    ["th-0b77e4의 m-a0c000ef", "#/threads/tree/th-0b77e4/m-a0c000ef"],
  ];
  for (const [src, href] of forms) {
    const b = node("div");
    mdInto(b, `결정 ${src}`, {thread: "th-230fe2"});
    const m = walk(b).find((k) => k.tag === "a" && /^m-/.test(textOf(k)));
    eq(m && m.getAttribute("href"), href, `${src}: the message link names that thread`);
  }
  const list = node("div");
  mdInto(list, "th-dfd89f(m-e15bdc27·m-d62050df)", {thread: "th-230fe2"});
  const second = walk(list).find((k) => k.tag === "a" && textOf(k) === "m-d62050df");
  eq(second && second.getAttribute("href"), "#/threads/tree/th-dfd89f/m-d62050df",
     "a second id after · stays under the same thread id");
  // A new clause is not a pair: a thread mentioned earlier in the sentence
  // does not take over the message the conversation itself is about.
  const clause = node("div");
  mdInto(clause, "th-6b9999 에서 말했듯 이 스레드 m-3a240cbb 를 본다", {thread: "th-6b1831"});
  const own = walk(clause).find((k) => k.tag === "a" && textOf(k) === "m-3a240cbb");
  eq(own && own.getAttribute("href"), "#/threads/tree/th-6b1831/m-3a240cbb",
     "an intervening clause keeps the conversation's own thread");
  // Outside a thread conversation the paired thread still resolves the
  // message; a lone m-… keeps opening the index as before.
  const lone = node("div");
  mdInto(lone, "th-fb4789 m-f0912e79");
  const ltm = walk(lone).find((k) => k.tag === "a" && textOf(k) === "m-f0912e79");
  eq(ltm && ltm.getAttribute("href"), "#/threads/tree/th-fb4789/m-f0912e79",
     "with no conversation context the paired thread names the message");
  const bare = inline("m-f0912e79");
  eq(walk(bare).find((k) => k.tag === "a").getAttribute("href"), "#/threads",
     "a lone m-… with no thread still goes to the index");
}
{
  // 19% of one real board's ids carry no digit (claunch-jpqat). Those only
  // link once the page has seen the board's prefix from a beads payload.
  beadsIdPrefixes.add("claunch");
  const p = inline("follow-up claunch-jpqat stays");
  const a = walk(p).find((k) => k.tag === "a");
  ok(a, "a digit-less id links once its board prefix is known");
  eq(a.getAttribute("href"), "#/beads/claunch-jpqat", "…to its board page");
  beadsIdPrefixes.delete("claunch");
  eq(walk(inline("claunch-jpqat")).filter((k) => k.tag === "a").length, 0,
     "…and stays text again when the prefix is not known");
}
{
  // Hyphenated prose must not turn into links: no digit, no known prefix.
  eq(walk(inline("a node-based approach")).filter((k) => k.tag === "a").length, 0,
     "'node-based' is not an issue id");
  eq(walk(inline("well-known and state-of-the-art")).filter((k) => k.tag === "a").length, 0,
     "none of the hyphens in prose link");
  eq(walk(inline("mail me at user-1abc@example.test")).filter((k) => k.tag === "a").length, 0,
     "an email address is not an issue id");
  eq(walk(inline("under dir/claunch-adk8 or so")).filter((k) => k.tag === "a").length, 0,
     "an id-shaped path tail stays text");
}
{
  // claunch mints ids for its own objects that look exactly like issue ids
  // (prefix, dash, lowercase hex with digits). Linking those opened a board
  // page for an issue that never existed — the dashboard showed a thread id
  // as a beads link (claunch-lukfj). Every prefix below is read from the
  // module that mints it.
  // `th-…` is absent here now: it is an explicit kind above (a thread link),
  // so it never reaches the beads rule. The rest keep having no page of their
  // own and stay text.
  for (const mention of [
    "qa-78302411",      // qa/store.py
    "qn-1a2b3c4d",      // qa/store.py nudge
    "ask2-1a2b3c4d",    // cflow2/runtime.py
    "ask-1a2b3c",       // cflow/engine.py
    "mr-1a2b3c",        // cflow2/runtime.py move request
    "gr-1a2b3c",        // cflow/engine.py
    "run-1a2b3c4d",     // cflow/engine.py
    "req-1a2b3c",       // cflow/engine.py, daemon/mesh.py
    "sim-1a2b3c",       // sim/store.py
    "mt-1a2b3c",        // megathread/store.py
    "loop-1a2b3c4d",    // daemon/loops.py
    "wd-1a2b3c4d",      // wrapup/store.py
    "rt-1a2b3c4d",      // retrospection.py
    "qf-1a2b3c4d",      // daemon/handoff.py
    "msg-1a2b3c4d",     // daemon/mesh.py
    "w-1a2b3c",         // daemon/webdebug.py window
  ]) {
    eq(walk(inline(`see ${mention} for it`)).filter((k) => k.tag === "a").length, 0,
       `an internal claunch id (${mention}) is not a beads link`);
  }
  // A digit-bearing id whose prefix the page does not know still links: the
  // real boards' ids must not be caught by the internal-prefix guard.
  const p = inline("see claunch-dvg6c and gds6-bfu7.1");
  eq(walk(p).filter((k) => k.tag === "a").length, 2,
     "real issue ids still link with the internal-prefix guard in place");
  // A board's own issue_prefix still wins over the blocklist for ids that
  // have no explicit kind — but an explicit kind wins over both (claunch-6t2m1):
  // even a board that minted under `th` cannot take th- back from the thread
  // kind, because the id's shape is what classifies it now.
  beadsIdPrefixes.add("qa");
  eq(walk(inline("qa-78302411")).filter((k) => k.tag === "a").length, 1,
     "a prefix the page has seen from a real board links even if it looks internal");
  beadsIdPrefixes.delete("qa");
  beadsIdPrefixes.add("th");
  const thr = walk(inline("th-4acf1b")).find((k) => k.tag === "a");
  ok(thr && hasClass(thr, "md-ref-thread") && !hasClass(thr, "md-beads-link"),
     "an explicit thread kind wins over a board prefix named th");
  beadsIdPrefixes.delete("th");
}
{
  // Markdown's own markers keep their meaning: an id inside a code span or
  // inside a link's label stays inert, and no <a> nests in an <a>.
  eq(walk(inline("`claunch-dvg6c`")).filter((k) => k.tag === "a").length, 0,
     "an id inside a code span stays code");
  const p = inline("[see claunch-dvg6c](https://example.test/x)");
  eq(walk(p).filter((k) => k.tag === "a").length, 1,
     "an id inside a link label does not add a second link");
  eq(walk(p).find((k) => k.tag === "a").getAttribute("href"),
     "https://example.test/x", "…the outer link is the one that survives");
}

/* ---- 6. headings, rules, quotes ---------------------------------------- */
{
  const [h] = mdBlocks("## What happened");
  ok(hasClass(h, "md-h") && hasClass(h, "md-h2"), "'## ' is a level-2 heading");
  eq(textOf(h), "What happened", "…without its markers");
}
{
  eq(mdBlocks("a\n\n---\n\nb").map((b) => b.tag), ["p", "hr", "p"], "'---' is a rule");
  eq(mdBlocks("- a\n- b").length, 1,
     "a '- ' bullet is not mistaken for a rule");
}
{
  const [q] = mdBlocks("> quoted line\n> second");
  eq(q.tag, "blockquote", "'> ' is a blockquote");
  eq(textOf(q), "quoted line\nsecond", "…keeping its own line breaks");
}

/* ---- 7. tables ---------------------------------------------------------- */
{
  const [t] = mdBlocks("| axis | value |\n| --- | ---: |\n| suite | 812/812 |");
  eq(t.tag, "table", "a pipe table with a rule row is a <table>");
  eq(walk(t).filter((k) => k.tag === "th").map(textOf), ["axis", "value"], "header cells");
  eq(walk(t).filter((k) => k.tag === "td").map(textOf), ["suite", "812/812"], "body cells");
  eq(walk(t).filter((k) => k.tag === "td")[1].getAttribute("style"),
     "text-align:right", "'---:' right-aligns its column");
}
{
  const [b] = mdBlocks("a | b was not a table");
  eq(b.tag, "p", "a stray pipe with no rule row stays a paragraph");
}
{
  // claunch-la6sr: a caption line with the table straight under it, no blank
  // line between -- how agents write thread replies. GFM lets the table
  // interrupt the paragraph; this used to render as raw pipes.
  const out = mdBlocks("**실패와 원인**\n| 실패 | 원인 |\n|---|---|\n| s472 | 루프 멈춤 |\nafter");
  eq(out.map((b) => b.tag), ["p", "table", "p"],
     "a table right under a paragraph line breaks out of the paragraph");
  eq(textOf(out[0]), "실패와 원인", "…leaving the caption as its own paragraph");
  eq(walk(out[1]).filter((k) => k.tag === "td").map(textOf), ["s472", "루프 멈춤"],
     "…and the rows as table cells");
}
{
  const [p] = mdBlocks("one | two\nthree | four");
  eq(p.tag, "p", "pipes on consecutive lines with no rule row stay one paragraph");
}

/* ---- 8. a report that was never markdown still reads as typed ---------- */
{
  const legacy = "ran the sweep; 812 passed, 0 failed.\n" +
    "touched src/claude_launcher/web/static/app.js (100% of it, 2+2=4).";
  eq(textOf(box(mdBlocks(legacy))), legacy,
     "plain prose survives the renderer character for character");
}

/* ---- 9. nothing in a report becomes an element ------------------------- */
{
  const nasty = '<img src=x onerror="boom()"> & <b>bold?</b>';
  const rendered = box(mdBlocks(nasty));
  eq(walk(rendered).filter((k) => k.tag === "img" || k.tag === "b").length, 0,
     "html in a report is text, not markup — the path builds nodes, never innerHTML");
  eq(textOf(rendered), nasty, "…and it is shown exactly as the agent wrote it");
}

/* ---- 10. the flat forms, for one-line rails and title tooltips --------- */
{
  const md = "## Head\n\n- **first** fact\n- `second` fact\n\nand [a link](https://x.test)";
  const flat = mdPlain(md);
  ok(!/[*`#\[]/.test(flat), "mdPlain leaves no markers behind: " + flat);
  ok(!flat.includes("\n"), "…and folds onto one line for an ellipsised row");
  ok(flat.includes("• first fact") && flat.includes("a link"),
     "…keeping the words and marking the bullets: " + flat);

  const kept = mdText(md);
  ok(kept.includes("\n"), "mdText keeps the line structure a tooltip can show");
  ok(!/\*\*|`|^#/m.test(kept), "…but still drops the markers: " + kept);
}
eq(mdPlain(undefined), "", "a missing summary flattens to empty, not 'undefined'");
eq(textOf(box(mdBlocks(null))), "", "…and renders to nothing");

/* ---- 11. the wiring: the report cards really go through markdown ------- */
{
  const ui = { getStep: () => null, select: () => {} };
  const data = {
    reports: [{
      step: "work", visit: 1, at: "2026-08-26T07:00:00",
      summary: "**done** — the sweep is green",
      details: "- touched `app.js`\n- 812/812",
    }],
  };
  const out = wfReports(data, ui);
  const summary = find(out, "wf-report-summary")[0];
  const details = find(out, "wf-report-details")[0];
  ok(summary, "the run page still renders a summary");
  ok(hasClass(summary, "md"), "…as a markdown block");
  eq(walk(summary).filter((k) => k.tag === "strong").map(textOf), ["done"],
     "…whose markdown is actually rendered");
  ok(details && hasClass(details, "md"), "and the details likewise");
  eq(walk(details).filter((k) => k.tag === "li").map(textOf),
     ["touched app.js", "812/812"],
     "…so evidence written as a list arrives as a list");
  ok(!walk(out).some((k) => k.tag === "pre" && hasClass(k, "wf-report-details")),
     "the old <pre> that showed raw markers is gone");
}

/* ---- 11b. a callee's reports under the card that called it ------------- */
/* claunch-az237.12: the v2 run page folds each sub procedure call under the
   report of the task that made it. The callee's text is an agent's string
   like any report's, so it goes through the same renderer: a <script> in it
   is text, never an element. */
{
  const call = {
    id: "c1", procedure: "improv-category-v2", outcome: "ok", journal: "ok",
    scope: "s7435-l@main~c1", cwd: "/w/x",
    reports: [
      { node: "pick", outcome: "ok", ts: "2026-11-24T04:47:00+00:00", text: "first" },
      { node: "tag", outcome: "ok", by: "user", ts: "2026-11-24T04:47:36+00:00",
        text: "**placed** <script>alert(1)</script>", value: { assigned: true } },
    ],
    calls: [{ id: "c1", procedure: "inner", journal: "missing", reports: [],
              scope: "s7435-l@main~c1~c1", cwd: "/w/x" }],
  };
  const view = cflow2CallReportsView(call);
  eq(view.tag, "details", "a call under a card is its own fold");
  eq(view.open, undefined, "and it starts folded");
  eq(view.dataset.cf2Key, "call:s7435-l@main~c1", "its fold is keyed by the callee's slot");
  const link = walk(view).find((k) => hasClass(k, "cf2-callee-link"));
  ok(link && link.href === "#/wf/" + encodeURIComponent("s7435-l@main~c1|/w/x"),
     "the call links the callee run's page");
  const rows = find(view, "cf2-callee-report").filter((r) => !find(r, "cf2-callee").length);
  eq(rows.map((r) => textOf(find(r, "cf2-head")[0])), ["tag", "pick"],
     "the callee's reports, newest first");
  const body = find(rows[0], "cf2-body")[0];
  ok(!walk(body).some((k) => k.tag === "script"), "a <script> in a callee report is not an element");
  ok(textOf(body).includes("<script>alert(1)</script>"), "…it is the report's text, as written");
  ok(walk(body).some((k) => k.tag === "strong"), "and the rest is markdown, as on the card above");
  ok(find(rows[0], "cf2-value").length === 1, "a callee report's value is its own fold");
  const nested = find(view, "cf2-callee");
  eq(nested.length, 1, "the callee's own call nests in the same shape");
  ok(find(nested[0], "cf2-callee-none").length === 1 && textOf(nested[0]).includes("기록 없음"),
     "a callee whose journal is gone says 기록 없음");
  const deep = cflow2CallReportsView({ id: "c1", procedure: "deep", truncated: true });
  ok(textOf(deep).includes("see the callee run's page") && !find(deep, "cf2-callee-link").length,
     "a call past the depth limit points at its own page and claims nothing more");
}

/* ---- 12. the source itself: no innerHTML on this path ------------------ */
{
  const start = src.indexOf("const MD_BULLET");
  const end = src.indexOf("function mdPlain");
  ok(start > 0 && end > start, "the markdown block is where the slices expect it");
  ok(!src.slice(start, src.indexOf("}", end)).includes("innerHTML"),
     "the renderer never touches innerHTML");
}

if (failures) {
  console.error(`${failures} check(s) failed`);
  process.exit(1);
}
console.log("mdrender_check: ok");
