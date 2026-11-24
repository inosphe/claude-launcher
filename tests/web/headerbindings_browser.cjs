/* The page's own script finds its header controls.

   Stage A moved the header's markup into a template and has app.js mount the
   session screen's copy before its listeners run (session-header.js, contract
   `claunch-canvas-view-mode-e6w1s` 4절 단계 A). The failure this guards is
   quiet: if the mount happens after the first `$("term-…")` lookup, that
   lookup returns null, the listener is never attached, and the control is
   simply dead — no error, no warning.

   So this loads real app.js on the real markup and requires that the page's
   own bindings exist: every element app.js attaches a listener to by
   `$("term-…")` must be in the document. It counts those bindings from the
   source, so a new one is covered the day it is written. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");

const root = path.join(__dirname, "../../src/claude_launcher/web/static");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const app = fs.readFileSync(path.join(root, "app.js"), "utf8");

/* Every id inside the header template, read from index.html. The page binds
   many other `term-*` elements too (the composer, the split bar, the floating
   session window) and those are not the header's. */
function headerIds(src) {
  const open = '<template id="term-header-template">';
  const at = src.indexOf(open);
  const body = src.slice(at + open.length, src.indexOf("</template>", at));
  return new Set([...body.matchAll(/id="([^"]+)"/g)].map((m) => m[1]));
}

/* The ids app.js binds directly AND that belong to the header:
   `$("term-x").addEventListener(...)`. A header control the page never binds
   is not this harness's business (it may be bound through a delegation). */
function boundHeaderIds(src, header) {
  const ids = new Set();
  const re = /\$\("(term-[a-z0-9-]+)"\)\??\.addEventListener/g;
  for (const m of src.matchAll(re)) if (header.has(m[1])) ids.add(m[1]);
  return [...ids].sort();
}

(async () => {
  const ids = boundHeaderIds(app, headerIds(html));
  assert(ids.length >= 30,
    `only ${ids.length} header controls are bound by app.js; the scrape is wrong`);

  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    const tpl = html.indexOf('<template id="term-header-template">');
    const shell = html.slice(
      html.indexOf('<div id="term-header-host"></div>'),
      html.indexOf('<div id="term-header-host"></div>') + '<div id="term-header-host"></div>'.length);
    const tplEnd = html.indexOf("</template>", tpl) + "</template>".length;
    /* Served from an http origin, not setContent(): app.js reads
       localStorage at load (the login token) and a blank origin throws there
       before its listeners run, which would make this harness measure the
       fixture rather than the page. Everything else is answered empty. */
    await page.route("**/*", (route) => {
      const url = route.request().url();
      if (url.endsWith("/index.html") || url === "http://cli.test/") {
        return route.fulfill({
          contentType: "text/html",
          body: `<!doctype html><meta charset="utf-8"><div id="layout">`
            + shell + html.slice(tpl, tplEnd) + "</div>",
        });
      }
      if (url.endsWith("/style.css")) {
        return route.fulfill({
          contentType: "text/css",
          body: fs.readFileSync(path.join(root, "style.css"), "utf8"),
        });
      }
      if (url.endsWith("/session-header.js") || url.endsWith("/app.js")) {
        const name = url.split("/").pop();
        return route.fulfill({
          contentType: "text/javascript",
          body: fs.readFileSync(path.join(root, name), "utf8"),
        });
      }
      return route.fulfill({ contentType: "text/plain", body: "" });
    });
    await page.goto("http://cli.test/");
    await page.addStyleTag({ path: path.join(root, "style.css") });
    // app.js is the thing under test: its `SessionHeader.boot()` runs at the
    // top and its listeners follow. Loaded on the fixture, it fails later (no
    // daemon, no route table) — which is fine, and is why errors below are
    // filtered to the ones that would mean the header never appeared.
    await page.addScriptTag({ path: path.join(root, "session-header.js") });
    await page.addScriptTag({ path: path.join(root, "app.js") }).catch(() => {});

    const missing = await page.evaluate(
      (names) => names.filter((n) => !document.getElementById(n)), ids);
    assert.deepEqual(missing, [],
      `app.js binds ${missing.length} header controls that are not in the document ` +
      `after the mount: ${missing.join(", ")}`);

    // And the mount is the one the page expects: the bar the listeners sit in.
    const shape = await page.evaluate(() => {
      const bar = document.getElementById("term-header");
      return {
        inHost: bar.parentElement.id,
        controls: bar.querySelectorAll("button, input, .badge, span[id]").length,
        hidden: bar.classList.contains("hidden"),
      };
    });
    assert.equal(shape.inHost, "term-header-host",
      "the mounted header is not inside #term-header-host");
    assert(shape.controls >= 45, `the mounted header holds only ${shape.controls} controls`);
    assert.equal(shape.hidden, true,
      "the header starts shown; the page decides when it is up (syncTermHeader)");

    /* app.js keeps going on this fixture until it reaches a part of the page
       the fixture does not have (a route table, a socket), and that failure is
       this harness's own limit, not the header's. What must not happen is a
       null read of a header element: that would mean a listener ran before
       the mount. */
    const headerErrors = errors.filter((e) => /term-|term-header/i.test(e));
    assert.deepEqual(headerErrors, [],
      "app.js touched a header element that was not there: " + headerErrors.join(" | "));
    assert.equal(await page.evaluate(() => SessionHeader.mounts.length), 1,
      "app.js's own boot did not run, or ran more than once");
    console.log(`header bindings: all ${ids.length} ids app.js binds are present `
      + `in one mount of ${shape.controls} controls`);
  } finally {
    await browser.close();
  }
})();
