/* The one frame every pane in the terminal's split slot (#term-wf) sits in
   (claunch-039we): the run, the simulations, the category tree, a
   pi-durable chart, and the conversation pane (threads / QA). Each of them
   used to draw its own top edge, so only the conversation pane had ⤢ and ×;
   the frame gives every kind the same head row:

     [group | lead .................... ☐ float ⤢ ×]
     [body                                          ]
     [                                         grip ]

   group  the session's other panes as tabs (claunch-u7mcb.3): empty and
          hidden until the page fills it (app.js frameGroupPaint draws it in
          the docked column only), so a frame with no group is as before
   lead   the pane's name (the header button's label), or whatever the pane
          puts there instead -- the conversation pane's tabs
   ☐ float  turns floating mode on (claunch-xkw8o/-arhf5): every open pane
          becomes a window on a canvas over the session, the session itself
          one of them, so sizing or closing one no longer resizes the
          others; it asks through onFloat, and ⤢ has no meaning while it is
          on, so it is hidden
   A− n% A+  the panel's own layout scale (claunch-arhf5.1.1, and in the
          column too since claunch-arhf5.4): like a per-panel DPI, it lays the
          body out at another density inside the same box. The page remembers
          the number per session and per kind and passes it back as `scale`;
          the buttons ask through onScale.
   ⤢/⤡   enlarges the pane to the whole column and gives the terminal back
   ×      closes the pane
   grip   the floating pane's resize corner

   The page owns the layout (app.js remembers the float flag, ⤢ and × per
   session), so the controls only ask through onMax / onFloat / onClose;
   setMax draws which way ⤢ points and setFloat draws the checkbox and hides
   ⤢. A pane mounts into `body` and never touches the head, so a new kind of
   pane gets the same controls without drawing any of its own. The frame is
   kept on its host, so whoever holds the host (syncSplitPane) can reach it
   with of(host). */
globalThis.SplitFrame = (() => {
  "use strict";
  const frames = new WeakMap();

  /* The panel scale's ends and step. Past 1.6 the chrome of a pane (its own
     inner heads, buttons) starts crowding its content out of a card-sized
     window; under 0.6 a pane is smaller than the frame's own controls. */
  const SCALE_MIN = 0.6;
  const SCALE_MAX = 1.6;
  const SCALE_STEP = 0.1;

  const node = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };

  /* A tenth of a step at a time, from a number that may have been stored or
     stored and read back: 0.1 + 0.2 must not leave 1.3000000000000002 in the
     session's layout. */
  function normScale(z) {
    const n = Number(z);
    if (!Number.isFinite(n)) return 1;
    return Math.round(Math.min(SCALE_MAX, Math.max(SCALE_MIN, n)) * 100) / 100;
  }

  function drawMax(btn, on) {
    btn.textContent = on ? "⤡" : "⤢";
    btn.title = on
      ? "shrink this pane — the terminal comes back above it"
      : "enlarge this pane to the whole column";
    btn.setAttribute("aria-label", on ? "shrink" : "enlarge");
    btn.setAttribute("aria-pressed", String(on));
  }

  function drawFloat(box, on) {
    box.checked = !!on;
  }

  /* Replace host's content with a fresh frame. opts: kind (the pane's
     key, kept as data-kind), title (the lead's text), max, float, scale,
     onMax(on), onFloat(on), onScale(scale), onClose(). */
  function mount(host, opts = {}) {
    const root = node("div", "split-frame");
    if (opts.kind) root.dataset.kind = opts.kind;
    const head = node("div", "split-frame-head");
    // The group's tabs sit before the lead, outside it: the conversation pane
    // replaces the lead's children with its own tabs (talk-pane.js), and the
    // group must survive that.
    const group = node("div", "split-frame-group");
    group.setAttribute("role", "tablist");
    group.setAttribute("aria-label", "panes");
    group.hidden = true;
    const lead = node("div", "split-frame-lead");
    if (opts.title) lead.append(node("span", "split-frame-title", opts.title));
    const ctl = node("div", "split-frame-ctl");
    const scaleWrap = node("div", "split-frame-scale");
    const scaleDown = node("button", "split-frame-btn split-frame-scalebtn", "A−");
    scaleDown.type = "button";
    scaleDown.setAttribute("aria-label", "lay this panel out smaller");
    // The readout is the way back: with a range of 0.6-1.6 a reader who has
    // been pressing one button should not have to count presses to land on
    // the density every other panel has.
    const scaleVal = node("button", "split-frame-btn split-frame-scaleval", "");
    scaleVal.type = "button";
    scaleVal.setAttribute("aria-label", "reset this panel's layout scale to 100%");
    const scaleUp = node("button", "split-frame-btn split-frame-scalebtn", "A+");
    scaleUp.type = "button";
    scaleUp.setAttribute("aria-label", "lay this panel out larger");
    scaleWrap.append(scaleDown, scaleVal, scaleUp);
    const floatWrap = node("label", "split-frame-float");
    floatWrap.title = "float every pane on a canvas over the session — each "
      + "window is moved and sized on its own, and the session becomes one too";
    const floatBox = node("input", "split-frame-floatbox");
    floatBox.type = "checkbox";
    floatWrap.append(floatBox, node("span", "split-frame-floattext", "float"));
    const big = node("button", "split-frame-btn split-frame-max");
    big.type = "button";
    const shut = node("button", "split-frame-btn split-frame-close", "×");
    shut.type = "button";
    shut.title = "close this pane — the terminal takes the column back";
    shut.setAttribute("aria-label", "close");
    ctl.append(scaleWrap, floatWrap, big, shut);
    head.append(group, lead, ctl);
    const body = node("div", "split-frame-body");
    const grip = node("div", "split-frame-grip");
    grip.title = "drag to resize the floating pane";
    root.append(head, body, grip);
    host.replaceChildren(root);

    let max = !!opts.max;
    let float = !!opts.float;
    let scale = normScale(opts.scale);

    /* The scale is a property of the panel, so it is written on the body in
       the column as well as in a window (claunch-arhf5.4): a docked pane and
       its window are the same panel, and a reader who set a density keeps it
       when the panel docks. `zoom` rather than `transform: scale`: the latter
       draws the old layout bigger and leaves the element's own box
       un-reflowed, so the pane overflowed its window (measured in Chromium,
       claunch-arhf5.1.1); zoom lays the content out again at the other
       density, which is what "a DPI of its own" means. */
    function applyScale() {
      body.style.zoom = scale !== 1 ? String(scale) : "";
    }

    function drawScale() {
      scaleVal.textContent = `${Math.round(scale * 100)}%`;
      scaleVal.title = scale === 1
        ? "this panel's layout scale — the window's own size is unchanged"
        : `this panel's layout scale is ${Math.round(scale * 100)}% — press to go back to 100%`;
      scaleVal.disabled = scale === 1;
      scaleDown.disabled = scale <= SCALE_MIN;
      scaleUp.disabled = scale >= SCALE_MAX;
      scaleDown.title = "lay this panel out smaller inside its window";
      scaleUp.title = "lay this panel out larger inside its window";
    }

    const frame = {
      root, head, group, lead, body, grip,
      max: () => max,
      float: () => float,
      scale: () => scale,
      setMax(on) { max = !!on; drawMax(big, max); },
      setScale(z) {
        scale = normScale(z);
        drawScale();
        applyScale();
      },
      setFloat(on) {
        float = !!on;
        drawFloat(floatBox, float);
        root.classList.toggle("floating", float);
        // ⤢ enlarges the pane within the column; a floating pane is not in
        // the column, so the button says nothing there.
        big.hidden = float;
        applyScale();
      },
    };
    floatBox.addEventListener("change", () => {
      if (opts.onFloat) opts.onFloat(!!floatBox.checked);
      else frame.setFloat(!!floatBox.checked);
    });
    big.addEventListener("click", () => {
      if (opts.onMax) opts.onMax(!max);
      else frame.setMax(!max);
    });
    shut.addEventListener("click", () => {
      if (opts.onClose) opts.onClose();
      else unmount(host);
    });
    const stepScale = (dir) => {
      const next = normScale(scale + dir * SCALE_STEP);
      if (next === scale) return;
      frame.setScale(next);
      if (opts.onScale) opts.onScale(next);
    };
    scaleDown.addEventListener("click", () => stepScale(-1));
    scaleUp.addEventListener("click", () => stepScale(1));
    scaleVal.addEventListener("click", () => {
      if (scale === 1) return;
      frame.setScale(1);
      if (opts.onScale) opts.onScale(1);
    });
    frame.setMax(max);
    frame.setFloat(float);
    frame.setScale(scale);
    frames.set(host, frame);
    return frame;
  }

  function of(host) {
    return (host && frames.get(host)) || null;
  }

  function setMax(host, on) {
    const f = of(host);
    if (f) f.setMax(on);
  }

  function setFloat(host, on) {
    const f = of(host);
    if (f) f.setFloat(on);
  }

  function setScale(host, z) {
    const f = of(host);
    if (f) f.setScale(z);
  }

  function unmount(host) {
    if (!host) return;
    frames.delete(host);
    host.replaceChildren();
  }

  return { mount, of, setMax, setFloat, setScale, unmount, SCALE_MIN, SCALE_MAX, SCALE_STEP };
})();
