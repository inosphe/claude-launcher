/* One browser for every harness a pytest process runs (claunch-0azlx).

   On this machine (WSL2, chrome-headless-shell 1248) a freshly launched
   browser often draws no frame for a long time -- 3 of 5 launches drew their
   first frame after 94-102 s -- and once frames come they keep coming, on new
   pages and new contexts too (0-10 ms, 5 of 5). Cause unknown. A harness that
   launches its own browser pays that wait each time; a harness that connects
   to a browser that has already drawn pays it never.

   So the gate (tests/test_web_topology.py) starts this once per pytest process:
   it launches a browser server, waits for a blank page's first frame, prints
   one line, and stays up until its stdin closes (the gate holds the pipe and
   closes it at exit, or the gate's process dies and the pipe closes with it).

     WS <endpoint>   frames flow; harnesses connect with CLAUNCH_BROWSER_WS
     NOFRAME         no frame within the limit (argv[2], ms)
     ERROR <message> the server could not start

   Harnesses connect through harness_timeout.cjs, which turns
   `chromium.launch(...)` into `chromium.connect(<endpoint>)` while
   CLAUNCH_BROWSER_WS is set. */
const { chromium } = require(process.env.CLAUNCH_PLAYWRIGHT || "playwright");

(async () => {
  const limit = Number(process.argv[2]) || 120000;
  const server = await chromium.launchServer({ headless: true });
  const stop = async () => {
    try { await server.close(); } catch { /* already gone */ }
    process.exit(0);
  };
  process.stdin.on("end", stop);
  process.stdin.on("close", stop);
  process.stdin.resume();
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);

  const browser = await chromium.connect(server.wsEndpoint());
  const page = await browser.newPage();
  const ms = await page.evaluate((limit) => new Promise((resolve) => {
    const t0 = performance.now();
    const timer = setTimeout(() => resolve(-1), limit);
    requestAnimationFrame(() => { clearTimeout(timer); resolve(performance.now() - t0); });
  }), limit);
  await browser.close();  // a connected browser: this disconnects, the server stays
  if (ms < 0) {
    console.log("NOFRAME");
    await stop();
    return;
  }
  console.log(`WS ${server.wsEndpoint()} ${Math.round(ms)}`);
})().catch((error) => {
  console.log(`ERROR ${String(error && error.message || error).split("\n")[0]}`);
  process.exit(1);
});
