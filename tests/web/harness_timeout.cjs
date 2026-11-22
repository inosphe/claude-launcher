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

/* Make the budget the default timeout of every page and context `browser`
   opens (claunch-pti7f.2). A wait that names no timeout otherwise uses
   Playwright's own 30000 ms, which the job's 120 s never reaches. Every
   harness wraps what `chromium.launch` returns: `budgeted(await
   chromium.launch(...))`. `browser.newPage` opens its own context, so its
   page is set too. */
function budgeted(browser) {
  const newContext = browser.newContext.bind(browser);
  const newPage = browser.newPage.bind(browser);
  browser.newContext = async (...args) => {
    const context = await newContext(...args);
    context.setDefaultTimeout(HARNESS_TIMEOUT);
    return context;
  };
  browser.newPage = async (...args) => {
    const page = await newPage(...args);
    page.setDefaultTimeout(HARNESS_TIMEOUT);
    return page;
  };
  return browser;
}

module.exports = { HARNESS_TIMEOUT, budgeted };
