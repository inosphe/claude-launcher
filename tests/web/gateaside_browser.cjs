/* The waiting-request cards, one kind at a time: every kind's card carries
   the same aside group — Hide, then the reminder waits 1h / 6h / 24h — and
   every kind's panel row carries those same waits.

   Why this file exists (claunch-gate-card-harness-one-callsite-4b6zr):
   `spawngate_browser.cjs` draws four cards, and all four come out of ONE
   builder — the spawn gate's. The aside group of every other kind is
   drawn by their own builders, each reaching for `gateAsideActions` for
   itself, so a kind that stopped reaching for it left the whole suite green.
   Here every kind `NOTICE_SOURCES` marks `gate: true` is drawn from its own
   poll and counted.

   The fixture map at the bottom of this comment block is the list of kinds.
   The last assertion compares its keys with NOTICE_SOURCES, so a kind added
   there fails here until this file draws it and counts its aside group. */
const { chromium } = require('playwright');
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '../../src/claude_launcher/web/static');

const soon = () => new Date(Date.now() + 272000).toISOString();
const asked = () => new Date(Date.now() - 60000).toISOString();
const SPEC = { profile: 'p', project: 'alpha', cwd: '/repo/alpha', task: 'Fix the login bug',
  workflow: 'improv-worker-v2', worktree: '', issue: 'alpha-7', source: 'agent', parent: '' };

// One pending request per kind. Each is the smallest record its own poll and
// card builder read; the card is found by the sentence it prints, so a builder
// that drew nothing fails on the sentence rather than on a selector.
const RECORDS = {
  restart: () => ({ id: 'r1', session: 'op1', reason: 'apply the new build', status: 'pending',
    deadline: soon(), extensions: 0, requested_at: asked() }),
  goto: () => ({ id: 'g1', session: 'op1', target_session: 'w1', from: 'review', step: 'land',
    reason: 'the reviewer is done', status: 'pending', deadline: soon() }),
  reposync: () => ({ id: 'p1', session: 'op1', status: 'pending', deadline: soon(),
    plan: { workspace: 'alpha', repo: '/repo/alpha', branch: 'work', local: 'abcdef1',
      remote: 'origin', remote_key: null, upstream: null, summary: 'push 1 commit',
      action: 'push', affected: [] } }),
  spawn: () => ({ id: 'a1', kind: 'spawn', scope: 'root', session: 'op1', status: 'pending',
    reason: 'no running session does it', deadline: soon(), extensions: 0, spec: SPEC,
    basis: { operator_name: 'Alpha' }, requested_at: asked() }),
  resume: () => ({ id: 's1', session: 'op1', target: 'old1', reason: 'it did this work',
    status: 'pending', requested_at: asked() }),
  kill: () => ({ id: 'k1', session: 'op1', target: 'old1', reason: 'its work is reported',
    status: 'pending', requested_at: asked() }),
  // An agent's adoption of a session outside its subtree (claunch-v5cav.2):
  // no deadline.
  adopt: () => ({ id: 'ad1', session: 'op1', target: 'old1', reason: 'it works my area',
    target_parent: 'op2', status: 'pending', requested_at: asked() }),
  // An agent's request to run a person's action (claunch-8p9oy): no deadline.
  execute: () => ({ id: 'x1', session: 'op1', action: 'milestone.export',
    title: 'gds6 milestone spec export', command: 'claunch milestone gds6 export --spec=m1',
    effects: 'reopens ended scopes', reason: 'the spec is needed', status: 'pending',
    requested_at: asked() }),
  // An agent's fleet launch proposal (claunch-9t953): no deadline.
  fleet: () => ({ id: 'fp-1', session: 'op1', preset: 'alpha', status: 'pending',
    reason: 'the review queue is backed up', launch: { task: 'Fix the login bug' },
    proposed_at: asked() }),
  meshjoin: () => ({ id: 'j1', mesh: 'other', handle: 'w9', machine: 'box2', session: 's9',
    role: 'worker', requested_at: asked() }),
  // The run gate is not an endpoint: its records are handed to applyRunGate by
  // the run polls, so this one is drawn by that call below.
  ask: () => ({ id: 'q1', session: 'op1', kind: 'choose', label: 'next step',
    prompt: 'which step next?', workflow: 'improv-worker-v2', version: 2,
    presses: [{ label: 'approve', path: '/api/cflow/answers/q1', cls: 'approve', body: {} },
      { label: 'decline', path: '/api/cflow/answers/q1', cls: 'clear', body: {} }] }),
  // op2, not op1: a nudge for a session whose run gate is already up is
  // folded into that card and never drawn as one of its own.
  nudge: () => ({ id: 'n1', session: 'op2', items: ['decide the gate'],
    message: 'the round is waiting', status: 'pending' }),
  // A workspace whose spec named a `workspace:` this machine has not
  // registered (claunch-q72iy). `check` is what workspace_gate.check_candidate
  // found by reading the directory itself — the card shows that, never the
  // spec's own `workspace_path`.
  workspace: () => ({ id: 'w1', workspace: 'alpha', candidate: '/repo/alpha',
    check: { ok: true, board: true, why: '' }, status: 'pending',
    created_at: asked(), deadline: soon() }),
  // An agent's mesh send that would reach five or more sessions, held for an
  // answer (daemon/broadcast_gate.py, claunch-gaz90).
  broadcast: () => ({ id: 'b1', session: 'op1', mesh: 'alpha', from_handle: 'op1', to: ['*'],
    session_count: 6, preview: 'stop and rebase', recipients: ['w1', 'w2', 'w3', 'w4', 'w5', 'w6'],
    status: 'pending', deadline: soon() }),
  // A cflow v2 node refused for not owning its worktree files a request
  // (daemon/tree_requests.py, claunch-bxqxw): no deadline.
  treereq: () => ({ id: 'tr-1', session: 'op1', tree: '/repo/.claude/worktrees/side',
    owner: 'old1', owner_state: 'exited', session_state: 'live', reason: 'not-owner',
    label: 'branch-reuse', actions: ['take-over', 'co-writer'], status: 'pending',
    at: asked() }),
};

// The endpoint each kind's own poll reads, and the payload it answers with.
const FETCHED_BY = {
  restart: '/api/daemon/restart-request',
  goto: '/api/cflow/goto-requests',
  reposync: '/api/reposync/requests',
  spawn: '/api/spawn-requests',
  resume: '/api/resume-requests',
  kill: '/api/kill-requests',
  adopt: '/api/adopt-requests',
  execute: '/api/execute-requests',
  fleet: '/api/fleet/proposals',
  meshjoin: '/api/mesh-join-requests',
  nudge: '/api/flow-nudges',
  workspace: '/api/workspace-requests',
  broadcast: '/api/broadcast-requests',
  treereq: '/api/tree-requests',
};
const payloadFor = (kind) => (kind === 'restart'
  ? { request: RECORDS.restart() }
  : kind === 'fleet' ? { proposals: [RECORDS.fleet()] }
  : { requests: [RECORDS[kind]()] });

// The sentence that proves the card on screen is the kind under test.
const SAYS = {
  restart: 'daemon restart requested',
  goto: 'run move requested',
  reposync: 'repository sync wants to push',
  spawn: 'no running session does it',
  resume: 'session resume requested',
  kill: 'session kill requested',
  adopt: 'session adopt requested',
  execute: 'action requested: gds6 milestone spec export',
  fleet: 'fleet launch proposed: alpha',
  meshjoin: 'asks to join mesh other',
  ask: 'waits on your pick: next step',
  nudge: 'needs you: decide the gate',
  workspace: "register workspace 'alpha'?",
  broadcast: 'broadcast to 6 sessions requested',
  treereq: '워크트리 쓰기 권한 요청: op1 → side',
};

// What the aside group is, in the order every builder draws it: Hide, then
// the three waits in NOTICE_REMIND_CHOICES' own order.
const ASIDE = ['Hide', '1h', '6h', '24h'];

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true,
    ...(process.env.PLAYWRIGHT_CHROMIUM_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHROMIUM_CHANNEL } : {}) }));
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
    const errors = [];
    let active = null;
    page.on('pageerror', e => errors.push(e.message));
    // What the daemon answers for one GET path: the active kind's payload on
    // its own endpoint, an empty list everywhere else.
    const answerFor = (pathname) =>
      active && FETCHED_BY[active] === pathname ? payloadFor(active) : {};
    await page.route('http://gate.test/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname === '/api/batch') {
        // A click opens an urgent-read window (claunch-az31y.2.1.2): the
        // refresh a press starts goes to /api/batch, not to the GET route, so
        // this answer has to carry the paths the way the daemon does --
        // {answers, errors, statuses} keyed by path. A bare {} reads as "no
        // such request" and drops the reminder the press just filed.
        const { paths } = JSON.parse(route.request().postData() || '{}');
        const answers = Object.fromEntries((paths || []).map(p => [p, answerFor(p)]));
        return route.fulfill({ json: { answers, errors: {}, statuses: {} } });
      }
      if (url.pathname.startsWith('/api/')) {
        return route.fulfill({ json: answerFor(url.pathname) });
      }
      const name = url.pathname === '/' ? 'index.html' : url.pathname.replace('/static/', '');
      let content = fs.readFileSync(path.join(root, name));
      if (name === 'app.js') content = content.toString().replace(/^boot\(\);$/m, '');
      await route.fulfill({ body: content, contentType: name.endsWith('.js') ? 'text/javascript'
        : name.endsWith('.css') ? 'text/css' : 'text/html' });
    });
    await page.goto('http://gate.test/');
    // Reads go one by one, so the route above sees each path.
    await page.evaluate(() => { window.batchable = () => false; });

    const texts = (host, sel) => host.locator(sel)
      .evaluateAll(nodes => nodes.map(n => n.textContent.trim()));

    // Every gate poll run against an empty board: each reconciles its own keys
    // away, so the next kind starts from no card at all.
    const clearAll = async () => {
      active = null;
      await page.evaluate(async () => {
        for (const refresh of [refreshRestartGate, refreshGotoGate, refreshReposyncGate,
          refreshSpawnGate, refreshResumeGate, refreshKillGate, refreshAdoptGate, refreshExecuteGate, refreshFleetGate,
          refreshMeshJoinGate,
          refreshNudgeGate, refreshWorkspaceGate, refreshBroadcastGate,
          refreshTreeRequestGate]) await refresh();
        applyRunGate([], []);
      });
      await page.waitForFunction(() => document.querySelectorAll('.notice.gate').length === 0);
    };

    // A corner card opens collapsed on every width now (user, 2026-11-12):
    // one row of title, one of answers, and Hide / Remind / the back press
    // behind the fold. Expand it before reading what it carries.
    // The card has no toggle of its own any more (claunch-u7mcb A): the
    // header's switch opens every card on the strip, so "expand" is that one
    // press rather than a press on this card.
    const expand = async () => {
      await page.evaluate(() => {
        if (!noticeFoldDefaultExpanded()) {
          noticeFoldDefaultSet(true);
          noticeFoldScan();
        }
      });
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
    };

    for (const kind of Object.keys(RECORDS)) {
      await clearAll();
      active = kind;
      await page.evaluate(async ({ kind, record }) => {
        if (kind === 'ask') return applyRunGate([record], []);
        const refresh = { restart: refreshRestartGate, goto: refreshGotoGate,
          reposync: refreshReposyncGate, spawn: refreshSpawnGate, resume: refreshResumeGate,
          kill: refreshKillGate, adopt: refreshAdoptGate, execute: refreshExecuteGate, fleet: refreshFleetGate, meshjoin: refreshMeshJoinGate, nudge: refreshNudgeGate,
          workspace: refreshWorkspaceGate, broadcast: refreshBroadcastGate,
          treereq: refreshTreeRequestGate };
        await refresh[kind]();
      }, { kind, record: RECORDS[kind]() });
      const card = page.locator('.notice.gate');
      await card.waitFor();
      assert.equal(await page.locator('.notice.gate').count(), 1, `${kind}: one card`);
      // A corner card opens collapsed, and the reason sits in the brief
      // behind the toggle (claunch-qf41a, and the collapsed mode of
      // 2026-11-12).
      await expand(card);
      const text = await card.innerText();
      assert.ok(text.includes(SAYS[kind]),
        `${kind}: the card on screen is this kind — looked for ${JSON.stringify(SAYS[kind])} ` +
        `in ${JSON.stringify(text.slice(0, 300))}`);
      // The assertion this file was written for: this kind's own builder drew
      // the aside group. A builder that stops calling `gateAsideActions` — or
      // reaches for `gateHideButton` alone — leaves this empty or short here.
      // Since claunch-0uwor the group's Hide is MOVED into the card's fixed
      // controls row (`.notice-controls`, the top of the card) and the waits
      // stay on the answers row, so the group in `.gate-actions` is the waits
      // and Hide is counted where it now stands — a builder that stops
      // drawing either one still fails here.
      assert.deepEqual(await texts(card, '.gate-actions > .gate-aside button'), ASIDE.slice(1),
        `${kind}: the card carries the three reminder waits`);
      assert.deepEqual(await texts(card, '.notice-controls .gate-hide'), ['Hide'],
        `${kind}: the card carries Hide, in the fixed controls row`);
      // The panel row answers for the same card, and the waits it offers are
      // the card's own, in the card's order (claunch-gnlui).
      const row = await page.evaluate(({ kind, rec }) => {
        const node = noticePanelGateRow(kind, rec);
        return [...node.querySelectorAll('.gate-remind button')].map(b => b.textContent.trim());
      }, { kind, rec: RECORDS[kind]() });
      assert.deepEqual(row, ASIDE.slice(1),
        `${kind}: the panel row offers the card's reminder waits`);
    }

    // A reminder pressed on a kind that is not the spawn gate: the card goes
    // and the wait is filed under that kind and that request. Drawn labels
    // alone would pass a build where the buttons were wired to nothing.
    await clearAll();
    active = 'resume';
    await page.evaluate(async () => refreshResumeGate());
    const resumeCard = page.locator('.notice.gate');
    await resumeCard.waitFor();
    await expand(resumeCard);
    await resumeCard.getByRole('button', { name: '1h', exact: true }).click();
    await resumeCard.waitFor({ state: 'detached' });
    assert.equal(await page.evaluate(() => (gateRemindIds.get('resume:s1') || {}).after), 3600000,
      'the reminder is filed under the kind that drew the card');
    await page.evaluate(() => gateRemindClear('resume', 's1'));
    await clearAll();

    // The list above is every gate kind NOTICE_SOURCES names: a kind added
    // there is uncovered here until it gets a record, a sentence and an aside
    // group — which is what makes this file a per-kind check rather than one
    // more check of the kind someone happened to test.
    const gateKinds = await page.evaluate(() => NOTICE_SOURCES.filter(s => s.gate).map(s => s.id));
    assert.deepEqual(Object.keys(RECORDS).sort(), gateKinds.slice().sort(),
      'every gate kind in NOTICE_SOURCES is drawn here');

    // The restart card carries its request id as a getter, not a value
    // (`() => restartGateRid`, because the id is not known when the card is
    // built). The header's `3/7 · N unread` used to read the mark through
    // String(rid) and so counted this card as unread for ever; resolve the
    // getter the way the Hide press does and the mark lands (s7528-b,
    // th-c1306e).
    await clearAll();
    active = 'restart';
    await page.evaluate(() => refreshRestartGate());
    await page.locator('.notice.gate').waitFor();
    const restartPos = () => page.evaluate(() => document.getElementById('notice-head-pos').textContent);
    assert.equal(await restartPos(), '1/1 · 1 unread',
      'the restart card starts unread in the header position');
    await page.evaluate(() => gateMarkRead('restart', 'r1', true));
    await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
    assert.equal(await restartPos(), '1/1',
      'and reading it drops out of the unread half, as for any other gate');
    await page.evaluate(() => gateMarkRead('restart', 'r1', false));
    await clearAll();

    assert.deepEqual(errors, []);
    console.log(`gateaside_browser: ok (${Object.keys(RECORDS).length} gate kinds: card aside group, panel row waits)`);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
