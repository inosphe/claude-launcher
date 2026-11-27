/* One node process that runs the *_check.js harnesses one after another,
   each in a fresh worker thread (claunch-kj7f1).

   test_topology_diagram_logic used to start a node process per harness, and
   a process start is about 0.045 s of CPU before the harness reads a byte.
   A worker thread is a new V8 isolate with its own globals, module cache
   and event loop, started inside this process: measured script by script
   against the process start (684 alternating pairs, load 25-46), it costs
   0.021 s less per harness.

   Protocol, one JSON object per line on each side:
     in:  {"file": "<absolute path>", "timeout_ms": 60000}
     out: {"code": <exit code or null>, "stdout": "...", "stderr": "...",
           "timed_out": <bool>}
   A harness that throws is exit 1 with the error's stack in stderr, as node
   prints it when a script throws. A harness still running at timeout_ms is
   terminated and answered with code null and timed_out true.

   Only one harness runs at a time: the next line is read after the answer
   to the previous one is written. The process ends when stdin closes.

   What a worker does not isolate: `process.env` in a worker is the thread's
   own copy, and assigning `process.env.TZ` there does not change the time
   zone its Date uses. With the host at TZ=UTC a harness that sets
   Asia/Seoul sees offset 0 here and -540 in its own process. So
   test_web_topology.py does not send a harness whose source assigns
   process.env.TZ to this runner (`_sets_time_zone`); it runs in its own
   process.

   The worker loads the harness through PRELUDE, which changes one thing:
   `fs.readFileSync(p, "utf8")` (or `{encoding: "utf8"}`) reads the bytes and
   decodes them with `Buffer#toString("utf8")`. Both decode the same way and
   give the same string; on node 24 the first took 18.7 ms for app.js
   (3.8 MB, not all ASCII) and the second 2.2 + 3.9 ms, and ~300 harnesses
   read app.js. Measured as 684 alternating pairs against a worker without
   it: 0.0076 s less per harness (SE 0.0012), exit codes and output lengths
   all the same. Any other call goes to the real readFileSync untouched. */
"use strict";
const { Worker } = require("worker_threads");
const readline = require("readline");

const PRELUDE = `
const fs = require("fs");
const real = fs.readFileSync;
const UTF8 = new Set(["utf8", "utf-8"]);
fs.readFileSync = function readFileSync(p, options) {
  const plain = typeof options === "string" ? options
    : options && typeof options === "object"
      && Object.keys(options).every((k) => k === "encoding" || k === "flag") ? options.encoding
    : undefined;
  if (typeof plain === "string" && UTF8.has(plain.toLowerCase())) {
    const flag = typeof options === "object" && options.flag ? { flag: options.flag } : undefined;
    return real.call(this, p, flag).toString("utf8");
  }
  return real.apply(this, arguments);
};
require(require("worker_threads").workerData.file);
`;

function run(file, timeoutMs) {
  return new Promise((resolve) => {
    let stdout = "", stderr = "", thrown = null, timedOut = false;
    const worker = new Worker(PRELUDE, {
      eval: true, stdout: true, stderr: true, argv: [], workerData: { file },
    });
    worker.stdout.setEncoding("utf8");
    worker.stderr.setEncoding("utf8");
    worker.stdout.on("data", (d) => { stdout += d; });
    worker.stderr.on("data", (d) => { stderr += d; });
    worker.on("error", (e) => { thrown = e; });
    const timer = setTimeout(() => { timedOut = true; worker.terminate(); }, timeoutMs);
    worker.on("exit", (code) => {
      clearTimeout(timer);
      // The streams may still hold the last chunk; let them drain first.
      setImmediate(() => {
        if (thrown) stderr += `${thrown && thrown.stack || thrown}\n`;
        resolve({
          code: timedOut ? null : (thrown && code === 0 ? 1 : code),
          stdout, stderr, timed_out: timedOut,
        });
      });
    });
  });
}

const lines = readline.createInterface({ input: process.stdin });
const queue = [];
let busy = false;
async function drain() {
  if (busy) return;
  busy = true;
  while (queue.length) {
    const req = queue.shift();
    let answer;
    try {
      answer = await run(req.file, req.timeout_ms || 60000);
    } catch (e) {
      answer = { code: 1, stdout: "", stderr: `check_runner: ${e && e.stack || e}\n`, timed_out: false };
    }
    process.stdout.write(JSON.stringify(answer) + "\n");
  }
  busy = false;
}
lines.on("line", (line) => {
  if (!line.trim()) return;
  queue.push(JSON.parse(line));
  drain();
});
