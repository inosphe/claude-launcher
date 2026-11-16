/* The session header (#term-header) as something that can be mounted more
   than once (contract `claunch-canvas-view-mode-e6w1s` 4절 단계 A).

   The header is one bar of fifty `term-*` controls, and the page's code
   reaches into it with `$("term-pin")` and seventy more of those. A canvas
   tile needs the same controls — the user asked for the session's own menu on
   each tile — so the bar has to become a thing a page mounts, not a thing the
   document happens to contain.

   Two facts shape this module:

   * An `id` may appear once per document. The session screen's copy keeps
     every one of them, because that is what its code and eight other modules
     look the bar up by; a second copy therefore carries no ids at all and is
     found inside its own root instead.
   * The bar's look is written against those ids in style.css, so a copy with
     no ids matches none of it. `tools/mirror_header_css.py` derives a mirror
     of every header rule, selector for selector, keyed on
     `[data-sh="term-x"]`; that block is generated, never hand-edited.

   The markup itself lives in `<template id="term-header-template">`. A
   template's contents are not in the document, so the ids inside it are not
   duplicated by being there — and a harness that reads index.html still finds
   the header's markup exactly where it was.

   So a mount is: clone the template, and either keep its ids (the session
   screen, once) or replace each with `data-sh` (every other mount, with a
   name of its own for its radio groups). Then hang it in the caller's host.
   A control added to the template appears on every mount without touching
   this file.

   What this module does NOT do: it does not poll, paint or bind behaviour.
   Those are the screen's (app.js and toolbar.js); a later stage hands a tile
   the same functions through a spec. Until then a tile's header is markup —
   present, styled, and inert. */
globalThis.SessionHeader = (() => {
  "use strict";

  const TEMPLATE_ID = "term-header-template";
  const ROOT_ID = "term-header";

  /* The session screen's own mount, made once by `boot()`. */
  let screen = null;
  const mounts = new Set();
  let counter = 0;

  function template() {
    const t = document.getElementById(TEMPLATE_ID);
    if (!t) throw new Error("SessionHeader: #" + TEMPLATE_ID + " is not in the page");
    return t;
  }

  /* Replace a copy's ids with `data-sh` names. An element is then found by id
     (the session screen, and only it) or by `[data-sh]` inside its own root
     (every other mount) — never both, so a tile's lookup cannot reach the
     session screen's control and vice versa. */
  function anonymise(root, key) {
    if (root.id) {
      root.dataset.sh = root.id;
      root.removeAttribute("id");
    }
    for (const el of root.querySelectorAll("[id]")) {
      const name = el.id;
      el.removeAttribute("id");
      el.dataset.sh = name;
    }
    // Radio groups are per document, not per root: without a name of its own
    // a tile's CLI|HTML pair would be the same group as the screen's, and
    // pressing one would uncheck the other.
    const groups = new Set();
    for (const radio of root.querySelectorAll('input[type="radio"][name]')) {
      groups.add(radio.name);
    }
    for (const name of groups) {
      for (const radio of root.querySelectorAll(
        `input[type="radio"][name="${CSS.escape(name)}"]`)) {
        radio.name = name + "--" + key;
      }
    }
  }

  /* Mount a header into `host`, replacing whatever was there.

     `opts.ids` keeps the template's ids — that is what the session screen
     gets, and only once: a second one would put two elements with the same id
     in the document. Anything else is anonymised. `opts.visible` mounts it
     shown; a copy starts hidden otherwise, because the page decides when the
     bar is up.

     The returned handle finds the controls it owns:
         mount.find("term-pin")   -> this mount's pin button
     and `unmount()` takes it away. */
  function mount(host, opts = {}) {
    if (!host) throw new Error("SessionHeader.mount needs a host element");
    const root = template().content.firstElementChild.cloneNode(true);
    root.classList.add("term-header");
    root.classList.toggle("hidden", !opts.visible);
    const primed = !!opts.ids && !screen;
    if (!primed) anonymise(root, String(++counter));
    const mount = {
      root,
      primed,
      find(name) {
        if (!name) return null;
        return primed
          ? document.getElementById(name)
          : root.querySelector(`[data-sh="${name}"]`);
      },
      findall(sel) { return root.querySelectorAll(sel); },
      unmount() {
        mounts.delete(this);
        if (screen === this) screen = null;
        if (root.parentNode) root.remove();
      },
    };
    host.replaceChildren(root);
    mounts.add(mount);
    if (primed) screen = mount;
    return mount;
  }

  /* The lookup for a caller that does not know which mount it has. The
     session screen's bar answers out of `document` (its ids are the page's),
     a copy out of its own root. */
  function of(host) {
    const el = host && host.nodeType === 1 ? host : null;
    const root = el
      ? (el.classList.contains("term-header") ? el : el.querySelector(".term-header"))
      : null;
    return (name) => (root
      ? (root.id === ROOT_ID ? document.getElementById(name)
                             : root.querySelector(`[data-sh="${name}"]`))
      : document.getElementById(name));
  }

  /* Put the session screen's header in place, once. app.js calls this at the
     top of its own script so `$("term-header")` and the rest exist before any
     listener that expects them runs. */
  function boot() {
    if (screen) return screen;
    const host = document.getElementById("term-header-host");
    if (!host) throw new Error("SessionHeader.boot: #term-header-host is not in the page");
    return mount(host, { ids: true });
  }

  return {
    mount,
    boot,
    of,
    get screen() { return screen; },
    get mounts() { return [...mounts]; },
  };
})();
