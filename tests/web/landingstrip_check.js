/* The landing strip: are the two landing answers actually in one place?

   `landingwait_browser.cjs` measures whether `#term-landing` is visible, what
   its summary says, and whether the keyboard opens it. It never looks at a
   parent, so a layout that splits the two answers across the header is green
   there. This check is the one that measures the placement itself
   (claunch-mlarx.1):

     1. `#term-landing` and the leader's queue button share ONE parent.
     2. `#term-landingq` sits where the choice says it sits (the same strip,
        or the header's own row below it) -- the assertion names which.
     3. The queue button's `aria-controls` names the queue line's id, so
        moving the line cannot silently break the disclosure.

   It reads index.html's real header markup, not a copy: the strip lives in
   the `<template>`, and a hand-built row would agree with whatever this
   check expects.

   The queue pair is REQUIRED, so this check is RED until s7396's
   `#term-landingq`/`#term-landingqbtn` land. That red is the measurement, not
   an accident: a check that stayed quiet while one of the two answers was
   missing would be green on the container-only commit, which is exactly the
   state this round exists to leave behind. */
const assert = require('node:assert/strict');
const { headerMarkup } = require('./header_fixture.cjs');

/* The header's child elements, in document order, as {tag, id, class,
   ariaControls}. A single-pass tokenizer rather than a DOM: this runs under
   plain node with no browser, and the markup it reads is one hand-written
   template whose tags do not nest ambiguously at the depth we need (no
   `<div>` inside an attribute value).

   HTML comments are stripped FIRST, and that is load-bearing: the header's
   comments are prose that names elements (`<!-- ... the <details> says ...
   -->`), so a tokenizer that reads them as markup pushes an element that is
   never closed and every later parent comes out wrong. The first version of
   this file did exactly that -- it reported the queue button's parent as
   `details`, which is the comment's tag, not the strip's. */
function elementsIn(html) {
  const withoutComments = html.replace(/<!--[\s\S]*?-->/g, "");
  const out = [];
  const stack = [];
  const tag = /<(\/?)([a-zA-Z][\w-]*)((?:\s+[^<>]*?)?)(\/?)>/g;
  let m;
  while ((m = tag.exec(withoutComments)) !== null) {
    const [, close, name, attrs, selfClose] = m;
    const lower = name.toLowerCase();
    if (close) {
      for (let i = stack.length - 1; i >= 0; i--) {
        if (stack[i].name === lower) { stack.length = i; break; }
      }
      continue;
    }
    const id = /\bid="([^"]*)"/.exec(attrs);
    const cls = /\bclass="([^"]*)"/.exec(attrs);
    const controls = /\baria-controls="([^"]*)"/.exec(attrs);
    const parent = stack.length ? stack[stack.length - 1].id || stack[stack.length - 1].name : null;
    const node = {name: lower, id: id ? id[1] : "", id0: id ? id[1] : "", className: cls ? cls[1] : "",
      ariaControls: controls ? controls[1] : "", parent};
    if (id) node.id = id[1];
    out.push(node);
    if (!selfClose && lower !== "input" && lower !== "br" && lower !== "img") {
      stack.push({name: lower, id: id ? id[1] : ""});
    }
  }
  return out;
}

const nodes = elementsIn(headerMarkup());
const byId = (id) => nodes.find((n) => n.id === id) || null;

const landing = byId('term-landing');
assert.ok(landing, '#term-landing must exist in the header template');
const strip = byId('term-landing-strip');
assert.ok(strip, '#term-landing-strip must exist -- the container the two answers share');
assert.equal(landing.parent, 'term-landing-strip',
  '#term-landing must be a child of #term-landing-strip, not a loose header item');

// The strip does not answer for either child: it is a place. `landing-wait.js`
// rewrites only its own descendants, so a strip that the renderer also wrote
// would be written by two renderers.
assert.equal(strip.id, 'term-landing-strip',
  'the strip is its own element -- not #term-landing renamed');
assert.equal(strip.ariaControls, '', 'the strip owns no aria-controls; each display names its own target');

const queueBtn = byId('term-landingqbtn');
const queueLine = byId('term-landingq');
// Both are REQUIRED, not optional. A check that stays quiet while the pair is
// absent cannot tell "one place, two answers" from "one answer alone": it
// would be green on the container-only commit, which is precisely the state
// the pair is supposed to fix. So this check is red until the leader's queue
// lands beside the progress display (s7396's claunch-h1gi4.3), and that red
// is the honest measurement -- not a pending note.
assert.ok(queueBtn, '#term-landingqbtn must exist: the strip exists to hold BOTH landing answers, '
  + 'so a tree with only #term-landing has not done claunch-mlarx.1 yet');
assert.ok(queueLine, '#term-landingq must exist beside #term-landing for the same reason');
{
  assert.equal(queueBtn.parent, 'term-landing-strip',
    '#term-landingqbtn must be a sibling of #term-landing inside #term-landing-strip');
  // Which parent the queue LINE keeps is the round's decision, and the
  // assertion names it rather than accepting either: the line is inside the
  // strip too (the container is the row; a line under the header would be a
  // second place to read the same fact).
  assert.equal(queueLine.parent, 'term-landing-strip',
    '#term-landingq must live in the same strip -- the point of claunch-mlarx.1 is one place');
  assert.equal(queueBtn.ariaControls, queueLine.id,
    'the queue button must point at the queue line by id; moving the line must not orphan aria-controls');
  assert.notEqual(queueLine.id, landing.id, 'the two displays keep distinct ids');
}

// The ids the two renderers look up by name are still the ids they look up.
const app = require('node:fs').readFileSync(
  require('node:path').join(__dirname, '../../src/claude_launcher/web/static/landing-wait.js'), 'utf8');
assert.match(app, /for \(const id of \["term-landing", "mobile-landing"\]\)/,
  'landing-wait.js must still find #term-landing by name in both places');

// The strip is `display: contents` (claunch-mlarx.1.3). A box of its own made
// it one fixed-width header item: toolbar.js's fitter could not shrink it,
// and the queue button and line inside it were out of the fitter's reach
// (at 400px the menu held 28 items instead of 22). Four facts pin it:
//   * the strip's own rule says `display: contents` and nothing else that
//     would give it a box;
//   * no rule sets the strip `display: none` -- with `contents`, a later
//     `:has(...)`-hiding rule would win and remove BOTH answers from the row
//     whenever its condition misfired, and an empty `contents` strip takes no
//     gap, so the rule has no job left.
//   * toolbar.js flattens it (FLATTEN), the other half of the same change.
{
  const fs = require('node:fs');
  const path = require('node:path');
  const css = fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/style.css'), 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '');
  const rules = [...css.matchAll(/([^{}]*)\{([^{}]*)\}/g)]
    .map(([, sel, body]) => ({sel: sel.trim(), body: body.trim()}))
    .filter((r) => /\.term-landing-strip\b|#term-landing-strip\b/.test(r.sel));
  const own = rules.filter((r) => r.sel === '.term-landing-strip');
  assert.equal(own.length, 1, 'exactly one rule for .term-landing-strip itself, found ' + own.length);
  assert.match(own[0].body, /^display:\s*contents;?$/,
    'the strip must be `display: contents` and only that: got `' + own[0].body + '`');
  // One state is the exception, and it is named: while the landing detail is
  // open (`#term-header.landing-open`, claunch-pens8) the strip is a box
  // again -- the header's full-width second row, which toolbar.js skips as a
  // row item. Any other selector giving the strip a display takes it off the
  // flattened row while it is closed.
  for (const r of rules) {
    if (/\.landing-open\b/.test(r.sel)) continue;
    assert.doesNotMatch(r.body, /display:\s*(?![\s]|contents)/,
      'no rule may give the strip another display (it would take it off the fitter\'s flattened row): `'
      + r.sel + ' { ' + r.body + ' }`');
  }
  const open = rules.filter((r) => r.sel === '#term-header.landing-open #term-landing-strip');
  assert.equal(open.length, 1, 'one open-state rule for the strip');
  assert.match(open[0].body, /\bdisplay:\s*flex\b/,
    'open, the strip must be a box (`display: flex`): `display: contents` gives its full-width flex-basis nothing to apply to');
  // The strip's children are row items, so they are `flex: none` like every
  // other row item. Without it the browser shrinks `#term-landing`
  // (min-width: 0) to a few px behind the fitter, which reads the shrunk
  // width as room: measured 216px -> 2px at 1200px (claunch-mlarx.1.3).
  // Read on the session header's own rule (`#term-header > *`); the canvas
  // tile's mirror (`.term-header > *`) is kept in step by mirror_header_css.py.
  const rowRule = [...css.matchAll(/([^{}]*)\{([^{}]*)\}/g)]
    .map(([, sel, body]) => ({sels: sel.split(',').map((x) => x.trim()), body}))
    .filter((r) => r.sels.includes('#term-header > *'));
  assert.equal(rowRule.length, 1, 'one `#term-header > *` rule, found ' + rowRule.length);
  assert.ok(rowRule[0].sels.includes('.term-landing-strip > *') && /\bflex:\s*none\b/.test(rowRule[0].body),
    'the strip\'s children must be `flex: none` like the header\'s own row items (`.term-landing-strip > *`)');
  // The queue line is the header's second row while it shows (user decision
  // line-width ④, claunch-mlarx.1.3): on the menu row it was `flex: 0 1 auto`
  // and the browser cut it to a 21-45px stub before the fitter acted. It is
  // absolutely placed in a band the header's bottom padding reserves; a
  // wrapping header moved `term-more` to a third row wherever the fitter had
  // nothing left to move (360px and below).
  const all = [...css.matchAll(/([^{}]*)\{([^{}]*)\}/g)].map(([, sel, body]) => ({sel: sel.trim(), body}));
  for (const r of all.filter((r) => /\.landingq-open\b/.test(r.sel)))
    assert.doesNotMatch(r.body, /flex-wrap:\s*wrap/, 'landingq-open must not wrap the header: `' + r.sel + '`');
  const band = all.filter((r) => r.sel === '#term-header.landingq-open:not(.landing-open)');
  assert.equal(band.length, 1, 'one rule reserving the band under the menu row, found ' + band.length);
  assert.match(band[0].body, /padding-bottom:\s*calc\(16px \+ var\(--lq-row\)\)/, 'the band is --lq-row plus the 8px gap and 8px padding');
  const line = all.filter((r) => r.sel === '#term-header.landingq-open:not(.landing-open) #term-landingq');
  assert.equal(line.length, 1, 'one rule placing the queue line in the band, found ' + line.length);
  assert.match(line[0].body, /position:\s*absolute/, 'the queue line is out of the row flow');
  assert.match(line[0].body, /bottom:\s*8px/, 'the queue line sits in the band');
  assert.match(line[0].body, /right:\s*var\(--tb-reserve/, 'the queue line ends where the row items end (the details lane)');
  assert.match(line[0].body, /\bmax-width:\s*none\b/, 'the row-item width cap must not apply on its own line');
  assert.match(line[0].body, /height:\s*var\(--lq-row\)/, 'the line height is the --lq-row the band and details offset are computed from');
  // `#term-details` is placed at the header's middle (`top: 50%`); with the
  // band it is moved back to the menu row's middle.
  const det = all.filter((r) => r.sel === '#term-header.landingq-open:not(.landing-open) #term-details');
  assert.equal(det.length, 1, 'one rule keeping #term-details on the menu row under landingq-open, found ' + det.length);
  assert.match(det[0].body, /top:\s*calc\(50% - \(var\(--lq-row\) \+ 8px\) \/ 2\)/, 'the details chip moves up by half the band');
  const appJs = fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/app.js'), 'utf8');
  assert.match(appJs, /classList\.toggle\("landingq-open", show\)/,
    'renderTermLandingQ must set `landingq-open` on the header exactly while the line shows');
  const toolbar = fs.readFileSync(path.join(__dirname, '../../src/claude_launcher/web/static/toolbar.js'), 'utf8');
  const flatten = /const FLATTEN = \[([^\]]*)\]/.exec(toolbar);
  assert.ok(flatten, 'toolbar.js must declare FLATTEN, the containers fit() works inside');
  assert.match(flatten[1], /"term-landing-strip"/, 'toolbar.js FLATTEN must name term-landing-strip');
}

console.log('landing strip: one container for the two landing answers, ids and aria-controls intact');
