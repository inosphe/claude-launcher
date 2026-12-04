/* Session beads tree (claunch-e8nos): the terminal's split pane (app.js
   openSplit "beadstree") over /api/sessions/<name>/beads/tree.

   The session's header already carries a pane button for each thing a reader
   comes back to -- the run, its plan, its threads, its wrap-up drafts. What
   none of them answered is the one question a lead asks from its own screen:
   what came out of this session and what are my children on. The board page
   answers it for the whole board (and needs a filter to find the session),
   and the detail panel's Beads section answers it for one session only. This
   pane draws the three axes together, as one forest:

     * the issues this session holds (linked, assigned, created, referenced);
     * the issues its descendant sessions hold, each row naming the child
       that holds it -- that chip is the whole difference between this pane
       and the detail panel's list;
     * their parent-child neighbours, so a child issue sits under the parent
       that explains it and an epic shows what it contains.

   Read-only. Every control that writes to a board lives on the Beads page;
   a pane that could also edit would be a second writer on the same rows and
   a click away from a round's issue in a screen the reader opened to look.

   The daemon decides "related" (daemon/beads.py session_tree) and sends the
   forest already flattened: one row per node with its depth, in draw order.
   The pane does not re-derive the hierarchy -- a second implementation of
   that rule is how the two surfaces would drift apart.

   Every text is textContent. An issue title is a session's writing and this
   pane draws it as text, never as markup.

   The 5 s poll redraws only when the answer moved: a fingerprint of the
   payload is kept and a poll that brings the same forest leaves the DOM
   alone, so a selection the reader is dragging survives the tick (the same
   trade plan-pane.js and wrapup-pane.js make). */

const BEADS_TREE_EVERY = 5000;
/* A node's indentation is a class rather than an inline style, so the depth
   scale lives in style.css with the rest of the pane's rules and a very deep
   family cannot push the column narrow with inline padding. */
const BEADS_TREE_MAX_DEPTH = 8;

function beadsTreeNode(tag, text, cls) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}

/* The status badge's classes are the board page's (`beadsStatusBadge` in
   app.js) so an in_progress issue reads in one colour wherever it is drawn.
   Duplicated rather than called because that function builds an element with
   the page's own helper, and this module has to run in a harness without it. */
function beadsTreeStatusClass(status) {
  return {
    in_ready: "ready", in_progress: "busy", in_review: "review",
    blocked: "blocked", open: "open", closed: "exited",
  }[status] || "";
}

function makeBeadsTreePane({ root, session, request }) {
  const node = beadsTreeNode;
  let data = null, error = "", seq = 0, timer = null, lastDraw = "";

  /* What the pane compares across polls. The whole payload minus the fields
     that move on their own (nothing today, but keeping this a projection of
     the drawn facts means a new field cannot turn every poll into a redraw
     by accident). */
  function fingerprint(doc) {
    if (!doc) return "";
    return JSON.stringify({
      nodes: (doc.nodes || []).map(n => [n.id, n.title, n.status, n.priority,
                                         n.assignee, n.owner, n.depth]),
      sessions: (doc.sessions || []).map(s => [s.name, s.parent, s.status]),
      truncated: !!doc.truncated,
      error: doc.error || "",
      available: !!doc.available,
    });
  }

  /* The read on open goes outside the page's read batch (claunch-az31y.2);
     the poll stays batched. */
  async function load(urgent) {
    const mine = ++seq;
    try {
      const out = await request(`/api/sessions/${encodeURIComponent(session)}/beads/tree`,
                                urgent === true ? {noBatch: true, urgent: true} : undefined);
      if (mine !== seq) return;
      data = out; error = "";
    } catch (exc) {
      if (mine === seq) error = exc.message;
    }
    if (mine !== seq) return;
    const now = fingerprint(data) + "|" + error;
    if (now !== lastDraw) { lastDraw = now; render(); }
    schedule();
  }

  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(load, BEADS_TREE_EVERY);
  }

  function head(box) {
    const title = node("h3", "beads", "beads-tree-title");
    box.appendChild(title);
    if (data && data.issue) {
      const own = node("a", data.issue, "beads-tree-own");
      own.href = "#/beads/" + encodeURIComponent(data.issue);
      own.title = "this session's issue — open it on the Beads page";
      box.appendChild(own);
    }
    if (data && data.board) {
      const where = node("span", data.board, "beads-tree-board");
      where.title = data.db || "";
      box.appendChild(where);
    }
  }

  /* The key to the ownership chips. One line, because the distinction the
     pane exists for (mine / a child's) is invisible until it is named. */
  function legend(box) {
    const others = ((data && data.sessions) || []).filter(s => s.name !== session);
    const line = node("p", null, "beads-tree-legend");
    line.append(node("span", "mine", "beads-tree-owner mine"), node("span", " 이 세션"));
    if (others.length) {
      line.append(node("span", others[0].name, "beads-tree-owner child"),
                  node("span", ` ${others[0].name} 등 자식 세션 ${others.length}`));
    }
    box.appendChild(line);
  }

  function row(n) {
    const depth = Math.max(0, Math.min(BEADS_TREE_MAX_DEPTH, n.depth | 0));
    const line = node("div", null, "beads-tree-row beads-tree-d" + depth);
    line.dataset.issue = n.id || "";
    line.dataset.owner = n.owner || "";
    const status = node("span", n.status || "?", "badge beads-status " +
                        beadsTreeStatusClass(n.status));
    line.appendChild(status);
    const id = node("a", n.id || "?", "beads-tree-id");
    id.href = "#/beads/" + encodeURIComponent(n.id || "");
    line.appendChild(id);
    // The chip names who holds the issue: this session, one of its children,
    // or nobody (a parent pulled in by the hierarchy, which no session among
    // those in view claims).
    const chip = n.owner
      ? node("span", n.owner, "beads-tree-owner " +
             (n.mine ? "mine" : "child"))
      : node("span", "—", "beads-tree-owner none");
    if (!n.owner) chip.title = "no session here holds this issue — drawn because it is a parent or child of one that is";
    line.appendChild(chip);
    const title = node("span", n.title || "(untitled)", "beads-tree-text");
    line.appendChild(title);
    if (n.assignee && n.assignee !== n.owner) {
      line.appendChild(node("span", `→ ${n.assignee}`, "beads-tree-assignee"));
    }
    return line;
  }

  function render() {
    const box = root();
    if (!box) return;
    box.replaceChildren();
    const pane = node("div", null, "beads-tree-pane");
    const top = node("div", null, "beads-tree-head");
    head(top);
    pane.appendChild(top);
    box.appendChild(pane);
    if (error) { pane.appendChild(node("p", error, "beads-tree-error")); return; }
    if (!data) { pane.appendChild(node("p", "loading…", "beads-tree-muted")); return; }
    if (!data.available) {
      pane.appendChild(node("p", data.error || "the board is not available here",
                            "beads-tree-muted"));
      return;
    }
    if (data.error) { pane.appendChild(node("p", data.error, "beads-tree-error")); return; }
    legend(pane);
    const rows = data.nodes || [];
    if (!rows.length) {
      pane.appendChild(node("p",
        "no issues for this session or its children yet", "beads-tree-muted"));
      return;
    }
    const list = node("div", null, "beads-tree");
    for (const n of rows) list.appendChild(row(n));
    pane.appendChild(list);
    if (data.truncated) {
      pane.appendChild(node("p",
        "the tree was cut — this session's family of issues is larger than the pane draws",
        "beads-tree-truncated"));
    }
    const others = (data.sessions || []).filter(s => s.name !== session);
    if (others.length) {
      const foot = node("p", null, "beads-tree-muted");
      foot.textContent = `자식 세션 ${others.length}: ` +
        others.map(s => s.name).join(", ");
      pane.appendChild(foot);
    }
  }

  return {
    open: () => load(true),
    stop: () => { ++seq; clearTimeout(timer); timer = null; },
    _state: () => ({ data, error }),
  };
}

async function beadsTreeRequest(path, opts) {
  const response = await api(path, opts || {});
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw Object.assign(Error(result.error || `HTTP ${response.status}`),
                        {status: response.status, body: result});
  }
  return result;
}

/* One instance per call (claunch-canvas-implement-lntx1.5): the page's
   own panes use the default instance below, and a canvas panel window
   asks `BeadsTreePane.create()` for one of its own, so two windows of this
   kind never share a view, a poll or a selection. */
function BeadsTreePaneModule(deps) {
  let view = null, el = null, host = null, name = "";
  function mount(target, session, opts = {}) {
    if (view && host === target && name === session && target.contains(el)) return;
    unmount();
    el = document.createElement("div");
    el.className = "beads-tree-host";
    target.replaceChildren(el);
    name = session;
    host = target;
    view = makeBeadsTreePane({
      root: () => el, session, request: opts.request || beadsTreeRequest,
    });
    view.open();
  }
  function unmount() {
    if (view) view.stop();
    view = null;
    if (el) el.remove();
    el = host = null;
    name = "";
  }
  return {
    mount, unmount, _view: () => view, _make: makeBeadsTreePane,
  };
}
globalThis.BeadsTreePane = BeadsTreePaneModule();
globalThis.BeadsTreePane.create = (deps) => BeadsTreePaneModule(deps);
