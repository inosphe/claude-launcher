// Tools claunch adds to every Pi session it launches.
//
//  - full_read: return a whole file with 1-based line numbers, never
//    truncated. Pi's built-in `read` caps its output (lines and bytes), which
//    is right for a quick look and wrong for a design document or a log the
//    model must see end to end. The tool refuses directories, missing files
//    and binaries, and reports the size it returned so the caller can judge
//    the context it just spent.
//
//  - flow_status, flow_select, flow_report: the cflow v2 agent tools a Claude
//    session gets from claunch's MCP server. Pi has no MCP, so each call runs
//    `claunch cflow2 agent-call <tool> <json>` in this session's environment
//    and directory -- the same engine call, authority and payload as the MCP
//    tool (claunch-cb3kh: a gds6 job session reads its run and takes its own
//    give-up door; claunch-pb1jz: a pi session driving a run reports its
//    tasks, so a run whose first node is a task does not stall there).
//
// CLAUNCH_PI_TOOLS names the tools to register (comma-separated); unset means
// all of them. The launcher sets it from `harness_options.pi.tools`.

import { execFile } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { Type } from "@sinclair/typebox";

const FLOW_TOOLS = ["flow_status", "flow_select", "flow_report"];
const ALL_TOOLS = ["full_read", ...FLOW_TOOLS];

function enabledTools() {
  const raw = process.env.CLAUNCH_PI_TOOLS;
  if (raw === undefined || raw === "") return new Set(ALL_TOOLS);
  return new Set(
    raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean),
  );
}

/** Whether the first bytes look like a binary file (a NUL within 8 KiB). */
export function looksBinary(buffer) {
  const head = buffer.subarray(0, Math.min(buffer.length, 8192));
  return head.includes(0);
}

/** Number every line, right-aligned, `N│text`. */
export function numberLines(text) {
  const lines = text.split(/\r?\n/);
  if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
  const width = String(lines.length).length;
  const body = lines.map((l, i) => `${String(i + 1).padStart(width)}│${l}`).join("\n");
  return { body, count: lines.length };
}

/** The complete tool output for `file` (absolute, or relative to `cwd`). */
export function fullRead(file, cwd) {
  const p = path.resolve(cwd, file);
  let stat;
  try {
    stat = fs.statSync(p);
  } catch (err) {
    return { error: `No such file: ${file} (resolved to ${p})` };
  }
  if (stat.isDirectory()) {
    return { error: `${file} is a directory; full_read takes one file` };
  }
  const buffer = fs.readFileSync(p);
  if (looksBinary(buffer)) {
    return { error: `${file} looks binary (${buffer.length} bytes); full_read returns text only` };
  }
  const text = buffer.toString("utf8");
  const { body, count } = numberLines(text);
  const header = `# ${p} (${count} lines, ${buffer.length} bytes)`;
  return { text: `${header}\n${body}`, lines: count, bytes: buffer.length, path: p };
}

/** The argv that runs one cflow2 agent tool for this session. */
export function agentCallArgv(tool, params) {
  const bin = process.env.CLAUNCH_CLI || "claunch";
  return [bin, ["cflow2", "agent-call", tool, JSON.stringify(params ?? {})]];
}

/** Run `claunch cflow2 agent-call` and turn its JSON line into a tool result. */
export function agentCall(tool, params, cwd, run = execFile) {
  const [bin, args] = agentCallArgv(tool, params);
  return new Promise((resolve) => {
    run(bin, args, { cwd, env: process.env, maxBuffer: 16 * 1024 * 1024 }, (err, stdout, stderr) => {
      let doc = null;
      try {
        doc = JSON.parse(String(stdout || "").trim().split("\n").pop() || "null");
      } catch (_e) {
        doc = null;
      }
      if (doc && doc.ok) {
        resolve({ content: [{ type: "text", text: JSON.stringify(doc.result, null, 2) }], details: {}, isError: false });
        return;
      }
      const why = (doc && doc.error) || String(stderr || "").trim() || (err && err.message) || "no answer";
      resolve({ content: [{ type: "text", text: `error: ${why}` }], details: {}, isError: true });
    });
  });
}

function registerFlowTools(pi, enabled) {
  if (enabled.has("flow_status")) {
    pi.registerTool({
      name: "flow_status",
      label: "Flow Status",
      description:
        "Where this session's cflow v2 run stands: its status, open choices (with each " +
        "option's fields), waits, and, once finished, its outcome and value.",
      promptSnippet: "Read this session's cflow run: status, open choices and their options",
      parameters: Type.Object({}),
      async execute(_toolCallId, _params, _signal, _onUpdate, ctx) {
        return agentCall("flow_status", {}, (ctx && ctx.cwd) || process.cwd());
      },
    });
  }
  if (enabled.has("flow_select")) {
    pi.registerTool({
      name: "flow_select",
      label: "Flow Select",
      description:
        "Pick an option of an open choice of this session's cflow v2 run (flow_status " +
        "'choices'). An option that lists 'fields' needs 'value': an object with exactly " +
        "those fields (a list type names the strings a field may be). A wrong or missing " +
        "field is refused and the run is unchanged; fix it and call again.",
      promptSnippet: "Pick an option of an open choice of this session's cflow run",
      promptGuidelines: [
        "Pick give-up only when the job cannot succeed as given; say why in reason and fill every field of value.",
      ],
      parameters: Type.Object({
        node: Type.Optional(Type.String({ description: "the choice's label or instance id" })),
        option: Type.String({ description: "the option's name" }),
        reason: Type.Optional(Type.String({ description: "why, from what you read" })),
        value: Type.Optional(Type.Record(Type.String(), Type.Any(), { description: "the option's fields" })),
      }),
      async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
        return agentCall("flow_select", params ?? {}, (ctx && ctx.cwd) || process.cwd());
      },
    });
  }
  if (enabled.has("flow_report")) {
    pi.registerTool({
      name: "flow_report",
      label: "Flow Report",
      description:
        "Report an active task's result and advance this session's cflow v2 run. " +
        "'node' is the task's instance id (or its name when only one instance is " +
        "active). 'outcome' must be one the task's 'returns' declares (default " +
        "'ok'); 'fail' is always accepted. 'value' must carry that outcome's " +
        "fields with the declared types (fields marked '?' are optional). 'text' " +
        "is your prose summary for the journal. A non-ok outcome stops the " +
        "enclosing sequence and goes to the try/catch that names it. Returns the " +
        "new flow_status payload. 'select' picks the choice this report opens and " +
        "'steps' adds more reports/picks in order; a refused step stops the batch.",
      promptSnippet: "Report an active task of this session's cflow run and advance it",
      promptGuidelines: [
        "Report each task with its outcome and exactly the fields that outcome declares; a refused report leaves the run unchanged.",
      ],
      parameters: Type.Object({
        node: Type.Optional(Type.String({ description: "task instance id or task name" })),
        outcome: Type.Optional(Type.String({ description: "declared outcome (default ok)" })),
        value: Type.Optional(Type.Record(Type.String(), Type.Any(), { description: "the outcome's fields" })),
        text: Type.Optional(Type.String({ description: "markdown summary of what happened" })),
        select: Type.Optional(Type.Record(Type.String(), Type.Any(), {
          description: "{node, option, reason, value?}: pick in the choice this report opens (as flow_select)",
        })),
        steps: Type.Optional(Type.Array(Type.Record(Type.String(), Type.Any()), {
          description: "more steps after this report, in order: {node, outcome?, value?, text?, select?}",
        })),
      }),
      async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
        return agentCall("flow_report", params ?? {}, (ctx && ctx.cwd) || process.cwd());
      },
    });
  }
}

export default function (pi) {
  const enabled = enabledTools();
  registerFlowTools(pi, enabled);
  if (!enabled.has("full_read")) return;

  pi.registerTool({
    name: "full_read",
    label: "Full Read",
    description:
      "Read an entire file without truncation. Returns the complete UTF-8 text " +
      "with 1-based line numbers, prefixed by a header with the line and byte " +
      "counts. Use it when a document or log must be seen end to end; the " +
      "built-in read tool caps its output. Text files only.",
    promptSnippet: "Read a whole file with line numbers, never truncated (text only)",
    promptGuidelines: [
      "Prefer full_read over read when a file must be understood end to end; the header tells you how much context it cost.",
    ],
    parameters: Type.Object({
      path: Type.String({
        description: "Path of the file to read, absolute or relative to the working directory.",
      }),
    }),
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const cwd = (ctx && ctx.cwd) || process.cwd();
      const result = fullRead(String(params.path ?? ""), cwd);
      if (result.error) {
        return { content: [{ type: "text", text: result.error }], details: {}, isError: true };
      }
      return {
        content: [{ type: "text", text: result.text }],
        details: { path: result.path, lines: result.lines, bytes: result.bytes },
      };
    },
  });
}
