/* Can the header fitter reach every control it is told to move?

   toolbar.js's `fit()` builds its item list from the header's children and,
   for the containers named in FLATTEN, from their children. A control that
   MINIMIZE_ORDER, ROW_PINNED or the glyph table names but that sits one
   level deeper, inside some other container, is never iconified and never
   overflowed: its entry is dead and nothing reports it. PR #1380
   (claunch-mlarx.1) did exactly that -- it moved `#term-landingqbtn` and
   `#term-landingq` into `#term-landing-strip` without flattening the strip,
   and the 400px leader header kept 28 menu items instead of 22
   (claunch-mlarx.1.3). The browser harness that would show it runs only
   after landing, so this check is the landing gate's measurement.

   It reads toolbar.js's own lists and index.html's real header template,
   resolves each element's name the way `key()` does (id, then `data-sh`,
   then its first `term-` class), and requires every named control that the
   template contains to be a direct child of `#term-header` or of a FLATTEN
   container. Controls the template does not contain (built by script) are
   out of its reach and listed, not failed. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { headerMarkup, ROOT } = require('./header_fixture.cjs');

const toolbar = fs.readFileSync(path.join(ROOT, 'toolbar.js'), 'utf8');

function stringsOf(name, open, close) {
  const at = toolbar.indexOf(`const ${name} = ${open}`);
  assert.ok(at >= 0, `toolbar.js must declare ${name}`);
  const end = toolbar.indexOf(close, at);
  return [...toolbar.slice(at, end).matchAll(/"([^"]+)"/g)].map((m) => m[1]);
}
const MINIMIZE_ORDER = stringsOf('MINIMIZE_ORDER', '[', '];');
const ROW_PINNED = stringsOf('ROW_PINNED', 'new Set([', ']);');
const FLATTEN = stringsOf('FLATTEN', '[', '];');
// The glyph table's keys: `"term-x": "glyph"` pairs inside the icons object.
const iconsAt = toolbar.indexOf('"term-reviewreq": "⚖"');
assert.ok(iconsAt >= 0, 'toolbar.js glyph table not found (anchor "term-reviewreq": "⚖")');
const iconsLine = toolbar.slice(toolbar.lastIndexOf('\n', iconsAt), toolbar.indexOf('\n', iconsAt));
const ICONS = [...iconsLine.matchAll(/"(term-[\w-]+)":\s*"/g)].map((m) => m[1]);
assert.ok(MINIMIZE_ORDER.length > 20 && FLATTEN.length >= 1 && ICONS.length > 5,
  'the lists were read: ' + JSON.stringify({order: MINIMIZE_ORDER.length, flatten: FLATTEN, icons: ICONS.length}));

// fit() must actually flatten by FLATTEN; a list nobody reads proves nothing.
assert.match(toolbar, /const flat = \(el\) => [^\n]*FLATTEN\.some\(cls => el\.classList\.contains\(cls\)\)/,
  'fit() must decide what to flatten from FLATTEN');
assert.match(toolbar, /header\.children\]\.flatMap\(el => flat\(el\) \? \[\.\.\.el\.children\] : \[el\]\)/,
  'fit() must build its items from header.children, flattening what `flat` names');

/* Elements with their parent element, in document order. Comments are
   stripped first: header comments name tags in prose. */
function elementsIn(html) {
  const src = html.replace(/<!--[\s\S]*?-->/g, '');
  const tag = /<(\/?)([a-zA-Z][\w-]*)((?:\s+[^<>]*?)?)(\/?)>/g;
  const VOID = new Set(['input', 'br', 'img', 'hr', 'meta', 'link', 'source', 'wbr']);
  const out = [];
  const stack = [];
  let m;
  while ((m = tag.exec(src)) !== null) {
    const [, close, name, attrs, selfClose] = m;
    const lower = name.toLowerCase();
    if (close) {
      for (let i = stack.length - 1; i >= 0; i--) if (stack[i].tag === lower) { stack.length = i; break; }
      continue;
    }
    const attr = (a) => { const r = new RegExp(`\\b${a}="([^"]*)"`).exec(attrs); return r ? r[1] : ''; };
    const classes = attr('class').split(/\s+/).filter(Boolean);
    const node = {tag: lower, id: attr('id'), sh: attr('data-sh'), classes,
      parent: stack.length ? stack[stack.length - 1] : null};
    node.key = node.id || node.sh || classes.find((c) => c.startsWith('term-')) || '';
    out.push(node);
    if (!selfClose && !VOID.has(lower)) stack.push(node);
  }
  return out;
}

const nodes = elementsIn(headerMarkup());
const header = nodes[0];
assert.equal(header.id, 'term-header', 'the template starts with #term-header');
const isFlatten = (n) => n && FLATTEN.some((cls) => n.classes.includes(cls));
const reachable = (n) => n.parent === header || (isFlatten(n.parent) && n.parent.parent === header);

const named = [...new Set([...MINIMIZE_ORDER, ...ROW_PINNED, ...ICONS])];
const unreachable = [];
const absent = [];
for (const name of named) {
  // The outermost element carrying the name is the one fit() would meet.
  const hits = nodes.filter((n) => n.key === name && n !== header);
  const top = hits.filter((n) => !hits.some((h) => h !== n && isAncestor(h, n)));
  if (!top.length) { absent.push(name); continue; }
  for (const n of top) {
    if (!reachable(n)) unreachable.push(`${name} (parent: ${describe(n.parent)})`);
  }
}
function isAncestor(a, n) { for (let p = n.parent; p; p = p.parent) if (p === a) return true; return false; }
function describe(n) { return n ? (n.id ? '#' + n.id : n.tag + (n.classes.length ? '.' + n.classes.join('.') : '')) : 'none'; }

assert.deepEqual(unreachable, [],
  'controls toolbar.js names but fit() never meets -- flatten their container (FLATTEN) or move them: '
  + unreachable.join(', '));

// Every FLATTEN container must be a header child, or flattening it does nothing.
for (const cls of FLATTEN) {
  const c = nodes.filter((n) => n.classes.includes(cls));
  assert.ok(c.length, `FLATTEN names .${cls} but the header template has no such element`);
  for (const n of c) assert.equal(n.parent, header, `.${cls} must be a direct child of #term-header`);
}

// The leader's queue pair (claunch-mlarx.1.3) is named, present and reachable.
for (const name of ['term-landing', 'term-landingq', 'term-landingqbtn']) {
  assert.ok(!absent.includes(name), `${name} must be in the header template`);
}
// The queue LINE is not ranked: while it shows it is the header's second row
// (style.css `landingq-open`, user decision line-width ④), so fit() leaves it
// out and only its button iconifies and overflows. A rank for it would be a
// name the fitter never moves.
assert.ok(MINIMIZE_ORDER.indexOf('term-landingqbtn') >= 0,
  'the queue button has a place in MINIMIZE_ORDER (it iconifies and overflows)');
assert.equal(MINIMIZE_ORDER.indexOf('term-landingq'), -1,
  'the queue line is the second row, not a ranked row item (MINIMIZE_ORDER must not name it)');
assert.match(toolbar, /key\(el\) === "term-landingq"/,
  'fit() must leave the queue line out of the row items (it is a line of its own)');
assert.ok(ROW_PINNED.includes('term-landing') && !ROW_PINNED.includes('term-landing-strip'),
  'ROW_PINNED pins #term-landing itself; the strip is a container, not an item');

console.log(`toolbar reach: ${named.length - absent.length} named controls reachable by fit(); `
  + `not in the template (script-built): ${absent.join(', ') || 'none'}`);
