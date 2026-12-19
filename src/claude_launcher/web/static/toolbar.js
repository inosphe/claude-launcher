/* Keep the session controls on one line at the actual column width. Original
 * controls retain their text and handlers. A column that is too narrow gives
 * up space in three stages, each finished before the next starts
 * (claunch-xbhbg):
 *
 *   1. squeeze — the gap between controls (10px -> 4px) and each button's
 *      side padding (9px -> 4px) shrink by exactly the missing width, so a
 *      pixel less column is a pixel less row;
 *   2. iconify — one control at a time, in MINIMIZE_ORDER, trades its label
 *      for its glyph (CSS, `[data-toolbar-glyph]` — an attribute, because
 *      app.js rewrites whole class lists of the status, tps, hold and link
 *      chips on every poll, and a class put there would be gone each time);
 *   3. overflow — only once every control is a glyph and the row still does
 *      not fit, controls leave for the `⋯` menu one at a time, in the same
 *      order — all but the ROW_PINNED ones, which stay on the row as glyphs
 *      at any width (claunch-xbhbg.1), except ROW_LAST: it leaves after every
 *      other leavable control, only while the row still overflows.
 *
 * The iconified and the overflowed controls are always a prefix of the order
 * (the overflowed ones of the order without ROW_PINNED, then ROW_LAST), so a
 * narrower column never makes any control wider: every width is one position
 * on one ordered list. */
globalThis.Toolbar = (() => {
  /* One fitter per header. A canvas tile mounts a second copy of the header
     (contract `claunch-canvas-view-mode-e6w1s` 4절 단계 A), and each copy
     must give up its own space in its own column — a tile is 260px wide while
     the session screen's bar is the whole window, so the two rows reach the
     glyph and menu stages at different widths.

     Everything below was written for the one header, so it read
     `document.getElementById` and compared `.id`. A tile's controls carry
     `data-sh` instead of `id` (an id may appear once per document), so the
     lookups go through the mount and the comparisons through `key()` — which
     is the name either way. */
  const key = (el) => el.id || el.dataset.sh
    || [...el.classList].find(c => c.startsWith("term-")) || "";

  function apply(header) {
  if (!header) return null;
  /* This mount's control by name. On the session screen's bar the ids are the
     page's own and `document.getElementById` is the same element; on a tile's
     copy the ids are on the session screen's bar, so the lookup has to stay
     inside this root or it would fit the wrong header. */
  const bySh = (name) => header.querySelector(`[data-sh="${name}"]`);
  const control = (name) => header.id ? document.getElementById(name) : bySh(name);
  /* The bar's own elements: the `⋯` button and the menu are made here, not in
     the template, so each mount gets one of its own. */
  const hasIds = !!header.id;
  // Who gives up space first, first. Controls not named here (a control
  // added later) go before all of these, in reverse row order, so a new
  // control never pushes a named one out of its place. The title never
  // moves; `details` floats in its own lane and only iconifies.
  const MINIMIZE_ORDER = [
    "term-goto", "term-pin", "term-fx", "term-fork", "term-merge", "term-reparent", "term-retro",
    "term-webdebug", "term-observer", "term-blockbar", "term-procsbtn", "term-landingqbtn",
    "term-conn",
    "term-zoom", "term-view", "term-life",
    "term-reviewreq",
    // The one pane button (claunch-u7mcb.6) stands where the talk panes'
    // buttons stood, the last of the panes to leave: it carries their lights.
    // The pane buttons themselves are its list's sources in #term-pane-src,
    // never on the row, so they are not named here.
    "term-panesbtn", "term-brief", "term-details",
    "term-reminder", "term-hold", "term-link", "term-scroll", "term-size",
    "term-note", "term-handle", "term-status", "term-defupdate",
    "term-fatal",
  ];
  // Controls that iconify but never leave the row: the goto button is how a
  // session is reached at all, so a narrow column keeps it as `⇱`.
  // Landing progress remains readable while the other controls overflow;
  // it and the fatal badge are the pinned controls that still leave last
  // (ROW_LAST below).
  // The fatal badge (claunch-jlr6m) is an alarm: in the overflow menu it
  // would be up where nobody sees it.
  // `#term-landing` sits inside `#term-landing-strip` (claunch-mlarx.1), a
  // `display: contents` container that `fit()` flattens like `.term-actions`
  // (FLATTEN below), so the fitter meets the progress `<details>` and the
  // leader's queue pair as separate items. Pinning the strip instead made
  // the queue button and line unreachable to the fitter (claunch-mlarx.1.3).
  const ROW_PINNED = new Set(["term-goto", "term-landing", "term-fatal"]);
  // The one pinned control that may still leave, and only last: when every
  // other control is already in the menu and the row still overflows, the
  // landing progress goes too (claunch-mlarx.1.1, the user's decision d-how).
  // Title, goto and the menu button are then all that is left, and they fit
  // down to 160px; with the progress kept, the row overflowed at 331px and
  // below. In the menu it reads as its summary line, its full text the title.
  // The fatal badge follows it, last of all (claunch-mlarx.1.2, the user's
  // decision d-fatal): with the badge pinned the row overflowed at 425px and
  // below. In the menu it reads as its `.fatal-text`; the row under the
  // header (#term-fatal-row) still carries the whole error sentence.
  const ROW_LAST = ["term-landing", "term-fatal"];
  // Header children that are containers, not items: the fitter works on
  // their children. Each one is `display: contents` in style.css, so its
  // children are the row's flex items. toolbarreach_check.js reads this
  // list and fails when a control named in MINIMIZE_ORDER sits in a
  // container that is neither the header nor one of these.
  const FLATTEN = ["term-actions", "term-landing-strip"];
  // Squeeze range: [full, tightest] in px.
  const GAP = [10, 4];
  const PAD = [9, 4];
  // The lane #term-details floats in (absolute, right: 14px): its width plus
  // the inset and a gap, so no flowing control slides under it.
  const DETAILS_INSET = 14 + 8;
  // A lit control (a split pane with something in it, a thread with news, a
  // shell with proposals waiting) in the menu would be lit where no one can
  // see it, so `⋯` wears it too. Ordered strongest claim first: syncLit picks
  // one, so a menu holding both a thread's news and a pending count shows the
  // news.
  const LIT = ["has-news", "has-resource", "has-pending"];
  const icons = {
    "term-goto": "⇱", "term-pin": "📌", "term-status": "●",
    "term-handle": "@", "term-timer": "◷",
    "term-note": "note",
    "term-timer-skip": "⏭", "term-hold": "⇥", "term-link": "↻", "term-conn": "⇄",
    "term-scroll": "↥", "term-resume": "▶", "term-brief": "▤",
    "term-observer": "◉", "term-webdebug": "⧉", "term-blockbar": "☰",
    "term-fork": "⑂", "term-merge": "↩", "term-reparent": "↳", "term-idle-hold": "☾", "term-pause": "Ⅱ",
    "term-kill": "×", "term-archive": "▣",
    // The pane buttons are the pane list's sources and never on the row
    // (claunch-u7mcb.6); the one panes button is the row's.
    "term-reviewreq": "⚖", "term-retro": "⟲", "term-procsbtn": "⚙", "term-landingqbtn": "⌛", "term-size": "⤢", "term-details": "ⓘ", "term-defupdate": "⇧", "term-panesbtn": "▦", "term-fx": "✦",
    "term-zoom-level": "A",
    // Already one character: described like the rest, but no glyph -- the
    // fixed glyph width would make them wider, not narrower.
    "term-zoom-out": null, "term-zoom-in": null,
  };
  const more = document.createElement("button");
  if (hasIds) more.id = "term-more";
  else more.dataset.sh = "term-more";
  more.className = "term-btn hidden";
  more.type = "button";
  more.textContent = "⋯";
  more.title = "More session controls";
  more.setAttribute("aria-label", more.title);
  more.setAttribute("aria-expanded", "false");
  header.append(more);
  const menu = document.createElement("div");
  // The menu is per mount: two headers' menus must not be one popover.
  if (hasIds) menu.id = "term-overflow-menu";
  else menu.dataset.sh = "term-overflow-menu";
  more.setAttribute("aria-controls", key(menu));
  menu.setAttribute("popover", "auto");
  menu.setAttribute("aria-label", "More session controls");
  document.body.append(menu);
  const descriptions = new WeakMap();
  let overflow = [];
  let frame = 0;
  // Each item's width as the last fit left it. A text change inside an item
  // that leaves its width where it was cannot change what fits, and the
  // reminder countdown changes its text every second -- the measuring pass
  // for that was a forced style and layout of the header once a second
  // (claunch-i3es6).
  let widths = new Map();
  // The text each item held at that fit, for the same reason and read the
  // same way: a settled row's item width is its share of the space, so a
  // text change can only be shown not to matter by comparing texts.
  let texts = new Map();
  function populateMenu() {
    menu.replaceChildren();
    for (const item of overflow) {
      // A group (the reminder frame) goes into the menu as its visible
      // buttons, together; a hidden one has nothing to offer there. The view
      // switch (CLI | HTML) goes in as one button per radio, pressed on the
      // view on screen.
      // The fatal badge (ROW_LAST) goes in as its wording, a line that does
      // nothing when pressed, then its dismiss button. Its only button is the
      // ×, so without the wording the menu held a bare "×" that resolved a
      // failure it never named (claunch-mlarx.1.2, review @ 153b19b14).
      const fatalText = item.matches("button") ? null : item.querySelector(":scope > .fatal-text");
      const inner = item.matches("button") ? []
        : item.querySelectorAll('button:not(.hidden), input[type="radio"]');
      const sources = item.matches("button") ? [item] : [...(fatalText ? [fatalText] : []), ...inner];
      for (const source of sources.length ? sources : [item]) {
        if (source.matches('input[type="radio"]')) {
          const proxy = document.createElement("button");
          proxy.type = "button";
          proxy.className = "term-btn";
          proxy.textContent = source.closest("label")?.textContent.trim() || source.value;
          proxy.title = source.closest("label")?.title || "";
          proxy.setAttribute("aria-pressed", String(source.checked));
          proxy.addEventListener("click", () => { menu.hidePopover(); source.click(); });
          menu.append(proxy);
          continue;
        }
        const proxy = document.createElement(source.matches("button") ? "button" : "span");
        proxy.className = "term-btn";
        for (const cls of LIT) if (source.classList.contains(cls)) proxy.classList.add(cls);
        proxy.textContent = source.textContent.trim() || source.getAttribute("aria-label");
        proxy.setAttribute("aria-label", source.getAttribute("aria-label") || source.textContent);
        proxy.title = source.title;
        // A `<details>` (the landing progress, ROW_LAST) reads as its summary
        // line; the whole text, summary and body, stays its title and label.
        const summary = source.matches("details") ? source.querySelector("summary") : null;
        if (summary) {
          proxy.title = source.title || proxy.textContent;
          proxy.textContent = summary.textContent.trim() || proxy.textContent;
        }
        if (source === fatalText) proxy.title = item.title || proxy.title;
        if (source.matches(".fatal-dismiss")) {
          proxy.textContent = "× dismiss the start failure";
          proxy.setAttribute("aria-label", proxy.textContent);
        }
        if (source.matches("button")) {
          proxy.type = "button";
          proxy.disabled = source.disabled;
          if (source.hasAttribute("aria-pressed")) proxy.setAttribute("aria-pressed", source.getAttribute("aria-pressed"));
          // A segment of the lifecycle group (resume | pause | kill |
          // archive) is a radio: in the menu it is pressed on the state the
          // session is in, like the view switch's buttons.
          if (source.getAttribute("role") === "radio") proxy.setAttribute("aria-pressed", source.getAttribute("aria-checked") || "false");
          proxy.addEventListener("click", () => { menu.hidePopover(); source.click(); });
        }
        menu.append(proxy);
      }
    }
  }
  function positionMenu() {
    const rect = more.getBoundingClientRect();
    menu.style.top = `${Math.min(rect.bottom + 4, innerHeight - menu.offsetHeight - 8)}px`;
    menu.style.left = `${Math.max(8, Math.min(rect.right - menu.offsetWidth, innerWidth - menu.offsetWidth - 8))}px`;
  }
  more.addEventListener("click", () => {
    if (menu.matches(":popover-open")) menu.hidePopover();
    else { populateMenu(); menu.showPopover(); positionMenu(); }
  });
  // `beforetoggle` fires synchronously as the popover opens or closes (Escape,
  // light dismiss, hidePopover); `toggle` is queued as a task and can land
  // well after, leaving the button reading expanded on a closed menu
  // (claunch-gqp8c). `toggle` stays to settle on the state that took.
  menu.addEventListener("beforetoggle", (e) => more.setAttribute("aria-expanded", String(e.newState === "open")));
  menu.addEventListener("toggle", () => more.setAttribute("aria-expanded", String(menu.matches(":popover-open"))));
  // The lifecycle group (resume | hold | pause | kill | archive) keeps one Tab stop
  // and moves between its segments with the arrow keys, as a radio group does
  // (claunch-468ec). The stop is the focused segment, else the checked one,
  // else the first that can be pressed — the checked segment is often the one
  // the state disables (resume while it runs). An arrow only moves focus: it
  // does not press, because kill and archive end the session and a key that
  // walks the group must not fire them. Space or Enter presses, as on any
  // button.
  const life = control("term-life");
  const lifeSegments = () => (life ? [...life.querySelectorAll('[role="radio"]')] : []);
  const pressable = (b) => !b.disabled && !b.classList.contains("hidden") && !b.closest(".toolbar-overflow");
  function syncLifeTabstop() {
    const segments = lifeSegments();
    const open = segments.filter(pressable);
    const stop = open.find(b => b === document.activeElement)
      || open.find(b => b.getAttribute("aria-checked") === "true") || open[0];
    for (const b of segments) {
      const value = b === stop ? "0" : "-1";
      if (b.getAttribute("tabindex") !== value) b.setAttribute("tabindex", value);
    }
  }
  if (life) life.addEventListener("keydown", (e) => {
    const open = lifeSegments().filter(pressable);
    const at = open.indexOf(document.activeElement);
    if (at < 0) return;
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    const next = step ? open[(at + step + open.length) % open.length]
      : e.key === "Home" ? open[0] : e.key === "End" ? open[open.length - 1] : null;
    if (!next) return;
    e.preventDefault();
    next.focus();
    syncLifeTabstop();
  });
  // The label-plus-description each control's tooltip and aria-label carry.
  // Written only where it moved: the session poll rewrites these controls
  // every tick, and each write is a mutation a page-watching extension pays
  // for (claunch-v87).
  function describe() {
    const title = control("term-title");
    if (title) {
      // The tooltip carries the full name a long title clips, and what a click does.
      const name = title.textContent.trim();
      const tip = name ? `${name} — click to copy` : "";
      if (title.title !== tip) title.title = tip;
    }
    for (const [id, icon] of Object.entries(icons)) {
      const el = control(id);
      if (!el) continue;
      if (icon === null) { if ("toolbarIcon" in el.dataset) delete el.dataset.toolbarIcon; }
      else if (el.dataset.toolbarIcon !== icon) el.dataset.toolbarIcon = icon;
      const label = el.textContent.trim() || id.replace("term-", "");
      const previous = descriptions.get(el);
      const description = previous && el.title === previous.rendered ? previous.description : el.title;
      const rendered = description && description !== label ? `${label} — ${description}` : label;
      descriptions.set(el, { description, rendered });
      // Guarded: writing `title` drops a tooltip the pointer is waiting on,
      // even with the same text.
      if (el.title !== rendered) el.title = rendered;
      if (el.getAttribute("aria-label") !== rendered) el.setAttribute("aria-label", rendered);
    }
    syncLifeTabstop();
  }
  // Where the last fit left the row: how far it squeezed (0..1) and how many
  // controls it turned into glyphs. With `overflow`, the three stages.
  let squeeze = 0;
  let iconified = 0;
  // `key` (above) is an item's name in MINIMIZE_ORDER: its id, or its
  // `data-sh` on a tile's copy, or for a group without either (the zoom pair)
  // its `term-` class.
  function setSqueeze(t) {
    squeeze = t;
    header.style.setProperty("--tb-gap", `${GAP[0] - (GAP[0] - GAP[1]) * t}px`);
    header.style.setProperty("--tb-pad", `${PAD[0] - (PAD[0] - PAD[1]) * t}px`);
  }
  // The right padding follows `details` as it is now (squeezed, a glyph),
  // so its lane shrinks with it instead of in one step. The value is
  // computed from the lane's own width and written once, at the end of a fit
  // (`reserveAt`): writing it inside the measuring pass below made every pass
  // two style recalcs and two layouts of the page — the write invalidated,
  // the read after it re-solved, and the computed padding read after that
  // re-solved again (claunch-xi94z).
  function reserveWidth(laneWidth) {
    return laneWidth ? Math.ceil(laneWidth + DETAILS_INSET) : 14;
  }
  function reserveAt(laneWidth) {
    const value = `${reserveWidth(laneWidth)}px`;
    if (header.style.getPropertyValue("--tb-reserve") !== value) header.style.setProperty("--tb-reserve", value);
  }
  // `⋯` lit as the most urgent lit control it holds (news over a resource).
  function syncLit() {
    const lit = LIT.find(cls => overflow.some(item =>
      item.classList.contains(cls) || item.querySelector(`.${cls}:not(.hidden)`)));
    for (const cls of LIT) {
      if (more.classList.contains(cls) !== (cls === lit)) more.classList.toggle(cls, cls === lit);
    }
  }
  function fit() {
    frame = 0;
    tabular = new WeakMap();
    observer.disconnect();
    sizes.disconnect();
    header.querySelectorAll(".toolbar-overflow, [data-toolbar-glyph]").forEach((el) => {
      el.classList.remove("toolbar-overflow");
      el.removeAttribute("data-toolbar-glyph");
    });
    more.classList.add("hidden");
    overflow = [];
    iconified = 0;
    setSqueeze(0);
    describe();
    const shown = (el) => el && getComputedStyle(el).display !== "none";
    // A row item takes a line of its own, so `fit()` must not count it. The
    // landing detail no longer grows one (claunch-y3fxf.1: that detail is a
    // row BELOW the bar now, so the old `landing-open` branch on the strip is
    // gone). The leader's queue line (`#term-landingq`) still is one: while it
    // shows, `app.js` sets `landingq-open` and style.css reserves a band under
    // the menu row for it, so counting its full band width as a row item
    // pushed other controls into glyphs and the menu (claunch-mlarx.1.3).
    // The landing strip stays `display: contents`, so `flat` hands its children
    // to the fit.
    const rowItem = (el) => key(el) === "term-landingq";
    const flat = (el) => !rowItem(el) && FLATTEN.some(cls => el.classList.contains(cls));
    const items = [...header.children].flatMap(el => flat(el) ? [...el.children] : [el])
      .filter(el => el !== more && key(el) !== "term-details" && !rowItem(el) && shown(el));
    const details = control("term-details");
    const lane = shown(details) ? details : null;
    // What the row has left over at the squeeze it is in now, and every
    // visible item's width there, in one read. The pass this replaces wrote
    // `--tb-reserve` and then read the header's padding back on every call,
    // and each of those write/read pairs cost the page a style recalculation
    // and a layout of the whole document; a fit made a dozen of them
    // (claunch-xi94z). `last` is what the final state is written from.
    let last = null;
    // The iconified/overflowed row's widths, when the fit took that path.
    let settled = null;
    // The lane's width as the fit left it — the reserve is written from this
    // once, so it has to follow the lane into its glyph.
    let laneNow = 0;
    const measure = () => {
      const style = getComputedStyle(header);
      const laneWidth = lane ? lane.getBoundingClientRect().width : 0;
      const available = header.clientWidth - parseFloat(style.paddingLeft) - reserveWidth(laneWidth);
      const gap = parseFloat(style.columnGap);
      const visible = items.filter(el => !el.classList.contains("toolbar-overflow"));
      if (!more.classList.contains("hidden")) visible.push(more);
      let needed = Math.max(0, visible.length - 1) * gap;
      const seen = new Map();
      for (const el of visible) {
        const width = el.getBoundingClientRect().width;
        seen.set(el, width);
        needed += width;
      }
      laneNow = laneWidth;
      last = { room: available - needed, available, needed, gap, widths: seen, laneWidth };
      return last;
    };
    const fits = () => measure().room >= -0.5;
    const rank = (el) => MINIMIZE_ORDER.indexOf(key(el));
    const byRank = (list) => [...list.filter(el => rank(el) < 0).reverse(),
      ...list.filter(el => rank(el) >= 0).sort((a, b) => rank(a) - rank(b))];
    const movable = items.filter(el => key(el) !== "term-title");
    const glyphOrder = byRank(lane ? [...movable, lane] : movable);
    const leaveOrder = [...byRank(movable.filter(el => !ROW_PINNED.has(key(el)))),
      ...ROW_LAST.map(k => movable.find(el => key(el) === k)).filter(Boolean)];
    const slack = measure().room;
    if (slack < -0.5) {
      // 1. Squeeze. The row's room is roughly linear in the squeeze — the
      // column gap, every control's side padding and the lane's reserve all
      // shrink in step with it — so its widest and its tightest state
      // describe every state between them, and the least squeeze that fits
      // is arithmetic (claunch-xi94z: the bisection this replaced measured
      // twelve more times for the same answer, each step a style
      // recalculation and a layout of the whole page).
      setSqueeze(1);
      const tight = measure();
      if (tight.room >= -0.5) {
        // room(t) is solved at two pixels of spare room rather than at the
        // fit test's own edge (minus half a pixel). The curve is not quite
        // the straight line between its two ends: a control whose width is
        // clamped (a max-width), a ceil() in the lane's reserve and the
        // pixel rounding of each width make it a stair-step a pixel or two
        // below the line, so a solve aimed at the edge landed short and
        // fell into the twelve-step bisection below. On a loaded dashboard
        // that fallback ran on every fit in the squeezed band and each pass
        // is a style recalculation of the whole page — ~390 ms of main
        // thread per fit, and the keystrokes that arrived in it waited
        // (claunch-lz530). Aimed inside the curve by two pixels the one
        // arithmetic solve fits in every column of a 1 px sweep, and the
        // squeeze it lands on is a few hundredths of a pixel tighter than
        // the minimum. The bisection stays as the fallback for a row whose
        // curve bends more than that.
        setSqueeze(Math.max(0, Math.min(1, (2 - slack) / (tight.room - slack))));
        if (!fits()) {
          let lo = squeeze;
          let hi = 1;
          for (let i = 0; i < 12; i++) {
            const mid = (lo + hi) / 2;
            setSqueeze(mid);
            if (fits()) hi = mid; else lo = mid;
          }
          setSqueeze(hi);
          measure();   // the state the row is left in, for `widths` below
        }
      } else {
        // 2. Iconify, one control at a time. A control whose glyph is no
        // narrower than its label (a label that is already one character)
        // keeps its label: the glyph would cost width, not save it. What is
        // left over is tracked here rather than measured again: the old code
        // measured every visible control after every glyph and every menu
        // move, and each of those passes is a style recalculation and a
        // layout of the page (claunch-xi94z). Only a control's own two reads
        // stay.
        const now = new Map(tight.widths);
        let avail = tight.available;
        const room = () => {
          let sum = 0;
          let n = 0;
          for (const [el, width] of now) {
            if (el.classList.contains("toolbar-overflow")) continue;
            sum += width;
            n++;
          }
          return avail - (sum + Math.max(0, n - 1) * tight.gap);
        };
        let done = false;
        for (const el of glyphOrder) {
          const before = el.getBoundingClientRect().width;
          el.setAttribute("data-toolbar-glyph", "");
          const after = el.getBoundingClientRect().width;
          if (after >= before - 0.5) { el.removeAttribute("data-toolbar-glyph"); continue; }
          iconified++;
          // The lane is not one of `items` — it is what the reserve is taken
          // from — so it moves `avail` and not the row's sum.
          if (el === lane) { avail += reserveWidth(before) - reserveWidth(after); laneNow = after; }
          else now.set(el, after);
          if (room() >= -0.5) { done = true; break; }
        }
        // 3. Overflow, in the same order, only once nothing is left to
        // iconify. No put-back pass: what is in the menu is always a prefix
        // of the order, so the menu's contents follow the column width alone.
        if (!done) {
          more.classList.remove("hidden");
          now.set(more, more.getBoundingClientRect().width);
          for (const el of leaveOrder) {
            if (room() >= -0.5) break;
            el.classList.add("toolbar-overflow");
            overflow.push(el);
          }
          // The menu lists them in row order.
          overflow.sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
        }
        settled = now;
      }
    }
    if (menu.matches(":popover-open")) {
      if (!overflow.length) menu.hidePopover();
      else if (!menu.contains(document.activeElement)) { populateMenu(); positionMenu(); }
    }
    // Again now the overflow is settled: a group moved into the menu has no
    // stop on the row.
    syncLifeTabstop();
    syncLit();
    // The widths this fit left the row with, reused rather than read a second
    // time: the last measurement (or the iconify/overflow tracking) already
    // holds them. A control that went into the menu is a `display: none`
    // zero, as the read found it.
    widths = new Map(items.map((el) => {
      if (el.classList.contains("toolbar-overflow")) return [el, 0];
      if (settled && settled.has(el)) return [el, settled.get(el)];
      if (last && last.widths.has(el)) return [el, last.widths.get(el)];
      return [el, el.getBoundingClientRect().width];
    }));
    // The right padding the lane needs, written once at the state the row was
    // left in — after every read of this fit, so it costs no second style
    // recalculation (claunch-xi94z).
    reserveAt(laneNow);
    texts = new Map(items.map(el => [el, el.textContent]));
    // Every item's settled size, to keep a width-neutral proof honest: if one
    // of them does move, the next layout says so without anyone reading a
    // rect, and the row is measured again. The delivery for the observation
    // just made is the size `widths` already holds, so it schedules nothing.
    for (const el of items) sizes.observe(el);
    watch();
  }
  // A text change that only swapped digits inside a `tabular-nums` run cannot
  // move a width: every digit in such a run is the same width, so the same
  // number of characters at the same positions lays out the same. That is the
  // one text change this row gets once a second — the reminder chip's
  // countdown — so without this the measuring pass below ran at 1 Hz for as
  // long as a session was on screen (claunch-hwbuc). The app writes the
  // countdown with `textContent` (paintTermTimer). quietdom.js turns that
  // write into a change of the one text node's data, so a MutationObserver
  // sees a characterData record (claunch-qnq1c); without quietdom it is a
  // childList swap. A record of either kind does not carry the old text the
  // item was fitted at, so the comparison is made against the text each item
  // had at the last fit.
  //
  // It is a claim about the tabular run only, so it is checked twice: every
  // character that moved must be a digit on both sides, and the element the
  // text sits in must actually resolve to `font-variant-numeric: tabular-nums`
  // (computed, not assumed — the chip gets it from the stylesheet, and a
  // harness that lifts this function out alone still has to answer the same
  // way). The style answer is cached per element: it cannot change without a
  // class or an attribute, and both are records this observer sees.
  // Replaced at the start of every fit: a fit writes classes, and a class is
  // exactly what a computed style can move under (review of claunch-hwbuc,
  // s1305-rev). Cached between fits only, for the mutations between them.
  let tabular = new WeakMap();
  function tabularUnder(node) {
    // A characterData record's target is the text node; the style belongs to
    // the element it sits in.
    const start = node && node.nodeType === Node.ELEMENT_NODE ? node : node && node.parentElement;
    if (!start) return false;
    const known = tabular.get(start);
    if (known !== undefined) return known;
    let answer = false;
    for (let el = start; el && el !== header; el = el.parentElement) {
      if (getComputedStyle(el).fontVariantNumeric.includes("tabular-nums")) { answer = true; break; }
    }
    tabular.set(start, answer);
    return answer;
  }
  function digitsOnly(before, after) {
    if (typeof before !== "string" || before.length !== after.length) return false;
    for (let i = 0; i < after.length; i++) {
      if (before[i] === after[i]) continue;
      if (!(before[i] >= "0" && before[i] <= "9") || !(after[i] >= "0" && after[i] <= "9")) return false;
    }
    return true;
  }
  // True when every text change in `records` sits inside an item the last
  // fit measured, on the row, at the width it was measured at. A change to
  // the row itself (an item added or removed) or to an item in the menu is
  // not, and neither is anything the last fit did not see. Only a full row
  // (no squeeze, no glyph, no menu) is the state fit measures in, so only
  // there does an unchanged width mean an unchanged answer: a glyph is a
  // fixed width whatever its label says, and a squeezed row's spacing was
  // solved for the widths it had, so a narrower label there could have
  // needed less of it. In those
  // states a text change therefore has to be provably width-neutral — digits
  // swapped inside a tabular run, at the same length — before the same answer
  // can be assumed.
  //
  // A batch the proof covers needs no measurement at all (claunch-xy9s0):
  // digits of one width at the same positions leave the item's content the
  // same width, and on a full row an item's width is its content's. Reading a rect to confirm that was a
  // style and a layout of the header forced on every countdown tick — the
  // 1 Hz write this row takes for as long as a session is on screen, and in
  // the trace the read the observer spent a third of its batches on. The
  // measurement is not what holds the row together: `sizes` (in fit) reports
  // any item whose settled width actually moved, after layout and without a
  // forced reflow, so a proof that did not hold still ends in a fit. A
  // settled row keeps the stricter rule above — a glyph or a squeezed
  // spacing is not provably unmoved by a text change the proof does not
  // cover — and a batch the proof does not cover is measured as before.
  function sameWidths(records) {
    const settled = squeeze > 0 || iconified > 0 || overflow.length > 0;
    const touched = new Set();
    let proven = true;
    for (const r of records) {
      let node = r.target.nodeType === Node.ELEMENT_NODE ? r.target : r.target.parentElement;
      while (node && node !== header && !widths.has(node)) node = node.parentElement;
      if (!node || node === header) return false;
      touched.add(node);
      if (!(digitsOnly(texts.get(node), node.textContent) && tabularUnder(r.target))) {
        if (settled) return false;
        proven = false;
      }
    }
    if (proven) return true;
    for (const el of touched) {
      if (el.classList.contains("toolbar-overflow")) return false;
      if (Math.abs(el.getBoundingClientRect().width - widths.get(el)) > 0.5) return false;
    }
    return true;
  }
  function watch() {
    observer.observe(header, { subtree: true, childList: true, characterData: true, attributes: true,
      attributeFilter: ["class", "title", "disabled", "aria-pressed", "aria-checked"] });
  }
  function schedule() { if (!frame) frame = requestAnimationFrame(fit); }
  // A tooltip or a pressed state does not change what fits on the line, and
  // neither does a text change that leaves its item as wide as it was
  // (sameWidths), so those alone re-describe the controls without the
  // measuring pass, which takes the squeeze, glyph and overflow states off and
  // puts them back.
  const quiet = r => r.type === "attributes" && (r.attributeName === "title" || r.attributeName === "aria-pressed" || r.attributeName === "aria-checked");
  const observer = new MutationObserver((records) => {
    const texts = records.filter(r => !quiet(r));
    if (texts.every(r => r.type !== "attributes") && (!texts.length || sameWidths(texts))) {
      if (frame) return;
      observer.disconnect();
      describe();
      watch();
      return;
    }
    schedule();
  });
  // The settled width of every item on the row, reported after layout (no
  // forced reflow, unlike the rect a proof would otherwise have to read). A
  // width that moved under a proof that did not hold ends in a fit here; the
  // delivery for a fresh observation is a size fit has just recorded, so it
  // schedules nothing.
  const sizes = new ResizeObserver((entries) => {
    for (const e of entries) {
      // Border box, the same box `widths` was measured on. An engine that
      // reports only the content box is left out rather than compared against
      // padding it does not have — a mismatch there would fit forever.
      const raw = e.borderBoxSize;
      const box = Array.isArray(raw) ? raw[0] : raw;
      if (!box) continue;
      const known = widths.get(e.target);
      if (known === undefined || Math.abs(box.inlineSize - known) > 0.5) { schedule(); return; }
    }
  });
  new ResizeObserver(schedule).observe(header);
  document.fonts.ready.then(schedule);
  fit();
  return { refit: schedule, fit, header, more, menu };
  }

  /* The session screen's bar, fitted on load as before. It is mounted by
     app.js's `SessionHeader.boot()` before this script runs, so it is here;
     `of()` below makes the fitter for it anyway if it was not (a harness that
     loads this file alone, a page that mounts the header later). */
  let fitted = apply(document.getElementById("term-header"));
  /* Toolbar.of(host) is how a canvas tile gets a fitter for its own copy; it
     is made on demand and kept, so two calls for one host are one fitter. */
  const fitters = new WeakMap();
  function of(host) {
    const root = host && host.nodeType === 1
      ? (host.matches(".term-header") ? host : host.querySelector(".term-header"))
      : null;
    if (!root) return null;
    if (root.id === "term-header") return fitted || (fitted = apply(root));
    if (!fitters.has(root)) fitters.set(root, apply(root));
    return fitters.get(root);
  }
  return { of };
})();
