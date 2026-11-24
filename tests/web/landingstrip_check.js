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

console.log('landing strip: one container for the two landing answers, ids and aria-controls intact');
