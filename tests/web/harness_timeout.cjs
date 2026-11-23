/* The wait budget every browser harness uses, in milliseconds.

   Default 15000: what each harness spelled as a literal before claunch-ry8in,
   so a run that sets nothing (T0, T1, the T2 sweep) waits exactly as before.
   `tools/browser_job.py` sets CLAUNCH_HARNESS_TIMEOUT_MS=120000: on this
   machine the 15s `waitForFunction` budget flips between runs (cause unknown),
   and the job judges a harness by its green rate over repeats, which a budget
   that times out at random would turn into noise.

   A value that is not a positive number falls back to the default, so a typo
   cannot turn every wait into an immediate timeout. */
const raw = Number(process.env.CLAUNCH_HARNESS_TIMEOUT_MS);
const HARNESS_TIMEOUT = Number.isFinite(raw) && raw > 0 ? raw : 15000;

/* The budget, but never less than `ms`: a wait that used to name more than
   the default budget keeps what it had in a run that sets nothing (15000),
   and in browser_job's run (120000) it takes the budget like every other
   wait. The second half is the point of claunch-pti7f.2: the job raises the
   budget so that no wait times out at random, and a wait left at its old
   value would be the one wait the job's budget does not reach.
   Measured (claunch-pti7f.2, browser_job --timeout-ms 15000, 3 runs a side):
   paneoverlay_browser.cjs's 20000 ms wait cut to 15000 went from base 2/3 to
   tip 0/3. */
function atLeast(ms) {
  return Math.max(HARNESS_TIMEOUT, ms);
}

/* Playwright's own default timeout. */
const PLAYWRIGHT_DEFAULT = 30000;

/* The words a harness prints when its page never drew a frame. The gate in
   tests/test_web_topology.py looks for them: such a run is re-run with the
   longer budget like a wait timeout, and skipped if the frames still do not
   come -- it says nothing about the page under test. */
const NO_FRAMES = "host rAF starvation";

/* Wait until `page` has drawn a frame, at most HARNESS_TIMEOUT.

   On this machine (WSL2, chrome-headless-shell 1248) a freshly launched
   browser's first page often draws no frame for a long time: measured in
   claunch-0azlx, 3 of 5 launches drew their first frame after 94-102 s and
   2 of 5 at once; once frames came they kept coming, on the same page after
   new content and on a second page (0-17 ms). Cause unknown. Launch flags
   did not change it (--disable-gpu, --disable-gpu-compositing, both,
   --in-process-gpu, channel chromium: each went without a frame for 30 s in
   at least one of its runs).

   Without frames nothing that runs on requestAnimationFrame moves, and that
   is more than the page's own animation: Playwright's actionability check
   (click) and waitForFunction's default polling wait on frames too. So a
   harness that starts before the first frame fails at a line that has
   nothing to do with what it tests -- timelinecursor_browser.cjs failed 10
   of 10 runs that way (its 480 ms glide never ran, and the
   waitForFunction after the gate press never polled). The wait is per
   page, so it costs one frame (about 16 ms) once frames flow. */
async function awaitFrames(page) {
  const ms = await page.evaluate((limit) => new Promise((resolve) => {
    const t0 = performance.now();
    const timer = setTimeout(() => resolve(-1), limit);
    requestAnimationFrame(() => { clearTimeout(timer); resolve(performance.now() - t0); });
  }), HARNESS_TIMEOUT);
  if (ms < 0) {
    throw new Error(`browser frames unavailable within ${HARNESS_TIMEOUT}ms (${NO_FRAMES})`);
  }
  // A wait that took long is the cost this adds to the harness's run time;
  // say so, so a run's output shows where the time went.
  if (ms > 1000) console.log(`harness_timeout: first frame after ${Math.round(ms)} ms`);
  return page;
}

/* Make the budget the default timeout of every page and context `browser`
   opens (claunch-pti7f.2), never below Playwright's own 30000 ms. A wait
   that names no timeout otherwise stays at 30000 ms, which the job's 120 s
   never reaches; and one that took 15-30 s must not start timing out in a
   run that sets nothing. Every harness wraps what `chromium.launch`
   returns: `budgeted(await chromium.launch(...))`. `browser.newPage` opens
   its own context, so its page is set too.

   Every page it hands back has drawn a frame (awaitFrames, claunch-0azlx),
   including the pages of a context it opened. */
function budgeted(browser) {
  const newContext = browser.newContext.bind(browser);
  const newPage = browser.newPage.bind(browser);
  browser.newContext = async (...args) => {
    const context = await newContext(...args);
    context.setDefaultTimeout(atLeast(PLAYWRIGHT_DEFAULT));
    const contextPage = context.newPage.bind(context);
    context.newPage = async (...pageArgs) => awaitFrames(await contextPage(...pageArgs));
    return context;
  };
  browser.newPage = async (...args) => {
    const page = await newPage(...args);
    page.setDefaultTimeout(atLeast(PLAYWRIGHT_DEFAULT));
    return awaitFrames(page);
  };
  return browser;
}

/* While CLAUNCH_BROWSER_WS is set, `chromium.launch(...)` connects to that
   browser instead of starting one (claunch-0azlx): the gate starts one
   browser per pytest process (browser_server.cjs) and waits for its first
   frame once, so a harness does not pay the first-frame wait of a fresh
   browser (up to ~100 s here) on every run. Every harness requires this file
   (the static check in tests/test_web_topology.py), so this one place covers
   them all; the launch options a harness passes (headless, executablePath)
   do not apply to a browser it connects to, except two: a launch that
   names a different browser (`executablePath` or `channel` set to a value)
   launches its own as asked, since the server's browser is not the one it
   named. `headless` and `args` are dropped -- the server runs headless
   with Playwright's defaults. A connect that fails (the server died)
   launches its own too and says so on stderr, so one dead server costs
   each later harness one first-frame wait instead of failing all of them.
   `browser.close()` on a connected browser closes its contexts and
   disconnects; the server stays up for the next harness. */
const BROWSER_WS = process.env.CLAUNCH_BROWSER_WS || "";
if (BROWSER_WS) {
  let playwright = null;
  try {
    playwright = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");
  } catch { /* the harness will fail on its own require */ }
  if (playwright && playwright.chromium) {
    const { chromium } = playwright;
    const launch = chromium.launch.bind(chromium);
    chromium.launch = async (options) => {
      const o = options || {};
      if (o.executablePath || o.channel) return launch(options);
      try {
        return await chromium.connect(BROWSER_WS);
      } catch (error) {
        console.error(`harness_timeout: connect to the shared browser failed (${String(error && error.message || error).split("\n")[0]}); launching its own`);
        return launch(options);
      }
    };
  }
}

module.exports = { HARNESS_TIMEOUT, NO_FRAMES, atLeast, awaitFrames, budgeted };
