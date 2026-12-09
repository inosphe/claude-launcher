/* Session Fleet pane (claunch-zjbjs): the terminal's split pane (app.js
   openSplit "fleet") over the milestone fleet launch the session belongs to.

   #/fleet's status tab (fleet-page.js, claunch-n5fvj) draws a launch's
   scopes, its planner panel, its sessions and its actions, but a reader on a
   scheduler's or a worker's screen had to leave it to see them. This pane
   draws the same launch beside that session, with the same function
   (FleetPage.statusView): the two surfaces call one renderer, so they cannot
   drift. A worker's own scopes (milestone.state assignments) go first.

   Which launch, and whether the pane is offered at all, is the daemon's
   answer (GET /api/fleet/members, daemon/fleet_status.py members): only a
   session a milestone launch named has one. The member map is read once a
   minute at most and shared by the header button (app.js
   syncSessionResourceButtons) and the pane.

   The actions keep their confirmation: FleetPage.pressAction asks first,
   and the daemon lets only a person press. The planner link follows the
   status payload (no public address, no link); nothing here adds a token. */

const FLEET_PANE_EVERY = 30000;
const FLEET_MEMBERS_TTL = 60000;
const FLEET_ROLE_LABEL = { scheduler: "스케줄러", worker: "워커" };

globalThis.FleetPane = (() => {
  // --------------------------------------------------- the member map
  let members = null, membersAt = 0, membersBusy = null;
  const waiting = new Set();

  async function json(path) {
    const response = await api(path);
    const body = await response.json().catch(() => ({}));
    return { ok: response.ok, status: response.status, body };
  }

  function loadMembers(force = false) {
    const now = Date.now();
    if (membersBusy) return membersBusy;
    if (!force && members !== null && now - membersAt < FLEET_MEMBERS_TTL) return Promise.resolve(members);
    membersBusy = (async () => {
      let next = members;
      try {
        const got = await json("/api/fleet/members");
        // No Fleet routes in this daemon: no session has a pane.
        next = got.ok ? (got.body.members || {}) : {};
      } catch {
        next = members || {};
      }
      const moved = JSON.stringify(next) !== JSON.stringify(members);
      members = next; membersAt = Date.now(); membersBusy = null;
      if (moved) for (const fn of [...waiting]) { try { fn(); } catch { /* a caller's redraw */ } }
      return members;
    })();
    return membersBusy;
  }

  /* The session's membership ({launch, role, root, ...}) or null. Answers
     what is known now and reads again when that is stale; `onChange` runs
     when the map the read brings differs from the one answered. */
  function memberOf(name, onChange) {
    if (typeof onChange === "function") waiting.add(onChange);
    loadMembers();
    return (name && members && members[name]) || null;
  }

  // ------------------------------------------------------------ the pane
  /* One pane: its own state, poll and host. The session screen's split pane
     is the default instance below; a canvas window of a tile's session makes
     one of its own (create, claunch-1ltfz.2), so two of them never stop each
     other's poll or draw into each other's host. */
  function makePane() {
    let P = null;   // { name, el, host, timer, seq, member, status, error, busy, notice, loading }

    const node = (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    };

    function draw() {
      if (!P || !P.el) return;
      const box = node("div", "fl-pane");
      box.setAttribute("aria-label", "Fleet 창");
      const m = P.member;
      if (!m) {
        box.appendChild(node("p", "fl-muted fl-pane-none", members === null
          ? "읽는 중…" : `${P.name} 은 마일스톤 fleet 실행에 속하지 않는다`));
        P.el.replaceChildren(box);
        return;
      }
      const who = node("p", "fl-pane-role");
      who.dataset.role = m.role;
      who.textContent = `${P.name} · ${FLEET_ROLE_LABEL[m.role] || m.role} · ${m.launch}`;
      box.appendChild(who);
      if (P.error) box.appendChild(node("p", "wt-error", P.error));
      if (!P.status) box.appendChild(node("p", "fl-muted", P.loading ? "읽는 중…" : ""));
      else {
        const view = globalThis.FleetPage && globalThis.FleetPage.statusView;
        if (typeof view !== "function") box.appendChild(node("p", "wt-error", "fleet-page.js 가 없다"));
        else for (const n of view(P.status, {
          press, refresh: () => loadStatus({ quiet: true }), rerender: draw, busy: P.busy, notice: P.notice,
          me: m.role === "worker" ? P.name : "",
        })) box.appendChild(n);
      }
      P.el.replaceChildren(box);
    }

    async function loadStatus({ quiet = false } = {}) {
      if (!P || !P.member) return;
      const mine = ++P.seq, cur = P, id = P.member.launch;
      if (!quiet) { P.loading = true; draw(); }
      let got;
      try { got = await json(`/api/fleet/launches/${encodeURIComponent(id)}/status`); }
      catch (err) { got = { ok: false, status: 0, body: { error: String(err && err.message || err) } }; }
      if (P !== cur || mine !== P.seq) return;
      P.loading = false;
      if (got.ok) { P.status = got.body; P.error = ""; }
      else { P.error = got.body.error || `HTTP ${got.status}`; }
      draw();
    }

    async function press(a, extra = {}) {
      const cur = P;
      if (!cur || !cur.member) return;
      const notice = await globalThis.FleetPage.pressAction(cur.member.launch, a, (id) => {
        if (P !== cur) return;
        cur.busy = id;
        if (id) cur.notice = "";
        draw();
      }, extra);
      if (notice === null || P !== cur) return;
      cur.notice = notice;
      await loadStatus({ quiet: true });
    }

    async function open() {
      const cur = P;
      await loadMembers(true);
      if (P !== cur) return;
      P.member = (members || {})[P.name] || null;
      draw();
      if (P.member) await loadStatus();
    }

    function mount(target, session) {
      if (P && P.host === target && P.name === session && target.contains(P.el)) return;
      unmount();
      const el = document.createElement("div");
      el.className = "fleet-pane-host";
      target.replaceChildren(el);
      P = { name: session, el, host: target, timer: null, seq: 0, member: null, status: null,
        error: "", busy: "", notice: "", loading: false };
      draw();
      open();
      if (typeof setInterval === "function") {
        const cur = P;
        P.timer = setInterval(() => { if (P === cur) loadStatus({ quiet: true }); }, FLEET_PANE_EVERY);
      }
    }

    function unmount() {
      if (!P) return;
      if (P.timer !== null && typeof clearInterval === "function") clearInterval(P.timer);
      if (P.el) P.el.remove();
      P = null;
    }
    return { mount, unmount, state: () => P };
  }

  const screen = makePane();
  const create = () => {
    const pane = makePane();
    return { mount: pane.mount, unmount: pane.unmount };
  };

  return { mount: screen.mount, unmount: screen.unmount, create, memberOf, loadMembers,
    _state: () => screen.state() };
})();
