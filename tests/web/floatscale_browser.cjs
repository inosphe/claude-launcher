/* A floating panel has a layout scale of its own (claunch-arhf5.1.1): each
   window lays its body out at its own density inside the box it keeps, the
   way a per-panel DPI control would. The session window is excluded — it
   already has the grip, the size ownership and the font control.

   What this measures, on the shipped app.js and split-frame.js in Chromium:

     own     -- raising the scale changes how the body is laid out (a fixed
                200px probe draws larger) while the window's box on screen is
                the size the reader set;
     inside  -- the frame and its body stay inside the window at both ends of
                the range, and the body has nothing to scroll sideways;
     kept    -- a press writes the number into the session's layout, the way
                the box is remembered, and a second pane keeps its own;
     docked  -- a pane back in the column keeps the panel's own density
                (claunch-arhf5.4: the scale belongs to the panel, not to the
                window) and the control stays drawn there;
     switch  -- the conversation pane's tabs rename its window in place, and
                the scale moves to the kind it became, so the next load mounts
                it at the same density;
     excluded-- the session window carries no scale control.

   syncSplitPane is stubbed out: it opens panes from the daemon's answers, and
   this harness mounts the one frame it measures. Everything else — the frame,
   the control, the layout store — is the shipped code. */
const { chromium } = require("playwright");
const { HARNESS_TIMEOUT, budgeted } = require("./harness_timeout.cjs");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../../src/claude_launcher/web/static");

(async () => {
  const browser = budgeted(await chromium.launch({ headless: true }));
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 900 } });
    await page.addInitScript(() => { window.setInterval = () => 0; });
    await page.route("http://scale.test/**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith("/api/")) return route.fulfill({ json: {} });
      const name = url.pathname === "/" ? "index.html"
        : url.pathname.replace(/^\/static\//, "").replace(/^\//, "");
      let body;
      try { body = fs.readFileSync(path.join(root, name)); }
      catch { return route.fulfill({ status: 404, body: "" }); }
      if (name === "app.js") body = body.toString().replace(/^boot\(\);$/m, '');
      const type = name.endsWith(".js") ? "text/javascript"
        : name.endsWith(".css") ? "text/css" : "text/html";
      return route.fulfill({ body, contentType: type });
    });
    await page.goto("http://scale.test/");

    const setup = await page.evaluate(() => {
      window.__errors = [];
      try { localStorage.clear(); } catch { /* storage off */ }
      syncSplitPane = () => {};          // see the header comment
      currentName = "scale";
      // What syncSplitPane would have drawn for floating mode: the canvas
      // layer up and the page in its floating dress.
      document.getElementById("term-wf").classList.remove("hidden");
      document.body.classList.add("split-float");
      // Two windows, side by side, sized by hand: the harness is about what
      // happens inside a box, not about where app.js puts it.
      const layer = document.getElementById("term-wf");
      const mk = (id, left) => {
        const win = document.createElement("div");
        win.className = "float-win";
        win.id = id;
        win.style.cssText = `position:absolute;left:${left}px;top:20px;width:620px;height:420px`;
        layer.appendChild(win);
        return win;
      };
      const runHost = mk("win-run", 20);
      const planHost = mk("win-plan", 700);
      // The shipped path that mounts a frame for a pane window.
      mountSplitFrame(runHost, "scale", { kind: "run", name: "scale" }, true);
      mountSplitFrame(planHost, "scale", { kind: "plan", name: "scale" }, true);
      for (const [host, id] of [[runHost, "run"], [planHost, "plan"]]) {
        const frame = SplitFrame.of(host);
        // A probe with fixed px size: whatever the scale does to it is the
        // layout density, told apart from the window's own box.
        const probe = document.createElement("div");
        probe.className = `probe probe-${id}`;
        probe.style.cssText = "width:200px;height:100px;flex:none";
        frame.body.appendChild(probe);
      }
      return {
        run: !!SplitFrame.of(runHost),
        floatClass: document.getElementById("win-run").querySelector(".split-frame")
          .classList.contains("floating"),
        hasScale: !!document.querySelector("#win-run .split-frame-scale"),
        sessionScale: !!document.querySelector("#term-session .split-frame-scale"),
        sessionFrame: !!document.querySelector("#term-session .split-frame"),
      };
    });
    assert.equal(setup.run, true, "the run window did not get a frame");
    assert.equal(setup.floatClass, true, "the frame does not know it is a window");
    assert.equal(setup.hasScale, true, "a floating pane has no scale control");
    assert.equal(setup.sessionScale, false, "the session window carries a scale control");
    assert.equal(setup.sessionFrame, false, "the session window is a split frame after all");

    const snap = () => page.evaluate(() => {
      const of = (sel, within) => {
        const el = within ? within.querySelector(sel) : document.querySelector(sel);
        const r = el ? el.getBoundingClientRect() : null;
        return r && { w: Math.round(r.width), h: Math.round(r.height),
                      left: Math.round(r.left), top: Math.round(r.top),
                      right: Math.round(r.right), bottom: Math.round(r.bottom) };
      };
      const win = document.getElementById("win-run");
      const frame = SplitFrame.of(win);
      const body = frame.body;
      const probe = win.querySelector(".probe-run");
      const val = win.querySelector(".split-frame-scaleval");
      const scaleWrap = win.querySelector(".split-frame-scale");
      let stored = null;
      try {
        const key = Object.keys(localStorage).find((k) => k.startsWith("claunch_sesslayout:"));
        stored = key ? JSON.parse(localStorage.getItem(key) || "{}")["scale"] : null;
      } catch { /* storage off */ }
      return {
        scale: frame.scale(),
        label: val ? val.textContent : null,
        controlShown: !!(scaleWrap && scaleWrap.getClientRects().length),
        downDisabled: !!win.querySelector(".split-frame-scalebtn")?.disabled,
        resetDisabled: !!win.querySelector(".split-frame-scaleval")?.disabled,
        zoom: getComputedStyle(body).zoom,
        win: of("#win-run"),
        body: of(".split-frame-body", win),
        probe: of(".probe-run", win),
        scrollX: body.scrollWidth > body.clientWidth + 1,
        scrollY: body.scrollHeight > body.clientHeight + 1,
        stored,
        planStored: stored && stored.scales ? stored.scales.plan : null,
        planScale: SplitFrame.of(document.getElementById("win-plan")).scale(),
      };
    });

    // The layout store may hold nothing at all (a mutation that never writes
    // it), so read through a map that is empty rather than absent.
    const scalesOf = (s) => (s && s.scales) || {};

    const press = (sel, times) => page.evaluate(([sel, times]) => {
      for (let i = 0; i < times; i++) {
        const btn = document.querySelector(sel);
        if (!btn || btn.disabled) break;
        btn.click();
      }
    }, [sel, times]);

    const base = await snap();
    assert.equal(base.scale, 1, `a fresh pane is not at 1 (${base.scale})`);
    assert.equal(base.label, "100%", `the control reads ${base.label}, not 100%`);
    assert.equal(base.controlShown, true, "the control is hidden on a floating pane");
    assert.ok(base.probe.w === 200 && base.probe.h === 100,
              `the probe is not 200x100 at scale 1: ${JSON.stringify(base.probe)}`);
    assert.equal(base.resetDisabled, true, "the readout offers a reset at 100%");

    // ---- up: the body is laid out larger, the window's box is not ----
    await press("#win-run .split-frame-scalebtn:last-of-type", 2);
    const big = await snap();
    assert.equal(big.scale, 1.2, `two presses of A+ left the scale at ${big.scale}`);
    assert.equal(big.label, "120%", `the control reads ${big.label} at 1.2`);
    assert.equal(big.zoom, "1.2", `the body is not laid out at the scale (zoom ${big.zoom})`);
    assert.ok(Math.abs(big.probe.w - 240) <= 2 && Math.abs(big.probe.h - 120) <= 2,
              `a 200px probe did not draw at 240x120 under scale 1.2: ${JSON.stringify(big.probe)}`);
    assert.deepEqual(big.win, base.win, "the window's own box changed with the scale");
    assert.ok(big.body.right <= big.win.right + 0.5 && big.body.bottom <= big.win.bottom + 0.5,
              `the frame runs past its window at 1.2: body ${JSON.stringify(big.body)} win ${JSON.stringify(big.win)}`);
    assert.equal(big.scrollX, false, "the body has sideways overflow at 1.2");
    assert.equal(scalesOf(big.stored).run, 1.2, `the scale was not written to the session's layout (${JSON.stringify(big.stored)})`);
    assert.equal(big.planScale, 1, "raising one panel's scale moved another panel's");

    // ---- down, through 1 and under it ----
    await press("#win-run .split-frame-scalebtn:first-of-type", 3);
    const small = await snap();
    assert.equal(small.scale, 0.9, `A− three times from 1.2 left ${small.scale}`);
    assert.ok(Math.abs(small.probe.w - 180) <= 2,
              `a 200px probe did not draw at 180 under scale 0.9: ${JSON.stringify(small.probe)}`);
    assert.deepEqual(small.win, base.win, "shrinking the layout moved the window's box");
    assert.ok(small.body.right <= small.win.right + 0.5 && small.body.bottom <= small.win.bottom + 0.5,
              "the frame left its window at 0.9");
    assert.equal(scalesOf(small.stored).run, 0.9, "the smaller scale was not written down");

    // ---- the ends: no press takes a pane where a press cannot bring it back ----
    await press("#win-run .split-frame-scalebtn:first-of-type", 12);
    const floor = await snap();
    assert.equal(floor.scale, 0.6, `the smallest scale is ${floor.scale}, not 0.6`);
    assert.equal(floor.downDisabled, true, "A− is still pressable at the floor");
    await press("#win-run .split-frame-scalebtn:last-of-type", 20);
    const ceiling = await snap();
    assert.equal(ceiling.scale, 1.6, `the largest scale is ${ceiling.scale}, not 1.6`);
    assert.ok(ceiling.probe.right <= ceiling.body.right + 0.5,
              `a 320px probe runs past the body at 1.6: ${JSON.stringify(ceiling.probe)} vs ${JSON.stringify(ceiling.body)}`);

    // ---- a second pane keeps its own number ----
    await press("#win-plan .split-frame-scalebtn:first-of-type", 4);
    const two = await snap();
    assert.equal(two.planScale, 0.6, `the plan pane is at ${two.planScale}, not the 0.6 it was given`);
    assert.equal(scalesOf(two.stored).plan, 0.6, "the plan pane's scale was not written down");
    assert.equal(scalesOf(two.stored).run, 1.6, "the plan pane's presses changed the run pane's scale");

    // ---- docked: the same panel, the same density (claunch-arhf5.4) ----
    const docked = await page.evaluate(() => {
      const win = document.getElementById("win-run");
      const frame = SplitFrame.of(win);
      frame.setFloat(false);
      const body = frame.body;
      const probe = win.querySelector(".probe-run").getBoundingClientRect();
      const wrap = win.querySelector(".split-frame-scale");
      return {
        zoom: getComputedStyle(body).zoom,
        probe: { w: Math.round(probe.width), h: Math.round(probe.height) },
        shown: !!(wrap && wrap.getClientRects().length),
        scale: frame.scale(),
      };
    });
    assert.equal(docked.zoom, "1.6", `a docked pane lost its density (zoom ${docked.zoom})`);
    assert.ok(Math.abs(docked.probe.w - 320) <= 2,
              `a docked pane is not laid out at its scale: ${JSON.stringify(docked.probe)}`);
    assert.equal(docked.shown, true, "the scale control is not drawn on a docked pane");
    assert.equal(docked.scale, 1.6, `docking forgot the panel's scale (${docked.scale})`);

    // ---- and back to a window: the remembered density returns ----
    const refloated = await page.evaluate(() => {
      const win = document.getElementById("win-run");
      const frame = SplitFrame.of(win);
      frame.setFloat(true);
      const probe = win.querySelector(".probe-run").getBoundingClientRect();
      const box = win.getBoundingClientRect();
      return {
        zoom: getComputedStyle(frame.body).zoom,
        probe: { w: Math.round(probe.width) },
        win: { w: Math.round(box.width), h: Math.round(box.height) },
      };
    });
    assert.equal(refloated.zoom, "1.6", `floating again did not restore the scale (zoom ${refloated.zoom})`);
    assert.ok(Math.abs(refloated.probe.w - 320) <= 2,
              `the probe did not draw at 320 again: ${JSON.stringify(refloated.probe)}`);
    assert.ok(refloated.win.w === 620 && refloated.win.h === 420,
              `restoring the scale resized the window: ${JSON.stringify(refloated.win)}`);

    // ---- the readout is the way back: one press lands on 100%, whatever the
    //      reader was pressing before ----
    await page.evaluate(() => document.querySelector("#win-run .split-frame-scaleval").click());
    const reset = await snap();
    assert.equal(reset.scale, 1, `the reset left the scale at ${reset.scale}`);
    assert.equal(reset.label, "100%", `the readout says ${reset.label} after the reset`);
    assert.equal(reset.resetDisabled, true, "the readout still offers a reset at 100%");
    assert.ok(reset.zoom === "" || reset.zoom === "1" || reset.zoom === "normal",
              `the body is still laid out at ${reset.zoom} after the reset`);
    assert.ok(reset.probe.w === 200 && reset.probe.h === 100,
              `the reset left the layout at ${JSON.stringify(reset.probe)}`);
    assert.deepEqual(reset.win, base.win, "the reset resized the window");
    assert.equal(scalesOf(reset.stored).run, 1, `the reset was not written down (${JSON.stringify(reset.stored)})`);
    assert.equal(scalesOf(reset.stored).plan, 0.6, "the reset cleared another panel's scale");

    // ---- a tab press carries the pane's scale to the kind it becomes ----
    // The conversation pane's tabs rename its window in place, and the frame
    // goes on drawing the density, so the screen looks right either way. What
    // this measures is the next load: a window is mounted from the number the
    // session's layout holds (mountSplitFrame), and a scale left under the
    // old kind would be gone there (claunch-arhf5.1.1, peer review).
    const switched = await page.evaluate(() => {
      const read = () => {
        try {
          const key = Object.keys(localStorage).find((k) => k.startsWith("claunch_sesslayout:"));
          return key ? JSON.parse(localStorage.getItem(key) || "{}")["scale"] : null;
        } catch { return null; }
      };
      setSessLayout("scale", { float: true, floatPanes: ["threads"], pane: "threads" });
      const rec = openSplit("scale", "threads", { win: true });
      const up = () => rec.frame.root.querySelector(".split-frame-scalebtn:last-of-type").click();
      up(); up(); up();
      const before = { scale: rec.frame.scale(), stored: read() };
      setPaneMode("scale", "threads", "both");
      const after = {
        scale: rec.frame.scale(),
        zoom: getComputedStyle(rec.frame.body).zoom,
        stored: read(),
        kind: rec.kind,
        panes: (sessLayoutFor("scale").floatPanes || []).slice(),
      };
      // What coming back to the page does: the window mounted from the layout.
      const fresh = openSplit("scale", "both", { win: true });
      const probe = document.createElement("div");
      probe.className = "probe-switch";
      probe.style.cssText = "width:200px;height:100px;flex:none";
      fresh.frame.body.appendChild(probe);
      const reloaded = {
        scale: fresh.frame.scale(),
        zoom: getComputedStyle(fresh.body).zoom,
        probe: Math.round(fresh.body.querySelector(".probe-switch").getBoundingClientRect().width),
      };
      return { before, after, reloaded };
    });
    assert.equal(scalesOf(switched.before.stored).threads, 1.3,
                 `the conversation pane's scale was not written under its kind (${JSON.stringify(switched.before.stored)})`);
    assert.equal(switched.after.kind, "both", `the tab press left the record as ${switched.after.kind}`);
    assert.equal(switched.after.zoom, "1.3", `the pane on screen is not still at 1.3 (zoom ${switched.after.zoom})`);
    assert.equal(scalesOf(switched.after.stored).both, 1.3,
                 `the scale did not move to the kind the pane became (${JSON.stringify(switched.after.stored)})`);
    assert.equal(scalesOf(switched.after.stored).threads, undefined,
                 `the scale was left behind under the old kind (${JSON.stringify(switched.after.stored)})`);
    assert.ok(switched.after.panes.includes("both") && !switched.after.panes.includes("threads"),
              `the open windows did not follow the tab press: ${JSON.stringify(switched.after.panes)}`);
    assert.equal(switched.reloaded.scale, 1.3,
                 `a reload after the tab press came back at ${switched.reloaded.scale}`);
    assert.equal(switched.reloaded.zoom, "1.3",
                 `the reloaded window is laid out at ${switched.reloaded.zoom}`);
    assert.ok(Math.abs(switched.reloaded.probe - 260) <= 3,
              `a 200px probe draws at ${switched.reloaded.probe} after the reload, not 260`);

    // ---- the same in the column, where the density is only remembered ----
    // A docked pane is drawn at the column's density, but the number is still
    // per kind: it is what the pane floats back at, so the tab press has to
    // carry it there too.
    const columnSwitch = await page.evaluate(() => {
      setSessLayout("scale", { float: false, split: true, pane: "threads",
                               floatPanes: [], scales: { threads: 1.2 } });
      const rec = openSplit("scale", "threads", { win: false });
      const scale = rec.frame.scale();
      setPaneMode("scale", "threads", "both");
      let stored = null;
      try {
        const key = Object.keys(localStorage).find((k) => k.startsWith("claunch_sesslayout:"));
        stored = key ? JSON.parse(localStorage.getItem(key) || "{}")["scale"] : null;
      } catch { /* storage off */ }
      return { scale, stored };
    });
    assert.equal(columnSwitch.scale, 1.2,
                 `the docked pane did not come back at its remembered density (${columnSwitch.scale})`);
    assert.equal(scalesOf(columnSwitch.stored).both, 1.2,
                 `a docked pane's scale did not follow its tab press (${JSON.stringify(columnSwitch.stored)})`);
    assert.equal(scalesOf(columnSwitch.stored).threads, undefined,
                 `the docked pane's scale was left under the old kind (${JSON.stringify(columnSwitch.stored)})`);

    console.log("ok: per-panel floating layout scale");
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
