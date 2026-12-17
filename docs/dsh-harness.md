# dsh harness (dsh-acp, dsh-tui)

DeepSeek Harness (`@deepseek-ai/dsh`) is declared as two claunch harnesses that
share one provider projection and install path:

- `dsh-acp` runs `dsh --profile acp` for a session driver over ACP (stdio
  JSON-RPC).
- `dsh-tui` runs `dsh-tui` (`@deepseek-harness-tui/dsh-tui`), whose launcher
  delegates to `dsh --profile dsh-tui` for a terminal UI session.

Both use API-key auth with `token_env: DEEPSEEK_API_KEY`. The `dsh-acp`
session driver is implemented in `daemon/dsh_acp_session.py`; the `dsh-tui`
PTY driver is a follow-up issue. This document covers the declaration,
provider projection, install layout, the ACP driver and the isolation facts
measured so far.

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
fed through the normal session log/screen path.

Deliberately not supported by the ACP surface, and rejected or omitted with a
reason rather than emulated: session fork, `session/load`, transcript replay,
slash commands, plans/terminals, streamed provider deltas, and raw
interactive terminal typing (the ACP driver is not a PTY). Permission asks
are answered `cancelled` unless a caller sets an allow policy; the full-access
profile preset projection (a later follow-up) decides whether tools still
need an ask. The `session/resume` capability is used instead of
`session/load` because dsh-acp advertises resume and not load.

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
- the `agent-default-model` row naming `claunch-profile` and the default model
  (plus `reasoningEffort` when projected).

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
  feed. On the development machine the profile install was still in progress
  at the time of writing (`dsh-tui --version` reported the profile as not
  installed), so the `dsh-tui` path has not yet been exercised end to end.
- **`~/.dsh-tui` is machine-wide.** dsh-tui keeps TUI preferences such as
  `model.json`, `effort.json`, `permission`, `settings.json`, `resume.txt`,
  `last-used.json` and `agent-preset.json` under the OS user home
  (`~/.dsh-tui`), outside `DSH_HOME`. Its `/model` choice outranks the
  profile's provider/model default and is shared by every claunch session and
  direct user run. Isolating or bounding these preferences is still open and
  is tracked in the follow-up issues for `dsh-tui` and model selection.
- **dsh-tui defaults on Windows.** The dsh-tui profile patch sets sandbox
  `danger-full-access` and approval `never` on win32; elsewhere it follows
  `DSH_PERMISSION_MODE` (default `workspace-write`). claunch's full-auto
  projection must set these explicitly rather than rely on the profile
  default.

## Follow-up work

The ACP/TUI session drivers, session log reader (model, context size, effort),
model selection vocabulary, fork refusal and full-auto preset projection are
tracked in the follow-up issues of the original design record. The README
install instructions are recorded with the integration and documentation
issue.
