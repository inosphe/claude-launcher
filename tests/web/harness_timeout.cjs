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

/* Make the budget the default timeout of every page and context `browser`
   opens (claunch-pti7f.2), never below Playwright's own 30000 ms. A wait
   that names no timeout otherwise stays at 30000 ms, which the job's 120 s
   never reaches; and one that took 15-30 s must not start timing out in a
   run that sets nothing. Every harness wraps what `chromium.launch`
   returns: `budgeted(await chromium.launch(...))`. `browser.newPage` opens
   its own context, so its page is set too. */
function budgeted(browser) {
  const newContext = browser.newContext.bind(browser);
  const newPage = browser.newPage.bind(browser);
  browser.newContext = async (...args) => {
    const context = await newContext(...args);
    context.setDefaultTimeout(atLeast(PLAYWRIGHT_DEFAULT));
    return context;
  };
  browser.newPage = async (...args) => {
    const page = await newPage(...args);
    page.setDefaultTimeout(atLeast(PLAYWRIGHT_DEFAULT));
    return page;
  };
  return browser;
}

module.exports = { HARNESS_TIMEOUT, atLeast, budgeted };
