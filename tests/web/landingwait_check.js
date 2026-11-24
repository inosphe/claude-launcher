const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');
const summary = {textContent: ''}, detail = {textContent: ''};
const flags = new Set();
const box = {dataset: {}, open: true,
  classList: {toggle(k, value) { value ? flags.add(k) : flags.delete(k); },
    contains(k) { return flags.has(k); }},
  querySelector(s) { return s === 'summary' ? summary : detail; }};
const ctx = vm.createContext({console, Date, currentName: 'w', railClockSkew: 0,
  cflow2RailCache: {}, document: {getElementById() { return box; }, addEventListener() {}},
  window: {setInterval() {}}});
vm.runInContext(fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/landing-wait.js'), 'utf8'), ctx);
const ui = ctx.LandingWaitUi;
const now = Date.now() / 1000;
const v = {state: 'queued', message: '<img src=x onerror=alert(1)> 상황 설명', owner: 'leader',
  position: {index: 3, total: 7, provisional: false}, review_by: now + 600,
  expected_start: {earliest: now + 120, latest: now + 300}, updated_at: now,
  owner_state: 'running', issues: ['i1'], tip: 'abc'};
assert.match(ui.describe(v, now).summary, /3\/7.*2–5분/);
assert.match(ui.describe(v, now + 601).summary, /예상 미정.*갱신 필요/);
assert.doesNotMatch(ui.describe({...v, state: 'preview', expected_start: null}, now).summary, /처리 시작 예상/);
assert.match(ui.describe({...v, owner_state: 'hold'}, now).summary, /소유 세션 중지/);
assert.match(ui.describe({...v, partial: true}, now).summary, /일부 등록.*예상 미정/);
// Neither a gated flag nor an approval strip is needed to display progress.
ctx.cflow2RailCache.w = {gated: false, landing_wait: v};
ui.header();
assert.equal(flags.has('hidden'), false);
assert.match(summary.textContent, /착지 대기 3\/7/);
assert.match(detail.textContent, /<img src=x onerror=alert\(1\)>/);
assert.match(detail.textContent, /이슈: i1/);
ui.connection(false);
assert.match(summary.textContent, /연결 끊김/);
assert.doesNotMatch(summary.textContent, /처리 시작 예상/);
ui.connection(true);
ctx.currentName = 'other'; ui.header();
assert.equal(flags.has('hidden'), true);
assert.equal(box.open, false);
// Real page wiring: selection and rail refresh both update the header.
const app = fs.readFileSync(path.join(root, 'src/claude_launcher/web/static/app.js'), 'utf8');
assert.ok((app.match(/LandingWaitUi\?\.header\(\)/g) || []).length >= 2);
console.log('landing wait: ordering, expiry, lifecycle, offline, text-only details and session switch passed');
