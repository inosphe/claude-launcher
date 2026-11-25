/* One status line, one renderer (claunch-y3fxf.1, th-e4f8bf m-22f3a048).

   The session screen grew six one-line statuses one at a time, each with its
   own markup, its own colours and its own way of going away: the terminal
   notice bar (#term-notice), the fatal badge (#term-fatal), the landing
   detail, the timer line, the cflow answer line and the window line. The
   person asked for one shape instead: a line whose colour and kind is all a
   caller changes, with the close button shared.

   A caller writes a spec and this file draws it:

     StatusRow.apply(box, {
       kind:    "notice" | "fatal" | "landing" | "timer" | "gate" | "queued",
       tone:    "info" | "warn" | "error" | "neutral" | "success",
       text:    "the one line",
       title:   "the whole text, when `text` is ellipsised" (optional),
       dismiss: "click" | "button" | "auto" | "none"   (default "none"),
       actions: [{label, onClick, title?}],            (optional)
       ttl:     60,                                    (seconds, "auto")
     })

   and `StatusRow.hide(box)` takes it down. The element keeps its own id and
   its own place: this file never decides where a line lives (a row under the
   header, an overlay over the terminal, a chip inside the bar). What it owns
   is the class set (`status-line status-line-<tone>` plus `kind-<kind>`), the
   text node, the close control, the actions and the timer.

   A surface that draws MORE than one line -- the timer chips, the window's
   rows and verdict buttons, the queued banner's fold-out list, the cflow
   question's answer buttons -- uses `frame()` instead of `apply()`
   (claunch-y3fxf.1.2). `frame()` owns the same furniture (kind, role,
   hidden, title, the press-to-close wiring) and leaves the body to its
   caller: those four strips are laid out by their own `#term-*` rules and
   repaint only the parts that moved, so taking their children away would be
   a layout change, not a rendering one. Their colour is also their own
   (each `#term-*` rule sets one), so `frame()` adds a tone class only when
   the caller asks for the shared palette; the tone still decides the role.

     StatusRow.frame(box, {
       kind:    "queued" | "window" | "timer" | "gate",
       tone:    "info" | "warn" | "neutral" | "error",
       title:   "the whole sentence" (optional),
       dismiss: "click" | "none",
       palette: true when the shared tone colour is wanted (default off --
                these strips paint themselves),
       role:    "keep" to leave the role the markup declares (default: the
                tone's -- error is `alert`, the rest `status`),
       onDismiss
     })

   `status-line.js` is a different thing and keeps its name: that file draws
   the rail header's machine badges. This one draws the session's status
   rows. */
globalThis.StatusRow = (() => {
  const TONES = new Set(["info", "warn", "error", "neutral", "success"]);
  const DISMISS = new Set(["click", "button", "auto", "none"]);
  /* One timer per box, and the element carries it: a second `apply` on the
     same box must clear the first one's timer, or the older ttl takes a newer
     line down. */
  const timers = new WeakMap();

  function toneOf(spec) {
    return TONES.has(spec && spec.tone) ? spec.tone : "neutral";
  }

  function clearTimer(box) {
    const t = timers.get(box);
    if (t) clearTimeout(t);
    timers.delete(box);
  }

  /* The parts are kept and only their text moves: these lines repaint on
     polls, and rebuilding children each time is a mutation per poll for
     anything watching the page (the timer chip learned the same). */
  function parts(box) {
    let text = box.querySelector(":scope > .status-text");
    if (!text) {
      text = document.createElement("span");
      text.className = "status-text";
      box.appendChild(text);
    }
    return text;
  }

  function actionsBox(box) {
    let row = box.querySelector(":scope > .status-actions");
    if (!row) {
      row = document.createElement("span");
      row.className = "status-actions";
      box.appendChild(row);
    }
    return row;
  }

  function hide(box) {
    if (!box) return;
    clearTimer(box);
    box.classList.add("hidden");
    box.dataset.statusSig = "";
  }

  /* The furniture both entry points share: which classes of ours this box
     carries, whether the reader can press it away, its role and its title.
     `layout` is the difference between them -- `apply` draws the one-line
     shape (`.status-line`), `frame` leaves the caller's own `#term-*` layout
     alone. */
  function paint(box, o) {
    const tone = toneOf(o);
    box.classList.remove(...[...box.classList].filter(
      (c) => c.startsWith("status-line-") || c.startsWith("kind-")));
    if (o.layout) box.classList.add("status-line");
    if (o.palette) box.classList.add(`status-line-${tone}`);
    if (o.kind) box.classList.add(`kind-${o.kind}`);
    box.classList.toggle("status-clickable", o.dismiss === "click");
    box.classList.remove("hidden");
    box.dataset.dismiss = o.dismiss;
    if (o.sig !== undefined) box.dataset.statusSig = o.sig;
    /* A row that must stop the reader is an alert; everything else is a
       status the screen reader announces without interrupting. A caller that
       passes `role: null` keeps the role its markup declares (the cflow
       strip is a labelled `region`, a landmark: replacing it with `status`
       would take it out of the landmark tree). */
    if (o.role !== null) {
      const role = o.role || (tone === "error" ? "alert" : "status");
      if (box.getAttribute("role") !== role) box.setAttribute("role", role);
    }
    if (o.title) box.setAttribute("title", String(o.title));
    else box.removeAttribute("title");
  }

  /* The press-to-close listener is installed once and reads `dismiss` from
     the element, so a line that stops being clickable stops closing. */
  function wireDismiss(box) {
    if (!box.dataset.statusWired) {
      box.dataset.statusWired = "1";
      box.addEventListener("click", (ev) => {
        if (box.dataset.dismiss !== "click") return;
        if (ev.target && ev.target.closest && ev.target.closest(".status-action, .status-dismiss")) return;
        hide(box);
        const hook = box.statusOnDismiss;
        if (typeof hook === "function") hook(ev);
      });
    }
  }

  /* Draw `spec` into `box`. `dismiss` decides the way out: the whole line is
     the button ("click"), a × is drawn ("button"), the ttl closes it ("auto"),
     or the caller closes it itself ("none"). */
  function apply(box, spec) {
    if (!box) return;
    const s = spec || {};
    const dismiss = DISMISS.has(s.dismiss) ? s.dismiss : "none";
    if (!s.text) { hide(box); return; }
    const sig = JSON.stringify([s.kind || "", toneOf(s), String(s.text), String(s.title || ""),
      dismiss, (s.actions || []).map((a) => a.label)]);
    /* Only the classes this file owns are rewritten: the element keeps the
       host's own class (`term-notice`, `tile-landing-row`, ...) and with it
       the host's placement and padding. */
    paint(box, {kind: s.kind, tone: toneOf(s), layout: true, palette: true,
      dismiss, title: s.title, sig});
    parts(box).textContent = String(s.text);
    const actions = actionsBox(box);
    actions.replaceChildren();
    for (const a of s.actions || []) {
      if (!a || !a.label) continue;
      const b = document.createElement("button");
      b.type = "button";
      b.className = "status-action";
      b.textContent = String(a.label);
      if (a.title) b.title = String(a.title);
      b.addEventListener("click", (ev) => {
        if (ev && ev.stopPropagation) ev.stopPropagation();
        if (typeof a.onClick === "function") a.onClick(ev);
      });
      actions.appendChild(b);
    }
    if (dismiss === "button") {
      const close = document.createElement("button");
      close.type = "button";
      close.className = "status-dismiss";
      close.textContent = "×";
      close.title = s.dismissTitle || "닫기";
      close.addEventListener("click", (ev) => {
        if (ev && ev.stopPropagation) ev.stopPropagation();
        hide(box);
        if (typeof s.onDismiss === "function") s.onDismiss(ev);
      });
      actions.appendChild(close);
    }
    wireDismiss(box);
    box.statusOnDismiss = typeof s.onDismiss === "function" ? s.onDismiss : null;
    clearTimer(box);
    const ttl = Number(s.ttl);
    if ((dismiss === "auto" || dismiss === "click") && Number.isFinite(ttl) && ttl > 0) {
      timers.set(box, setTimeout(() => { hide(box); }, ttl * 1000));
    }
  }

  /* The furniture without the body: kind, tone-derived role, hidden, title
     and the press-to-close wiring. The caller keeps its children and its own
     `#term-*` layout (see the header comment). `palette: true` asks for the
     shared tone colour; the four multi-row strips paint themselves, so they
     leave it off and only the role is shared with the one-line rows. */
  function frame(box, spec) {
    if (!box) return;
    const s = spec || {};
    paint(box, {
      kind: s.kind,
      tone: toneOf(s),
      layout: false,
      palette: !!s.palette,
      dismiss: DISMISS.has(s.dismiss) ? s.dismiss : "none",
      title: s.title,
      role: s.role === "keep" ? null : undefined,
    });
    wireDismiss(box);
    box.statusOnDismiss = typeof s.onDismiss === "function" ? s.onDismiss : null;
  }

  return {apply, hide, frame};
})();
