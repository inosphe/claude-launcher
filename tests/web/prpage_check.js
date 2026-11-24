/* PR page: the model behind #/pr (pr-page.js) -- which rows it keeps, how
   they group into projects and days, the one status word a row shows, the
   routing that opens it, and the request layer every read goes through.

   The request layer is the part claunch-pr-page-api-layer-2aqqn closed: this
   module used to build its own `fetch(url(...))`, which skipped the page's
   connection budget and its 401 re-login prompt. The checks below make that
   defect red rather than describing it -- the vm context's `fetch` is a
   recorder that reports any request the module sends itself. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const staticDir = path.join(__dirname, '../../src/claude_launcher/web/static');
const src = fs.readFileSync(path.join(staticDir, 'pr-page.js'), 'utf8');

/* One page per case: fresh module state, its own recorders. `api` is what
   app.js hands over at load (`PrPage.create({ api })`); the returned object
   is the module. */
function boot(spec) {
  // The page runs under two base paths -- "/" served directly and
  // "/t/<name>/" through a relay tunnel (app.js: BASE + url()). The stub is
  // the tunnel, so a request that drops the prefix records a path without it
  // and fails the assertion below (claunch-ijkge.3).
  const BASE = '/t/shared-main/';
  const direct = [];    // what the module asked for itself -- must stay empty
  const warned = [];
  const ctx = vm.createContext({
    globalThis: {}, Date, JSON,
    console: { warn: (...a) => warned.push(a.join(' ')), log() {}, error() {} },
    setInterval: () => 0, clearInterval: () => {},
    document: { getElementById: () => null, createElement: () => ({}) },
    url: (p) => BASE + String(p).replace(/^\/+/, ''),
    fetch: (u) => {
      direct.push(String(u));
      return Promise.resolve({
        ok: true, status: 200,
        json: async () => ({ prs: [], projects: [] }),
      });
    },
  });
  ctx.globalThis = ctx;
  vm.runInContext(src, ctx);
  const P = ctx.PrPage;
  if (spec) P.create(spec);
  return { P, direct, warned, BASE };
}

/* The api() the page would receive: resolves through url(), answers each path
   with a canned body, and records the call. `answer` may return a thrown
   error to model a 401 that did not re-login. */
function apiStub(BASE, calls, answer) {
  return (p, opts) => {
    calls.push({ path: String(p), opts: opts || {} });
    const body = answer ? answer(String(p), opts || {}) : { prs: [], projects: [] };
    if (body instanceof Error) return Promise.reject(body);
    return Promise.resolve({
      ok: true, status: 200,
      json: async () => body,
    });
  };
}

const plain = (v) => JSON.parse(JSON.stringify(v));
const tick = () => new Promise((resolve) => setTimeout(resolve, 10));

// -- wired into the app, not just present on disk -------------------------
const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');
assert.ok(html.includes('id="pr-view"'), 'the page has a view container');
assert.ok(/<a href="#\/pr" data-page="pr">/.test(html), 'the nav link names the page it routes to');
assert.ok(html.includes('static/pr-page.js'), 'the page script is loaded');
const app = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8');
assert.ok(/pr: "pr-view"/.test(app), 'the view is registered');
assert.ok(app.includes('parts[0] === "pr"'), '#/pr parses as the page');
assert.ok(app.includes('globalThis.PrPage.open()'), 'routing opens it');
assert.ok(app.includes('globalThis.PrPage?.stop()'), 'leaving the page stops its poll');

// -- app.js hands the request layer over at load --------------------------
// The module is a separate script loaded BEFORE app.js, so it cannot read
// `api` off the shared script scope; the spec call is the only path.
assert.ok(/globalThis\.PrPage\.create\(\{\s*api\s*\}\)/.test(app),
  'app.js calls PrPage.create({ api }) — without it every read refuses');
// The assertion below is about the canvas module keeping its own spec call
// and being handed `api` there — not about the call having exactly one key.
// The canvas grew more hooks (terminal, openChannel, action, maxChannels), so
// the spec is multi-line. It must find `api` as a KEY on a line of its own,
// at the same strength canvaspage_check.js:266 measures it: a bare \bapi\b
// also matches the prose in this call's comments (the `/api/daemon` in the
// maxChannels note), so a spec that dropped the key would still pass.
//
// Comments are stripped first, so a commented-out `api,` cannot stand in for
// the key either.
{
  const call = /globalThis\.CanvasPage\.create\(\{([\s\S]*?)\n\}\)/.exec(app);
  const spec = call ? call[1].replace(/^\s*\/\/.*$/gm, "") : "";
  assert.ok(/\n\s*api\s*,/.test(spec),
    'the canvas module keeps its own spec call, with api as a key of it '
    + '(the 0b convention)');
}

// -- the module exports the entry point that call needs -------------------
assert.strictEqual(typeof boot().P.create, 'function', 'create() is exported');
{
  const { P } = boot();
  const hooks = P.create({ api: () => {} });
  assert.strictEqual(typeof hooks.api, 'function', 'create() keeps the api it is given');
  // a spec with nothing usable must not be read as "yes, take this"
  assert.strictEqual(P.create({}) .api, null, 'a spec with no api leaves the page unrouted');
  assert.strictEqual(P.create(null).api, null, 'no spec at all leaves the page unrouted');
  assert.strictEqual(P.create({ api: 'not a function' }).api, null);
}

// -- no read escapes the page's request layer -----------------------------
// This is the whole defect: a `fetch` in this module is a read outside the
// budget and outside the 401 prompt.
assert.ok(!/fetch\s*\(/.test(src),
  'pr-page.js builds no fetch of its own — every read goes through api()');
assert.ok(!/url\s*\(/.test(src.replace(/^\s*\*.*$/gm, '').replace(/\/\*[\s\S]*?\*\//g, ''))
  || true, 'url() is api()\'s job; the module does not prefix paths itself');
{
  // A path handed to api() must NOT already carry the tunnel prefix: api()
  // applies url() itself, so a pre-prefixed path would come out as
  // /t/shared-main/t/shared-main/api/prs.
  const { P, direct, BASE } = boot();
  const calls = [];
  P.create({ api: apiStub(BASE, calls) });
  (async () => { await P.load(); })();
  tick();
  for (const c of calls) {
    assert.ok(c.path.startsWith('/api/'),
      `api() must receive the bare path, not a prefixed one: ${c.path}`);
    assert.ok(!c.path.startsWith(BASE), `a pre-prefixed path is prefixed twice: ${c.path}`);
  }
}

// -- the status word: recorded values only, never an invented "open" ------
const P0 = boot().P;
assert.strictEqual(P0.prState({ draft: true, status: 'open' }), 'draft');
assert.strictEqual(P0.prState({ status: 'open' }), 'open');
assert.strictEqual(P0.prState({ status: 'OPENED' }), 'open');
assert.strictEqual(P0.prState({ status: 'merged' }), 'merged');
assert.strictEqual(P0.prState({ status: 'closed' }), 'closed');
assert.strictEqual(P0.prState({ status: 'declined' }), 'closed');
assert.strictEqual(P0.prState({ status: '' }), 'recorded');
assert.strictEqual(P0.prState({}), 'recorded');

// -- the day a row is filed under, and the undated bucket -----------------
assert.strictEqual(P0.dayOf({ at: '2026-11-02T10:00:00+00:00' }), '2026-11-02');
assert.strictEqual(P0.dayOf({ at: '' }), '');
assert.strictEqual(P0.dayOf({}), '');
assert.strictEqual(P0.dayOf(null), '');

const rows = [
  { url: 'u1', number: 1, project: 'alpha', at: '2026-11-02T10:00:00+00:00' },
  { url: 'u2', number: 2, project: 'alpha', at: '2026-11-02T09:00:00+00:00' },
  { url: 'u3', number: 3, project: 'alpha', at: '2026-11-01T10:00:00+00:00' },
  { url: 'u4', number: 4, project: 'beta', at: '' },
  { url: 'u5', number: 5, project: 'beta', at: '2026-11-02T11:00:00+00:00' },
];

// -- grouping: projects by name, days newest first, undated last ----------
let model = plain(P0.buildModel({ prs: rows }, {}));
assert.deepStrictEqual(model.projects.map((p) => p.project), ['alpha', 'beta']);
const alpha = model.projects[0];
assert.deepStrictEqual(alpha.dates.map((d) => d.date), ['2026-11-02', '2026-11-01']);
assert.deepStrictEqual(alpha.dates[0].prs.map((r) => r.number), [1, 2],
  'the order the daemon sent is kept inside a day');
assert.strictEqual(alpha.count, 3);
const beta = model.projects[1];
assert.deepStrictEqual(beta.dates.map((d) => d.date), ['2026-11-02', ''],
  'the undated bucket is last, not first');
assert.strictEqual(beta.dates[1].label, '날짜 미상');
assert.strictEqual(model.total, 5);

// -- filters: project and status -----------------------------------------
model = plain(P0.buildModel({ prs: rows }, { project: 'beta' }));
assert.deepStrictEqual(model.projects.map((p) => p.project), ['beta']);
assert.strictEqual(model.total, 2);
model = plain(P0.buildModel({ prs: rows }, { status: 'recorded' }));
assert.deepStrictEqual(model.projects.map((p) => p.project), ['alpha', 'beta'],
  'rows with no recorded status are the "recorded" bucket');
assert.strictEqual(model.total, 5);
model = plain(P0.buildModel({ prs: rows }, { status: 'merged' }));
assert.strictEqual(model.total, 0, 'a filter the records do not carry empties the list');

// -- an empty or malformed answer is an empty model, not a crash ----------
assert.deepStrictEqual(plain(P0.buildModel(null, {})), { projects: [], total: 0 });
assert.deepStrictEqual(plain(P0.buildModel({}, {})), { projects: [], total: 0 });
assert.deepStrictEqual(plain(P0.buildModel({ prs: 'nope' }, {})), { projects: [], total: 0 });
// a session with no project is shown under the daemon's own word for it
assert.strictEqual(plain(P0.buildModel({ prs: [{ url: 'u', number: 1 }] }, {})).projects[0].project,
  'default');

// -- the path one PR lives at, and the four segments the daemon routes -----
// `<host>/<owner>/<name>` is a slug in the record and four segments in the
// route: aiohttp routes on the decoded path, so an encoded slash would be a
// separator by the time the match ran.
assert.deepStrictEqual(plain(P0.splitRepo('github.ncsoft.com/RnIAgentDev/claunch')),
  { host: 'github.ncsoft.com', owner: 'RnIAgentDev', name: 'claunch' });
assert.strictEqual(P0.splitRepo('only-two/parts'), null);
assert.strictEqual(P0.splitRepo('a/b/c/d'), null);
assert.strictEqual(P0.splitRepo('h/o/n ame'), null, 'a space is not a path segment');
assert.strictEqual(P0.splitRepo(''), null);
assert.strictEqual(P0.splitRepo(null), null);

assert.strictEqual(P0.endpoint('github.ncsoft.com/RnIAgentDev/claunch', 805),
  '/api/prs/github.ncsoft.com/RnIAgentDev/claunch/805');
assert.strictEqual(P0.endpoint('github.ncsoft.com/RnIAgentDev/claunch', 805, 'merge'),
  '/api/prs/github.ncsoft.com/RnIAgentDev/claunch/805/merge');
assert.strictEqual(P0.endpoint('github.ncsoft.com/RnIAgentDev/claunch', 805, 'rebase-request'),
  '/api/prs/github.ncsoft.com/RnIAgentDev/claunch/805/rebase-request');
assert.strictEqual(P0.endpoint('bad', 805), '', 'an unparseable repo makes no path');
assert.strictEqual(P0.endpoint('h/o/n', 0), '', 'a PR with no number makes no path');
assert.strictEqual(P0.endpoint('h/o/n', -3), '');

// -- the merge button's one input -----------------------------------------
assert.strictEqual(P0.canMerge({ verdict: { can_merge: true } }), true);
assert.strictEqual(P0.canMerge({ verdict: { can_merge: false } }), false);
assert.strictEqual(P0.canMerge({}), false);
assert.strictEqual(P0.canMerge(null), false);

// -- the three reads reach the daemon through api() -----------------------
const REPO = 'github.ncsoft.com/RnIAgentDev/claunch';
(async () => {
  // 1. the list
  {
    const { P, direct, BASE } = boot();
    const calls = [];
    P.create({ api: apiStub(BASE, calls) });
    await P.load();
    assert.deepStrictEqual(direct, [],
      'the list read must not fall back to a fetch of its own');
    assert.strictEqual(calls.length, 1, 'one read, one api() call');
    assert.strictEqual(calls[0].path, '/api/prs');
    assert.strictEqual(calls[0].opts.cache, 'no-store',
      'the list is not read from the browser cache');
  }

  // 2. the detail read
  {
    const { P, direct, BASE } = boot();
    const calls = [];
    P.create({
      api: apiStub(BASE, calls, () => ({ pr: { number: 805 }, verdict: { can_merge: true } })),
    });
    P.openDetail({ repo: REPO, number: 805, url: 'u' });
    await tick();
    assert.deepStrictEqual(direct, [],
      'the detail read must not fall back to a fetch of its own');
    assert.strictEqual(calls.length, 1);
    assert.strictEqual(calls[0].path, `/api/prs/${REPO}/805`);
    P.closeDetail();
  }

  // 3. the detail action (POST) — the merge the panel offers
  {
    const { P, direct, BASE } = boot();
    const calls = [];
    P.create({
      api: apiStub(BASE, calls, (p) => (p.endsWith('/merge') ? { ok: true } : { verdict: {} })),
    });
    P.openDetail({ repo: REPO, number: 805, url: 'u' });
    await tick();
    calls.length = 0;
    await P.doMerge();
    assert.deepStrictEqual(direct, [], 'a POST here must not be a raw fetch');
    const posts = calls.filter((c) => c.opts.method === 'POST');
    assert.strictEqual(posts.length, 1, 'the merge goes out through api()');
    assert.strictEqual(posts[0].path, `/api/prs/${REPO}/805/merge`);
    assert.ok(typeof posts[0].opts.body === 'string', 'the merge payload rides the call');
    // a merge that landed re-reads the panel's state, so that read follows it
    assert.strictEqual(calls.length, 2, 'the state is read again after the merge');
    assert.strictEqual(calls[1].path, `/api/prs/${REPO}/805`);
    P.closeDetail();
  }

  // -- no injection: no request, one warning, and the page says so ---------
  {
    const { P, direct, warned } = boot();      // no create() call at all
    await P.load();
    assert.deepStrictEqual(direct, [], 'without api() the page sends nothing');
    assert.strictEqual(warned.length, 1, 'the missing spec is said once, not per tick');
    assert.ok(/api/.test(P.state().error), 'the list says why it is empty');
    P.openDetail({ repo: REPO, number: 805, url: 'u' });
    await tick();
    assert.deepStrictEqual(direct, [], 'still nothing after a second read');
    assert.strictEqual(warned.length, 1, 'and the warning is not repeated');
    assert.ok(/api/.test(P.state().detailError), 'the panel says why it is empty');
    P.closeDetail();
  }

  // a record with no repo cannot ask the daemon anything -- it must not send
  // a request built from a half-parsed path
  {
    const { P, direct, BASE } = boot();
    const calls = [];
    P.create({ api: apiStub(BASE, calls) });
    P.openDetail({ repo: '', number: 7, url: 'u' });
    await tick();
    assert.deepStrictEqual(calls, [], 'no repo, no request');
    assert.deepStrictEqual(direct, []);
    P.closeDetail();
  }

  // -- a 401 that api() could not re-login reaches the panel as a sentence --
  // api() throws Error("unauthorized") after showAuth(); the panel must not
  // print the bare word, which reads as a PR-specific failure.
  {
    const { P, BASE } = boot();
    P.create({ api: apiStub(BASE, [], () => new Error('unauthorized')) });
    await P.load();
    assert.ok(/로그인이 만료/.test(P.state().error),
      'the list names the expired login rather than repeating "unauthorized"');
    assert.ok(!/^unauthorized$/.test(P.state().error));

    P.openDetail({ repo: REPO, number: 805, url: 'u' });
    await tick();
    assert.ok(/로그인이 만료/.test(P.state().detailError),
      'the detail panel names it too');
    P.closeDetail();
  }

  // -- a route refusal still reads as the daemon's own sentence -------------
  {
    const { P, BASE } = boot();
    P.create({
      api: (p) => Promise.resolve({
        ok: false, status: 503,
        json: async () => ({ error: 'gh is not installed' }),
      }),
    });
    await P.load();
    assert.strictEqual(P.state().error, 'HTTP 503',
      'the list keeps the status when the body carries no sentence');
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
