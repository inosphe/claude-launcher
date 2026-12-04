/* An address that names an issue shows that issue before the board's page.

   The detail (/api/beads/<id>) and the page (/api/beads/stream) are each a
   second or more on the live board. The page used to be read first and the
   detail only after it, and the board drew no detail pane until the page was
   in, so #/beads/<id> stayed on "loading…" for both reads (claunch-jx5y6).
   What must hold:

   1. with an issue open, loadBeadsPage sends the detail request before the
      page has answered;
   2. a detail that lands first is drawn at once, with no page loaded yet,
      and the board draws the detail pane beside the "loading…" list;
   3. the page that lands afterwards finishes the load as before;
   4. with no issue open, no detail request is made and nothing extra is
      drawn. */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const src = fs.readFileSync(path.join(__dirname, "../../src/claude_launcher/web/static/app.js"), "utf8");
function slice(name) {
  const start = src.indexOf(`function ${name}(`);
  if (start < 0) throw new Error("missing " + name);
  const head = src.slice(start - 6, start) === "async " ? start - 6 : start;
  let depth = 0;
  for (let n = src.indexOf(") {", start) + 2; n < src.length; n++) {
    if (src[n] === "{") depth++;
    if (src[n] === "}" && !--depth) return src.slice(head, n + 1);
  }
  throw new Error(name);
}
const ctx = vm.createContext({ URLSearchParams, Math, requests: [], shown: [] });
vm.runInContext(`
let beadsOpen = true, beadsSection = "board", beadsLoading = false, beadsMore = false;
let beadsPage = 0, beadsTotal = null, beadsStreamVersion = 0, beadsPri = null;
let beadsCache = null, beadsError = "", beadsSort = "updated_at", beadsDirection = "desc";
let beadsFilter = "active", beadsLayout = "tree", beadsSession = "", beadsWorkspace = "/repo";
let beadsLanePages = {}, beadsFocus = "", beadsDetail = null;
const BEADS_PAGE_SIZE = 48;
const BEADS_ACTIVE = new Set(["open", "in_ready", "in_progress", "in_review", "blocked"]);
const BEADS_DETAIL_KEEP = 64;
const beadsDetailKept = new Map();
function renderBeads() {
  shown.push({ page: beadsCache && beadsCache.marker, detail: beadsDetail && beadsDetail.issue && beadsDetail.issue.id });
}
function refreshBeadsRelated() {}
function restartBeadsStream() { throw new Error("no board move expected"); }
function api(url) { return new Promise(resolve => requests.push({ url, resolve })); }
` + "let beadsIdPrefixes = new Set();\n" + slice("beadsNotePrefixes") + "\n"
  + slice("loadBeadsPage") + slice("beadsReadPage") + slice("beadsPageCount") + slice("beadsStatusQuery")
  + slice("beadsRootOf") + slice("beadsDetailKey") + slice("keepBeadsDetail")
  + slice("refreshBeadsDetail") + slice("beadsFollowDetailBoard"), ctx);
const run = (code) => vm.runInContext(code, ctx);
const flush = () => new Promise(resolve => setImmediate(resolve));
const plain = (v) => JSON.parse(JSON.stringify(v));
const ok = (body) => ({ ok: true, status: 200, json: async () => body });

(async () => {
  // 1. Both requests leave before either answers, the detail one included.
  run('beadsFocus = "claunch-ipbux"; loadBeadsPage({ page: 0 })');
  await flush();
  const urls = ctx.requests.map((r) => r.url);
  assert.strictEqual(urls.length, 2, urls.join("\n"));
  const detail = ctx.requests.find((r) => r.url.startsWith("/api/beads/claunch-ipbux"));
  const page = ctx.requests.find((r) => r.url.startsWith("/api/beads/stream"));
  assert(detail, "the detail was not asked for beside the page: " + urls.join("\n"));
  assert(page, "the page was not asked for: " + urls.join("\n"));

  // 2. The detail lands first and is drawn with no page yet.
  detail.resolve(ok({ root: "/repo", issue: { id: "claunch-ipbux" } }));
  await flush();
  assert.deepStrictEqual(plain(ctx.shown), [{ page: null, detail: "claunch-ipbux" }]);
  assert.strictEqual(run("beadsLoading"), true);

  // 3. The page lands and the load finishes as it did.
  page.resolve(ok({ marker: "page-1", boards: [{ root: "/repo", issues: [], has_more: false, total: 1 }] }));
  await flush();
  assert.strictEqual(run("beadsCache.marker"), "page-1");
  assert.strictEqual(run("beadsLoading"), false);
  assert.deepStrictEqual(plain(ctx.shown[ctx.shown.length - 1]), { page: "page-1", detail: "claunch-ipbux" });

  // 4. No issue open: the page alone, and no render for a detail never asked.
  ctx.requests.length = 0;
  ctx.shown.length = 0;
  run('beadsFocus = ""; beadsDetail = null; loadBeadsPage({ page: 0 })');
  await flush();
  assert.deepStrictEqual(plain(ctx.requests.map((r) => r.url.split("?")[0])), ["/api/beads/stream"]);
  assert.deepStrictEqual(plain(ctx.shown), []);

  // The board draws the detail pane while the page is still on its way.
  const body = src.slice(src.indexOf("function renderBeadsInto("));
  const early = body.slice(body.indexOf("if (!beadsCache) {"), body.indexOf("view.appendChild(beadsNewBlock());"));
  assert(early.includes("beadsDetailPane()"),
    "renderBeadsInto draws no detail pane before the page is loaded");

  console.log("beadsdetailfirst_check ok");
})().catch(err => { console.error(err); process.exitCode = 1; });
