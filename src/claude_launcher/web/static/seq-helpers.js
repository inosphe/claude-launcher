/* Moved out of app.js by tools/split_app.cjs (docs/web-modules.md).
   index.html loads it as a classic script before app.js, so its top-level
   names are globals there as they were; node can require() it. It declares
   no mutable state and reads no name of app.js. */

/* ---- geometry ----------------------------------------------------- */
const SEQ = {
  gutter: 74,   // the clock down the left, inside the same SVG as the lanes
  lane: 132,    // lane pitch — the minimum; widened to fit the page (seqFit)
  right: 124,   // room past the last lane for an "unanswered" chip
  row: 34,      // a collapsed row
  head: 52,     // the sticky lane heads
  line: 15,     // one wrapped line of an expanded body
};
const SEQ_LANE_MIN = 132;   // a handle and a role, side by side
const SEQ_LANE_MAX = 240;   // past this the arrows are more travel than picture

/* Spread the lanes across the page when there are few of them: the label a
   message gets to show is the width between its endpoints, and three agents
   on a wide screen would otherwise be read through a keyhole with the rest of
   the row left blank. Narrower than the minimum is never worth it — that way
   the diagram scrolls sideways instead of becoming unreadable. */
function seqFit(count, available) {
  if (!available || count < 1) return SEQ_LANE_MIN;
  const room = Math.floor((available - SEQ.gutter - SEQ.right) / count);
  return Math.max(SEQ_LANE_MIN, Math.min(SEQ_LANE_MAX, room));
}

const seqX = (i) => SEQ.gutter + SEQ.lane / 2 + i * SEQ.lane;
const seqW = (n) => SEQ.gutter + SEQ.lane * Math.max(n, 1) + SEQ.right;

function seqClock(at) {
  const t = String(at || "");
  const time = t.includes("T") ? t.split("T")[1] : t;
  return (time || "").replace("Z", "").split(".")[0].split("+")[0];
}

/* Fit a label to the width it has. Characters, not pixels: the stylesheet
   owns the font, and this is the same approximation the topology's cluster
   names use. */
function seqClip(text, width) {
  const room = Math.max(8, Math.floor(width / 6.3));
  const flat = String(text || "").replace(/\s+/g, " ").trim();
  return flat.length > room ? `${flat.slice(0, room - 1)}…` : flat;
}

function seqWrap(text, width) {
  const room = Math.max(20, Math.floor(width / 6.3));
  const out = [];
  for (const para of String(text || "").split("\n")) {
    let line = "";
    for (let word of para.split(/\s+/)) {
      // A path, a URL or a hash has nowhere to break and is exactly what gets
      // pasted into these messages — cut it rather than let it run off the
      // side of a row whose width is the lanes', not the text's.
      while (word.length > room) {
        if (line) { out.push(line); line = ""; }
        out.push(word.slice(0, room));
        word = word.slice(room);
        if (out.length >= 24) return [...out, "…"];
      }
      if (!line) line = word;
      else if ((line + " " + word).length <= room) line += " " + word;
      else { out.push(line); line = word; }
      if (out.length >= 24) return [...out, "…"];   // a long report is not the page
    }
    out.push(line);
  }
  return out;
}

/* A key per drawn event, unique within one draw, so the reconcile matches a
   row to the row it was: a message by its id, the rest by what they say. A
   gap takes the key of the event after it. */
function seqKeys(events) {
  const seen = new Map();
  const keys = new Array(events.length);
  for (let i = events.length - 1; i >= 0; i--) {
    const ev = events[i];
    let k;
    if (ev.kind === "msg") k = "m:" + ((ev.msg && ev.msg.id) || `${ev.at}|${ev.from}`);
    else if (ev.kind === "flow") k = `f:${ev.at}|${ev.label}`;
    else if (ev.kind === "join") k = `j:${ev.handle}|${ev.at}`;
    else k = "g:" + (i + 1 < events.length ? keys[i + 1] : "end");
    const n = seen.get(k) || 0;
    seen.set(k, n + 1);
    keys[i] = n ? `${k}#${n}` : k;
  }
  return keys;
}

if (typeof module !== "undefined" && module.exports) module.exports = {
  seqFit, seqClock, seqClip, seqWrap, seqKeys,
};
