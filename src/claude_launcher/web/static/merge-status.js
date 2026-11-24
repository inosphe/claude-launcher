/* The PR page's 「머지 상태」 tab (#/pr, claunch-izik1): where every leader /
   merger on this daemon stands in merging, on one screen.

   What it reads: /api/merge-status (daemon/merge_status.py). For each session
   whose mesh role is leader or merger, or that drives an improv-leader-v2
   run: the run's phase and active nodes, its landing queue (each request
   with the preview merge the leader measured for it), and, per repository,
   the delayed sweep queue -- the jobs running and queued and the recent
   failures. A failed sweep pauses no merge (claunch-xavjh.4): the leader's
   handle-regression files a P1 fix issue and spawns a worker. Everything the daemon answers is read from local
   files; no gh call is made.

   pr-page.js owns the tab bar and the poll; this module owns the model and
   the drawing, and receives the page's request layer through
   `create({api})` exactly like PrPage (app.js calls both at load). The
   model is plain data so tests/web/mergestatus_check.js runs it without a
   page. */
globalThis.MergeStatus = (() => {
  let hooks = { api: null };
  let payload = null;
  let loading = false;
  let error = "";

  function create(spec) {
    const s = spec || {};
    hooks = { api: typeof s.api === "function" ? s.api : null };
    return hooks;
  }

  /* The phase words the daemon answers (merge_status.PHASES) as the badge a
     person reads. A phase this page does not know is shown as it came. */
  const PHASE_LABELS = {
    repairing: "회귀 수정 위임",
    integrating: "통합 심사·머지",
    reflecting: "라이브 반영 확인",
    notifying: "착지 통지",
    standby: "관제 대기",
    intake: "회차 시작",
    "winding-down": "교대 종료",
    done: "런 종료",
    failed: "런 실패",
    halted: "런 정지",
    none: "런 없음",
    other: "진행 중",
  };

  /* Landing row status -> the order a reader wants (open work first). */
  const LANDING_ORDER = ["requested", "waiting", "deferred", "landed", "rejected"];
  const LANDING_LABELS = {
    requested: "착지 요청",
    waiting: "대기",
    deferred: "다음 회차로",
    landed: "착지됨",
    rejected: "거절됨",
  };

  function phaseLabel(phase) {
    return PHASE_LABELS[phase] || String(phase || "-");
  }

  function short(sha) {
    return typeof sha === "string" && sha ? sha.slice(0, 8) : "";
  }

  /* One preview's line: whether the leader has a green preview merge for
     this request, and whether it still means anything for the current
     master (`fresh`) and for the request's recorded tip (`on_tip`). */
  function previewText(preview) {
    if (!preview) return { text: "프리뷰 없음", kind: "none" };
    if (!preview.on_tip) return { text: `프리뷰 ${short(preview.sha)} — 다른 tip 기준`, kind: "stale" };
    if (preview.fresh === false) return { text: `프리뷰 ${short(preview.sha)} — 이전 master 기준`, kind: "stale" };
    if (preview.fresh === true) return { text: `프리뷰 통과 ${short(preview.sha)}`, kind: "ok" };
    return { text: `프리뷰 ${short(preview.sha)}`, kind: "ok" };
  }

  /* {sessions: [...], repos: [...]}
     Each session: its runs, each run's landing rows split into `open`
     (requested/waiting/deferred, in that order) and a count of settled
     ones. Each repo: the job counts and the active and failed jobs. */
  function buildModel(data) {
    const sessions = [];
    for (const s of Array.isArray(data && data.sessions) ? data.sessions : []) {
      const runs = [];
      for (const run of Array.isArray(s.runs) ? s.runs : []) {
        const rows = Array.isArray(run.landing) ? run.landing.slice() : [];
        rows.sort((a, b) => {
          const ia = LANDING_ORDER.indexOf(a.status);
          const ib = LANDING_ORDER.indexOf(b.status);
          if (ia !== ib) return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
          return (a.since || a.at || 0) - (b.since || b.at || 0);
        });
        const open = rows.filter((r) => ["requested", "waiting", "deferred"].includes(r.status));
        runs.push({
          scope: run.scope || "",
          workflow: run.workflow || "",
          status: run.status || "",
          phase: run.phase || "none",
          phaseLabel: phaseLabel(run.phase),
          current: Array.isArray(run.current) ? run.current : [],
          round: run.round,
          windows: Array.isArray(run.windows) ? run.windows : [],
          open,
          settled: rows.length - open.length,
        });
      }
      sessions.push({
        session: s.session || "",
        roles: Array.isArray(s.roles) ? s.roles : [],
        state: s.state || "",
        project: s.project || "",
        repo: s.repo || "",
        runs,
      });
    }
    const repos = [];
    for (const r of Array.isArray(data && data.repos) ? data.repos : []) {
      const sweep = r.sweep || null;
      repos.push({
        common: r.common || "",
        sessions: Array.isArray(r.sessions) ? r.sessions : [],
        master: r.master || "",
        previews: r.previews || 0,
        error: r.sweep_error || "",
        counts: (sweep && sweep.counts) || {},
        active: (sweep && sweep.active) || [],
        activeTotal: (sweep && sweep.active_total) || 0,
        failed: (sweep && sweep.failed) || [],
      });
    }
    return { sessions, repos };
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function when(epoch) {
    if (typeof epoch !== "number" || !epoch) return "";
    try {
      return new Date(epoch * 1000).toLocaleString();
    } catch (_e) {
      return "";
    }
  }

  function jobLine(job) {
    const line = el("div", `ms-job ms-job-${job.status}`);
    line.appendChild(el("span", "ms-job-status", job.status));
    line.appendChild(el("span", "ms-sha", short(job.sha)));
    if (job.issue) line.appendChild(el("span", "pr-issue", job.issue));
    if (job.owner) line.appendChild(el("span", "ms-owner", job.owner));
    if (job.covered_by) line.appendChild(el("span", "ms-note", `배치 ${short(job.covered_by)}에 포함`));
    const at = when(job.created);
    if (at) line.appendChild(el("span", "ms-when", at));
    return line;
  }

  /* The P1 fix issue handle-regression filed for a failed job (claunch-xavjh.8):
     a link to the board, 「수정 이슈 미생성」 when the board has none, and
     「수정 이슈 확인 불가」 when the daemon could not read the board. */
  function fixLine(job) {
    const line = el("div", "ms-fix");
    if (job.fix && job.fix.id) {
      line.appendChild(el("span", "ms-note", "수정 이슈"));
      const link = el("a", "pr-issue ms-fix-link", job.fix.id);
      link.href = "#/beads/" + encodeURIComponent(job.fix.id);
      line.appendChild(link);
      if (job.fix.status) line.appendChild(el("span", "ms-fix-status", job.fix.status));
      if (job.fix.assignee) line.appendChild(el("span", "ms-owner", job.fix.assignee));
    } else if (job.fix_unknown) {
      line.appendChild(el("span", "ms-note", "수정 이슈 확인 불가 (보드를 읽지 못함)"));
    } else {
      line.appendChild(el("span", "ms-note ms-fix-missing", "수정 이슈 미생성"));
    }
    return line;
  }

  function repoBox(repo) {
    const box = el("section", "ms-repo");
    const head = el("h3", "ms-repo-head");
    head.appendChild(el("span", "ms-repo-name", repo.common));
    if (repo.master) head.appendChild(el("span", "ms-sha", `master ${short(repo.master)}`));
    box.appendChild(head);
    if (repo.error) {
      box.appendChild(el("div", "pr-error", `스윕 큐를 읽지 못했습니다: ${repo.error}`));
      return box;
    }
    const counts = el("div", "ms-counts");
    for (const key of ["running", "queued", "covered", "failed", "stuck", "passed"]) {
      if (repo.counts[key]) counts.appendChild(el("span", `ms-count ms-job-${key}`, `${key} ${repo.counts[key]}`));
    }
    box.appendChild(counts);
    if (repo.active.length) {
      box.appendChild(el("h4", "ms-sub", `스윕 테스트 진행·대기 (${repo.activeTotal})`));
      for (const job of repo.active) box.appendChild(jobLine(job));
    }
    if (repo.failed.length) {
      box.appendChild(el("h4", "ms-sub", "최근 스윕 실패"));
      box.appendChild(el("div", "ms-note",
        "스윕 실패는 머지를 멈추지 않습니다. 리더의 handle-regression이 P1 수정 이슈를 만들고 워커에 맡깁니다."));
      for (const job of repo.failed) {
        box.appendChild(jobLine(job));
        box.appendChild(fixLine(job));
      }
    }
    return box;
  }

  function landingRow(item) {
    const line = el("div", `ms-landing ms-landing-${item.status}`);
    line.appendChild(el("span", "ms-landing-status", LANDING_LABELS[item.status] || item.status));
    const main = el("div", "pr-main");
    const top = el("div", "pr-meta");
    if (item.issue) top.appendChild(el("span", "pr-issue", item.issue));
    if (item.branch) top.appendChild(el("span", "pr-branch", item.branch));
    if (item.tip) top.appendChild(el("span", "ms-sha", short(item.tip)));
    if (item.requested_by) top.appendChild(el("span", "ms-owner", item.requested_by));
    if (item.pr_number) {
      const a = el("a", "pr-num", `#${item.pr_number}`);
      if (item.pr_url) {
        a.href = item.pr_url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
      }
      top.appendChild(a);
    }
    main.appendChild(top);
    const pv = previewText(item.preview);
    const bottom = el("div", "pr-meta");
    bottom.appendChild(el("span", `ms-preview ms-preview-${pv.kind}`, pv.text));
    if (item.note) bottom.appendChild(el("span", "ms-note", item.note));
    main.appendChild(bottom);
    line.appendChild(main);
    return line;
  }

  function sessionBox(s) {
    const box = el("section", "ms-session");
    const head = el("h3", "ms-session-head");
    const link = el("a", "pr-session", s.session);
    link.href = `#/s/${encodeURIComponent(s.session)}`;
    head.appendChild(link);
    if (s.roles.length) head.appendChild(el("span", "ms-roles", s.roles.join(", ")));
    if (s.state && s.state !== "live") head.appendChild(el("span", "ms-state", s.state));
    box.appendChild(head);
    if (!s.runs.length) {
      box.appendChild(el("div", "ms-note", "이 세션 자리의 v2 런이 없습니다."));
      return box;
    }
    for (const run of s.runs) {
      const line = el("div", "ms-run");
      line.appendChild(el("span", `ms-phase ms-phase-${run.phase}`, run.phaseLabel));
      line.appendChild(el("span", "ms-workflow", `${run.workflow}${run.round ? ` · 회차 ${run.round}` : ""}`));
      if (run.current.length) line.appendChild(el("span", "ms-nodes", run.current.join(", ")));
      for (const w of run.windows) {
        line.appendChild(el("span", "ms-note", `${w.option} 창 ${when(w.opens_at)}`));
      }
      box.appendChild(line);
      if (run.open.length) {
        const rows = el("div", "ms-landings");
        for (const item of run.open) rows.appendChild(landingRow(item));
        box.appendChild(rows);
      } else {
        box.appendChild(el("div", "ms-note", "열린 착지 요청 없음"));
      }
      if (run.settled) box.appendChild(el("div", "ms-note", `이번 회차에 정리된 요청 ${run.settled}건(착지·거절)`));
    }
    return box;
  }

  /* Draws the tab's body into `host` (pr-page.js has drawn the tab bar). */
  function render(host) {
    if (!host) return;
    host.appendChild(el("p", "wf-note",
      "leader·merger 역할 세션과 improv-leader-v2 런의 머지 상태입니다. 런 상태·착지 큐·프리뷰 ref·스윕 큐를 데몬이 로컬에서 읽으며 gh를 묻지 않습니다."));
    if (loading && !payload) {
      host.appendChild(el("div", "pr-empty", "불러오는 중…"));
      return;
    }
    if (error) {
      const box = el("div", "pr-error");
      box.appendChild(el("strong", null, "머지 상태를 읽지 못했습니다. "));
      box.appendChild(el("span", null, error));
      host.appendChild(box);
      if (!payload) return;
    }
    const model = buildModel(payload);
    const wrap = el("div", "ms-wrap");
    const repos = el("div", "ms-col");
    repos.appendChild(el("h3", "ms-col-head", "스윕 큐"));
    if (!model.repos.length) repos.appendChild(el("div", "pr-empty", "대상 저장소가 없습니다."));
    for (const repo of model.repos) repos.appendChild(repoBox(repo));
    const sessions = el("div", "ms-col");
    sessions.appendChild(el("h3", "ms-col-head", "리더·머저"));
    if (!model.sessions.length) {
      sessions.appendChild(el("div", "pr-empty",
        "leader·merger 역할 세션이나 improv-leader-v2 런이 이 데몬에 없습니다."));
    }
    for (const s of model.sessions) sessions.appendChild(sessionBox(s));
    wrap.appendChild(repos);
    wrap.appendChild(sessions);
    host.appendChild(wrap);
  }

  /* Reads the daemon; `onChange` is called after each state change so the
     page redraws (pr-page.js passes its own render). */
  async function load(onChange) {
    const redraw = typeof onChange === "function" ? onChange : () => {};
    if (!hooks.api) {
      error = "페이지의 요청 층(api)이 주입되지 않아 데몬에 읽을 수 없습니다.";
      redraw();
      return;
    }
    loading = true;
    redraw();
    try {
      const res = await hooks.api("/api/merge-status", { cache: "no-store" });
      if (!res.ok) {
        let text = `HTTP ${res.status}`;
        try {
          const body = await res.json();
          if (body && body.error) text = String(body.error);
        } catch (_e) { /* keep the status line */ }
        throw new Error(text);
      }
      payload = await res.json();
      error = "";
    } catch (err) {
      error = err && err.message ? err.message : String(err);
    } finally {
      loading = false;
      redraw();
    }
  }

  function state() {
    return { loading, error, payload };
  }

  return { create, load, render, buildModel, previewText, phaseLabel, state, PHASE_LABELS };
})();
