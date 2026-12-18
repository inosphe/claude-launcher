// The claunch daemons on this machine, and how the plugin talks to them.
//
// A daemon writes its address to `daemon.json` and its API token to `token`
// in its own directory (claude_launcher/daemon/paths.py): the default daemon
// in `<launcher home>/daemon`, a named instance in
// `<launcher home>/daemons/<name>`. Both files are read on every request, so
// a rotated token or a moved port is followed without a restart, and the
// token is never copied into the plugin's settings.
"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const http = require("http");

function launcherHome(env = process.env) {
  return env.CLAUDE_LAUNCHER_HOME || path.join(os.homedir(), ".claude-launcher");
}

/* Every daemon directory that holds a daemon.json: [{id, label, dir}]. */
function daemonDirs(home = launcherHome()) {
  const out = [];
  const def = path.join(home, "daemon");
  if (fs.existsSync(path.join(def, "daemon.json"))) out.push({ id: "default", label: "default", dir: def });
  const named = path.join(home, "daemons");
  let names = [];
  try { names = fs.readdirSync(named).sort(); } catch { /* none */ }
  for (const name of names) {
    const dir = path.join(named, name);
    if (fs.existsSync(path.join(dir, "daemon.json"))) out.push({ id: name, label: name, dir });
  }
  return out;
}

/* {host, port, token} for a daemon directory, read now; null when unreadable. */
function address(dir) {
  try {
    const info = JSON.parse(fs.readFileSync(path.join(dir, "daemon.json"), "utf8"));
    const token = fs.readFileSync(path.join(dir, "token"), "utf8").trim();
    let host = String(info.host || "");
    // A daemon listening on every interface is reached on loopback here.
    if (!host || host === "0.0.0.0" || host === "::") host = "127.0.0.1";
    const port = Number(info.port);
    if (!port || !token) return null;
    return { host, port, token };
  } catch {
    return null;
  }
}

function request(addr, method, urlPath, body, timeoutMs = 4000) {
  return new Promise((resolve) => {
    const data = body === undefined ? null : Buffer.from(JSON.stringify(body), "utf8");
    const headers = { "User-Agent": "claunch-ulanzi", Accept: "application/json" };
    if (addr.token) headers.Authorization = `Bearer ${addr.token}`;
    if (data) { headers["Content-Type"] = "application/json"; headers["Content-Length"] = data.length; }
    const req = http.request({ host: addr.host, port: addr.port, path: urlPath, method, headers,
                               timeout: timeoutMs }, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => {
        const text = Buffer.concat(chunks).toString("utf8");
        let json = null;
        try { json = JSON.parse(text); } catch { /* not JSON */ }
        resolve({ ok: res.statusCode >= 200 && res.statusCode < 300, status: res.statusCode, json });
      });
    });
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", (err) => resolve({ ok: false, status: 0, json: null, error: String(err.message || err) }));
    if (data) req.write(data);
    req.end();
  });
}

class Daemon {
  constructor(entry) {
    this.id = entry.id;
    this.label = entry.label;
    this.dir = entry.dir;
  }
  addr() { return address(this.dir); }
  async call(method, urlPath, body) {
    const a = this.addr();
    if (!a) return { ok: false, status: 0, json: null, error: "daemon.json or token unreadable" };
    return request(a, method, urlPath, body);
  }
  get(urlPath) { return this.call("GET", urlPath); }
  post(urlPath, body) { return this.call("POST", urlPath, body); }
  async alive() {
    const a = this.addr();
    if (!a) return false;
    const r = await request({ host: a.host, port: a.port }, "GET", "/api/health", undefined, 1500);
    return r.ok;
  }
  /* The dashboard address a browser on this machine opens. */
  webUrl(hash = "#/") {
    const a = this.addr();
    return a ? `http://127.0.0.1:${a.port}/${hash.startsWith("#") ? hash : "#/"}` : "";
  }
}

/* The daemons that answer now, default first: [Daemon]. */
async function discover(home = launcherHome()) {
  const all = daemonDirs(home).map((e) => new Daemon(e));
  const live = await Promise.all(all.map((d) => d.alive()));
  return all.filter((_, i) => live[i]);
}

module.exports = { launcherHome, daemonDirs, address, request, Daemon, discover };
