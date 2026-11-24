/* The session header's markup, for harnesses that need the real bar.

   The header lives in `<template id="term-header-template">` because a canvas
   tile mounts a second copy of the same controls (contract
   `claunch-canvas-view-mode-e6w1s` 4절 단계 A, web/static/session-header.js).
   Its ids are unchanged, so what a harness wants is the template's contents —
   the same `#term-header` element the session screen ends up with.

   Slicing index.html between two other landmarks no longer works: the header
   is inside a template now, and a naive slice carries the `</template>` with
   it. Use this instead of a new slice; the last landmark-based slice that
   broke is why it exists.
*/
const fs = require("node:fs");
const path = require("node:path");

const ROOT = path.join(__dirname, "../../src/claude_launcher/web/static");

function indexHtml() {
  return fs.readFileSync(path.join(ROOT, "index.html"), "utf8");
}

/* The header element's outer HTML, ids intact. */
function headerMarkup(html) {
  const src = html || indexHtml();
  const open = '<template id="term-header-template">';
  const at = src.indexOf(open);
  if (at < 0) throw new Error("index.html has no #term-header-template");
  const end = src.indexOf("</template>", at);
  if (end < 0) throw new Error("#term-header-template is not closed");
  const inner = src.slice(at + open.length, end).trim();
  if (!inner.startsWith('<div id="term-header"')) {
    throw new Error("the template does not start with #term-header");
  }
  return inner;
}

module.exports = { headerMarkup, indexHtml, ROOT };
