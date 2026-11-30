/* Moved out of app.js by tools/split_app.cjs (docs/web-modules.md).
   index.html loads it as a classic script before app.js, so its top-level
   names are globals there as they were; node can require() it. It declares
   no mutable state and reads no name of app.js. */

function decisionOptionText(sel) {
  if (!sel) return "";
  const opt = sel.selectedOptions && sel.selectedOptions[0];
  return ((opt ? opt.textContent : sel.value) || "").trim();
}

function decisionFirstLine(text) {
  return (String(text || "").split("\n").map((l) => l.trim())
    .find(Boolean)) || "";
}

/* The group's own header: its legend, or the fold's summary. */
function decisionHead(section) {
  for (const child of section.children) {
    if (child.tagName === "LEGEND" || child.tagName === "SUMMARY") return child;
  }
  return null;
}

/* The header's words without the step badge or the fold's summary line. */
function decisionTitle(head) {
  const copy = head.cloneNode(true);
  copy.querySelectorAll(".sess-spawn-step, #new-runtime-sum")
    .forEach((n) => n.remove());
  return copy.textContent.replace(/\s+/g, " ").trim();
}

/* Which groups have their header above the stack's lower edge. The edge
   moves down a row with every group taken, so the test is made in form
   order against the height the stack will have once it holds the earlier
   ones. Hidden groups (a quick fork's form) never stack. */
function decisionRowsPassed(sections, stackTop, rowPx) {
  const rows = [];
  for (const section of sections) {
    if (!section || section.classList.contains("session-field-hidden") ||
        section.classList.contains("hidden")) continue;
    const head = decisionHead(section);
    if (!head) continue;
    if (head.getBoundingClientRect().top < stackTop + rows.length * rowPx) {
      rows.push({ section, head });
    }
  }
  return rows;
}

if (typeof module !== "undefined" && module.exports) module.exports = {
  decisionOptionText, decisionFirstLine, decisionHead, decisionTitle, decisionRowsPassed,
};
