(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var NUM = ["min_idle_seconds", "min_free_memory_mb", "min_free_cpu_pct", "cpu_count", "cpu_multiplier"];
  var BUD = ["total", "sweep_width", "targeted_width"];
  var dirty = false;

  function setText(el, text, cls) { el.textContent = text; el.className = cls || ""; }

  function fill(state) {
    var cfg = state.config;
    var mode = $("mode");
    if (!mode.options.length) {
      state.modes.forEach(function (m) {
        var o = document.createElement("option"); o.value = m; o.textContent = m.charAt(0).toUpperCase() + m.slice(1);
        mode.appendChild(o);
      });
      document.querySelectorAll("[data-help]").forEach(function (p) { p.textContent = state.help[p.dataset.help] || ""; });
    }
    if (!dirty) {
      mode.value = cfg.mode;
      $("uv_system_certs").checked = !!cfg.uv_system_certs;
      NUM.forEach(function (k) { $(k).value = cfg[k] === null ? "" : cfg[k]; });
      BUD.forEach(function (k) { $("budget_" + k).value = cfg.budget[k] === null ? "" : cfg.budget[k]; });
      fillCommands(cfg);
    }
    var d = state.decision;
    setText($("decision"), (d.accept ? "Accepting work: " : "Not accepting work: ") + d.reason, d.accept ? "accept" : "reject");
    var w = state.worker || { running: false };
    setText($("runner"), w.running
      ? "claunch worker run is running: " + (w.active_workers || 0) + " of " + ((w.budget || {}).total || "?") + " workers in use, " + (w.leases || []).length + " lease(s)."
      : "claunch worker run is not running; this decision leaves out the worker's own leases.", "muted");
    setText($("signal"), d.input_idle_signal ? "" : "No input-idle signal on this platform; only CPU and memory are checked.", "muted");
    var lc = cfg.last_change;
    setText($("lastchange"), lc ? "Last changed by " + lc.by + " at " + lc.at : "No changes recorded yet.", "muted");
    var b = state.effective.budget;
    setText($("effective"), "In effect: " + state.effective.cpu_allowance + " CPUs; budget " + b.total + " total, sweep " + b.sweep_width + ", targeted " + b.targeted_width + ".", "muted");
    var ul = $("daemons"); ul.textContent = "";
    var names = Object.keys(cfg.daemons);
    if (!names.length) { var li0 = document.createElement("li"); li0.textContent = "None connected."; ul.appendChild(li0); }
    names.forEach(function (n) {
      var li = document.createElement("li");
      var box = document.createElement("input"); box.type = "checkbox"; box.className = "daemon-edit";
      box.dataset.daemon = n; box.checked = !!cfg.daemons[n].remote_edit;
      box.addEventListener("change", function () { setEdit(n, box); });
      var lab = document.createElement("label");
      lab.appendChild(box); lab.appendChild(document.createTextNode(" " + n + ": allow remote editing"));
      li.appendChild(lab);
      ul.appendChild(li);
    });
  }

  // One box per workspace this worker has; a name the list holds for a
  // workspace since removed stays ticked so saving does not drop it silently.
  function fillCommands(cfg) {
    var box = $("command_workspaces"); box.textContent = "";
    var allowed = cfg.command_workspaces || [];
    var names = Object.keys(cfg.workspaces || {});
    allowed.forEach(function (n) { if (names.indexOf(n) < 0) names.push(n); });
    names.sort();
    if (!names.length) { setText(box, "No workspaces on this worker.", "muted"); return; }
    names.forEach(function (n) {
      var lab = document.createElement("label");
      var cb = document.createElement("input"); cb.type = "checkbox"; cb.className = "command-ws";
      cb.value = n; cb.checked = allowed.indexOf(n) >= 0;
      lab.appendChild(cb); lab.appendChild(document.createTextNode(" " + n + ": run commands"));
      box.appendChild(lab);
    });
  }

  function commandWorkspaces() {
    var out = [];
    document.querySelectorAll("input.command-ws").forEach(function (cb) { if (cb.checked) out.push(cb.value); });
    return out;
  }

  function setEdit(name, box) {
    var want = box.checked;
    fetch("/api/daemons/" + encodeURIComponent(name), { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ remote_edit: want }) })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res.ok) { setText($("message"), "Remote editing " + (want ? "allowed" : "turned off") + " for " + name + ".", "good"); }
        else { box.checked = !want; setText($("message"), res.errors.join("; "), "bad"); }
      })
      .catch(function (e) { box.checked = !want; setText($("message"), "Save failed: " + e, "bad"); });
  }

  function load() {
    return fetch("/api/state").then(function (r) { return r.json(); }).then(fill)
      .catch(function (e) { setText($("message"), "Cannot load: " + e, "bad"); });
  }

  function num(id) { var v = $(id).value.trim(); return v === "" ? null : Number(v); }

  $("form").addEventListener("input", function () { dirty = true; });
  $("form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var body = { mode: $("mode").value, uv_system_certs: $("uv_system_certs").checked,
                 command_workspaces: commandWorkspaces(), budget: {} };
    NUM.forEach(function (k) { var v = num(k); if (v !== null || k === "cpu_count") body[k] = v; });
    BUD.forEach(function (k) { body.budget[k] = num("budget_" + k); });
    fetch("/api/config", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res.ok) { dirty = false; setText($("message"), "Saved.", "good"); return load(); }
        setText($("message"), res.errors.join("; "), "bad");
      })
      .catch(function (e) { setText($("message"), "Save failed: " + e, "bad"); });
  });

  load();
  setInterval(load, 5000);
})();
