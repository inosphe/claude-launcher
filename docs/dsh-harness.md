# dsh harness (dsh-acp, dsh-tui)

DeepSeek Harness (`@deepseek-ai/dsh`) is declared as two claunch harnesses that
share one provider projection and install path:

- `dsh-acp` runs `dsh --profile acp` for a session driver over ACP (stdio
  JSON-RPC).
- `dsh-tui` runs `dsh-tui` (`@deepseek-harness-tui/dsh-tui`), whose launcher
  delegates to `dsh --profile dsh-tui` for a terminal UI session.

Both use API-key auth with `token_env: DEEPSEEK_API_KEY`. The `dsh-acp`
session driver is in `daemon/dsh_acp_session.py`; `dsh-tui` runs in the
generic PTY `Session` with the helpers in `daemon/dsh_tui_session.py` and
`DshTuiSession`. This document covers the declaration, provider projection,
install layout, both drivers and the isolation facts measured so far.

## dsh-acp session driver

`daemon/dsh_acp_session.py` runs one `dsh --profile acp` process per session
and speaks newline-delimited JSON-RPC (Agent Client Protocol v1) over its
stdin/stdout. The manager stages `DshAcpSession` for the `dsh-acp` harness;
`start_async` performs `initialize`, then `session/new` (or `session/resume`
when the definition already pins a conversation id) with the claunch stdio
MCP server in `mcpServers`. The returned session id is stored on the
definition as `conversation_id`, so the existing context-size reader and
resume path find the session log.

Supported: session prompt turns (queued one at a time), `session/cancel`,
`session/close`, model and reasoning-effort selection through
`session/set_config_option` (`select_model` / `select_effort`), and
`session/request_permission` replies. Server `session/update` notifications
are rendered as transcript text (`agent_message_chunk`, tool-call rows) and
fed through the normal session log/screen path. When the definition carries a
model role or effort, the driver applies it after `session/new` or
`session/resume`: the role word becomes the provider table's backend id and
then dsh-acp's opaque option value (`["provider","model"]`).

Deliberately not supported by the ACP surface, and rejected or omitted with a
reason rather than emulated: session fork, `session/load`, transcript replay,
slash commands, plans/terminals, streamed provider deltas, and raw
interactive terminal typing (the ACP driver is not a PTY). Permission asks
are answered `selected` (`allow_once`) in a full-auto session and `cancelled`
otherwise; the projected `approval.policy` is `never` for full auto so tools
should not ask at all there. The `session/resume` capability is used instead
of `session/load` because dsh-acp advertises resume and not load.

## Model, effort and full auto

The harness declaration lists the role vocabulary
(`default, small, medium, large, xlarge, subagent`) as `models` and
`low, medium, high` as `efforts`. A session's `model` stays a role word
(d-model): the projection resolves it through the profile provider's
`models:` table to the backend id, and the session log reader maps an
observed backend id back to the first matching role. `default` falls back to
the provider table's first model, and a role the table does not name is
refused at spawn with `models.<role>` in the message. Model tiers and cflow
model inputs read the same role list (`input_options.dsh_models`).

For `dsh-acp` the overlay also overrides the profile's own `acp` row with
`{provider: claunch-profile, model: <default_model>}`. The shipped acp
template pins `deepseek-official`/`deepseek-v4-flash` in that row, and dsh
reads it ahead of `agent-default-model`, so without this override a real ACP
prompt bypasses the claunch route and fails with a deepseek-official
authentication error (measured 2026-12-17 with ds4/Fireworks).

The overlay ends with the `sandbox-policy` and `approval` rows, both written
explicitly rather than left to the profile defaults:

- full auto (`--claunch-full-auto` in the session's args, written by the
  daemon's skip-permissions toggle and stripped before dsh starts):
  `danger-full-access` + `never`;
- otherwise the default preset: dsh-tui on Windows uses `danger-full-access`
  + `never` (its shipped profile does, since Windows has no sandbox backend
  yet); other cases follow a non-empty `DSH_PERMISSION_MODE` or
  `workspace-write` + `ask`.

The resolved sandbox mode is also exported as `DSH_PERMISSION_MODE` for the
launch. The dsh-acp driver sets its ACP permission policy to allow exactly
when the full-auto sentinel is present. The new-session form shows the same
one-checkbox "full auto" row for both dsh harnesses (the Claude runtime
panel's Claude-only rows are hidden for dsh).

Fork is refused for both dsh harnesses for now (d-fork: add later). The
transport capability report says `conversation_fork: false`, the ACP surface
has no fork method, and the refusal texts say the harness does not support
conversation fork instead of claiming only a missing transcript.

## dsh-tui session driver

`DshTuiSession` keeps the generic PTY driver (screen rendering, idle/busy from
output timing, interrupt, web-terminal projection, opening delivery) and adds
the dsh-tui-specific pieces:

- **launchpad and workspace.** `daemon/harness.build_command` sets
  `DSH_TUI_NO_LAUNCHPAD=1`, `DSH_TUI_BACKEND=dsh` and, for a fresh session,
  `DSH_TUI_WORKSPACE_TARGET=<session cwd>`; the launchpad's workspace picker
  is therefore skipped and the TUI opens the session's directory. The opening
  message is typed into the chat after the TUI's bracketed-paste mode appears
  and the screen goes quiet (`input_readiness: bracketed-paste`).
- **session id and resume.** dsh-tui records its active session in
  `$HOME/.dsh-tui/last-run.json` (`{backendId, sessionId, cwd, attemptId}`)
  and `resume.txt`. Because the launch redirects `HOME`/`USERPROFILE` to the
  isolated per-session home (`<DSH_HOME>/homes/<session>`), the manager
  snapshots that home before launch and claims a new `sessionId` after launch
  (`dsh_tui_session.claim_new`, pending claims retried by the listing poll).
  The claimed id is stored as `SessionDef.conversation_id`; a restore or
  respawn passes it as `DSH_TUI_RESUME_SESSION` and no workspace target, so
  dsh-tui reopens the same conversation. A record from another backend
  (`backendId` not `dsh`) is ignored. If the TUI never writes a new record
  the id stays unpinned and a restore starts a fresh session (the session log
  is still under `$DSH_HOME/sessions` for context-size reading by cwd).
- **commands and model/effort.** Slash commands (`/model`, `/effort`,
  `/permission`, ...) are ordinary TUI input; `DshTuiSession.send_command`
  types one with Enter, and the web terminal passes raw typing through the
  same PTY. Startup model/effort come from the isolated home's
  `.dsh-tui/model.json` and `effort.json` written on every launch; the session
  log reader (`daemon/ctxsize.py`) observes the resulting model/effort and
  context size.
- **preference isolation.** `HOME` and `USERPROFILE` point at the per-session
  tree, so the machine-wide `~/.dsh-tui` cannot leak into or out of a claunch
  session. Tools dsh-tui spawns inherit that `HOME` (see the Isolation caveat
  below).

Not supported: fork (refused for both dsh harnesses), multi-session
switching inside one claunch session (the TUI `/resume` picker can park
another session in the same process but claunch pins one session id), and
uncontrolled changes made through the TUI's own `/restart` or `/new` (the
manager's pending claim for a launch settles the id once; a `/new` inside the
TUI is not tracked yet).

## Provider projection

`src/claude_launcher/dsh_provider.py` is the provider adapter. On every launch
it writes `claunch-provider.patch.yml` under the harness profile home
(`DSH_HOME`) and prepends `--patch <path>` to the command line:

- one inserted `@deepseek-ai/dsh-llm-pi-ai/provider` row under the route key
  `claunch-profile` (`api: openai-completions`, `baseURL` from the provider's
  normalized `endpoints.openai`, `apiKeyEnv` equal to the declared `token_env`,
  the provider's model table, optional `contextWindow`, `reasoningEfforts`
  low/medium/high when an effort is projected, and `compat.thinkingFormat`
  when the provider declares `openai_reasoning_format`);
- the `agent-default-model` row naming `claunch-profile` and the session's
  resolved model id (plus `reasoningEffort` when projected);
- the `sandbox-policy` (`mode`) and `approval` (`policy`) rows described
  under "Model, effort and full auto".

The token itself never enters the overlay: the runner puts the profile token
(or the lender's token for `borrow`) into `DEEPSEEK_API_KEY`. A borrowing
session also takes the lender's model table through `providers.launch_spec`.
The base URL goes through `routing.front` like Pi's projection, so a routing
or metering shim is used when configured.

## Install

`claunch install` (profile/all-profile scope) writes two things into the same
profile home:

- `skills/` for `$DSH_HOME/skills`, the user skill root dsh's skill filesystem
  provider scans;
- `claunch-install.patch.yml`, an MCP client row
  (`@deepseek-ai/dsh-mcp-client`, `serverName: claunch`, `transport: stdio`,
  `claunch mcp`) with the session environment names (`CLAUNCH_SESSION`,
  `CLAUNCH_MCP_TOKEN`/`CLAUNCH_MCP_URL` and the rest of `MCP_SESSION_ENV`)
  passed explicitly as `!!js process.env.NAME`. The launch passes this overlay
  after the provider overlay with `--patch`.

## Isolation

`harness.home_env` is `DSH_HOME` and points at the profile home
(`<profile config dir>/<harness name>`), so dsh profiles, session logs and
skills stay inside the claunch profile. `dsh --profile <name>` creates shipped
profiles (`acp`, `headless`, …) under `$DSH_HOME/profiles/<name>` from its
bundled templates on first boot.

Measured caveats (2026-12-17, dsh 0.3.0-rc.3 and dsh-tui 0.21.3):

- **dsh-tui profile bootstrap.** `dsh-tui` is not a shipped dsh profile. Its
  launcher checks `$DSH_HOME/profiles/dsh-tui` and, when missing, runs
  `dsh plugin --profile dsh-tui add @deepseek-harness-tui/dsh-tui@<version>`
  before delegating. Because each claunch profile has its own `DSH_HOME`, the
  bootstrap runs once per profile/harness home and needs access to the package
  feed. With dsh 0.3.0-rc.3 and dsh-tui 0.21.3 the plain `add` is rejected:
  the plugin's `@deepseek-ai/dsh-*` peer ranges list up to `0.3.0-rc.2`
  (measured 2026-12-17). Installation succeeds after an explicit
  exact-version exemption in that profile home:

  ```bash
  DSH_HOME=<profile config dir>/dsh-tui \
    dsh plugin --profile dsh-tui allow-version \
      @deepseek-harness-tui/dsh-tui@0.21.3 \
      --dsh-version 0.3.0-rc.3 --accept-risk
  DSH_HOME=<profile config dir>/dsh-tui \
    dsh plugin --profile dsh-tui add @deepseek-harness-tui/dsh-tui@0.21.3
  ```

  After this one-time exemption the installed profile reports
  `profile: 0.21.3` from `dsh-tui --version` and needs no network on later
  launches. Without the exemption the bootstrap exits 1 and `dsh-tui` stays
  uninstalled; this is a dsh-tui/dsh version-compatibility limit, not a
  claunch failure. On the same dsh 0.3.0-rc.3, `dsh-tui run` (the headless
  one-shot CLI) still refuses with `ADAPTER_UNAVAILABLE: ... validates DSH
  0.2.0-rc.2, 0.2.1-rc.2, 0.2.1-rc.3, 0.2.1-rc.4, 0.2.1-rc.5`, and the
  interactive TUI did not produce a session id or a completed turn in the
  PTY smoke test (`last-run.json` had an empty `sessionId`). Real dsh-tui
  turns need a dsh-tui release that includes dsh 0.3.0-rc.3, or a matching
  dsh 0.2.1-rc.5 runtime.
- **`~/.dsh-tui` isolation.** dsh-tui keeps TUI preferences such as
  `model.json`, `effort.json`, `permission`, `settings.json`, `resume.txt` and
  `last-used.json` under `node:os.homedir()/.dsh-tui`, outside `DSH_HOME`, and
  a saved `/model` pick outranks the profile default. For `dsh-tui` launches
  the runner redirects `HOME` and `USERPROFILE` to
  `<DSH_HOME>/homes/<session>` and writes that session's
  `.dsh-tui/model.json` (`{"provider": "claunch-profile", "model": <id>}`)
  and `.dsh-tui/effort.json` (`{"effort": <level>}`) on every launch, so the
  machine-wide file never wins and two sessions do not share a choice. The
  redirected home is also what dsh-tui's own cache and `last-run.json` see;
  tools it spawns inherit that `HOME`, so user-level git/ssh config outside
  the profile is not visible to them unless copied into the session home.
- **dsh-tui defaults on Windows.** The dsh-tui profile patch sets sandbox
  `danger-full-access` and approval `never` on win32; elsewhere it follows
  `DSH_PERMISSION_MODE` (default `workspace-write`). The projection writes
  the resolved `sandbox-policy` and `approval` rows explicitly and exports
  `DSH_PERMISSION_MODE`, so the result does not depend on the profile's
  fallback expression.

## Follow-up work

End-to-end live verification on real ds4 sessions is tracked in
`claunch-vhk1t.5.1`; the README install instructions are recorded there and
above.

## CLI install

Both CLIs come from npm and are installed globally:

```bash
npm install -g @deepseek-ai/dsh @deepseek-harness-tui/dsh-tui
```

The `dsh-tui` package is `@deepseek-harness-tui/dsh-tui`
(https://github.com/ccch1mneyyy/dsh-TUI). `dsh --profile acp` uses a shipped
template copied to `$DSH_HOME/profiles/acp` on first boot; `dsh-tui`
bootstraps `$DSH_HOME/profiles/dsh-tui` with
`dsh plugin --profile dsh-tui add @deepseek-harness-tui/dsh-tui@<version>`,
which needs package-feed access once per profile/harness home. A minimal ds4
(Fireworks) provider is in
[README.md](../README.md#deepseek-harness-dsh-acp-dsh-tui).

## Verification status

- Unit/regression coverage: `tests/test_dsh_provider.py`,
  `tests/test_dsh_acp_session.py`, `tests/test_dsh_model_fork_permissions.py`,
  `tests/test_ctxsize.py` (dsh cases) and `tests/test_model_persistence.py`
  (dsh role reverse mapping), plus targeted runs of the spawn, model-tier,
  fork, skip-permissions, codex-runtime and web-form checks.
- Real dsh CLI: an isolated `DSH_HOME` with a ds4 (Fireworks) route overlay
  answered `dsh --profile headless --patch <overlay> "Reply with exactly: OK"`
  with exit 0 and stdout `OK` (recorded under `claunch-vhk1t.1`).
  `dsh --profile acp --dump-config` confirmed the generated overlay rows
  (`llm-pi-ai` route, `agent-default-model`, `acp`, `sandbox-policy`,
  `approval`) compose as intended.
- Real dsh-acp prompt (2026-12-17, `claunch-vhk1t.5.1`): with the `acp` row
  override in place, a real `AcpClient` session against
  `dsh --profile acp --patch <overlay>` with the ds4 Fireworks token
  advertised model config option value
  `["claunch-profile","accounts/fireworks/models/deepseek-v4p1-flash-1214"]`,
  and `session/prompt("Reply with exactly: OK")` returned
  `{"stopReason": "end_turn"}` with streamed text `OK`. Before the override
  the same path used the profile's `deepseek-official` row and Fireworks
  answered `Authentication Fails, Your api key: ****PTbD is invalid`.
- `dsh-tui` driver unit coverage: `tests/test_dsh_tui_session.py` (launch
  env, session-id claim from `last-run.json`/`resume.txt`, slash command
  typing). The profile bootstrapped only after the `allow-version`
  exemption above; the PTY smoke test started the TUI but did not complete a
  turn (`last-run.json` kept `sessionId: ""`), and `dsh-tui run` reports the
  dsh 0.3.0-rc.3 version mismatch described under Isolation.
- Not yet verified end to end: live daemon create/conversation/restart
  resume for either dsh harness, provider switch and borrow on live ds4
  sessions, MCP tool calls from a live dsh-acp session, real full-auto
  permission behavior, and a real dsh-tui TUI turn (remaining work of
  `claunch-vhk1t.5.1.1`).
