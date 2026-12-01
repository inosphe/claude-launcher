/* web/static/sweep-warn.js: the leader's sweep-script bar (claunch-jkrxm).
   Same form as the files marked "Moved out of app.js by tools/split_app.cjs"
   (docs/web-modules.md), written new rather than moved: a classic script
   loaded before app.js, no mutable state, no name of app.js read, node can
   require() it. renderTermSweepWarn in app.js draws the text into
   #term-sweep-warn. */

/* The bar's one sentence for a rail row's `sweep_warning`
   (daemon/sweep_warning.py), or null when there is nothing to show.
   `missing`: the repository has no tools/sweep.py; `unusable`: the newest
   ended job was skipped because the script could not be imported or lacks a
   runner name, and `error` is what the runner recorded. */
function sweepWarnText(warning) {
  if (!warning || typeof warning !== "object") return null;
  const path = String(warning.path || "");
  if (!path) return null;
  const tail = ", so merges in this repository are recorded as skipped and not swept";
  if (warning.kind === "missing") {
    return `sweep script missing: ${path} does not exist${tail}`;
  }
  if (warning.kind === "unusable") {
    const error = String(warning.error || "").trim() || "no error recorded";
    return `sweep script unusable: ${path} cannot be used (${error})${tail}`;
  }
  return null;
}

if (typeof module !== "undefined" && module.exports) module.exports = { sweepWarnText };
