/* The session header's definition-update control (claunch-f1og0).

   A live cflow v2 run's chart is a snapshot taken at start, so a definition
   edited on disk never reached it: only the next round did. An operator who
   adds a permission gate or a step has to wait for a boundary that may be
   hours away. This control makes that one press.

   What it shows comes from the rail row's `definition_update`, which the
   daemon fills from the sweep it runs once per start (cflow2_definition.py):

     same        the run already runs the definition on disk -- nothing shown
     differs     the definition moved and every live frame has a seat in it
     mismatch    the definition moved and at least one live frame does not;
                 the press reports which frames and applies nothing
     unreadable  the definition could not be reloaded -- nothing to press
     unmeasured  this start's sweep did not look at this slot -- nothing shown
     none        no live run (or none at all) -- nothing shown

   Nothing here polls. The rail is polled already, and the verdict in it moves
   only when a daemon start measured it or a person applied one.

   A `mismatch` frame is a refusal, not something this button can force: the
   definition update keeps the callstack, and a frame with no seat is exactly
   the case it does not do. So the press on a mismatch asks the server anyway
   and shows the frames it answers with (409), rather than hiding the fact
   that the run cannot take the update. */
(() => {
  const CHIP = "term-defupdate";
  const MARK = "⇧";

  /* The rail row of session `name` (the attached session when it is not
     given). A canvas tile's copy of the chip reads its own session's row
     (claunch-1ltfz.4), so the name is a parameter. */
  function row(of) {
    const name = typeof of === "string" ? of : (typeof currentName === "string" ? currentName : "");
    // `cflow2RailCache` is a script-level `let` (app.js), so it is visible as a
    // bare identifier here and NOT through globalThis -- subprocs.js reads it
    // the same way.
    const rows = typeof cflow2RailCache === "object" && cflow2RailCache ? cflow2RailCache : {};
    return name ? rows[name] || null : null;
  }

  /* The one fact this control draws. `null` means draw nothing. */
  function stateOf(r) {
    const upd = r && r.definition_update;
    if (!upd || typeof upd !== "object") return null;
    if (upd.state === "differs") return { kind: "ready", upd };
    if (upd.state === "mismatch") return { kind: "blocked", upd };
    return null;
  }

  function label(found) {
    const upd = found.upd;
    if (found.kind === "ready") {
      return `workflow definition updated${upd.workflow ? ` (${upd.workflow})` : ""} — press to apply`;
    }
    const n = (upd.problems || []).length;
    return `workflow definition updated, but ${n} live frame${n === 1 ? " has" : "s have"} `
      + "no seat in it — press to see which";
  }

  function detail(found) {
    const upd = found.upd;
    const lines = [label(found)];
    for (const p of (upd.problems || []).slice(0, 8)) {
      lines.push(`  ${p.instance} (${p.node}${p.label ? ` "${p.label}"` : ""}): ${p.why}`);
    }
    if ((upd.problems || []).length > 8) lines.push(`  … ${upd.problems.length - 8} more`);
    if (upd.source) lines.push(`definition: ${upd.source}`);
    lines.push("The run keeps its place: already-running tasks are not restarted, "
      + "and their prompts are not re-sent.");
    return lines.join("\n");
  }

  function draw() {
    paint(document.getElementById(CHIP), row());
  }

  /* One chip, from one rail row: the session screen's (draw), or a canvas
     tile's copy about the tile's session (app.js paintHeaderViewer). */
  function paint(chip, r) {
    if (!chip) return;
    const found = stateOf(r);
    const sig = found ? JSON.stringify([found.kind, found.upd.workflow, found.upd.problems || []]) : "hidden";
    if (chip.dataset.sig === sig) return;
    chip.dataset.sig = sig;
    if (!found) {
      chip.classList.add("hidden");
      chip.classList.remove("defupdate-blocked");
      chip.textContent = "";
      chip.title = "";
      return;
    }
    chip.classList.remove("hidden");
    chip.classList.toggle("defupdate-blocked", found.kind === "blocked");
    chip.textContent = MARK;
    chip.title = detail(found);
    chip.setAttribute("aria-label", label(found));
    // the header is one fixed-width line; a chip that just appeared or changed
    // width has to be measured before the next squeeze pass
    if (typeof refitSoon === "function") refitSoon(60);
  }

  /* Apply the updated definition to session `name`'s run (the attached
     session when it is not given); `btn` is the chip that was pressed, the
     session screen's or a tile's copy. */
  async function apply(name, btn) {
    const r = row(typeof name === "string" ? name : undefined);
    const found = stateOf(r);
    if (!found) return;
    const chip = btn && typeof btn === "object" ? btn : document.getElementById(CHIP);
    const scope = r.scope || "";
    const cwd = r.cwd || "";
    if (!cwd) return;
    if (chip) {
      chip.disabled = true;
      chip.classList.add("busy");
    }
    let out = null;
    let failure = "";
    try {
      const resp = await api("/api/cflow2/definition-update", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cwd, scope, run: r.run || "" }),
      });
      let body = null;
      try { body = await resp.json(); } catch { body = null; }
      if (!resp.ok) {
        failure = (body && (body.error || body.message)) || `HTTP ${resp.status}`;
      } else {
        out = body;
      }
    } catch (err) {
      failure = String(err && err.message ? err.message : err);
    }
    if (chip) {
      chip.disabled = false;
      chip.classList.remove("busy");
    }
    if (failure) {
      // The refusal IS the answer for a mismatch: name the frames, do not
      // retry, and leave the chip showing the same blocked state.
      if (typeof toast === "function") toast(`definition update refused: ${failure}`, "warn", 9000);
      else console.warn("definition update refused:", failure);
      return;
    }
    if (typeof toast === "function") {
      toast(out && out.applied
        ? `applied the updated definition${out.reseated ? ` (${out.reseated} frame(s) re-seated)` : ""}`
        : "the run already runs this definition", "info", 5000);
    }
    if (typeof refreshCflow2Rail === "function") refreshCflow2Rail();
    if (typeof refreshSession === "function") refreshSession();
  }

  function bind() {
    const chip = document.getElementById(CHIP);
    if (!chip || chip.dataset.bound) return;
    chip.dataset.bound = "1";
    chip.addEventListener("click", () => apply());
  }

  globalThis.DefinitionUpdateUi = {
    header: () => { bind(); draw(); },
    draw,
    paint: (chip, name) => paint(chip, row(name)),
    apply,
    /* The one verdict, for every surface that draws it (claunch-f1og0.1).
       The rail row's icon (app.js applyCflow2Badges) reads THIS rather than
       repeating the state mapping: two copies of "differs means ready" is
       how the header and the list start disagreeing about the same run. */
    stateOf,
    label,
  };
})();
