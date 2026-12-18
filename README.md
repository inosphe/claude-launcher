# claude-launcher

`claude-launcher` (command: `claunch`) runs [Claude Code](https://claude.com/claude-code)
under **multiple isolated profiles**. Each profile owns its own login and
configuration by pointing `CLAUDE_CONFIG_DIR` at a dedicated directory.

Logging in uses `claude setup-token` (a long-lived OAuth token) instead of the
interactive `/login` flow, so each profile keeps its own credentials.

**Contents:** [Install](#install) · [Quick start](#quick-start) ·
[Commands](#commands) · [Login & tokens](#login--tokens) ·
[Seeding](#seeding-skip-onboarding) ·
[Env vars](#per-profile-environment-variables) ·
[Inheritance](#inheritance-parent-profiles) ·
[Providers](#api-providers-third-party-backends) ·
[Migrate](#migrating-skills--mcp-servers) ·
[Config file](#configuration-source-of-truth) · [Usage](#usage-reporting) ·
[Sessions](#managed-sessions-tmux-style-daemon) · [Web UI & API](#web-ui--http-api) ·
[Test worker pool](#test-worker-pool) ·
[Workflows](#cflow-declarative-agent-workflows) ·
[How it works](#how-it-works) · [Configuration](#configuration)

## Why

By default Claude Code keeps credentials and settings under a single config
directory. If you switch between accounts (personal vs. work, or multiple Max
subscriptions), they collide. `claunch` gives every profile its own
`CLAUDE_CONFIG_DIR`, so tokens and settings never mix.

## Install

```bash
uv tool install --python 3.14 claude-launcher
# or, from a local checkout:
uv tool install --python 3.14 .
```

This puts `claunch` on your PATH. The `claude` CLI must already be installed.

The daemon runs on CPython 3.14 (the regular build, with the GIL; not the
free-threaded `3.14t`). Keep `--python 3.14` on every install command:
`uv tool install` does not read the repository's `.python-version`, and without
the flag uv takes whichever interpreter it finds first, so a reinstall can move
the daemon to another Python version. With the flag, uv records `python = "3.14"`
in the tool's receipt and `uv tool upgrade` keeps it. `.python-version` pins the
same version for `uv run` / `uv sync` in a checkout (tests, the shim below).
`requires-python` in `pyproject.toml` is `>=3.14`, so `uv sync` resolves only for
the interpreter range the daemon runs on. An existing
`.venv` made with another version keeps working under `uv run --no-sync` (uv
prints a warning); `uv sync --extra test` rebuilds it on 3.14.

### Free-threaded 3.14t (experimental, claunch-d18v8)

The code runs on `3.14t`: the daemon, CLI and the targeted test modules pass
there, and background threads no longer delay the event loop (8 threads
ranking and scanning an index: loop lag p99 132 ms on 3.14, 0.6 ms on 3.14t,
one measurement on a loaded development machine, 2026-10-23; no script is kept in the
repository). The blocker is `zvec`: PyPI has no `cp314t` wheel and no
sdist for 0.7 or 0.8, so `uv sync` cannot resolve it for `3.14t`. It builds
from source in about 9 minutes on that machine (cmake, a C++ toolchain, network for the
submodules):

```bash
uv venv --python 3.14t .venv-ft
uv pip install -p .venv-ft/bin/python "zvec @ git+https://github.com/alibaba/zvec" pyyaml "aiohttp>=3.10,<4" pyte truststore
uv pip install -p .venv-ft/bin/python --no-deps -e .
PYTHON_GIL=0 .venv-ft/bin/python -m claude_launcher.daemon
```

To install the CLI and daemon as a separate `claunch-nogil` command instead,
run `tools/install_freethreaded.sh` (Linux, WSL, macOS) or
`tools\install_freethreaded.ps1` (Windows). The script builds a `zvec` wheel
from source once and caches it, installs this checkout editable on `3.14t` with
`uv tool install` with `--editable ".[p2p]"`, `--reinstall` and `--overrides` pointing at the wheel, and
writes a `claunch-nogil` wrapper that sets `PYTHON_GIL=0`. The tool environment
lives under `~/.local/share/claunch-nogil` (`%LOCALAPPDATA%\claunch-nogil` on
Windows), so the regular `claunch` tool is not replaced. `pyproject.toml` is not
changed: its `zvec>=0.7,<0.8` cap conflicts with the `0.8.x` source build, which
the override replaces. `aiortc` has no `cp314t` wheels, so the optional `p2p`
extra needs the `libsrtp2` headers and compiles them from source: on Linux
`libsrtp2-dev`, `libssl-dev` and `pkg-config`, on macOS `brew install srtp openssl pkg-config`
(plus the Xcode Command Line Tools for the `zvec` build), on Windows the vcpkg port
`libsrtp[openssl]` (`vcpkg install libsrtp[openssl]:x64-windows`, run from inside
the cloned `vcpkg` directory after putting it on `PATH` —
`$env:PATH = "<vcpkg root>;$env:PATH"` — or as `.\vcpkg install ...`, which needs
no `PATH` change). vcpkg has no winget package: install it by cloning
[the repository and running `bootstrap-vcpkg.bat`](https://learn.microsoft.com/en-us/vcpkg/get_started/overview);
bootstrapping does not add it to `PATH`.
`-VcpkgRoot <path>` (or `CLAUNCH_FT_VCPKG_ROOT`) says where that tree is; the
script then puts its `lib` and `include` directories on `LIB` and `INCLUDE`
itself, so neither has to be exported by hand. The script checks for them
before the `zvec` build and,
when they are missing, prints the install commands and asks whether to finish
without that feature or stop. A non-interactive run stops (exit code 1) unless
told which way: `--no-p2p` finishes without it and skips the check,
`--require-p2p` always stops when it cannot be built (Windows: `-NoP2p`,
`-RequireP2p`). The closing summary states whether the feature is in. The
script does not restart the daemon: both commands share
`~/.claude-launcher` and port 8378, so run `claunch-nogil daemon restart` to
move the daemon to `3.14t` and `claunch daemon restart` to move it back. The
`.ps1` script has not been run to completion: the Windows install path (the
MSVC toolchain and the `zvec` build) was written without access to a Windows
machine. Its p2p decision branches have been exercised on Linux under `pwsh`,
with `LOCALAPPDATA` unset — the script falls back to
`[Environment]::GetFolderPath('LocalApplicationData')` for its default paths
instead of throwing, so those branches are reachable off Windows
(claunch-fsn9f.1).

`zvec`'s extension does not declare that it runs without the GIL, so importing
it turns the GIL back on for the whole process unless `PYTHON_GIL=0` is set.
The daemon logs a warning at start when that happened. Without `PYTHON_GIL=0`
a `3.14t` daemon behaves like the regular build. The supported install above
stays `--python 3.14`.

Optional: `uv tool install --python 3.14 ".[p2p]"` adds aiortc (about 88 MB). With it, a web
page reached through the relay tunnel moves its control socket onto a WebRTC
DataChannel straight to the daemon host when one can be negotiated, and stays
on the relay when not. Without it nothing changes. `daemon.p2p_enabled: false`
turns it off; `p2p_stun`, `p2p_probe_stun` and `p2p_predict` are the other keys.

### Development / live patching

Install editable so the tool imports straight from this repo instead of a copy:

```bash
uv tool install --force --python 3.14 --editable .
```

Or skip uv's tool venv entirely and put a shim on PATH that runs the launcher
from this checkout (Windows):

```powershell
pwsh -File stubs\install-shim.ps1
```

That renders [`stubs/claunch.bat`](stubs/claunch.bat) into `~\.local\bin\claunch.bat`
with this repo's path baked in, so every `claunch ...` becomes
`uv run --project <repo> claunch ...`. Nothing is copied and there is no second
environment to keep in sync — handy when an editable tool install has drifted or
broken. Useful flags:

| Flag | Effect |
| --- | --- |
| `-BinDir <dir>`     | Install somewhere other than `~\.local\bin` (or set `CLAUNCH_BIN_DIR`). |
| `-NoSync`           | Bake `--no-sync` in for a faster start; run `uv sync` yourself when deps change. |
| `-AddToPath`        | Append the bin directory to the persisted user PATH. |
| `-Force`            | Overwrite a foreign `claunch.bat`, and delete a `claunch.exe` that would shadow it. |
| `-Uninstall`        | Remove the shim. |

Set `CLAUNCH_PROJECT` in your environment to point the installed shim at a
different checkout without reinstalling.

Either way, source edits take effect on the **next** `claunch` invocation — no reinstall.
Because nothing is copied into uv's tool venv, the source files are never locked,
so you can patch the launcher **while a `claunch run` session is active**. The
running session keeps the code it started with (Python loads modules into memory
at launch); the patch applies to the next command you run. The `claude`
subprocess is independent of the launcher, so editing launcher code never
disturbs a live session.

## Quick start

```bash
claunch create work     # create a profile (seeds your global config)
claunch login work      # log in via `claude setup-token`
claunch run work        # launch Claude Code as that profile
claunch validate work   # confirm the login works (claude -p heartbeat)
claunch usage work      # show this profile's subscription usage

# One profile can run several harnesses. They share one set-token secret but
# keep harness-owned config/auth homes separate:
claunch set-token work
claunch run work:pi                      # token -> ANTHROPIC_API_KEY; selected
                                         # custom provider -> Pi model adapter
claunch login work:kimi                  # Kimi harness OAuth, token ignored
claunch run work:kimi
claunch run work:claude                  # explicit Claude selector
# DeepSeek Harness (install first; see "DeepSeek Harness" under API providers):
# npm install -g @deepseek-ai/dsh @deepseek-harness-tui/dsh-tui
claunch run work:dsh-acp                 # dsh over ACP (stdio JSON-RPC)
claunch run work:dsh-tui                 # dsh-tui terminal UI
```

## Commands

| Command | Description |
| ------- | ----------- |
| `create <name>`        | Create a profile (`--harness`, `--parent` to inherit). Claude profiles seed/apply Claude config; other harnesses start clean. |
| `set-harness <name> [h]` | Show or pin the profile's harness; `--clear` inherits from its parent/default. |
| `login <name[:harness]>` | Run the selected OAuth harness's login flow (Claude setup-token, Codex/Kimi/Cursor login). |
| `run <name[:harness]> [args...]` | Launch the profile default or an explicit harness. `--borrow BASE_PROFILE` works for Claude and declared API-key harnesses; `--null`, `--provider`, `--add-prompt` and `--keep-reg-exe` are Claude-only. Under WSL claude starts with Windows `reg.exe` hidden, like daemon sessions (`daemon.wsl_hide_reg_exe`); `--keep-reg-exe` skips that for one run (e.g. to use `sudo`). Other args pass through untouched. |
| `env <name> [...]`     | View/edit the profile's env vars (`--effective` for merged). |
| `parent <name> [p]`    | Show, set, or `--clear` a profile's parent. |
| `template [--init]`    | Show the profile template (the layer under every profile) or write its bootstrap file. |
| `migrate <name> [src]` | Copy skills/MCP servers from a global or local path. |
| `plugin [list\|install\|uninstall\|marketplace]` | Declare [plugins and marketplaces](#plugins--shared-settings-every-profile) for every profile, and install them. |
| `shared [KEY=VALUE ...]` | Show the `settings.json` keys every profile carries (`--unset KEY`). A dotted `KEY` writes inside a nested object, e.g. `shared permissions.defaultMode=auto` — the value claunch ships as a default. |
| `apply [name]`         | Converge profiles onto the shared declaration (`--dry-run`, `--check`). |
| `fastsh install\|uninstall\|status [--profile NAME]` | Register or remove the [fastsh](#fastsh-mcp-shell-runner) MCP shell runner, its `Bash\|PowerShell` hook, allow rule and rules file in a Claude profile (default: this shell's profile; `--binary`, `--no-hooks`, `--dry-run`). |
| `data-apply measure\|propose\|run <def>` | Apply changes to real sqlite data by the standard procedure: measure on a copy, one 적용/보류 card, backup + integrity_check, per-step compare, stop and restore on a mismatch, result comment (see [docs/apply-run.md](docs/apply-run.md)). |
| `prune [--dry-run]`    | Delete local profile dirs not declared in `~/.claude-launcher/.claunch.yaml`. |
| `sync [--mode ...]`    | Reconcile `~/.claude-launcher/.claunch.yaml` with the sync server (`merge`/`up`/`down`). |
| `search <query> [--kind beads\|sessions\|unified]` | Rank the repository board or the daemon's sessions by meaning, or both corpora with `unified` (`all` was that corpus's name before the rename and is refused now; needs the `rag:` block; see [docs/rag-search.md](docs/rag-search.md)). |
| `rag status\|reindex`  | The semantic-search index: configuration, coverage, and a sync. |
| `validate [name[:harness]]` | Run the selected harness's declared non-interactive heartbeat (all bare profile defaults if no name). |
| `usage <name[:harness]>` | Query Claude, Codex, or managed Kimi subscription usage (`--json` for the raw response). |
| `set-provider [p] <provider>` | Pin a provider globally or per profile (`--clear` to inherit). |
| `providers`            | List API providers from the config file and the active one. |
| `routing [set\|clear\|stop]` | Show or change [request-body routing](#pinning-the-upstream-provider-openrouter-routing) (e.g. pin OpenRouter to CoreWeave). |
| `set-token <name> [t]` | Store the profile's launcher token. The harness declaration chooses its destination env; OAuth harnesses ignore it. `--clear` deletes it (and any key pool); on a pooled profile this replaces the selected key (`--key ID` for another). |
| `keys list\|add\|remove\|strategy\|roll\|select <name>` | Register several tokens on one profile and choose one per launch (see [several keys per profile](#several-keys-per-profile)). |
| `get-token <name>`     | Print the profile's OAuth token (resolves inheritance; `--own`). |
| `list`                 | List profiles and each login's state (alias: `ls`). |
| `path <name[:harness]>` | Print the profile root, or the explicit harness's namespaced home. |
| `remove <name>`        | Delete a profile and its tokens (aliases: `delete`, `rm`). |

Plus the **[managed-session commands](#managed-sessions-tmux-style-daemon)** —
`new-session`, `attach`, `sessions`, `send-keys`, `capture-pane`, `wait-for`,
`kill-session`, `resize`, `daemon ...`, `web` — which run harnesses in
daemon-owned PTYs instead of the current terminal, the
**[mesh commands](#mesh-session-to-session-messaging)** (`claunch mesh ...`)
for session-to-session (and cross-machine) agent messaging, and the
**[cflow commands](#cflow-declarative-agent-workflows)** (`claunch cflow ...`)
for declarative agent workflows with human — and delegated — approvals.

### Passing arguments to claude

Anything after the profile name on `run` is forwarded to `claude` as-is — no `--`
separator needed:

```bash
claunch run work --resume
claunch run work --teammate-mode
claunch run work -p "summarize this repo" --model opus
```

Use a leading `--` only if an argument would otherwise be read by `claunch`
itself (e.g. `claunch run work -- --help` to show claude's help).

### Appending context to the system prompt

`--add-prompt` opens your editor (`$VISUAL`/`$EDITOR`, or Notepad/vi) so you can
type multi-line context for a single run. What you save is forwarded to
`claude --append-system-prompt`, so it is **appended** to Claude Code's built-in
system prompt (it does not replace it, and it is separate from `CLAUDE.md`):

```bash
claunch run work --add-prompt
claunch run work --add-prompt --resume   # other args still pass through
```

Everything from the `# ---- >8 ----` scissors line down in the editor is
ignored, so Markdown `#` headings in your text are preserved. Save an empty body
to launch without adding anything. To forward a literal `--add-prompt` to
claude, put it after `--`.

### Borrowing another profile's token

Run a profile selector but authenticate with **another base profile's** shared
credential, just for that run. The running selector still owns the harness,
config dir, env and skills; the lender never selects the program:

```bash
claunch run company:claude --borrow company2
claunch run company:pi --borrow company2
```

`--borrow` always takes a bare name. `--borrow company2:claude` is rejected:
the harness belongs to the running selector and all variants of `company2`
share the one credential. For Claude, the lender's
**[provider](#api-providers-third-party-backends)** comes with its token, so a
Kimi/other backend brings its base URL, model ids and auth. For an `auth:
api-key` harness such as Pi, only the lender's launcher token crosses the
boundary and the packaged `token_env` decides its destination. Lender env,
storage and harness do not cross. OAuth harnesses (Codex, Kimi and Cursor)
cannot borrow: select `company2:HARNESS` to use that profile's namespaced OAuth
home instead.

The **model ids come from the lender too**, role for role. A borrow runs on
the lender's backend, so the tier each Claude alias reaches is the one that
profile's `models:` declares — with the lender `glm-flash` owning `small` and
`ds4` owning `large`, `--borrow glm-flash` sends `haiku` to the lender's small
model and `opus` to its large one, never the running profile's ids. This holds
inside one provider as well: the running profile's own model pins describe
*its* tiers, and a borrow is the lender's launch. Everything else the lender
holds stays behind — its `env`, its skills, its config dir — and everything
else the running profile pins (context window, compaction, effort) stays the
running profile's, because a borrow changes whose credential is spent, not how
much room the session keeps.

The direct `run` form persists nothing. A missing or expired lender credential
is reported by the shared borrow validation; managed sessions expose the same
live verdict under **Borrowed auth** in the Web detail pane, so deleting a token
after creation turns the next poll into a warning without exposing its value.
To forward a literal `--borrow` to a harness, put it after `--`.

`--null` launches with **no OAuth token at all**: the profile's stored token is
not injected, and any `CLAUDE_CODE_OAUTH_TOKEN` inherited from the shell or set
in profile env is cleared, so claude starts unauthenticated (e.g. to `/login`
fresh):

```bash
claunch run company --null
```

Both flags exist on **managed sessions** too: `claunch new-session --borrow
NAME` / `--null` (and `claunch spawn`, under the [spawn
policy](#agents-that-build-their-own-team-spawn--hierarchy--member-graph)). There the choice
is part of the session's *definition*, so it holds across daemon restarts and
`respawn` — and the token is looked up fresh at every relaunch, so a restore
borrows what the lender holds *then*, not a copy from creation day. And
because it is the definition's, it can be changed later: `claunch reborrow
S NAME` stops the session and relaunches it on another profile's token
— same name, same conversation, same directory. Claude offers three answers:
borrow, `--none` (its own token again), or `--null` (no token). API-key
harnesses offer borrow or their own token; OAuth harnesses offer neither.

The Web detail pane's **Restart settings** changes two answers in that one
stop: whose token, and which model the session starts on. They are one form
because they are one relaunch — two restarts for one decision would reopen
the conversation twice.

Neither the **profile** nor the **harness** is a restart setting. A
conversation is filed under the profile's `CLAUDE_CONFIG_DIR`, so a restart
that moved the profile would not find the transcript it pins and would come
back on a fresh conversation (claunch-credy); the harness is refused for the
same reason — a conversation belongs to the program that wrote it. The panel
draws no profile row, and `POST /api/sessions/<name>/reborrow` refuses a body
carrying `profile` or `harness` as a 400 before anything is stopped. A model
or auth change keeps the profile, so it keeps the conversation.

### Running in a git worktree

Two agents in the **same checkout** is the failure mode this exists for: they
edit each other's files mid-edit, one's build races the other's, and a branch
switch by either silently rewrites what the other is looking at. A git
worktree is the cheap fix — a second checkout of the same repository on its
own branch, sharing one object store.

So `run` and `new-session` ask, at the one moment the answer is free:

```
$ claunch run work
create a git worktree for this launch, so it does not share claude-launcher
with other agents? [y/N]: y
worktree name [w4-p4-20260818-173005]:
created worktree 'w4-p4-20260818-173005' on branch 'w4-p4-20260818-173005':
  F:\works\claude-launcher\.claude\worktrees\w4-p4-20260818-173005
```

The suggested name is **the Herdr pane you are in plus the time**, so it is
unique per pane per second and `git worktree list` afterwards says which pane
made which checkout, and when. Outside Herdr the
managed session's name is used instead, and outside both, `wt`.

Answer ahead of time — or from a script — with either flag:

```bash
claunch run work --worktree=review      # name it yourself
claunch run work --worktree             # name it after this pane and the time
claunch run work --no-worktree          # this checkout, and do not ask
claunch new-session --profile work --worktree=review -a
```

Naming the **same worktree twice** returns to it, branch and uncommitted work
intact — `--worktree=review` is a place you go back to, not a new checkout
each time. An existing *branch* of that name is checked out rather than recut.
Launching from *inside* a worktree makes the next one a **sibling**, not a
nested checkout inside the one an agent is editing.

Worktrees are created under `<repo>/.claude/worktrees/<name>` — beside the
ones Claude Code makes itself, so one `git worktree list` shows every checkout
an agent is working in, whoever made it. Point them elsewhere with
`CLAUNCH_WORKTREE_DIR` (absolute, or relative to the repository root).

**A resume decides the directory by itself.** Claude Code keeps transcripts
**per working directory**, so a conversation resumed in a checkout that has
never been worked in resolves to nothing — bare `--resume` opens an empty
picker, and `--resume <uuid>` finds no such conversation. So a launch carrying
`--resume`, `--continue`, `-r`, `-c` or `--session-id` is not asked the
question at all: `claunch run nc --resume` means *carry on where I was*, and
where it was is this directory.

Pairing one with a **new** worktree is refused rather than silently obeyed:

```bash
claunch run nc --resume                       # stays put, no question
claunch run nc --worktree=fresh --resume      # error: nothing there to resume
claunch run nc --worktree=review --resume     # fine — that checkout has a history
```

The last one is the useful case, and the reason this is a rule about *new*
worktrees only: go back to a checkout you worked in before and carry on the
conversation you had there.

**Who gets asked.** Only a human at an interactive terminal. A managed session
runs on a PTY, so an agent's stdin passes every `isatty()` test there is — a
prompt printed into one is not answered, it hangs the launch. `$CLAUNCH_SESSION`
is what tells them apart, so an agent, the daemon, the web UI, a restore after
a restart and any script all skip the question and stay put unless a flag says
otherwise. `claunch spawn` never asks at all: a **child inherits its parent's
directory**, so it is already in whatever worktree the parent was launched
into.

**Herdr pane labels.** When the pane a launch runs in is a Herdr pane, it is
relabelled with *who is running there, on what, and where* — session · branch
· directory:

| Launch | Pane label |
| ------ | ---------- |
| `claunch run nc` (main checkout) | `nc · master · F:\works\claude-launcher` |
| `claunch run nc --worktree=review` | `nc · review · F:\works\claude-launcher\.claude\worktrees\review` |
| `claunch attach api` (worktree `review`, since switched to `other`) | `api · other · …\worktrees\review` |
| `claunch new-session -s api --worktree=review -a` | `api · review · …\worktrees\review` |

`run` uses the profile, which is its nearest thing to a session name; a
session uses its own. The branch and the directory are read from wherever the
launch actually lands, so they are the same three facts whether the checkout
was cut a moment ago, entered from an earlier run, or never a worktree at all
— and the directory is what separates two checkouts of one branch, which is
the case a fleet runs into first. `$HOME` is written as `~`, and a label that
would run past 120 characters loses *leading* path segments: the tail is the
half that tells two worktrees of a repository apart.

The label is tied to **occupancy, not creation**: it is set while this pane
really is the agent's terminal, and cleared when that ends — when claude
exits, or when you detach. A `new-session` *without* `-a` leaves the pane
alone entirely: that session runs in the daemon's PTY, not here, and a label
for an agent that is somewhere else (or has since exited) is worse than no
label, because it still reads as true.

None of this is required. Outside Herdr every call is a silent no-op, and a
failed one never touches the launch.

A worktree that was *asked for* and could not be made fails the launch rather
than quietly falling back to the shared checkout — that fallback is the exact
collision the flag was used to avoid.

#### A repository's own create command (copy-on-write checkouts)

`git worktree add` checks out tracked files only. For a repository whose
working tree is mostly untracked build output — an Unreal project's
`Intermediate/`, `DerivedDataCache/`, `Binaries/` — that is a checkout that
needs hours of rebuilding before an agent can compile in it. A repository can
name its own command for making checkouts instead, in
`.claunch/worktree.yaml`:

```yaml
create:
  command: [pwsh, -NoProfile, -File, tools/cow-worktree.ps1]  # argv, run from the repo root
  timeout: 1800   # seconds (default 1800)
  cow: true       # the command block-clones (ReFS); used to say so up front
```

The command is run only for a **new** checkout (a reused one is entered as
it is) and receives the request in its environment: `CLAUNCH_WT_ROOT` (the
main checkout), `CLAUNCH_WT_PATH` (where the checkout must be),
`CLAUNCH_WT_BRANCH`, `CLAUNCH_WT_NEW_BRANCH` (`1` to cut that branch, `0` to
check out the existing one) and `CLAUNCH_WT_START` (where a new branch starts;
empty for HEAD). It must leave a registered worktree of the repository at
`CLAUNCH_WT_PATH`: a non-zero exit, a timeout, or a zero exit with no worktree
there fails the launch with the command's last lines of output. A config that
cannot be read also fails it — a repository that asked for its own command
never silently gets a bare checkout.

**Whether a new checkout will be copy-on-write is decided before it is made,
and shown.** The daemon reads the config and the volume the worktrees
directory is on, and every place that offers "new worktree" says which of
these it will be:

| Mode | Shown as | When |
| ---- | -------- | ---- |
| `cow` | copy-on-write | `cow: true` and the worktrees directory is on ReFS, on the repository's volume |
| `cow-unavailable` | full copy (warning) | `cow: true`, but the volume is not ReFS or is a different volume: the hook will copy every file |
| `hook` | create hook | a create command without `cow: true` |
| `git` | git worktree add | no create command |
| `invalid` | config error | `.claunch/worktree.yaml` cannot be read; creating fails until it is fixed |

It appears in the web form's Worktree step under *new worktree*, in the
wizard's *new worktree* rows, before the interactive `claunch run` question,
and in the launch line (`created worktree 'x' on branch 'x' [copy-on-write]`).
`GET /api/git` carries it as `create`. Each checkout claunch makes is stamped
with how it was made (`claunch-create.json` in the checkout's git admin
directory, so the tree stays clean), and the Worktrees page shows that on
every card — a checkout made before the stamp existed, or not by claunch,
reads *생성 방식 기록 없음* rather than being guessed — together with each
repository's mode for the next checkout. The volume probe is Windows-only;
elsewhere the filesystem reads as unknown and a `cow: true` hook is reported
as `cow-unavailable`.

#### Cleaning up finished worktrees (`claunch worktree`)

Nothing takes a checkout away when its session ends: it keeps its branch and
whatever was left in it, and the list grows. By 2026-10-22 that list was 442
`git worktree list` lines — 308 of them under the per-session scratch trees,
about 600k inodes by sample. The web UI's Worktrees page can clear the ones it
lists, but it lists only the repositories the fleet has touched, and most of
those 308 belong to repositories no live session stands in.

`claunch worktree` is the same reading from a shell, over every root, and a
selection rule severe enough to be run unattended:

```bash
claunch worktree list                    # every launcher worktree, and its size
claunch worktree list --repo . --no-size # one repository, without the file walk
claunch worktree prune                   # the plan: what would go, what is kept, and why
claunch worktree prune --older-than 30   # a wider horizon than the default week
claunch worktree prune --force           # remove what the plan listed
```

`list` prints one row per checkout — state (`active` / `orphaned` /
`unlinked`), name, branch (with `*merged*` when the trunk already has it), the
sessions standing in it with their lifecycle partition, when it was made, and
the file count and size. Branches are never shown as removable: removing a
checkout keeps the branch, because a branch is history and whether it can go is
a separate decision. `--json` dumps the rows for a script.

`prune` removes a checkout only when **all four** hold:

| Condition | Kept when |
| --------- | --------- |
| no session that can come back | a joined session is `running`, `hold`, `delayed` or `paused` — the four that read as Running on both surfaces, since a held session is asleep and a message wakes it into the same directory. `archived`, `killed` and `failed` are gone for good; a checkout with no session record has nobody to come back |
| clean tree | `git status` reports a modified or untracked file, or cannot be read |
| reachable commit | it stands detached on a commit no branch and no `refs/claunch/preview/*` names — removing it would lose that commit |
| old enough | its directory's mtime is younger than `--older-than` days (default 7). The mtime, not the creation stamp: a checkout made long ago and written to today is not old |

**The default is a plan.** Without `--force` the command prints what it would
remove and why each other checkout is kept, and removes nothing — so it can be
run first, read, and then run again with `--force`. `--force` here means
"remove for real", the way git uses it; it does **not** discard changes. A
dirty checkout is reported and kept, and has to be handled by hand.

Removal goes through the page's own verb (`daemon/worktree_inventory.remove`),
so both surfaces behave the same: links inside the checkout are unlinked
first and never followed, the branch stays, and a checkout with a directory
that is already gone has its registration cleared with `git worktree prune`.
The web page's delete still lists only the repositories the fleet has touched;
the CLI covers the scratch trees as well.

Exit codes follow `claunch window`: `0` the plan was made (or the removals
ran), `1` something was refused or failed, `2` the session state could not be
read — no daemon, or one that could not answer the session read — in which case
nothing was planned at all, since whether a session can come back is the
daemon's answer. `2` is not "declined": a script that acts on `1` must not act
on `2`.

## Login & tokens

`claude setup-token` runs an interactive flow (it renders a full-screen TUI), so
`claunch login` hands the terminal straight to it — no output is intercepted.
When it finishes, the login is stored inside the profile's `CLAUDE_CONFIG_DIR`,
and `claunch run` uses it automatically.

`setup-token` is meant for non-interactive use via the `CLAUDE_CODE_OAUTH_TOKEN`
environment variable. If a run prints a token instead of persisting a login,
store it once and `claunch run` will inject it for you:

```bash
claunch set-token work sk-ant-oat01-...   # or omit the value to paste via stdin
```

The token is saved at `<profile>/.launcher-token` (`0600`) and exported as
`CLAUDE_CODE_OAUTH_TOKEN` on `claunch run`.

### Several keys per profile

A profile can hold more than one token and pick one for each launch. The
chosen key is written into `.launcher-token` before the launch, so everything
that already reads that file — `get-token`, inheritance from a parent
profile, borrow checks, the dashboard — keeps seeing exactly one effective
token.

```bash
claunch keys add work sk-ant-oat01-aaa --label home    # the first add adopts
claunch keys add work sk-ant-oat01-bbb --label office  # the current set-token value
claunch keys list work
claunch keys strategy work rotation                    # rotation (default)
claunch keys strategy work manual 2                    # this key, every launch
claunch keys strategy work random && claunch keys roll work   # draw, re-draw
claunch keys select work                               # what the next launch picks
```

The dashboard's New session / Spawn child form shows the same answers for the
profile picked in its **Runs as** section: what that account's usage reads
(the same windows as `claunch usage`), every key of the pool with its own
usage, which key the next launch takes, and the strategy — editable there,
since it decides the pick for every launch of that profile. The key the next
launch takes is named for every strategy, and the form's controls change it in
place: `roll` draws again for `random`, and each key's `use` button switches
the profile to `manual` with that key **and** pins the session the form is
about to create to it (the same pin the rail's key modal sets on an existing
session — `SessionDef.key_id`, written into the token file on every launch,
restores included).

Strategies:

| Strategy | What it picks |
| -------- | ------------- |
| `rotation` | Keys in file order, one per launch, wrapping at the end. The default. |
| `usage-min` | The key whose own subscription usage is lowest. |
| `usage-max` | The key whose own subscription usage is highest. |
| `random` | The key last drawn; the launch takes it, then the next draw is stored. `claunch keys roll` (or the form's `roll`) re-draws. |
| `manual` | The key you name: `claunch keys strategy work manual <id-or-index>`. |

`random` and `manual` store their key in the pool (`pick`), which is what lets
`claunch keys select` and the form name the next launch's key before it runs.
Without a stored draw (`random` on a pool written by an older claunch) the next
launch draws and stores one, and the form says so instead of naming a key. A
stored `manual` key that is later removed (`claunch keys remove`) makes the
next launch fall back to `rotation` and report that in `claunch keys select`.

`usage-min`/`usage-max` read each key's own usage, so they only work where the
launcher token *is* the account credential (a Claude provider key, a Kimi
provider key, a Fireworks key, an OpenCode Go key, a Command Code key). A
harness whose usage belongs to its own login (`codex`, the `kimi` CLI) has nothing to compare per
key: the strategy falls back to `rotation` for that launch and says so in
`claunch keys select`, naming the reason from one table
(`usage.LOGIN_SCOPED_READERS`; a reader with no per-key path at all is reported
as such rather than as a login). The keys of one pool need not report the
same windows -- a Command Code pool can hold a Provider-plan key (monthly only)
beside a key with 5-hour and weekly limits. A tie on the peak is broken window
by window on the 5-hour / week / month ladder, a window a key does not report
counting as 0. Each `usage-*` launch reads every key's
usage, so expect one usage request per key (and for Claude setup-tokens, one
minimal API call per key) at launch time.

Storage: the pool is `<profile>/.launcher-keys.json` (`0600`); `.launcher-token`
stays the effective token. `claunch keys add` on a profile that still has a
single `set-token` value starts the pool with that value as its first key, so
nothing is lost. `claunch set-token NAME --clear` removes the pool with the
token, and `claunch set-token NAME <value>` on a pooled profile replaces the
selected key (`--key <id>` replaces another one and leaves the effective token
alone). A child profile that holds no token of its own rotates its nearest
ancestor's pool — the one whose token its launch injects; a child that holds
its own token keeps it and rotates nothing. `claunch keys list` on such a child
shows that pool and names its owner (`pool: profile 'base' (inherited …)`)
instead of claiming the child has none, because that is the pool every launch
of the child advances. `claunch keys strategy` on the child reports that pool's
strategy for the same reason, and names the owner on a second line — and
`claunch keys strategy <child> <strategy>` *sets* that same pool, naming the
owner in its output, because that is the strategy the child's next launch
obeys. Where the chain holds a single stored token and no pool yet, both forms
answer about the same place: the display says that setting a strategy there
adopts that token into a pool, and the set is what creates it. A profile that
authenticates only through a `/login` `.credentials.json` has nothing to adopt
(a pool starts from the launcher token file), so there the display gives the
set's own advice — `claunch keys add <profile>` — instead of promising a pool.
A profile that holds no key anywhere in its chain is refused with the same
advice as before.

Two keys in one pool never hold the same token: `claunch keys add` and
`claunch set-token` (which replaces a key) both refuse a duplicate, so a
rotation cannot spend one account twice. `.launcher-token` is derived state —
every launch rewrites it with the key it selected, so a token file that was
deleted (or that names a key the pool no longer holds) is repaired by the
profile's next launch. `claunch keys list` reports that state
(`.launcher-token names no key of this pool …`) rather than repairing it, since
listing must not consume a rotation.

Writes to the pool are serialised by `<pool>.lock`, and that file stays behind
when the pool is removed (`keys remove` of the last key, `set-token --clear`).
The removal takes the same lock as the writes, so a launch or an `add` that was
already running cannot save the pool back after it is gone. The lock file is an
empty `0600` file that holds no state: deleting it would let a writer
that is already waiting for the lock keep the old file while the next writer
locks a new one. Nothing reads it as "there is a pool" — `load()` and the
inheritance chain ask for `.launcher-keys.json` itself. A profile that holds
neither a pool nor a token gets no lock file either: `set-token --clear` there
deletes nothing, so it skips the lock rather than leaving an empty file in a
config directory that never had a key (`claunch-wllke.1.2.1.1.1`).

#### Pinning one session to one key

The pool's strategy decides for a launch. A **session** can instead be pinned
to one key of that pool, from the dashboard: the session rail row carries a
`🔑 <label>` chip when (and only when) its profile holds a pool, and clicking
it opens a modal listing the keys, masked, with the one in use marked. Picking
another key restarts that session on it — the same name, the same
conversation (`--resume`), the harness relaunched on the new key.

The modal states three separate facts, and the rows carry them apart: the key
this session's process was given (`launched_key`, recorded at launch — the
profile's token file cannot answer it, because every launch of the pool writes
that file), the pin (`key_id`), and the key the pool's next launch will take
(the same peek the create form shows: the cursor's next key for `rotation`, the
reading-based answer for `usage-min`/`usage-max`, the stored draw for `random`
and the named key for `manual`). Above the list, the pool's own **Strategy**
select writes `POST /api/profiles/<pool>/keys/strategy` as it changes, so the
next launch's key can be chosen from here rather than only from the create
form; under `manual` the key marked in the list is the one it names, and
`random` carries a **roll** button (`POST …/keys/roll`) that re-draws.

The pin is part of the session's definition (`key_id`), so it holds across
daemon restarts and every later restore writes that key into the profile's
token file rather than taking the pool's next one; pinning one session does
not consume another session's rotation. A pinned session ignores the pool's
strategy, which is what the modal's note says while the pin is set. `No pin`
in the same modal clears it, and the strategy picks from the next launch on.
Keys themselves are still edited only with `claunch keys` — the modal picks a
key and the strategy, it does not add or remove keys.

The two routes behind it, for scripts: `GET /api/profiles/<profile>/keys`
(id, label, masked token, strategy, which is current — never a plaintext
token) and `POST /api/sessions/<session>/key {"key_id": "k-…"}` (or
`{"key_id": null}` to unpin), which answers with the restarted session.

`get-token` prints it back out on stdout — the value alone, so it pipes cleanly:

```bash
claunch get-token work                       # resolves inheritance (own, then a parent's)
claunch get-token work --own                 # only the profile's own token, no inheriting
export CLAUDE_CODE_OAUTH_TOKEN="$(claunch get-token work)"
```

`claunch list` shows each profile's login state — `[logged in]`, `[token
expired]` (a `.credentials.json` past its `expiresAt`), or `[no token]`:

```text
work       [logged in    ]  .../profiles/work
personal   [no token     ]  .../profiles/personal
```

To check that a login actually works (not just that a token exists), run a live
heartbeat:

```bash
claunch validate work    # one profile
claunch validate         # all profiles
```

`validate` runs `claude -p "heartbeat"` for each profile (with its config, env
and token) and reports `OK` with a snippet of the reply, or `FAIL` with the
reason; it exits non-zero if any profile fails. Profiles without a token fail
fast without calling the API. Tune with `--prompt` and `--timeout`.
For a claude-harness profile it also prints `onboarding: done` or
`onboarding: missing`; that line is informational and never fails `validate`.

A profile created without a seed source (or with `--no-seed`) has no
`hasCompletedOnboarding` in its `.claude.json`, so Claude Code opens its
first-run theme/login screens even though `run` injects a working token.
`claunch onboard` sets that one flag and keeps every other key:

```bash
claunch onboard work           # one profile (needs a stored credential)
claunch onboard --all          # every claude-harness profile that has one
claunch onboard work --check   # only report; exit 1 if missing
```

A profile with no credential is refused (log it in first: its first-run
screens are how it gets one). `claunch run` never writes the file; when the
flag is missing on a profile that has a credential it prints a hint naming
`claunch onboard <name>`.

Claude Code also asks a workspace trust question the first time it starts in
a directory. A claunch session's terminal cannot answer that dialog, so the
process exits before the session starts. When the daemon launches a
claude-harness session it checks the profile's `.claude.json`
(`projects[<directory>].hasTrustDialogAccepted`) for the session's working
directory and writes that flag when it is missing, keeping the rest of the
file intact. Fresh worktrees created for a session therefore need no manual
trust confirmation; a `.claude.json` that cannot be parsed is left untouched
and the session starts as before.

## Seeding (skip onboarding)

A profile is a fresh `CLAUDE_CONFIG_DIR`, so Claude Code would replay onboarding /
landing on first run. To avoid that, `claunch create` copies your global config
into the new profile — carrying over the onboarding flags
(`hasCompletedOnboarding` etc.), UI preferences and `settings.json`, while
**stripping** account- and project-specific data (`oauthAccount`, `projects`,
cached API-key responses) so profiles stay isolated. The `settings.json` `env`
block is also stripped — launcher env is owned by `~/.claude-launcher/.claunch.yaml`, and
profiles get their defaults from the [template](#default-template), not from your
global env. Each profile still logs in with its own setup-token.

```bash
claunch create work                 # seed from CLAUDE_CONFIG_DIR or ~/.claude
claunch create work --seed-from DIR # seed from a specific config dir
claunch create work --no-seed       # start fully fresh (onboarding will run)
```

`claunch create` makes the profile directory first and writes its entry into
`~/.claude-launcher/.claunch.yaml` second, so a failure on that write (on Windows a sharing
conflict can refuse the rename: "run the command again") leaves the directory
behind with no entry and no seeded config. Running `create` again then reports
`profile 'work' already exists`. `--reinit` finishes that setup in place:
it registers the directory, seeds only what is missing (a profile that already
ran keeps its own config), and re-applies the shared declaration. It is idempotent, so it is also how you converge an existing
profile after the shared declaration changes.

```bash
claunch create work --reinit        # finish or redo work's setup in place
```

### Installing into the new profile

`claunch create` ends by offering the install the profile needs
(`install the MCP server and skills into 'work'? [Y/n]`). A profile is an
isolated `CLAUDE_CONFIG_DIR`, so a global install never reaches it; answering
yes runs the same install as `claunch install work`.

`claunch create --reinit` asks a different question
(`reinstall the MCP server and skills into 'work', rewriting the files it
manages? [Y/n]`): that path runs over a directory someone may already have
used, and the install rewrites the files it manages.

The question is asked only where a person can answer it. A managed session
(`CLAUNCH_SESSION` set) and a stdin that is not a terminal -- or is not there
at all -- skip it and print the command to run later instead, so a scripted
`create` never blocks on stdin. `--install` and `--no-install` answer it
without a terminal.

```bash
claunch create work --install       # install without asking
claunch create work --no-install    # skip; 'claunch install work' later
```

## Per-profile environment variables

Each profile can set environment variables in its `env` block. They live in the
central config file (`~/.claude-launcher/.claunch.yaml`, the launcher's [source of truth](#configuration-source-of-truth)),
and `claunch run` and the daemon export them into the session's process, so they
take effect immediately and **override** any value inherited from your shell.

This `env` block is the **common env**: it applies to every harness the profile
runs (Claude, Pi, Codex, ...) and is inherited along the
[parent chain](#inheritance-parent-profiles), with a child's key overriding its
parent's. The template's `env` sits under the root of every chain (see
[Default template](#default-template)). For a harness other than Claude, `CLAUDE_CODE_*` and `ANTHROPIC_*`
keys are removed before launch (and, for an API-key harness such as Pi, any
other `*API_KEY` key). A value meant for one harness only goes under
`harness_options.<harness>.env` instead.

```bash
claunch env work                                  # list this profile's env vars
claunch env work CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000   # set one or more
claunch env work --unset FOO BAR                  # remove vars
claunch env work --clear GIT_CONFIG_GLOBAL        # do not use the template's/parent's value
claunch env work --effective                      # template + parent chain + own, merged
```

### Default template

The `template` section of `~/.claude-launcher/.claunch.yaml` is a profile *layer* that applies
**under every profile**. It holds the same fields a profile entry may carry
(`models`, `context_window`, `auto_compact_at`, `reasoning_effort`,
`harness_options`; see [API providers](#api-providers-third-party-backends))
plus the common `env`. At launch it is read as the lowest layer, under the
provider and the [parent chain](#inheritance-parent-profiles):

    template  <  provider  <  root ancestor  <  ...  <  the profile itself

The template is the general default, and a provider describes one backend.
So a field that neither the provider nor any profile in the chain sets takes
the template's value; one the provider sets (a backend's `models`,
`context_window`, its own `auto_compact_at`) wins over the template; and one a
profile or an ancestor sets wins over both. The same order holds for the
common `env` and a provider's env. Maps merge key by key, so a profile's
`harness_options.claude.env` adds to the template's instead of replacing it.
This holds for every profile: existing ones, children created with `--parent`,
and profiles of any harness.

Nothing is copied at `create`: a new profile's entry stays empty, and a change
to the template reaches every profile that does not override the field on the
next launch.

**Clearing a template value.** Write the key with no value (`KEY:`, which is
`null` in YAML). It removes the value that the template and the profile's
ancestors would give; the provider's own values are not affected. It works at
any depth, and only the key named is removed:

```yaml
template:
  auto_compact_at: 400000
  env:
    GIT_CONFIG_GLOBAL: /home/me/.gitconfig-main
  harness_options:
    claude:
      env:
        CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS: "0"
profiles:
  scratch:
    auto_compact_at:                  # no compaction threshold from the template
    env:
      GIT_CONFIG_GLOBAL:              # use ~/.gitconfig
    harness_options:
      claude:
        env:
          CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS:   # this one key only
```

`claunch env <name> --clear KEY` writes such a key into the profile's `env`.
In an `env` map an empty string (`KEY: ""`) is a value: the variable is
exported empty. Only a key with no value clears.

On a brand-new install the `template` section is created from a bootstrap
seed, `<launcher home>/template.yaml`, whose built-in defaults are:

```yaml
template:
  auto_compact_at: 400000
  harness_options:
    claude:
      env:
        CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS: "0"
```

`template.yaml` only *seeds* `~/.claude-launcher/.claunch.yaml` the first time; afterwards the
live `template` block in `~/.claude-launcher/.claunch.yaml` is authoritative (edit it directly, or
run `claunch template --init` to write the bootstrap seed). `claunch template`
shows the live block.

**`auto_compact_at` must fit in `context_window`.** The two values can come
from different layers (a template threshold over a provider's small window),
so the check runs on the merged result, when both are set:

- `claunch run` refuses to launch and prints the reason.
- `claunch daemon start` and `claunch daemon restart` print every profile
  that fails, as `error:` lines, and the daemon starts anyway. The daemon
  logs the same lines when it boots.
- The daemon refuses to create or restore a session on such a profile with
  the same message. The web UI shows it under the profile picker (the profile
  is marked `(config error)` in the list) and as the Create error.

The message names both values and the layer each came from, for example:

    error: profile 'work': auto_compact_at 400000 (from the template) exceeds
    context_window 128000 (from provider 'small'); lower auto_compact_at, or
    write 'auto_compact_at:' with no value on the profile to drop the template's

`claunch migrate-config` converts a `template.env` block only when it holds
backend keys (model pins, `CLAUDE_CODE_AUTO_COMPACT_WINDOW`,
`CLAUDE_CODE_EFFORT_LEVEL`); a block of other keys, such as
`GIT_CONFIG_GLOBAL`, is left as it is.

## Inheritance (parent profiles)

A profile can inherit from a **parent**, so you can build a base profile once and
spin off variants. Children inherit the parent's `harness`, `env` (child keys
win), API-key route and applicable login secret. Every `allowed_harnesses`
constraint in the parent chain also applies; a child list intersects it and
therefore cannot widen it. A local `set-harness` pin wins;
`set-harness --clear` returns to the inherited choice, else the provider's
default harness, else `claude`. `set-harness PROFILE` with no name prints the
effective harness and which of these it came from.

```bash
claunch create company                       # base profile
claunch login company                        # log in once
claunch env company COMPANY_REGION=eu        # base env

claunch create company_work --parent company    # inherits env + login
claunch create company_review --parent company
claunch env company_work CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000   # override

claunch parent company_work          # show parent / chain
claunch env company_work --effective # env actually used (merged)
```

`claunch list` marks children with `[inherited]` and their parent. A profile with
no token of its own resolves to the nearest ancestor that has one, so
`run`/`validate`/`usage` all work on children. (For a shared login, log the
parent in with `setup-token` — those tokens are long-lived.) Cycles and missing
parents are rejected. Use `claunch parent <name> <parent>` to re-parent an
existing profile or `--clear` to detach it. `claunch set-token <name> --clear` deletes a child's own
stored token so it inherits the parent's again (a `/login`-written
`.credentials.json` is left alone).

**What inheritance covers.** `harness`, `env` and applicable auth are resolved live at
launch, so changing them on a parent affects children immediately. **Skills and
MCP servers are *files* in each profile's own config dir**, which Claude Code
reads from a single `CLAUDE_CONFIG_DIR` — they can't be merged live, so they are
*copied*: `create --parent` copies the parent's skills + MCP into the new child,
and `claunch migrate <parent> --recursive` re-copies into the parent and every
descendant when you add more later.

| Inherited live (harness, env, auth) | Copied point-in-time (Claude skills, MCP) |
| --------------------------- | ---------------------------------- |
| change parent → children see it next run | `create --parent` seeds from parent |
| `env --effective` shows the merge | `migrate <parent> --recursive` re-syncs the tree |

## API providers (third-party backends)

A **provider** describes one API backend -- where it is, which models it
serves, how much context they carry -- in a vocabulary no harness owns. At
launch a per-harness *translator* turns that description into the harness's
own words: Claude Code's `ANTHROPIC_*` environment, Codex's `-c key=value`
overrides, Pi's in-process provider registration. Providers are defined and
selected **in the config file** (`~/.claude-launcher/.claunch.yaml`, the launcher's
[source of truth](#configuration-source-of-truth)), which the launcher reads
live at launch. You can edit that file directly, or use `set-provider`
(below), which just records the selection in it.

```yaml
providers:
  claude:
    # Named Anthropic provider; policy metadata is allowed here.
    allowed_harnesses: [claude]
  deepseek:
    service: custom
    allowed_harnesses: [claude, pi]     # optional compatibility/security boundary
    api_key: "sk-..."                   # or leave it out: `claunch set-token` per machine
    endpoints:                          # one URL per *protocol* the backend serves
      anthropic: https://api.deepseek.com/anthropic
      openai:    https://api.deepseek.com
    models:                             # role -> the id the backend accepts, undecorated
      default: deepseek-flash
      small:   deepseek-flash
      large:   deepseek-v4-pro
      # xlarge:   defaults to `large` (Claude's Fable slot; `large` is Opus)
      # subagent: defaults to `small`
    context_window: 1000000
    auto_compact_at: 900000
    reasoning_effort: high             # explicit low, medium, or high
    openai_reasoning_format: deepseek  # request encoding for the Pi adapter
    harness_options:                    # the one harness-keyed place (see below)
      claude:
        model_tag: "[1m]"

provider: deepseek             # use it for every profile by default (optional)

profiles:
  work:
    provider: deepseek         # ...or per profile (overrides the global one)
    models: {default: deepseek-v4-pro}   # same field names, one layer up
    auto_compact_at: 600000
    reasoning_effort: high     # overrides the provider value when present
  personal:
    provider: default          # pin one profile back to plain Anthropic
```

A profile overlays `api_key`, `models`, `context_window`, `auto_compact_at`,
`reasoning_effort` and `harness_options` on its provider (root ancestor first,
the profile itself last); `endpoints` and
`openai_reasoning_format` identify the backend and stay on the provider.
The profile's own `reasoning_effort` can be set from the Profiles page
(`#/settings/profiles`) instead of by hand — same key, same precedence, and
removing it there is the same as deleting the line.

`endpoints.openai` is the OpenAI-compatible API base URL, including any
version path required by the backend (for Fireworks,
`https://api.fireworks.ai/inference/v1`). Pi, profile-based briefings and
Observer share this URL interpretation: Pi receives the base, and direct
calls append `/chat/completions`. A full `/chat/completions` URL is also
accepted and reduced to its base for Pi. Custom paths such as `/api/v2` are
preserved. Query parameters and fragments in `endpoints.openai` are rejected
by Pi, profile-based briefings and Observer before a request is sent; their
clients append resource paths to the base URL. The historical Fireworks
`https://api.fireworks.ai/inference`
value is normalized to `/inference/v1` with a compatibility warning; other
URLs receive no implicit version suffix. `endpoints.anthropic` keeps its
own protocol's base URL convention.
Existing Pi configurations that depended on automatic `/v1` insertion for
other backends should declare that path explicitly in `endpoints.openai`.

**What each harness receives** (`claunch providers` prints the description;
`claunch run PROFILE:HARNESS` prints a `note:` for anything the harness
cannot carry):

| spec field | claude | codex | pi |
|---|---|---|---|
| `api_key` | `ANTHROPIC_AUTH_TOKEN` (below the profile's `set-token`) | not translated yet | `ANTHROPIC_API_KEY` (below `set-token`) |
| `endpoints.anthropic` | `ANTHROPIC_BASE_URL` | -- | -- |
| `endpoints.openai` | -- | not translated yet | the registered provider's API base URL (shared URL interpretation above) |
| `models` | `default` -> `ANTHROPIC_MODEL` + `..._DEFAULT_SONNET_MODEL`, `small` -> `..._DEFAULT_HAIKU_MODEL`, `large` -> `..._DEFAULT_OPUS_MODEL`, `xlarge` -> `..._DEFAULT_FABLE_MODEL`, `subagent` -> `CLAUDE_CODE_SUBAGENT_MODEL` | the session's own `--model` | the registered model list, `default` launched |
| `context_window` | appends `[1m]` to every model id when >= 1,000,000 | `-c model_context_window=N` | each registered model's `contextWindow` |
| `auto_compact_at` | `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | `-c model_auto_compact_token_limit=N` | `compaction.reserveTokens = context_window - auto_compact_at` in the profile's `pi/settings.json` |
| `reasoning_effort` | `CLAUDE_CODE_EFFORT_LEVEL` | `-c model_reasoning_effort=...` | `--thinking ...`, `defaultThinkingLevel`, and the outgoing request |
| `openai_reasoning_format` | -- | -- | the registered model's OpenAI Chat Completions reasoning encoding |

A `reasoning_effort` reaches a Pi launch only together with
`openai_reasoning_format`, which says how the level is encoded in the request
(`deepseek` adds a thinking envelope, `openai` sends `reasoning_effort`
alone). A provider that carries the effort without a format is not refused:
the launch runs without reasoning, the daemon logs a warning, and the Profiles
page names the provider field to set. A session launched with an explicit
`--effort <level>` is refused instead, because that level was asked for.
Both fields are edited on the Settings ▸ Providers tab.

`harness_options.<harness>` is the one place keyed by harness name, for what
no neutral field expresses. Each translator accepts its own channels and
rejects any other key at load time:

| harness | channels |
|---|---|
| `claude` | `env` (raw variables, applied last), `model_tag` (`"[1m]"` to force the tag, `""` to suppress it) |
| `codex` | `env`, `config` (each key becomes `-c key=value`, strings quoted) |
| `pi` | `env`, `settings` (dotted keys merged into the profile's `pi/settings.json`), `tools` (`{full_read: false}` switches a claunch builtin tool off) |

### A gateway that serves both protocols (OpenGateway)

A gateway can answer on both protocols from one host, so a single provider
entry serves the `claude` harness (Anthropic Messages) and the `pi` harness
(OpenAI Chat Completions). OpenGateway is the backend this was verified
against; its catalog is public (`GET https://apis.opengateway.ai/v1/models`,
no authentication) and names models `owner/model`:

```yaml
providers:
  opengateway:
    endpoints:
      anthropic: https://apis.opengateway.ai      # Claude Code appends /v1/messages
      openai:    https://apis.opengateway.ai/v1   # Pi appends /chat/completions
    models:
      default: deepseek/deepseek-v4.1-flash-ultrafast
      small:   deepseek/deepseek-v4.1-flash-ultrafast
      large:   deepseek/deepseek-v4.1-flash-ultrafast
    context_window: 1000000

profiles:
  opengateway:
    provider: opengateway
```

- `endpoints.anthropic` stops at the host: the `/v1/messages` path belongs to
  the harness, as with every Anthropic-protocol backend.
- Authentication is `Authorization: Bearer <key>`. A profile's `set-token`
  secret reaches it as `ANTHROPIC_AUTH_TOKEN`, so no `api_key:` is needed in
  the file. The same key is accepted as `x-api-key` too, so
  `anthropic_auth_header` stays unset.
- `context_window: 1000000` puts `[1m]` on every model id the launcher exports,
  and the id that reaches this backend is undecorated: the launcher writes the
  tag into `ANTHROPIC_MODEL` and does not rewrite request bodies, while the
  throughput record of the verification run shows
  `deepseek/deepseek-v4.1-flash-ultrafast` on `/v1/messages` with status 200.
  The same id with `[1m]` on the wire answers 404 `not_found_error`, so keep
  the `models:` values undecorated.
- Claude Code prints `[claude-code:unrecognized_model]` for an id it does not
  know. The request still reaches the backend; it is a notice, not a failure.
- **Usage and cost are read in the console, not with the key.** The
  data-plane key has no usage route (`GET
  https://apis.opengateway.ai/api/analysis/usage` answers `404`) and the
  management surface wants a login session, so no `claunch` command can ask
  the account what it spent. `claunch usage <profile>` reports only what this
  machine forwarded (`opengateway-local`), which is a subset of the account:
  requests from other machines, other tools or a shim that failed to start
  are not in it, and its own dollar figure is an estimate (next bullet). The
  account's own figures are in the console — `/billing` (balance and spend),
  `/analysis/usage` (24h, 7d, 30d, 90d; by key, model and status; CSV export)
  and `/logs` (per-request cost).
- **The reading estimates cost from a price table, and says so.** With
  `daemon.opengateway_price_fallback` on (the default) `claunch usage` groups
  the forwarded records by model and multiplies their tokens by the
  per-million rates in Settings ▸ Model prices (`daemon.model_prices`),
  appending `· ≈ $0.0011 (추정)` to the counts. The figure is a fallback, not
  the bill: retries and rate limits count as the records show them, this
  gateway never reports cache writes, and the rates are whatever a person
  entered. A model with no row in the table is named (`· N 모델
  미산정(<model>)`) rather than counted as free, and a second line says what
  that leaves out of the estimate: the calls and tokens of each such model,
  the daemon features that made them (`briefing`, `ctxsum`), and their share
  of the bucket's tokens (`비용 미산정: briefing 902건 · 7.4M tokens ·
  <model> · 전체 토큰의 0.4% — 단가가 없어 위 추정에 들어가지 않았다`). The
  profile-usage page prints that line under the window and the stats page
  keeps the count beside its cost cell, so a reader need not open a title to
  learn the estimate is short. With no table at all the line stays as it was
  and the command prints where to fill one in; `opengateway_price_fallback:
  false` puts the bare counts back.
- **A request can be attributed to a session: set `session_header`.** The
  gateway records the request headers it documents (`docs/gateway/headers`),
  including `x-opengateway-session-id`, and shows them with each request in
  the console's usage and log views. Sending that header on every request
  takes one config key, no code:

  ```yaml
  providers:
    opengateway:
      session_header: x-opengateway-session-id
  ```

  The value is the caller's session name, or `claunch` when the caller has
  none (the daemon's own calls send `claunch-briefing`, `claunch-observer` or
  `claunch-rag`). Setting it also puts the provider behind the routing shim
  even with metering off, which is the same path the metering records come
  from. It is not set by default: the gateway is shared by every session on
  the machine, and what that header costs an account is the account owner's
  call.
- **A budget warning arrives as a response header.** When the account nears
  or passes the spending limit configured on the console's Quota page,
  OpenGateway answers with `X-OG-Budget-Warn`, and past the limit it refuses
  with `429` and an error body typed `budget_exceeded`. Both are not visible
  in the request/response your harness prints, so claunch keeps them: the
  metering record carries the warning, and `claunch usage <profile>` names it
  and the number of refusals on its reading line (`· budget warn …`,
  `· N budget refused`). They appear only for traffic this machine forwarded,
  for the same reason the token counts do.

### Installing one from the dashboard (Settings ▸ Providers)

`~/.claude-launcher/.claunch.yaml` is still the file a provider lives in, but it does not have to
be typed there: the dashboard's **Settings ▸ Providers** tab (`#/settings/providers`)
draws the same entry as a form and writes it for you.

- **Every field is editable, a preset only fills the form.** Pick a preset, change
  anything, save. A preset is a starting value, not a sealed profile.
- **Presets are one YAML file per provider, shipped in the package** at
  `src/claude_launcher/provider-presets/<name>.yaml` (the directory the page
  prints). A preset is not an install target and not machine state: picking one
  and saving writes `~/.claude-launcher/.claunch.yaml`, which is the only place a provider then
  lives and where any per-machine adjustment belongs. The set travels with the
  package, so nothing copies it and there is no second layer to drift. A file
  that does not parse is marked in the picker and the others still load.

  ```yaml
  # src/claude_launcher/provider-presets/gateway.yaml
  label: Example gateway        # optional, shown in the picker
  note: serves both protocols   # optional
  provider:                     # the entry itself — the block you would have typed
    endpoints:
      anthropic: https://apis.example.com
      openai: https://apis.example.com/v1
    models: {default: some/model}
    context_window: 200000
  ```

  A bare entry (the `provider:` wrapper left off) is accepted too, since that is
  what copying the block out of `~/.claude-launcher/.claunch.yaml` produces.
- **A refusal writes nothing.** The entry is parsed with the same reader every
  launch uses and the extra keys are checked by the modules that consume them
  (`session_affinity`/`session_header`/`anthropic_auth_header` by the routing
  shim, `harness`/`allowed_harnesses` by the harness policy). A typo'd field name,
  no endpoint, a non-http endpoint, or `auto_compact_at` above `context_window`
  comes back as the reason, and the file keeps its bytes. The save itself is one
  atomic replace, and pinning a profile to the new provider goes in the same write.
- **Check connection** makes one real call: `GET <openai>/models` when the entry
  has an OpenAI endpoint, otherwise one `POST <anthropic>/v1/messages` with
  `max_tokens: 1`. The credential is the entry's `api_key`, or the pinned
  profile's `set-token` secret. A failure is reported and never blocks the save —
  a key that is not on this machine yet is not a typo.
- **Saving over an existing provider keeps what the form cannot draw.** The form
  draws a fixed list of top-level keys (`provider_install.FORM_FIELDS`); a
  stored entry can carry more. The listing's `kept` list is exactly
  `set(entry) - set(FORM_FIELDS)` — the top-level keys no control renders:
  `routing` and `dynamic` (written by `claunch routing set`), `capabilities`,
  and the two pre-schema spellings an unmigrated config may still carry, `env`
  and `api-key`. Those are merged back from the stored entry, and the page
  names them under the form. A control that does not exist cannot be cleared, so
  removing one of them is a `~/.claude-launcher/.claunch.yaml` edit. One exception: a save that
  types a new `api_key` stores that key alone and drops the stored `api-key`
  (below) — the two are one secret under two names.
- **`harness_options` is merged a level deeper, and the page does not name its
  channels.** The one leaf the form draws is `claude.model_tag`; the other
  channels (`pi.settings` and the rest) survive a save that touched only the
  tag. `harness_options` is itself one of `FORM_FIELDS`, so those channels are
  not in `kept`: the page neither lists them nor drops them.
  `harness_options.claude.env` is not sent to the page at all — the block can
  hold `ANTHROPIC_AUTH_TOKEN`, and no control draws it — and the merge puts the
  stored block back into a save that never named it.
- **A credential is never sent to the browser, under any spelling.** That covers
  `api_key`, the pre-schema `api-key`, the pre-schema `env` block (its
  `ANTHROPIC_AUTH_TOKEN` is the same secret) and `harness_options.claude.env`.
  The page still names `api-key` and `env` under the form (above) but receives
  none of their values. The listing reports `api_key_set: true/false` on the
  provider's row, beside the entry rather than in it — the entry a row carries is
  exactly what the page posts back, so a display flag inside it would be refused
  as an unknown field; the flag is true when any of those spellings holds a
  value. Leaving the key field empty keeps the stored key, typing one replaces
  it, and clearing it is a `~/.claude-launcher/.claunch.yaml` edit. **Typing a key also drops a
  stored pre-schema `api-key`.** The two spellings are one secret and
  `provider_spec.from_entry` prefers `api_key`, so keeping the old copy would
  leave a replaced secret in the file with nothing reading it — a save that
  names a non-empty key therefore stores `api_key` alone. A save that names no
  key leaves `api-key` where it is, because the form still cannot clear what it
  never showed. **A blank key counts as naming none.** The page never posts one
  — a blank input is left out of the entry rather than written as `""` — so a
  blank comes from an API caller, and storing it would shadow the real secret:
  `from_entry` reads `api_key` first, so the launcher would start with no
  credential while the stored one sat unread in the same entry. The write
  therefore drops a blank `api_key` and keeps whatever was there. The pre-schema
  `env` block is not touched by any of these cases: it can hold variables that
  are not this credential.

The page and its three routes (`GET /api/providers`, `POST /api/providers`,
`POST /api/providers/check`) come from the daemon process, which runs the
*installed* package: after upgrading claunch the tab appears on the next daemon
restart (`claunch daemon restart`, the operator's command).

### `models` roles vs. raw `ANTHROPIC_*` variables

A provider or profile that declares `models` does **not** need the matching
`ANTHROPIC_*` variables under `harness_options.claude.env`. The role table
above is the translation, and it runs at every launch: `default` fills both
`ANTHROPIC_MODEL` and `ANTHROPIC_DEFAULT_SONNET_MODEL`, `small` fills
`ANTHROPIC_DEFAULT_HAIKU_MODEL`, `large` fills `ANTHROPIC_DEFAULT_OPUS_MODEL`,
`xlarge` fills `ANTHROPIC_DEFAULT_FABLE_MODEL` (following `large` when unset),
and `subagent` fills `CLAUDE_CODE_SUBAGENT_MODEL` (following `small` when
unset). The `[1m]` decoration is applied by the same pass, from `model_tag`
or from a `context_window` of 1,000,000 or more, so an id written under
`models` stays undecorated.

The `env` channel is applied **after** that translation -- it is the last step
of each profile layer (see the precedence list below). A model variable
written there therefore overrides the role it corresponds to, and the two
sources can disagree with no error raised at load time. The disagreement is
easy to miss because `default` feeds two variables while an `env` block
usually names one of them:

```yaml
# split: ANTHROPIC_MODEL and ANTHROPIC_DEFAULT_SONNET_MODEL end up on
# different models, and which one serves a request depends on which
# variable the harness reads for that call
profiles:
  ds4:
    models:
      default: accounts/fireworks/models/deepseek-v4p1-flash
    harness_options:
      claude:
        model_tag: "[1m]"
        env:
          ANTHROPIC_DEFAULT_SONNET_MODEL: accounts/fireworks/models/deepseek-v4-flash-0731[1m]
          CLAUDE_CODE_SUBAGENT_MODEL: accounts/fireworks/models/dep-glm-5p2
```

```yaml
# one source per role; the tag comes from model_tag, and the env channel
# carries only what no role expresses
profiles:
  ds4:
    models:
      default:  accounts/fireworks/models/deepseek-v4p1-flash
      subagent: accounts/fireworks/models/dep-glm-5p2
    harness_options:
      claude:
        model_tag: "[1m]"
        env:
          CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS: "0"
```

Write a model variable under `env` only for a deliberate exception no role
expresses, and expect it to win over `models` for that key. `claunch
providers` prints a `claude options: env: ...` line listing the keys each
provider pins that way, which is where a leftover model variable shows up;
a profile's own block is read from the config file.

`reasoning_effort` accepts the common cross-harness values `low`, `medium`,
and `high`. Claude Code receives the value through
`CLAUDE_CODE_EFFORT_LEVEL`; Codex receives `model_reasoning_effort`; Pi
receives both a launch-time `--thinking` argument and a persisted
`defaultThinkingLevel`. A session argument written later on the command line
retains precedence.

Pi also requires `openai_reasoning_format` whenever `reasoning_effort` is set
on a custom provider. The currently implemented format is `deepseek`. It
registers the model with `reasoning: true`, enables DeepSeek-compatible
reasoning history, and sends both `thinking: {type: enabled}` and
`reasoning_effort: high` for a `high` request. The adapter rejects a provider
that declares only one member of this pair, so a backend default cannot supply
the missing value silently. Kimi and Agent have no reasoning-effort translator;
a profile carrying `reasoning_effort` is rejected for those harnesses. Use
`allowed_harnesses` to expose only the provider/harness combinations whose
endpoint and authentication adapters are implemented.

Pi's custom provider defaults to an output limit of 16,384 tokens. Set an
explicit budget per provider or profile through its Pi environment channel:

```yaml
profiles:
  ds4-official:
    context_window: 1000000
    reasoning_effort: high
    harness_options:
      pi:
        env:
          CLAUNCH_PI_MAX_TOKENS: "384000"
```

This sets both the registered model's `maxTokens` and the outgoing OpenAI
`max_tokens` field. Pi otherwise caps its default request at 32,000 even if
the model declares a larger limit. The value must be a positive integer
within the context window and the backend's supported output limit. It is
an upper bound per response. Start a new Pi session after changing the profile;
an existing process retains its launch environment.

Translated launch arguments go before the session's own, so an explicit
`-c`/`--model` from the session still wins. The `env` channel of a harness is
applied after the launcher's Claude-namespace filter: it is the one way to
hand an `ANTHROPIC_*` variable to another harness on purpose.

**Older files.** A provider written as a Claude `env:` bundle (schema
version 1) is still read: Claude receives the variables verbatim, and every
other harness reads a reverse translation of them (`endpoints.openai` is
assumed only when the Anthropic URL has no path). `claunch migrate-config
--dry-run` shows how such a file would be rewritten to the schema above, and
`claunch migrate-config` does it, keeping a `~/.claude-launcher/.claunch.yaml.v1.bak`. The
rewrite keeps the Claude outcome: any variable the translation would not
reproduce is pinned under `harness_options.claude.env`, the empty
`ANTHROPIC_API_KEY`/`CLAUDE_CODE_OAUTH_TOKEN` pins are dropped (the launcher
enforces both), and a model alias the roles imply but the env never set is
reported. `claunch providers` marks a provider still in the old form.

**Selecting a provider.** The effective provider for a run is the first of:
the profile's own `provider`, an ancestor's (inheritance, like `env`), the
top-level `provider`, then the built-in `default`. Selecting `default` on a
profile is itself a choice — it **pins** that profile to plain Anthropic even
when a global or inherited provider is set (the `personal` example above). The
built-in `default` is plain Anthropic with no overrides — the launcher injects
the profile's OAuth token as usual. For any other provider the launcher applies its `env` as a
**low-priority backend default** — above the shell but *below* the profile's own
`env`, so a per-profile (or inherited) value always wins over the provider for
the same key. The template's `env` sits under the provider's (see
[Default template](#default-template)). The implicit `default` provider and named `claude`
provider both use Anthropic OAuth. Other providers carry their own auth, so the launcher
does **not** inject `CLAUDE_CODE_OAUTH_TOKEN` — supply the backend token with
`claunch set-token PROFILE` (recommended; see *keeping
backend tokens out of the config file* below) or as a plaintext
`ANTHROPIC_AUTH_TOKEN` in the provider's `env`
(`ANTHROPIC_API_KEY` is forced to `""` by the packaged Claude harness).

The resulting precedence for a run is: shell env < the provider's Claude
translation < each profile layer's translation (its `models`/`auto_compact_at`,
then its raw `env` and `harness_options.claude.env`) < the projected
`set-token` value < the final harness auth boundary. For Claude that last
boundary always forces `ANTHROPIC_API_KEY=""`.

For `PROFILE:pi` with a non-default provider, the packaged adapter registers a
process-local Pi provider from `endpoints.openai` and the configured `models`
roles. It selects `models.default` first and passes the stored profile token
through Pi's declared `ANTHROPIC_API_KEY` route. The adapter appends `/v1` to
the OpenAI endpoint and uses OpenAI Chat Completions with Bearer authentication;
the Claude harness continues to use the same provider through
`endpoints.anthropic`.
The registration is loaded from a packaged Pi extension for each launch,
including managed-session restores and `validate`; it does not edit Pi's
`models.json`. Explicit Pi
`--provider`, `--model` or `--models` arguments retain model-selection
precedence. A non-default provider selected for Pi therefore needs both
`endpoints.openai` and at least `models.default`.

### DeepSeek Harness (`dsh-acp`, `dsh-tui`)

claunch ships two harness declarations for DeepSeek Harness
(`@deepseek-ai/dsh`):

- `dsh-acp` runs `dsh --profile acp` and talks Agent Client Protocol over
  stdio JSON-RPC (one child process per session, `initialize`/`session/new` or
  `session/resume`/`session/prompt`, ACP model and effort config options, and
  `session/request_permission` replies).
- `dsh-tui` runs `dsh-tui` (`@deepseek-harness-tui/dsh-tui`, source at
  https://github.com/ccch1mneyyy/dsh-TUI), which delegates to
  `dsh --profile dsh-tui` for a terminal UI. claunch runs it in the generic
  PTY session driver with `daemon/dsh_tui_session.py`: the launchpad is
  skipped, the session directory is opened directly, and the session id is
  claimed from the isolated `$HOME/.dsh-tui` and resumed across daemon
  restarts.

Install both CLIs globally (npm):

```bash
npm install -g @deepseek-ai/dsh @deepseek-harness-tui/dsh-tui
```

The first run of each profile creates its dsh profile under the harness home.
`dsh --profile acp` is a shipped template and is copied into
`$DSH_HOME/profiles/acp` on first boot. `dsh-tui` bootstraps
`$DSH_HOME/profiles/dsh-tui` by running
`dsh plugin --profile dsh-tui add @deepseek-harness-tui/dsh-tui@<version>`,
so that first run needs access to the package feed. With dsh 0.3.0-rc.3 and
dsh-tui 0.21.3 that `add` is refused because the plugin's peer ranges stop at
`0.3.0-rc.2`; grant the exact-version exemption once in the same home, then
install:

```bash
DSH_HOME=<profile config dir>/dsh-tui \
  dsh plugin --profile dsh-tui allow-version \
    @deepseek-harness-tui/dsh-tui@0.21.3 --dsh-version 0.3.0-rc.3 --accept-risk
DSH_HOME=<profile config dir>/dsh-tui \
  dsh plugin --profile dsh-tui add @deepseek-harness-tui/dsh-tui@0.21.3
```

claunch gives every profile/harness pair its own `DSH_HOME`
(`<profile>/dsh-acp` or `<profile>/dsh-tui`), so the bootstrap runs once per
profile and harness. See [docs/dsh-harness.md](docs/dsh-harness.md) for the
measured compatibility caveat.

A ds4 (Fireworks) provider connection example (see
[API providers](#api-providers-third-party-backends) for the full schema):

```yaml
providers:
  ds4:
    endpoints:
      openai: https://api.fireworks.ai/inference/v1
    models:
      default: accounts/fireworks/models/deepseek-v4p1-flash-1214
      large: accounts/fireworks/models/deepseek-v4p1-pro   # optional role
    context_window: 131072
    openai_reasoning_format: deepseek
profiles:
  work:
    provider: ds4
    harness: dsh-acp
```

```bash
claunch set-token work          # token goes to DEEPSEEK_API_KEY at launch
claunch run work:dsh-acp        # or work:dsh-tui
```

The dsh adapter writes a `--patch` overlay (`claunch-provider.patch.yml`)
under the harness home with the `llm-pi-ai` route, `agent-default-model`,
the `acp` row override for `dsh-acp`, and explicit
`sandbox-policy`/`approval` rows, plus the install-time MCP client row and
skills. Session model choices are the provider table's role
words (`default`, `small`, `medium`, `large`, ...); dsh-tui's `~/.dsh-tui`
preferences are redirected to a per-session home. Details, measured caveats
and limitations are in [docs/dsh-harness.md](docs/dsh-harness.md): fork is
refused for both dsh harnesses for now, the ACP surface has no slash
commands/plans/transcript replay, and image input is not declared for dsh.

A provider may declare `allowed_harnesses`. When present, selecting that
provider is only valid for the listed harnesses; `set-provider` refuses an
atomic config change that would make a profile's current harness illegal.

A provider also supplies the **default harness** for profiles that select it
without pinning one. When no profile in the inheritance chain sets `harness`
(and no `PROFILE:HARNESS` selector is given), the effective provider's own
`harness` is used; without it, an `allowed_harnesses` list that excludes
`claude` names its first entry; otherwise the default stays `claude`. So a
profile only needs `provider: codex` when the provider says so:

```yaml
providers:
  codex:
    harness: codex              # optional; the default for profiles on it
    allowed_harnesses: [codex]  # alone, this would also default to codex
profiles:
  codex:
    provider: codex             # no `harness: codex` needed
```

A profile's `harness` (own or inherited) still overrides the provider's
default, and the result goes through the same `allowed_harnesses` check.

`service` identifies the provider's account and authentication service; it is
separate from `allowed_harnesses` and a profile's selected harness. `default`
and `claude` use `anthropic`; providers without `service` retain the `custom`
backend behaviour. Future integrations can declare another service, such as
`openai`, without coupling provider identity to an executable harness.

**Keeping backend tokens out of the config file.** Whenever a **non-default
provider is active** for the run (selected on the profile, inherited, the
global default, or forced with `run --provider`), the launcher looks up the
profile's one **stored token** — the `set-token` value in the per-machine
`.launcher-token` file, resolved own first and then inherited (`--borrow`
uses the lender's) — and injects it as
`ANTHROPIC_AUTH_TOKEN`, **overriding** any plaintext value in the yaml. While
launching Claude, the packaged declaration always forces
`ANTHROPIC_API_KEY=""` so Claude Code cannot send a competing `X-Api-Key`
header. A provider therefore needs no secret in the file:

```yaml
providers:
  fireworks-glm5p2:
    endpoints: {anthropic: "https://api.fireworks.ai/inference", openai: "https://api.fireworks.ai/inference/v1"}
    models: {default: "accounts/fireworks/models/glm-5p2"}
    # no api_key here — supplied by set-token per machine
```

```bash
claunch set-provider work fireworks-glm5p2
claunch set-token work fw_...  # Claude provider route -> ANTHROPIC_AUTH_TOKEN
claunch run work
```

A plaintext `api_key` (also accepted as `api-key`) in the yaml is the fallback
when the profile has no nonempty stored token, including inherited tokens.
The provider supplies the default key; a nonempty profile key overrides it.
An empty or null profile key falls back to the provider key. A stored token
always wins when both exist -- for every API-key harness
the provider is used with. The trigger is the **provider selection itself** — env vars like
`ANTHROPIC_BASE_URL` set in a profile's `env` (or inherited from the shell)
don't change auth handling on their own. `run` tells you when this happens:

```text
provider 'fireworks-glm5p2' active (set on profile 'work'); auth: stored profile token exported as ANTHROPIC_AUTH_TOKEN
```

**Selecting from the CLI.** `set-provider` writes the selection into the config
file for you — no manual YAML editing needed:

```bash
claunch set-provider fireworks-glm5p2        # global default (top-level provider:)
claunch set-provider work fireworks-glm5p2   # just the 'work' profile
claunch set-provider work default            # pin 'work' to plain Anthropic
claunch set-provider work --clear            # drop 'work's override (inherit)
claunch set-provider --clear                 # clear the global default
```

For a **single run**, override the resolution without touching the config file
(`default` works too, to force plain Anthropic for one run):

```bash
claunch run work --provider fireworks-glm5p2
claunch run work --provider default --resume     # other args still pass through
```

`run`/`validate` use the provider; **`login` always targets Anthropic** (it never
applies a provider, so `claude setup-token` keeps working). Inspect what's
configured with:

```bash
claunch providers
```

```text
config file: /home/you/.claunch.yaml
global provider: default
available providers:
  default
  fireworks-glm5p2  -> https://api.fireworks.ai/inference
profiles using a provider:
  work                 fireworks-glm5p2
```

> **Secrets.** Prefer keeping backend keys **out** of `~/.claude-launcher/.claunch.yaml` via
> `set-token` (above) — the file is meant to be copied between machines. If you
> do put an `ANTHROPIC_AUTH_TOKEN` in a provider's `env`, it is plaintext:
> treat the file as a secret when committing or copying it.

### Pinning the upstream provider (OpenRouter routing)

A provider's `env` can say *which backend* to talk to, but not *which upstream
compute inside it* serves the request. OpenRouter decides that from a `provider`
object in the **request body** — and nothing else does it. A `:coreweave`
suffix on the model slug is accepted and quietly ignored (your request lands on
whichever endpoint the default router picks), and `@coreweave` is rejected
outright. Environment variables cannot reach the body.

So a provider may declare a **routing** spec, and the launcher runs a small
loopback shim that merges it into every JSON request on the way out:

```yaml
providers:
  openrouter:
    routing:
      order: [coreweave]        # try CoreWeave first
      allow_fallbacks: false    # ...and fail rather than use anyone else
    env:
      ANTHROPIC_BASE_URL: "https://openrouter.ai/api/"
      ANTHROPIC_MODEL: "deepseek/deepseek-v4-flash-0731"
```

The spec is forwarded verbatim, so every field the backend understands
(`order`, `only`, `ignore`, `sort`, `max_price`, ...) works. Provider slugs come
from the model's *Providers* tab, or from
`https://openrouter.ai/api/v1/models/<author>/<slug>/endpoints`; a base slug
(`coreweave`) matches all of that provider's endpoints, a full one
(`coreweave/fp8`) pins one variant.

Set it from the CLI instead of editing YAML:

```bash
claunch routing set openrouter --order coreweave --no-fallbacks
claunch routing                      # what is pinned, and which shims are live
claunch routing clear openrouter     # back to the backend's own routing
```

**How the shim behaves.** At launch, a provider with a `routing` block gets its
`ANTHROPIC_BASE_URL` swung to `http://127.0.0.1:<port>/`; the shim forwards
everything to the real upstream, adding the routing field to JSON object bodies
and leaving every other request byte-identical. It streams responses, so
token-by-token output is unaffected. One shim serves every session using the
same (upstream, spec) pair — the port is derived from that pair, so simultaneous
launches share one process, and editing the spec produces a different one that
the next launch picks up. A body that already carries a `provider` field is left
alone.

The shim is loopback-only and holds no credentials of its own — it forwards the
caller's. It outlives the session that started it; `claunch routing stop --all`
ends them. If it cannot start, the **launch fails** rather than falling back to
the direct URL: silently unpinning the request is the exact failure this
feature exists to prevent.

### Sticky session affinity (prompt-cached backends)

Backends whose prompt cache lives on a single replica only serve a session's
requests from cache while those requests keep reaching that replica. Fireworks
serverless is the case this exists for — their prompt-caching guide recommends
a stable `user`/`x-session-affinity` key per session. A provider can declare:

```yaml
providers:
  fireworks:
    session_affinity: true
    endpoints: {anthropic: "https://api.fireworks.ai/inference", ...}
```

The shim then forwards the calling session's name as the `x-session-affinity`
header on every request — the same header name the backend documents, so both
the Claude (Anthropic protocol) and Pi (OpenAI protocol) paths carry it. The
session's name reaches the shim as the `/s/<session>` prefix of its base URL,
which the shim takes off before forwarding. A caller that sets
`x-session-affinity` itself keeps its value.

The flag is read **live**: the shim re-reads `providers.<name>.session_affinity`
from the config on every request (at most ~100ms stale), so changing it —
including from the web Settings page, which writes the same key through
`GET`/`PUT /api/provider-affinity` — reaches already-running shims and sessions
without a daemon restart, in both directions. The flag is not part of the
shim's identity: one shim serves a provider in both states. A malformed
(non-boolean) flag is a config error the shim logs and treats as off, so a
typo degrades to no header instead of breaking traffic.

### Retry-After on an overloaded upstream (529)

Some upstreams answer a busy backend with `529 overloaded_error` and no
`Retry-After` header (open-design's
`"The service is temporarily busy. Please retry later."` is the case this
exists for). The shim adds one to such an answer, on the pass-through path and
on the OpenAI-translation path, before Claude Code reads it:

```yaml
providers:
  opendesign:
    overloaded_retry_after: 10   # seconds; 0 turns it off for this provider
```

The rule is narrow: only status 529, and only when the upstream sent no
`Retry-After` of its own — an upstream's header is forwarded unchanged. Absent
key, and a shim started without a provider, use the default of **10 seconds**
(`routing.DEFAULT_OVERLOADED_RETRY_AFTER`). No measurement backs that number:
it is under the 60 seconds the Anthropic SDK honours a `Retry-After` up to,
and it is meant to be tuned from live data. For that, each shim logs the
upstream headers of the first header-less 529 it sees once to its log file
(`set-cookie` values hidden) — the metering record keeps no response headers.
Whether Claude Code then retries is not verified by the tests. The key is read
live like `session_affinity` — a dynamic route shim (`provider:<name>` /
`profile:<name>`) reads it from the provider its route resolves to — is on the
web Settings provider form, and a
malformed value (not a whole number ≥ 0) is logged once and read as the
default.

### Upstreams with their own header rules (OpenCode Go)

Some upstreams accept a request only with a header neither harness sends, or
want the key under a different header than the one the harness picks. Two
provider keys fix the request: `routing.py` applies them
(`apply_session_header`, `apply_anthropic_auth`), and every caller that
reaches such an upstream runs that code — the shim for harness traffic, and
the daemon's own calls (`daemon/briefing.py`, `daemon/observer.py`,
`daemon/rag.py`) for the ones that have no shim in their path.

| Key | Value | What the rule does |
|---|---|---|
| `session_header` | a header name (`[A-Za-z0-9-]+`) | adds that header to every request, carrying the caller's session id (`claunch` when the caller has none — and `claunch-briefing`, `claunch-observer` or `claunch-rag` from the daemon's own calls). A caller that sets the header itself keeps its value. |
| `anthropic_auth_header` | `x-api-key` | on Anthropic-protocol requests (any path containing `/messages`) moves `Authorization: Bearer <key>` to `x-api-key: <key>`. OpenAI-protocol requests (`/chat/completions`, Pi) keep the bearer. |

Either key puts the provider behind the shim even with metering off. Both are
read live from the config on every request, like `session_affinity`. The shim
logs a malformed value once and treats it as unset so traffic keeps flowing;
a caller with no fallback path (`daemon/briefing.py`) fails the call instead
and names the config key.

[OpenCode Go](https://opencode.ai) needs both. Its endpoint
`https://opencode.ai/zen/go/v1` rejects a request without an
`x-opencode-session` header (`400 MissingSessionID`), its `/v1/messages`
accepts only `x-api-key` (a bearer gets `401 Go requires a credential`), and
its `/v1/chat/completions` accepts only a bearer. Claude Code sends the
profile token as a bearer (`ANTHROPIC_AUTH_TOKEN`), so without
`anthropic_auth_header` the Claude harness gets the 401. Model names are
checked upstream: an unknown name answers `400 Model is unavailable`.

```yaml
providers:
  opencode:
    endpoints:
      anthropic: https://opencode.ai/zen/go      # Claude Code appends /v1/messages
      openai: https://opencode.ai/zen/go/v1      # Pi appends /chat/completions
    session_header: x-opencode-session
    anthropic_auth_header: x-api-key
    models:
      default: deepseek-v4.1-flash
      large: deepseek-v4.1-flash
      small: deepseek-v4.1-flash

profiles:
  opencode:
    provider: opencode
```

The key is the profile's token, stored per machine and never in the file:

```bash
claunch set-token opencode            # paste the OpenCode API key
claunch validate opencode             # Claude harness heartbeat
claunch validate opencode:pi          # Pi harness heartbeat
```

The `https://opencode.ai/inference/...` paths belong to the pay-as-you-go Zen
account, not to a Go subscription; with a Go key they answer `402 Insufficient
account funds`.

Both keys apply to every caller that reaches the upstream, not only to the
harnesses behind the shim. The rules live in `routing.py`
(`apply_session_header`, `apply_anthropic_auth`) and the shim calls them; so
do the daemon's own calls, which talk to the configured backend directly.
Each of those sends the session header under a fixed id that marks the caller
at the upstream — deliberately not a session name, since none of them is a
session's turn:

| Caller | Id | Where the provider comes from |
|---|---|---|
| session briefing (`daemon/briefing.py`) | `claunch-briefing` | the resolved `llm` profile's provider; blank for a typed `llm.endpoint`/`llm.api_key`, so no rule applies |
| observer (`daemon/observer.py`) | `claunch-observer` | the `observer.profile` provider |
| semantic search (`daemon/rag.py`) | `claunch-rag` | the `rag` profile's provider, only when `rag.source: profile`; a typed `rag.base_url` names no provider entry |

Without this an OpenCode-backed briefing answered `400 MissingSessionID` while
sessions on the same provider worked — the header was applied inside the shim,
and the briefing never goes through the shim. The same failure reached every
observer pass and every search index sync for the same reason.

### Running Claude Code on an OpenAI-only backend (`anthropic_translation`)

Some backends serve a model on the OpenAI protocol only. Command Code's
`deepseek/deepseek-v4.1-flash` answers `/provider/v1/chat/completions` and is
refused on `/provider/messages` (`Model is not supported on this endpoint`),
so the Claude harness, which speaks only Anthropic Messages, cannot reach it.
`anthropic_translation: openai` on the provider makes the shim translate:

| Request at the shim | What goes upstream |
|---|---|
| `POST /v1/messages` (Claude Code) | `POST <endpoints.openai>/chat/completions`, body translated; the answer (JSON or SSE stream) is translated back to the Messages shape |
| `POST /v1/messages/count_tokens` | nothing — answered by the shim with an estimate (4 characters per token) |
| anything else (`/chat/completions` from Pi) | forwarded unchanged |

The key is opt-in and read live. Without it nothing is translated. With it the
provider always goes through the shim, and the shim's upstream is the
`endpoints.openai` base whether or not `endpoints.anthropic` is set; a value
other than `openai`, or a missing `endpoints.openai`, refuses the launch (and
the shim answers 502 for a value edited in later). The mapping lives in
`src/claude_launcher/anthropic_openai.py`:

- request: `system`, text/image/`tool_use`/`tool_result` blocks, `tools`
  (server tools such as web search are dropped), `tool_choice`,
  `max_tokens`, `stop_sequences`, `temperature`, `top_p`, and `thinking`
  carried as `openai_reasoning_format` says (`deepseek`: `thinking` +
  `reasoning_effort`, and earlier thinking returned as `reasoning_content`;
  `openai`: `reasoning_effort`; unset: dropped). A configured
  `reasoning_effort` wins over one derived from `budget_tokens`.
- response: `content` → text, `reasoning_content` (or `reasoning`) →
  thinking, `tool_calls` → `tool_use`, `finish_reason` → `stop_reason`,
  `usage` (cached prompt tokens → `cache_read_input_tokens`), and an
  upstream error body → an Anthropic error body with the same status.
- not carried: `top_k`, `cache_control`, `metadata`, non-text documents.

The credential is sent as `Authorization: Bearer`, the OpenAI form; an
`x-api-key` from the harness is moved there. The daemon's own LLM calls
(briefing, observer, search) do not go through the shim and do not read this
key.

```yaml
providers:
  commandcode:
    allowed_harnesses: [claude, pi]
    anthropic_translation: openai
    context_window: 1000000
    endpoints:
      openai: https://api.commandcode.ai/provider/v1
    models:
      default: deepseek/deepseek-v4.1-flash
      large: deepseek/deepseek-v4.1-flash
      small: deepseek/deepseek-v4.1-flash
    openai_reasoning_format: deepseek
```

### Prompt-cache TTL

Claude Code decides how long a prompt-cache entry lives: the setting
`promptCacheTtl` or the `CLAUDE_CODE_PROMPT_CACHE_TTL` environment variable
(`5m` or `1h`; the environment variable wins). With neither set the harness
picks 1 hour on a Claude subscription and 5 minutes on an API key (Bedrock,
Vertex and Foundry included); a subscription in overage falls back to 5
minutes. Subagents and background helpers read their own
`CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL`.

claunch sets neither value; it reports the one sessions inherit.
`claunch providers` prints it beside each provider, and the Settings page
shows it on each row of the sticky-affinity card. The value comes from the
launching process's environment (the base layer every session inherits),
otherwise the harness's automatic choice for the provider's service. Two
layers sit above that base and are not read here: a profile's own `env`, and
the harness's settings file (`promptCacheTtl`), so a profile that sets either
can still run on a different TTL than the reported one.

### Throughput records for API-key providers (`claunch tps`)

Sessions on the Anthropic OAuth route (a subscription profile, `provider:
default`/`claude`) and on Codex's own login talk to their backend directly.
Every **API-key provider** — anything with `endpoints`/`ANTHROPIC_BASE_URL` of
its own: DeepSeek, Fireworks, OpenRouter, a Kimi key, a self-hosted gateway —
is launched through the same loopback shim instead, whether or not it declares
a `routing` spec, and the shim writes **one record per `/v1/messages` call**:
when the request started, when the first byte and the first token came back,
when it ended, the model that answered, the token counts the response carried
(input, cache read/write, output), and the tokens per second those give —
`tps` over the generation (from the first token to the end) and `tps_total`
over the whole request.

```bash
claunch tps                     # totals, per model, per session, the last 10 calls
claunch tps --session s12 -n 30 # one session's calls
claunch tps --upstream deepseek --json
claunch tps --clear             # drop every record file
```

Records live under `~/.claude-launcher/metering/<shim fingerprint>.jsonl`, one
JSON object per line, so they are also easy to read with `jq`. A daemon-managed
session is named in its records: the daemon gives it the base URL
`http://127.0.0.1:<port>/s/<name>`, the harness appends its own path
(`/v1/messages`, `/chat/completions`), and the shim takes the `/s/<name>`
prefix off before the upstream sees the request. A `claunch run` from inside a
managed session gets the same prefix with that session's name; outside one
the URL has none. Sessions launched before this change still send the old
`X-Claunch-Session` header, which the shim reads and strips. A request the shim cannot
count (an error answer, a compressed body it did not ask for) is still
recorded with its timing and `counted: false`.

Switch it off for one provider, for everything, or for one shell:

```yaml
metering: false                 # top level: no shim for metering-only providers
providers:
  fireworks:
    metering: false             # this provider talks to its upstream directly
```

```bash
CLAUNCH_METERING=0 claunch run work   # this launch only (1 forces it on)
```

Metering is observability, so it fails soft: if the shim cannot start, the
launch prints a one-line warning and uses the upstream URL directly (a
`routing` spec keeps the hard failure described above).

The `pi` harness goes through the same shim: its resolved OpenAI base URL
from `endpoints.openai` is fronted the same way (with the same `/s/<name>`
prefix for daemon-managed sessions), and the shim records each `/v1/chat/completions` call. An OpenAI
stream only carries token counts when the request asks for them, so behind
the shim claunch lets Pi send `stream_options.include_usage` (a backend that
rejects that field can opt out with `providers.<name>.metering: false`).

The web UI shows the same records: an expanded session rail row carries a
throughput line (`⚡ 38.1 tok/s · ttft 715ms · avg 900ms · 97% · 45s ago`), its
briefing card a chip with the same figure, and the attached session's
header a badge with a twin overlay drawn over the top-right corner of its
terminal. All of them read the `tps` block the daemon hangs on the session
(`GET /api/sessions` and `/api/sessions/<name>/meta`); `GET /api/metering?session=<name>`
returns the records behind it.

After the rate comes the time to first token: the last call's own, then the
window's mean (`avg 900ms`, drawn only when at least two calls have one -- a
single call is not an average of itself, and a whole-body answer has no first
token to average at all). Both are in the tooltip spelled out.

The trailing percentage is the **cache's share of the last call's prompt**:
`cache_read / prompt tokens`, the same call the rate beside it describes. The
denominator follows the protocol the record came from, because the two wire
formats count it differently (`metering.prompt_tokens`): Anthropic reports
fresh input, cache read and cache write separately, so the prompt is their sum
(3,823 + 124,570 + 0 = 128,393 reads 97.0%), while OpenAI's `prompt_tokens`
already *includes* the cached part, so it is the denominator on its own
(34,688 of 36,486 reads 95.1%). A record that cannot say -- no path, or no
input counts -- carries no ratio and the line draws nothing there; a call that
read nothing from the cache is a measured `0%`. The rail and the card chip
show the bare percentage to fit the column, the PTY overlay's metrics show
`cache 97%`, and the tooltip gives the share beside both token
counts and the share over the whole window.

The overlay over the terminal is two stacked areas now: what is running right
now on top (the live state and its thirty-second chart), and how the last
finished call went underneath (model, its rate and age, then that call's
latency with the window's mean and the cache share). The divider between them
is drawn only when both are on screen. The rate and state the session header
used to show live in these areas (claunch-nj8xk), so the header keeps its
room and the overlay shows the reading once; an idle session draws its lone
state word as a muted pill in the overlay's own style (claunch-nj8xk.1).

At the foot of the overlay, under the last block, it draws one token timeline
(claunch-0af4e): the context size of each request, as stacked areas of write,
fresh input and cached input (bottom to top) that add up to what the request
sent to the model (claunch-0af4e.1.2). The horizontal axis is request order:
every request has the same width whatever the time between requests, and the
time of a request is in the axis labels (`#<number> · <age>` for the first,
middle and last request) and in the readout. After a compaction the next
request carries the summary, so the chart falls there; a dashed red mark is a
compaction and stands on that fall. Subagent requests run in their own context
and are not drawn. The small chart covers the last 200 requests of the
conversation, however long ago they were (the hover view covers all of it); past
600 requests consecutive requests are grouped
and a point is the largest context of its group (the readout says how many
requests it stands for). The readout names the request under the pointer and
keeps doing so while the overlay repaints under a pointer that does not move
(claunch-v5z9y). It is two lines: which request (`#<number> · <age>`, and
`max of <n>` when the point stands for a group), then what it sent
(`<total> = in <input> · cached <cached> · write <write>`) — the numbers alone
did not fit one line inside the chart's width (claunch-k5udr.1). Both lines
have their row reserved whether or not they carry text, so the chart stays
where it is while the pointer moves and after it leaves. The overlay keeps its dark wash and its dark-theme text colours
on the light page. The height axis is a log axis from 0 to the model's context
window (Claude without a declared window: 1M; Codex: the window it records; Pi:
the spec's `context_window`; no window known: the largest context), mapped as
`log_B(1 + (B-1)·v/top) / log_B(B)` with `B = 9`, so the middle of the axis
falls at `1/(1+sqrt(B))` of the top — 250k of a 1M window, where the linear axis
this replaced (claunch-k5udr) put 500k there (claunch-nw9ca). The base went from
5.44, which put 300k at the middle, to 9 for stronger compression
(claunch-nw9ca.1). A small session is
lifted off the baseline instead of flattened against it; on this axis a layer's
thickness is not its share of the tokens and the area under a line is not the
total sent. A request larger than the window pushes the top up to it.
A horizontal amber line marks the auto-compact threshold (Claude's
`CLAUDE_CODE_AUTO_COMPACT_WINDOW`, or the spec's `auto_compact_at`; Pi needs a
`context_window` as well). A borrowed session draws the line of each account it
can run on, labelled by profile, and one line where the two agree. It is one
chart because the series belongs to the session; under
each block it drew the same chart twice (claunch-0af4e.1.1). A solid cyan mark
with a diamond head is a profile swap (the session was relaunched onto a
borrowed token, onto another borrowed one, or back onto its own), named on
hover with the profiles before and after. Hovering the chart grows it and shows
the whole conversation, with the window as the label of the height axis
(`max`, plus a rule and a label at every round step below it — 100k, 200k,
300k, 500k, 700k on a 1M window; two rules are only both drawn when their
label boxes clear each other, so the labels never overlap, claunch-nw9ca.1),
an axis row, a legend and the context of the
request under the pointer in a row of its own kept at a fixed height, so the
chart stays where it is while that text changes; moving the pointer off it
returns it to the small view (claunch-a27zc).
`GET /api/sessions/{name}/token-series` serves it.

A call that failed is drawn where the rate would be (claunch-waakh.1): a
non-2xx last call shows the upstream's own HTTP status (`HTTP 429`) in the rail
line, the card chip, the overlay and the tooltip, in an alarm
colour, and keeps showing it while the retry is already in flight — Claude Code
shows the session only the harness's "API error", so this reading is where the
cause stays readable. A backend that answers 200 and then ends the body with an
error event has no failing status to report, so the shim keeps that error too
(`error.type` and a message cut to 200 characters) and the reading shows the
type instead (`rate_limit_error`, `overloaded_error`). An idle row draws
nothing from it: a call already outside the window is not an alarm about now.

That block is computed over a window bounded on two axes: the last ten calls,
and only those made in the last ten minutes. The count on its own was not a
window — a session that called ten times over a day and a half had its
"median over the last 10 calls" drawn from calls 34 hours apart. So a session
row has **three** states, and they are drawn differently because they are
different facts:

| state | what the row shows |
| --- | --- |
| never went through the shim (the OAuth routes) | nothing — no line, no chip, no badge |
| quiet longer than the window | `tps none` and how long ago the last call was |
| called within the window | the rate, the latency with its mean, the cache share and the rolling medians |

Change the bound with `metering.summary_max_age` (seconds); `0` switches it
off and restores the count-only window, where the last reading stands however
old it is.

```yaml
metering:
  enabled: true
  summary_max_age: 600          # a call describes the session for this long
```

One shim serves every session on the same upstream, so sessions that run at
the same time share its throughput. When a session and at least one other
session are active on the same shim (a call in flight, or output in the last
two seconds), the live reading also carries `parallel`: how many sessions are
active on that shim (`sessions`), their summed estimated rate (`total`),
that total divided by the session count (`mean`), and each session's calls in
flight (`counts`, this session first; `calls` their sum; `by_session` with
each session's name, calls and rate). The counts say how uneven the split is
— one call here and five in the other session reads `1+5`, which the mean
alone hides. `claunch tps` prints a `live now` section with the call counts
per shim and per session.

The dashboard does not draw those other sessions (claunch-waakh). A session's
rail line, card chip, terminal overlay and tooltip carry that session's own
reading only — the rail and badge used to append the shim's
`×3 (1+2) Σ≈120 avg≈40`, which grew as wide as the number of peers on the
shim. Its subagent calls are already inside those figures: they run under the
same session name, so the shim records them against the session. A session
running alone on its shim shows no `parallel` figure, since its own rate is
already the shim's total. The live rate is taken over the two-second window
it names: a bin that only partly overlaps the window contributes its
overlapping share.

## Migrating skills & MCP servers

Seeding copies the global `settings.json`, so the MCP servers defined there come
along — but **skills live in a separate `skills/` directory** and **project/local
MCP servers live outside `settings.json`**, so they aren't seeded. `claunch
migrate` pulls those into a profile from any source path:

```bash
claunch migrate work                 # from ~/.claude (global skills + MCP)
claunch migrate work ./my-project    # from a project's .claude/ and .mcp.json
claunch migrate work --mcp           # MCP servers only (--skills for skills only)
claunch migrate work --plugins       # copy the plugins/ directory as-is
claunch migrate company --recursive  # also into every child profile (see Inheritance)
claunch migrate work --dry-run       # preview without copying
```

The source may be a Claude config dir (`~/.claude`, or another profile via
`claunch path <name>`) or a project directory. Skills are merged into the
profile's `skills/`; MCP servers are gathered from `settings.json`,
`settings.local.json`, `.claude.json` and a project-root `.mcp.json`, then merged
into the profile's `settings.json`. Default migrates skills + MCP; pass `--skills`
or `--mcp` to narrow it.

`--plugins` copies the `plugins/` directory verbatim, which is a one-off move
between two profiles on this machine. To keep plugins the same across *every*
profile, declare them instead — see the next section.

## Plugins & shared settings (every profile)

A profile *is* its own `CLAUDE_CONFIG_DIR`, so everything Claude Code keeps there
exists once per profile: installed plugins, the marketplaces they came from, and
the global `settings.json` keys. Seeding copies that state at **creation** time
only, so a plugin installed afterwards reaches the one profile it was installed
in — and the set drifts apart without anything reporting it.

One declaration fixes that: the `shared` block of `~/.claude-launcher/.claunch.yaml` says what
every Claude Code profile should have, and `claunch apply` converges the
profiles onto it.

```yaml
shared:
  marketplaces: [snflkd/fluent-korean]
  plugins: [fluent-korean@fluent-korean]
  settings:
    outputStyle: fluent-korean:fluent-korean
```

You do not edit that block by hand — three commands write it and apply it in the
same call.

### Commands

| Command | What it does |
| ------- | ------------ |
| `plugin install <plugin@marketplace>` | Declare a plugin and install it in every profile (alias: `add`). |
| `plugin uninstall <plugin@marketplace>` | Drop the declaration and uninstall it from the profiles (alias: `remove`). |
| `plugin marketplace add <source>` | Declare a marketplace (URL, directory path or `owner/repo`) and register it everywhere. |
| `plugin marketplace remove <source>` | Stop declaring a marketplace; the profiles keep the one they have. |
| `plugin list [--json]` | The declaration, plus which profiles have drifted from it. |
| `shared` | List the effective `settings.json` keys, marking the ones claunch defaults. |
| `shared KEY=VALUE ...` | Declare settings keys and write them to every profile. A dotted `KEY` writes inside a nested object (`permissions.defaultMode`). |
| `shared --unset KEY` | Stop managing a key; each profile keeps the value it has — unless claunch defaults it, in which case the key returns to that default. |
| `apply [NAME]` | Converge every profile, or just `NAME`. |
| `apply --dry-run` | Show what applying would do, and do nothing. |
| `apply --check` | Report drift and exit 1 if any profile is missing something. |

`plugin install`, `plugin marketplace add` and `shared KEY=VALUE` apply straight
away. `--no-apply` declares without touching the profiles, and `--profile NAME`
narrows one call to a single profile.

### Keys claunch defaults

One `settings.json` key is converged whether or not you declare it:
**`permissions.defaultMode` = `"auto"`**. A profile *is* the file Claude Code
reads it from (`$CLAUDE_CONFIG_DIR/settings.json` is user scope, the only scope
where `auto` and `bypassPermissions` take effect at all), and the alternative is
that the profile asks before every tool call. `claunch create` writes it into a
new profile, and `claunch apply` writes it into the ones already on disk — so a
profile created before the default existed is one `claunch apply` away from it.

It is a default, not a decision: declaring `shared permissions.defaultMode=default`
replaces it (and `bypassPermissions`, `acceptEdits`, `plan` are the other modes
Claude Code accepts), while `shared --unset permissions.defaultMode` puts it back.
A write inside `permissions` merges — the `deny` rules `claunch install` puts
there for the cflow gate commands survive it.

```bash
claunch apply --check                                    # what is not converged yet
claunch shared permissions.defaultMode=default           # one profile set asks instead
```

### A worked run

```bash
claunch plugin install fluent-korean@fluent-korean      # declared + installed everywhere
claunch shared outputStyle=fluent-korean:fluent-korean  # a settings.json key, everywhere
claunch apply --check                                   # every profile matches, exit 0
```

`plugin install` needs the plugin's marketplace to be known. When any existing
profile already has it registered, the source is read back from there and
declared for you; otherwise declare it first with `plugin marketplace add`.

### What it does and does not touch

Installing runs Claude Code's own `claude plugin` CLI once per profile with
`CLAUDE_CONFIG_DIR` pointed at it — never a file copy. One install writes three
places that must agree (the plugin's files under `plugins/`, the two JSON indexes
beside them, and `enabledPlugins`/`extraKnownMarketplaces` in `settings.json`),
and those indexes record absolute install paths naming the profile they were
written for, so a copied index sends every other profile back to the profile it
came from. This is why `claunch migrate --plugins` is a file copy for one-off use
and this is the path for keeping profiles in step.

Convergence is **additive**: `apply` installs what is declared and missing and
never removes a plugin a profile has on its own. Removal is explicit —
`plugin uninstall` drops the declaration and uninstalls it from the profiles in
the same call, and `shared --unset KEY` only stops managing the key, leaving the
value each profile already has (the value it replaced was never recorded, so it
could not be restored).

Every command is idempotent, and a no-op really is one: re-declaring something
already declared writes neither `~/.claude-launcher/.claunch.yaml` nor any profile, and runs no
`claude` at all. That matters beyond tidiness, because rewriting the config file
is refused outright while another process holds it open — an editor with
`~/.claude-launcher/.claunch.yaml` loaded is enough on Windows — so a command with nothing to do
must stay off that path.

A profile created later gets the declaration during `claunch create`, so it is
never born drifted. Profiles on another harness are skipped: `claude` never reads
their config dir.

Values given to `shared` parse as JSON when they can, so `autoCompactEnabled=false`
stores a boolean and anything unparseable stays a string.

## fastsh (MCP shell runner)

`claunch fastsh install` registers [fastsh](https://github.com/QwinkleTee/fastsh)
in one Claude Code profile. It writes four pieces into the profile's
`CLAUDE_CONFIG_DIR` and nothing outside it:

- `.claude.json`: `mcpServers.fastsh = {"command": <fastsh.exe>, "args": ["mcp"]}`
- `settings.json`: a `PreToolUse` entry for `Bash|PowerShell` running
  `"<fastsh.exe>" hook claude-code`, and `mcp__fastsh` in `permissions.allow`
- `rules/fastsh.md`: the usage rule fastsh's own installer writes for Claude Code

The target profile is `--profile NAME`, or the profile this shell runs in
(`CLAUDE_CONFIG_DIR`). The executable comes from `--binary PATH`, `FASTSH_EXE`,
`PATH`, then `%LOCALAPPDATA%\fastsh\fastsh.exe`; claunch does not download or
build it. `--no-hooks` skips the `PreToolUse` entry, and `--dry-run` previews
the three files.

`claunch fastsh uninstall` reverses only those four edits: it removes the
`fastsh` MCP server, only fastsh hook commands (other `PreToolUse` entries and
their matchers stay), `mcp__fastsh` from `permissions.allow`, and
`rules/fastsh.md` when it is fastsh's rule. `claunch fastsh status [--json]`
shows which pieces are present. Restart running sessions so Claude Code picks
up the MCP server and hook.

The dashboard exposes the same state and writes: **Settings ▸ Profiles**
(`#/settings/profiles`) has a `fastsh` column showing installed (green) or not
installed (yellow) plus a one-click Install/Uninstall button (`POST
/api/profiles/fastsh`). A Claude Code session's detail panel shows the same
installed/not-installed row, with a `profile settings` link to that page.

With the hook active, a built-in `Bash`/`PowerShell` command is denied unless
it includes `# allow-shell`, sets `run_in_background: true`, or is a fastsh CLI
call; the denial tells the model to use `mcp__fastsh__run`, `run_batch`, or
`session`. Separate sessions only share the profile, so this affects every
session launched on that profile.

## Configuration source of truth

Every launcher-managed setting lives in **one file, `~/.claude-launcher/.claunch.yaml`**, which
the launcher reads live at launch — there is no separate "export" step, because
this file *is* the state. It holds the profile list, each profile's `harness`,
`env`, `parent` and Claude `provider`, the default `template`,
and provider/harness definitions:

```yaml
version: 2
template:
  auto_compact_at: 400000
  harness_options:
    claude:
      env:
        CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS: "0"
profiles:
  company:
    harness: claude
    env:
      COMPANY_REGION: "eu"
  company_work:
    parent: company
    env:
      CLAUDE_CODE_AUTO_COMPACT_WINDOW: "200000"
  personal:
    harness: pi
    env: {}
shared:
  marketplaces: [snflkd/fluent-korean]
  plugins: [fluent-korean@fluent-korean]
  settings:
    outputStyle: fluent-korean:fluent-korean
```

A profile **exists** when its directory exists; this file holds the config
attached to it. Commands write here as you go (`env`, `parent`, `set-provider`,
`create`, `remove`), and on every run the launcher reconciles: it **materializes**
any profile the file declares but whose directory is missing (creating and
seeding it), so a config copied to a new machine just works — no import command.

```bash
cp ~/.claude-launcher/.claunch.yaml  /backups/                 # back it up / version it / copy it
# on the new machine, drop it in place; the next command creates the dirs:
claunch list
claunch login work                            # tokens are per-machine (below)
```

Past two or three machines, copying stops being fun — point them all at a
[profile sync server](#profile-sync-server) and run `claunch sync` instead.

**Launcher-managed tokens are never stored here** — each profile has one
per-machine secret file. Run `claunch login` for OAuth harnesses or
`claunch set-token` for Pi/Claude providers on each machine. A plaintext provider
token placed manually in an `env` block is still plaintext (see the
[secrets note](#api-providers-third-party-backends)).
The file always sits in the launcher home (`<CLAUDE_LAUNCHER_HOME>/.claunch.yaml`),
so moving the home with `CLAUDE_LAUNCHER_HOME` moves the config file with it. It
has no path override of its own: the former `CLAUDE_LAUNCHER_SYNC_FILE` is
ignored, and a config file at the old default `~/.claunch.yaml` is not read —
copy it to `~/.claude-launcher/.claunch.yaml`. The daemon does not start in a
home without this file: it prints `error: config file ... not found` and exits
(code 3), and `claunch daemon start`/`restart`, the restart API and the restart
gate refuse before they stop the running daemon.

**Pruning.** Reconciliation only ever *creates* directories. To delete local
profile directories that the file no longer lists (the destructive direction),
run it explicitly:

```bash
claunch prune --dry-run        # show orphan dirs (not declared in ~/.claude-launcher/.claunch.yaml)
claunch prune                  # delete them
```

**Editing it over HTTP (`/api/config/doc`).** The daemon serves the same file
to a settings page behind its usual login (Bearer token or dashboard cookie).
`GET /api/config/doc` answers `{"doc", "hash", "machine", "credentials"}`: the
parsed file as JSON, the sha256 of its bytes, the host name, and per profile
`{"kind": "token"|"oauth"|"none", "has_token"}` -- `token` when the profile's
harness reads `.launcher-token`, `oauth` when the harness keeps its own login.
`POST /api/config/doc` takes `{"base_hash", "ops"}`, where each op is
`{"op": "set", "path": [...], "value"}` or `{"op": "delete", "path": [...]}`
(string keys address mappings, integers sequence items; `set` creates missing
mappings). A `base_hash` that no longer matches the file is 409 with the
current hash; a result that fails the config file's load checks is 422 and
nothing is written; otherwise the file is saved atomically and the new
`{"doc", "hash", "created_profiles"}` comes back. A profile the ops declare
that has no directory here is created and finished as `claunch create`
finishes one (seed, parent's skills/MCP, shared plugins) and, unless the body
says `"install": false`, gets the MCP server and skills (`claunch install
<profile>`); `created_profiles` has one `{"profile", "config_dir", "setup",
"installed", "error"}` row per profile created (`installed` is `null` when the
install did not run). A failed step is reported in its row and does not undo
the write. `install` other than `true`/`false` is 400. `GET`/`PUT /api/config/profiles/<profile>/token`
reads and stores a token-kind profile's `.launcher-token` (`{"token"}`); an
`oauth` profile is 400. On a profile with a key pool the `PUT` replaces the
selected key's token inside the pool, as `claunch set-token` does, so the next
launch keeps it; the rest of the pool (`.launcher-keys.json`) is not
synchronised by this route. A token the pool already holds under another key
is 409. Token values never appear in `/api/config/doc` or in a
`PUT` answer.

## Profile sync server

Copying `~/.claude-launcher/.claunch.yaml` by hand works for two machines and stops scaling at
three. `claunch sync` reconciles that file with a **sync server** — a small
service that holds one shared document per namespace — so every machine ends up
with the same profiles, providers and template.

What travels is **configuration only**. OAuth credentials and launcher tokens
never leave the machine (run `claunch login` or `set-token` on each host), and the
`daemon` and [`workspaces`](#workspaces-where-a-session-may-be-spawned) blocks
stay local too: ports, bind host, the relay token and absolute directory paths
describe *that* machine, not the profile set.

### Client setup

Describe the server in `~/.claude-launcher/.claunch.yaml`:

```yaml
sync:
  url: https://sync.example.com
  namespace: alice              # which document on the server
  token: "..."                  # better: CLAUNCH_SYNC_TOKEN in the environment
  # sections: [template, provider, providers, profiles, harnesses]   # the default
  # verify_tls: true
  # allow_insecure: false       # required to sync over plain http off-loopback
```

Then:

```bash
claunch sync                    # --mode merge (the default)
claunch sync --mode up          # local wins: push this machine's config
claunch sync --mode down        # server wins: overwrite local config
claunch sync --dry-run          # show both sides' changes, write nothing
claunch sync --status           # local config + pending changes, no network
```

| Mode | Direction | What it does |
| ---- | --------- | ------------ |
| `merge` | both | Three-way merge, then push the result. The default. |
| `up`    | local → server | Replaces the server document with this machine's sections. |
| `down`  | server → local | Replaces the local sections with the server's. Local-only edits are discarded. |

**A pulled profile is finished like `claunch create`.** When a sync brings in a
profile this machine has no directory for, it creates the directory, seeds
Claude's global config, copies the parent's skills and MCP servers (Claude
harness with a `parent`), applies the shared plugins, and then asks create's
question — `install the MCP server and skills into 'lab'? [Y/n]` — once per new
profile. In a managed session or without a terminal it does not ask and prints
`run 'claunch install lab'` instead; `--install` / `--no-install` answer it for
every new profile.

### How `merge` decides

It is a real three-way merge, not a union. Each machine caches the last state it
agreed on with the server (`<launcher home>/sync-base.yaml`) and uses it as the
merge base, which is what makes **deletions propagate**: a profile you removed
here is *gone*, not resurrected by the next machine that still has it.

- Changed on one side only → that change is taken.
- Changed on both sides, identically → nothing to decide.
- Changed on both sides, differently → a **conflict**: reported by path, and
  resolved by `--prefer local` (default) or `--prefer remote`.

Pushes are guarded by a revision. If another machine wrote while you were
merging, the server rejects the push and `claunch sync` merges again on top of
the winner and retries — so a race costs a round trip, never a lost edit.

```console
$ claunch sync
synced 'alice' with https://sync.example.com  (mode: merge)
  conflicts (1, kept local):
    ! profiles.work.env.REGION   local='apac'  remote='us'
  local changes (~/.claude-launcher/.claunch.yaml):
    + profiles.lab
  pushed to server:
    ~ profiles.work.env.REGION
  revision: 5
```

A pulled profile is **materialized immediately** — its `CLAUDE_CONFIG_DIR` is
created (Claude profiles are seeded), so it is usable after the matching
`claunch login`/`set-token`. A pulled *deletion* only removes the declaration: as everywhere
else in the launcher, deleting a directory is explicit, so run `claunch prune`
to finish the job.

### Running the server

```bash
claunch sync-server user add alice       # prints the token once; only its hash is stored
claunch sync-server serve --port 8378    # foreground; put it behind TLS in production
```

| Command | Description |
| ------- | ----------- |
| `sync-server serve` | Run the server (`--host`, `--port`). |
| `sync-server user add <name>` | Create an account, print its token once (`--namespace NS`, repeatable, `*` for all). |
| `sync-server user ls` | List accounts and the namespaces they may sync. |
| `sync-server user token <name>` | Issue a new token, invalidating the old one. |
| `sync-server user namespaces <name> <ns>...` | Replace an account's namespace list. |
| `sync-server user rm <name>` | Remove an account (documents are kept). |
| `sync-server docs` | List stored documents, revisions and last writer. |

Accounts are stored in `<data dir>/users.yaml` (default
`<launcher home>/sync-server`, override with `CLAUNCH_SYNC_SERVER_DIR` or
`--data-dir`); documents live beside them under `docs/`. **Tokens are stored
SHA-256 hashed**, so a leaked `users.yaml` does not hand over anyone's config;
the plaintext is shown once at `user add` / `user token` time. An account may
only touch its own namespaces — anything else is a 403, whether or not the
namespace exists.

The server also runs standalone, without the rest of the CLI:

```bash
python -m claude_launcher.syncserver --host 0.0.0.0 --port 8378
```

It speaks plain JSON over HTTP and stores documents opaquely, so a launcher
upgrade that adds config keys needs no server change:

| Route | Purpose |
| ----- | ------- |
| `GET /api/sync/health` | Liveness (the only unauthenticated route). |
| `GET /api/sync/whoami` | The calling account and its namespaces. |
| `GET /api/sync/doc/{ns}` | `{"revision": N, "doc": {...}, "updated_at": ..., "updated_by": ...}`; revision `0` when the namespace has no document. |
| `PUT /api/sync/doc/{ns}` | Body `{"revision": <what you read>, "doc": {...}}`; `409` with the winning document if the revision is stale. |
| `DELETE /api/sync/doc/{ns}` | Drop a namespace's document. |

**Secrets note.** Provider auth tokens live in `~/.claude-launcher/.claunch.yaml` (see the
[providers section](#api-providers-third-party-backends)), so they are part of
what syncs. `claunch sync` therefore refuses plain `http` to anything but
loopback unless you set `sync.allow_insecure: true`; put the server behind TLS,
or keep provider tokens out of the synced sections.

### Worked scenarios

#### 1. One person, several machines

A desktop that already has the profiles, a laptop that should match it, and a
small VPS in between. **On the VPS, once:**

```bash
uv tool install claude-launcher
claunch sync-server user add alice
#   created user 'alice' (namespaces: alice)
#   token (shown once — the server stores only its hash):
#     N2I6WmX2r7pQ...                       <- copy this now; it is never shown again
claunch sync-server serve --host 127.0.0.1 --port 8378
#   then front it with nginx/caddy for TLS -> https://sync.example.com
```

**On the desktop** (the machine whose config wins first). Add to `~/.claude-launcher/.claunch.yaml`:

```yaml
sync:
  url: https://sync.example.com
  namespace: alice
```

```bash
export CLAUNCH_SYNC_TOKEN=N2I6WmX2r7pQ...    # ~/.bashrc, or a secret manager
claunch sync --dry-run                       # look before you leap
claunch sync --mode up                       # publish this machine as the baseline
#   synced 'alice' with https://sync.example.com  (mode: up)
#     pushed to server:
#       + profiles
#       + template
#     revision: 1
```

**On the laptop** — same `sync:` block, same token, then:

```bash
claunch sync --mode down     # the server is authoritative on a fresh machine
claunch list                 # the profiles are here, directories already created
claunch login work           # ...but log in per machine: tokens never sync
```

**From then on, on either machine**, one command in both directions:

```bash
claunch sync                 # merge
claunch sync --status        # what is pending locally, without touching the network
```

#### 2. A team sharing one profile set

Two people, one shared namespace `team-infra`, plus a private namespace each.
**On the server:**

```bash
claunch sync-server user add alice --namespace alice --namespace team-infra
claunch sync-server user add bob   --namespace bob   --namespace team-infra
claunch sync-server user ls
#   alice  namespaces: alice, team-infra
#   bob    namespaces: bob, team-infra
#   documents: (none yet)
```

Two accounts, two tokens, and both may write the *same* document — that is the
whole point. Each member puts the shared namespace in their `~/.claude-launcher/.claunch.yaml`:

```yaml
sync:
  url: https://sync.example.com
  namespace: team-infra
```

```bash
claunch sync                 # first run pulls the team's profiles
```

Bob adds a provider definition to his `~/.claude-launcher/.claunch.yaml` and shares it:

```bash
claunch sync
#   synced 'team-infra' with https://sync.example.com  (mode: merge)
#     pushed to server:
#       + providers
#     revision: 2
```

Alice picks it up on her next sync, without having touched providers herself:

```bash
claunch sync
#   local changes (~/.claude-launcher/.claunch.yaml):
#     + providers
#   revision: 2
```

If they both changed the *same* key since their last sync, the second one to
run gets a conflict and keeps their own value:

```console
$ claunch sync
synced 'team-infra' with https://sync.example.com  (mode: merge)
  conflicts (1, kept local):
    ! profiles.work.env.REGION   local='apac'  remote='us'
  pushed to server:
    ~ profiles.work.env.REGION
  revision: 5
note: re-run with '--prefer remote' to resolve conflicts the other way
```

**Keeping a personal set *and* the team set on one machine:** give them separate
launcher homes rather than switching `namespace` back and forth. The merge base
is one file per launcher home, so alternating namespaces in a single home throws
it away each time — merges silently degrade to a union and deletions stop
propagating (`claunch sync --status` says `no base for this server yet`).

```bash
# personal (the default home)
claunch sync

# team, fully separate state (its own profiles, config file and merge base;
# the config file is ~/.claude-launcher-team/.claunch.yaml)
export CLAUDE_LAUNCHER_HOME=~/.claude-launcher-team
export CLAUNCH_SYNC_URL=https://sync.example.com   # the new file has no sync: block
export CLAUNCH_SYNC_NAMESPACE=team-infra
claunch sync --mode down                           # first run on an empty home
```

#### 3. Disposable machines (CI, containers)

A fresh container needs the config but has no `~/.claude-launcher/.claunch.yaml` to edit and must
never push. Every setting has an env override, so **no file editing at all**:

```bash
export CLAUNCH_SYNC_URL=https://sync.example.com
export CLAUNCH_SYNC_NAMESPACE=team-infra
export CLAUNCH_SYNC_TOKEN="$SYNC_TOKEN"        # from the CI secret store

claunch sync --mode down                       # config only, one way
claunch list                                   # the synced profiles, dirs created

claunch set-token work "$CLAUDE_OAUTH_TOKEN"   # the login is a separate secret
claunch run work -- -p "review the diff on this branch"
```

`--mode down` is the whole contract here: it pulls and never pushes, so a
throwaway machine cannot corrupt the shared document. It also refuses to run
when the namespace has no document yet, rather than "winning" with an empty one
and undeclaring every profile. No `sync:` block is ever written to disk — the
env vars are read fresh on each command.

Give CI its own account if you want to be able to revoke it alone:

```bash
claunch sync-server user add ci-runner --namespace team-infra
claunch sync-server user token ci-runner   # rotate; the old token dies instantly
```

## Managed sessions (tmux-style daemon)

`claunch` can run harnesses (`claude` first; any CLI agent via config) inside
**daemon-managed PTY sessions** — a tmux-server equivalent that also works on
Windows (ConPTY). Sessions belong to a background daemon, so they survive the
terminal that created them, can be driven programmatically (`send-keys` /
`capture-pane` / `wait-for`), and are viewable live in the browser.

```bash
claunch new-session -s work --profile work     # daemon auto-starts, claude spawns in a PTY
claunch send-keys work "fix the failing test" Enter
claunch wait-for work --idle --timeout 600     # block until claude stops producing output
claunch capture-pane work                      # print the rendered screen
claunch attach work                            # take over interactively (Ctrl+] detaches)
claunch sessions                               # list sessions + status
claunch kill-session work
```

`attach` is the tmux moment: your terminal goes raw and mirrors the session
1:1 — keystrokes go to the PTY, output paints locally, and the session resizes
to (and follows) your terminal. `Ctrl+]` detaches; the session keeps running
in the daemon, and you can reattach later from any terminal (or watch the same
session in the browser at the same time — viewers are just subscribers).
One viewer at a time sizes the session: `attach` takes the size as it
attaches, and a browser tab that opens the session afterwards mirrors that
grid and shows a **take size** button in the terminal header instead of
resizing it. If another viewer takes the size while you are attached, your
terminal stops resizing the session; detach and attach again to take it back.
`new-session --attach` (`-a`) creates a session and drops you straight into
it, so `claunch new -a --profile work` feels like plain `claude` — except the
session survives closing the terminal.

While attached, `Ctrl+C` (and everything else) goes to the program inside,
exactly like tmux/ssh — so hitting it twice quits *claude itself*, ending the
session. That's not the attach killing anything, and it isn't fatal either:
`claunch respawn <name>` relaunches the session with `--resume` of its pinned
conversation, picking up where it left off (the web UI's **resume** button on
an exited session does the same). `Ctrl+]` is the one key the
bridge keeps for itself — chosen precisely because nothing else uses it.

That `send-keys → wait-for → capture-pane` triple closes the automation loop:
external scripts (or another agent) can drive interactive claude sessions
without a human at the keyboard.

### Building one from a form (`--wizard`)

`new-session` spells every field out as a flag, which is what makes it
scriptable and what makes it hard to type — the profile, directory,
role, mesh, workflow and worktree are all **closed sets the daemon already
publishes**, and typing them from memory is guessing at names a picker could
show. `--wizard` opens exactly that picker in the terminal you are standing
in: the web dashboard's create form, minus the browser.

```bash
claunch new-session --wizard          # every field, from its list
claunch new -s api --wizard           # flags typed alongside pre-fill the form
```

```
claunch new-session

   Name            api
 > Profile : Harness  work/claude
   Borrow          (this profile's own token)
   Null token      no - inject the profile's token
   Project         default
   Directory       this directory  F:\works\claude-launcher
   Worktree        (none) - work in the directory as it stands
   Role            (no role)
   Resume          (new conversation)
   Fork            needs a conversation to fork
   Args            (extra harness flags)

  START IT WORKING
   Mesh            (none)
   Workflow        (none)
   Opening task    typed in once it has booted - what it is for

  AFTERWARDS
   Restore         (daemon default)
   Attach          no - leave it running in the daemon
   [ Create session ]

  which login and config the harness runs under ('claunch list')
  up/down move   left/right change   Enter open   Ctrl+S create   Esc cancel
```

`↑`/`↓` move, `←`/`→` change an answer in place, `Enter` opens the full list
for the field under the cursor (type a letter to jump inside it), `Ctrl+S`
creates, `Esc` backs out having created nothing. The form paints on the
alternate screen, so it leaves your scrollback as it found it.

**Everything with an answer set is multiple choice**, including the two
questions the flags can barely ask:

- **Worktree** — offered only inside a repository, with *no worktree*, *a new
  one* (auto-named after the pane and the time), *a new one you name*, and
  every launcher worktree already on disk, since returning to one is the
  common case a name exists for. It replaces the `[y/N]` prompt that would
  otherwise fire *after* the command line was already committed. Picking an
  existing one reveals **Update** — a checkout you come back to is as far
  behind as the day you left it — which rebases it onto a branch you pick
  (defaulting to the one the checkout was cut from, usually `master`; local
  only, no fetch). Uncommitted work, or a rebase that conflicts, **refuses the
  launch**: the rebase is aborted, nothing is created, and the checkout stays
  exactly as you left it — an agent must never wake up mid-conflict in a mess
  it did not make. By flag: `--worktree=NAME --rebase-onto BRANCH`.
  Picking a *new* one reveals **Branch from** instead — where the new branch
  starts: the main checkout's HEAD (the default, named with the branch it is
  on, which is not always the trunk), another worktree (its checked-out
  branch; committed work only), or a branch. By flag:
  `--worktree=NAME --branch-from REF`. The two rows answer the two kinds of
  checkout and never appear together: `--branch-from` is refused for a
  worktree or branch that already exists (it keeps its own branch) and
  together with `--rebase-onto`. (`--rebase-onto` on a new worktree still
  sets its start, as it always has, so older scripts keep working.) The web
  form's Worktree row asks the same two questions the same way.
- **Attach** — whether to take this terminal over the moment it starts
  (`Ctrl+]` detaches, and the session lives on either way).

The rest is the same list the daemon would have checked afterwards, so a mesh
that does not exist or a workflow not declared in that directory is never
offered rather than refused once the session is half arranged. Fields that do
not apply grey out rather than vanish: `Fork` says *needs a conversation to
fork* until you pick one under `Resume`; `Role`/`Resume`/`Null token` are
Claude-only; `Borrow` remains open for Claude and API-key harnesses and greys
for OAuth/none harnesses. `Profile : Harness` is the only execution selector;
use `claunch set-harness` to change a profile's default. `Borrow` candidates
are base profiles validated for the selected harness and current credential
state. New-session and reborrow forms fold the selected base profile into
their own-token choice. Spawn forms retain that profile as an explicit lender
because their empty choice inherits the parent's authentication; selecting it
lets the child use the selected profile's authentication when the parent is
borrowing another profile or running with `--null`. `Borrow` and `Null token`
are
`--borrow`/`--null` as rows — and since the daemon refuses
the pair outright, saying yes to null greys the borrow row and resets it,
so the form can never offer a combination the flags would error on.

Flags the form does not show — `--env KEY=VALUE`, `--cols/--rows`,
`--detached` — are left exactly as you typed them.

**`spawn` has one too**, and it is deliberately shorter — a child is a copy of
its parent, so the form only asks what a child may be asked:

```bash
claunch spawn --wizard
```

```
claunch spawn

 > Parent          lead  idle, work, /work/repo
   Name            (auto)
   Profile : Harness  the child inherits its parent's selection (spawn.allow_profile)
   Borrow          the child authenticates as its parent does (spawn.allow_profile)
   Null token      no - authenticate as the parent does
   Project         (the parent's: default)
   Workspace       (the parent's directory: /work/repo)
   Args            the child runs its parent's args (spawn.allow_args)

  START IT WORKING
   Mesh            (the parent's: team)
   Handle          (the session name)
   Role            (no role)
   Connect         (the whole mesh)
   Workflow        (none)
   Opening task    typed into the child once it has booted - what it is for

  AFTERWARDS
   Attach          no - leave it running in the daemon
   [ Spawn child ]

  child of this one: 1 running, 3 left (depth 0/3)
  up/down move   left/right change   Enter open   Ctrl+S create   Esc cancel
```

Every inherited field the policy can unlock is a row here, and a locked one
is **greyed out with the key that opens it** rather than hidden — the form is
also how a person learns what the policy currently is. `Profile` and
`Borrow` open together under `spawn.allow_profile` (both decide whose login
the child holds); `Null token` (`--null`) is never gated, because it takes a
credential away rather than granting one — and saying yes to it greys the
borrow row, exactly as in the other form; `Args` opens under
`spawn.allow_args` and **replaces** the inherited command line.
**Project** is the one row here the policy has no say in: filing a child under
a project is a label on the roster, not a change to what runs, so it is never
greyed. Left alone it travels as nothing and the child is filed under its
parent's project. Naming one moves the **Workspace** row to that project's
default workspace, which is the one consequence a project has at spawn time —
and that move *is* gated, by the same `spawn.allow_workspace` as the row it
moves, so under a shut gate the row stays where it is and the child stays with
its parent.
There is still no free-text directory row (a registered **workspace** is the
vouched-for exception). But there *is* a **Worktree** row, and it is the row
a fleet needs: two children
of one parent in the parent's checkout edit each other's files mid-edit, and a
worktree of that repository is the only directory a child may have that is
nobody's workspace — allowed because it is derived from where the parent
already stands, not a path anybody typed (`spawn.allow_worktree`, on by
default; the same reasoning as `allow_workspace`). The daemon cuts it from the
parent's repository — or from the workspace the child was sent to — so it
works with a remote daemon, and agents get the same field on their `spawn`
tool. The spawn field takes three kinds of value: `auto` (a new checkout of
its own, named `<parent>-<child>-<stamp>` since the daemon has no Herdr pane to
name a checkout after), `none` (no checkout of its own — the parent's
directory, the same as leaving it out) and any other word (the worktree of that
name, re-entered when it exists). `""` and `true`/`false` — as a string or a
boolean, in any case — are refused with that list, and `auto`, `none`, `true`
and `false` cannot name a worktree anywhere (claunch-ouvjx). Reusing one
offers the same **Update** rebase as `new-session`'s form, defaulting to the
parent's own branch — and a rebase that cannot be done cleanly refuses the
spawn with nothing created. By flag: `claunch spawn --worktree auto` (or
`none`, or `--worktree NAME --rebase-onto BRANCH`). A new one offers **Branch from** — start the child's
branch on another worktree or branch (`--branch-from REF`, `branch_from` on
the agents' `spawn` tool).

**Parent** is the field that has no equivalent in the other form, and it is
why this one exists. `spawn` normally reads its parent from
`$CLAUNCH_SESSION`, which is set for agents and for nobody else — a person at
a terminal has to name one. The form also reads that parent's
[spawn budget](#agents-that-build-their-own-team-spawn--hierarchy--member-graph)
and prints it under the cursor, so a session with no slots left says so on its
own row instead of refusing a filled-in form. What
[`spawn.allow_profile` / `allow_workspace`](#agents-that-build-their-own-team-spawn--hierarchy--member-graph)
leave locked is greyed out with the config key that would open it, rather than
hidden.

The list is ordered by what can actually take a child. Your own session leads
when you have one (`spawn` inside a session means *this* session, so the form
opens on the answer the bare command would have given); then the sessions that
can spawn; then the ones that cannot. An **exited** session is greyed out with
`respawn it first` — the daemon refuses a child of one outright, and offering
it as the default is offering a launch that is already lost. Names break the
tie and are read as numbers, so `s9` comes before `s10` instead of after it.

**Mesh** defaults to *the parent's own* (opening one for the pair if it is in
none) — that is what `spawn` means by leaving it out, so it is the first
entry, not an empty box. `- no mesh at all` is a deliberate answer beside it,
and picking it takes the handle and the roster with it. **Connect** lists that
mesh's members minus the parent, since a child can always reach its parent
anyway.

It is a form, so it needs somebody to fill it in: both are refused outside an
interactive terminal, and both are refused from inside a managed session —
an agent has its parent in `$CLAUNCH_SESSION` and needs no list to pick from,
and a form painted into its PTY would hang the session it was creating.

### Session commands

| Command | Description |
| ------- | ----------- |
| `new-session` (`new`) | Spawn the harness owned by required `--profile P` in a managed PTY. `--wizard` uses one `Profile : Harness` picker and picks every other field (see [Building one from a form](#building-one-from-a-form---wizard)); by flag: (`-s NAME`, `--profile P`, `--model M`, `-c CWD`, `--cols/--rows`, `--env K=V`, `--restore/--no-restore`, `--role R` with `--mesh`, Claude-only `--resume [S]`/`--fork-session`, `--worktree[=NAME]`/`--no-worktree`, `--rebase-onto BRANCH` (reused worktree), `--branch-from REF` (new worktree), `--kind WORD` (what the session is for, e.g. `pi-durable`: shown beside its harness, filterable with `GET /api/sessions?kind=`, not inherited by spawned children), `-a/--attach`; trailing args pass through). Also **what it is for**: `--mesh M --connect H` (the session joins under its own name; `--as HANDLE` is deprecated and ignored with a warning — claunch-exo1o), `--workflow W --context C`, `--task "..."`. `--harness` remains only as a deprecated, refused compatibility flag. **Yours, not an agent's**: refused from inside a managed session, which should use `spawn` (`--detached` overrides). |
| `spawn`               | Create a **child** of a session by hand, exactly as its agent would — same endpoint, same policy. `--wizard` uses the inherited or allowed replacement `Profile : Harness`; by flag: (`--parent S`, `-s NAME`, `--profile P` when allowed, `--model M` when `spawn.allow_args` permits it, `--mesh M`, `--role R`, `--connect HANDLE` (the child joins under its session name; `--as HANDLE` is deprecated and ignored with a warning), `--workflow W`, `--task "..."`, `-w/--workspace NAME`, `--worktree NAME --rebase-onto BRANCH` or `--branch-from REF`). `--harness` is refused; changing an allowed profile is the only way to change the child harness. `--mesh` defaults to the parent's own. |
| `sessions` (`lss`)    | List sessions: name, status (`starting/busy/idle/exited`), harness (`pi/pi-durable` when a kind was declared), profile, size, cwd, and `\| <progress>` when the session published one. Children are indented under the session that spawned them. |
| `attach [S]` (`a`, `attach-session`) | Mirror a session into this terminal, tmux-style; detach with `Ctrl+]` (session keeps running). Omit `S` when exactly one session is running. `-t S` also accepted. |
| `respawn S [-a]`      | Relaunch an exited session under its own name — claude comes back with `--resume` of its pinned conversation, so quitting it by accident (double `Ctrl+C` while attached) is recoverable. `-a` attaches right away. Also a **resume** button in the [web UI](#web-ui--http-api). |
| `migrate-session S`   | Move a session to another checkout: `--worktree [NAME]` cuts (or reuses) a worktree of its own repository, `--to DIR` moves it anywhere else — the daemon stops it, carries its claude conversation's transcript, moves its cflow v2 run slots, and relaunches it there. `--children` moves the descendants standing in the same directory too; `--project P` also re-files the session under that project (its cflow runs and future beads issues follow the new directory; followers keep their own project); the result line names the project and the run slots that travelled; `-a` attaches. Also a **Move to checkout** picker in the web UI's session panel, with the same project picker beside it (keep the current filing unless one is chosen — `default (unfiled)` puts it back). |
| `reborrow S [NAME]`   | Restart a token-capable session on another answer to "whose token": base profile `NAME` borrows its shared token (`--borrow`), `--none` uses the runtime profile's own, and Claude also supports `--null`. Stops and relaunches the session — same name, same conversation, same directory. `-a` attaches. The Web detail pane's **Borrowed auth** picker includes live credential validation. |
| `skip-permissions S on\|off` | Restart a session with claude's `--dangerously-skip-permissions` added (`on`) or removed (`off`) — the flag lives in the definition's args, so toggling it stops and relaunches the session: same name, same conversation, same directory. `-a` attaches. Also a **Permissions** toggle in the web UI's session panel. |
| `send-keys [-l] S KEYS...` | tmux semantics: `Enter`, `Escape`, `Tab`, `C-c`, `M-x`, `Up`... are keys; everything else is literal text. `-l` sends all args literally. `-t S` also accepted. |
| `progress [-t S]`     | Publish (`--stage`, `--done N --total M`, `--active K`, `--text`, `--file`, `--url`), clear (`--clear`) or print (no field) a session's progress line; `S` defaults to `$CLAUNCH_SESSION`. Each publish replaces the record. It shows in `claunch sessions`, the session list API (`progress`) and the dashboard rail and detail panel; `--file` is shown, never opened. A program inside the session's terminal publishes the same record by writing `ESC ] 777;claunch;progress;<JSON> BEL` (`{}` clears); the daemon takes that sequence out of the output before any screen sees it. API: `GET/POST/DELETE /api/sessions/S/progress`. |
| `notice S TEXT...`    | Show a line for a few seconds to whoever is *watching* `S` -- drawn over row 1 of a `claunch attach` terminal, as a banner on the web terminal -- without typing anything into the session (`--ttl SECS`, `--level info\|warn\|error`). The operator's form of `POST /api/sessions/S/notice`; `deliver`/`send-keys` are for the agent, this is for the person. |
| `capture-pane S`      | Print the current rendered screen (`--history` for scrolled-off lines, `--json` for lines + cursor + status). |
| `transcript ls\|path\|show\|search` | Read the conversation a session's harness keeps on disk — the record `capture-pane` cannot reach, because a claude session repaints its screen instead of scrolling it and nothing older than the last frame is in any scrollback. `ls` lists the sessions that have a transcript (path, size, mtime), `path S` prints one file's path, `show S` reads a page of it (`--limit`, `--before SEQ` walks backwards, `--prose` drops tool traffic), and `search PATTERN` says where something was said — across the recently written transcripts in the fleet, or in one with `--session S`. Each match carries the record's `seq`, which `show --before` reads in context. The same files and the same byte-offset index behind the web UI's transcript page. |
| `wait-for S`          | Block until `--idle` (default) or `--exited`; `--timeout SECS`, `--idle-threshold SECS`. Exits 1 on timeout. |
| `rebrief [--session S] [--id ID \| --pack ID]` | Print the session's briefing re-derived from current daemon state: mesh memberships and roster, replies it owes, the cflow run it drives, parent/children, and its recorded opening `--task`. Managed claude sessions run it **automatically** — a `SessionStart` hook injected at spawn fires it after `/compact` and `/clear`, and claude reads the output back into context — so an agent's lost context is restored without the agent having to remember to ask. The same hook also posts the payload's `session_id` back to the daemon: `/clear` mints a new conversation id, and reporting it keeps the pinned conversation (what a daemon restart resumes, and what the transcript page reads) pointing at the conversation the session is actually in. Defaults to `$CLAUNCH_SESSION`; also the **↻ rebrief** button in the web UI, which opens the session's packs pane (below, "Sending a pack to a running session") with this block's preview and a send button that types it into the session's terminal. `--id` prints one block by the text id it was given with; `--pack mcp-<family>` prints an `mcp-*` prompt pack for the session (the MCP `rebrief` tool's `pack`), whether or not it was ticked at creation. |
| `quick-fork [S] [--as NAME] [--task T] [--mesh M] [--workflow W] [--input K=V]… [--inputs-file F] [--role R] [--sibling] [-a]` | Start a **copy** of `S`'s conversation as a child of it (`--sibling`: beside it, under `S`'s parent), marked `--- forked from here ---` (see [quick-fork and merge](#quick-fork-and-merge--a-scratch-copy-that-reports-back)). `S` defaults to `$CLAUNCH_SESSION`. The copy joins no mesh and drives no run unless `--mesh`/`--workflow` say otherwise; `.` means the origin's mesh and, for the workflow, the pair the origin's run declares (`default_child_cflow`). `--input`/`--inputs-file` give a v2 workflow's start inputs, as on `spawn`. `--role` sets the copy's role in that mesh; a second leader is refused. It always shares the origin's checkout. |
| `quick-fork merge [TEXT] [-f FILE] [-t COPY]` | The way back from a copy: with text (or `-f`), from inside the copy, the wrap-up is typed into the origin (or, when it has ended, the nearest live session above it) and the copy ends; without text (`-t COPY` from outside) the copy is asked to write one. With no live session above, nothing is typed, the wrap-up is saved beside the copy's record and the copy is kept (exit 1). |
| `handoff --to C [TEXT] [-f FILE] [-t D]` | Hand `D`'s work to `C` and end `D` — with text it happens now, without it `D` is asked to write one; `--cancel` withdraws a pending request. Detail-panel-only in the web UI, because it needs the target picked. |
| `kill-session S`      | Terminate a running session (`--force` skips graceful terminate). From inside a managed session it files a kill request for a person instead; if the target's run stands on its end decision the person is asked to answer 'end' there (`--skip-end-decision` or `--force` files the kill request anyway). Idempotent: an already-exited session is left alone — dropping a record is a different verb, below. |
| `reparent S PARENT`   | Move a session — with everything spawned under it — under another parent. The operator's form of the agents' `reparent` MCP tool, which is scoped to the caller's own subtree; this one is not. Refused for a cycle, an exited parent, or a move that would push any session past `spawn.max_depth`. Opens the session's edge to its new parent in every mesh the two share. Also a `↳` button on a rail card (beside the spawn `+`) and `↳ move` in the session header, which pick the new parent by name in a filtering combo box. |
| `detach S`            | End a session's parent/child relation: it becomes a root, its own children stay under it. The operator's form of the agents' `detach` MCP tool (scoped to the caller's own subtree). Cuts the private parent channel the daemon opened for the pair; there is no re-attach verb beyond `reparent`. Also a `detach` button on the detail panel's "spawned by" row. |
| `clear-sessions` (`clear`) | Drop the records of **all** exited sessions at once — running ones are untouched. They are kept indefinitely otherwise (a restart never discards them), so this is the explicit cleanup; `--logs` also deletes their session directories — the captured output, scratch and uploads (the same clean `archive` performs). Names are not freed either way: auto-assigned numbers come from a counter that only moves forward, so a cleared session's `sN` is never handed out again. |
| `resize S COLS ROWS`  | Resize the session's terminal. |
| `harnesses`           | List the declared harnesses (`claude`, `codex`, `pi`, `kimi`, `agent`, plus your own) and whether each is installed here. |
| `workspace add\|ls\|rm` (`ws`) | Register / list / unregister the directories a session may be spawned in — the web UI's Directory picker is exactly this list, and (unless `spawn.allow_workspace` is off) where an agent may send a child (see [Workspaces](#workspaces-where-a-session-may-be-spawned)). `add` defaults to the current directory and refuses one that does not exist. |
| `workspace check [--session S] [--issue ID] [--cwd DIR]` | Check the issue's repository, the session's registered repository, and occupancy of a linked worktree. Runs from any workspace without a local script; uses the running daemon without starting one. Exit 0: match; 1: mismatch; 2: cannot measure. |
| `workspace code [WS] [--worktree NAME] [--session S] [--install] [--stop]` | Open a workspace, one of its worktrees, or a session's directory in VS Code in the browser (code-server run by the daemon) and print the URL; with no workspace, list the running servers (see [VS Code in the browser](#vs-code-in-the-browser-one-code-server-per-workspace-and-worktree)). |
| `daemon start\|stop\|status\|restart` | Explicit daemon control. Commands run from your own shell auto-start an absent daemon, tmux-style; a managed session's shell never starts one (a `mesh send` there is queued until the daemon is up, other commands fail), and a daemon that is up but not answering is reported, never replaced. |
| `daemon token [--rotate]` | Print (or rotate) the API/web auth token. |
| `daemon config [KEY [VALUE]]` | Show or set daemon settings (stored in `~/.claude-launcher/.claunch.yaml`). |
| `daemon relay [KEY [VALUE]] [--relay HANDLE] [--remove HANDLE]` | Show or set the relay uplinks (reach this daemon from outside the LAN — see below). With no argument it lists every configured relay; `--relay` targets one of several (a new handle adds it) and `--remove` drops one. |
| `web [--open]`        | Print (and open) the web UI URL. |

### Named daemon instances (tmux `-L`)

Like tmux's `-L socket-name`, `claunch -L NAME ...` (or `CLAUNCH_DAEMON=NAME`)
targets a separate **daemon instance**: an independent server with its own
state directory (`~/.claude-launcher/daemons/NAME/` — sessions, meshes, auth
token, lock), its own ephemeral port (discovered via its `daemon.json`;
pin one with `CLAUNCH_DAEMON_PORT`), and its own relay identity (defaults to
`<hostname>-NAME`; override with `CLAUNCH_RELAY_NAME`). The default instance
keeps the classic `~/.claude-launcher/daemon/` directory and fixed port, so
nothing changes unless you opt in.

The default instance's id is `main` (the `@main` of a cflow2 run slot).
`claunch -L main ...` and `CLAUNCH_DAEMON=main` select it, so `claunch -L main
run ...` is `claunch run ...`: same launcher home, same config file
(`~/.claude-launcher/.claunch.yaml`), same daemon. `-L main` also returns a
shell that inherited another instance to the default one. `default` is
refused as an instance name; it is not an alias of `main`.

```bash
claunch -L test daemon start             # creates the 'test' instance
claunch -L test new-session -s scratch   # later starts of it are automatic
claunch -L test sessions                 # separate world from the default daemon
claunch -L test daemon stop
claunch daemon restart --all             # restart every RUNNING instance
```

`-L NAME` with a name that has no state directory yet is refused rather than
started, so a typo or a relay's directory label cannot bring up a stray
instance; only `claunch -L NAME daemon start` creates one, and it refuses a
name equal to a `daemon.relays[].name`.

`daemon restart --all` restarts the default instance and every named one that
is currently serving (stopped instances are skipped, not started) — the "pick
up new code everywhere" verb after an upgrade.

#### What an instance shares

Out of the box a named instance separates only its **daemon state**. Everything
else is shared with the default daemon:

| Item | Default for a named instance | Where it lives |
| --- | --- | --- |
| Daemon state (sessions, meshes, token, lock, log) | Own | `~/.claude-launcher/daemons/NAME/` |
| Port | Own (ephemeral) | its `daemon.json` |
| Relay identity | Own | `<hostname>-NAME` |
| Config file, profiles (logins, settings, plugins), global workflows, sync merge base | **Shared** | `~/.claude-launcher/` (config file `~/.claude-launcher/.claunch.yaml`) |

So `claunch -L test new-session --profile work` runs the *same* `work` profile, with
the same login, as the default daemon does.

#### Giving an instance its own home and config

To separate the rest, write the instance a **manifest** once:

```bash
claunch daemon instance create team \
    --home ~/.claude-launcher-team \
    --seed            # optional: start the new config as a copy of the current one
```

This writes `~/.claude-launcher/daemons/team/instance.yaml`:

```yaml
home: C:\Users\me\.claude-launcher-team   # omitted = shared launcher home
port: 8390                                # omitted = ephemeral port
```

The instance's config file is the one in its home
(`~/.claude-launcher-team/.claunch.yaml`); there is no separate config path.
From then on `-L team` alone is enough. Every command run as `claunch -L team
...` (or with `CLAUNCH_DAEMON=team`), the daemon it starts, and every session
that daemon launches use the manifest's home (and so its config file) and port. Nothing has
to be exported in your shell:

```bash
claunch -L team create work        # a 'work' profile inside the team home
claunch -L team login work         # its own login
claunch -L team new-session --profile work
claunch daemon instance show team  # what it shares and what it owns
claunch daemon instance ls         # every named instance at a glance
```

Details:

- **The config file goes with the home.** An instance with its own config
  file has its own home; one that shares the home shares the config file.
  Give only `--port` to pin the port and share both.
- **The daemon state does not move.** It stays in
  `~/.claude-launcher/daemons/NAME/` next to the manifest, even when `home:`
  points elsewhere. That way `daemon restart --all` and `daemon instance ls`
  still see every instance from a plain shell.
- **`--seed`** (with `--home`) copies the config file you are currently using
  to `<home>/.claunch.yaml`.
  It leaves out the `sync:` block, because the sync merge base is kept per
  launcher home, and it never overwrites an existing file. Profiles declared
  in the copy are created empty in the new home on first use. Logins are
  **not** copied: log in again under `-L NAME`.
- **The manifest wins over the environment.** The manifest is read from the
  home in effect before it applies (normally `~/.claude-launcher`, or
  `CLAUDE_LAUNCHER_HOME` if you set one). Its values then replace
  `CLAUDE_LAUNCHER_HOME` and `CLAUNCH_DAEMON_PORT`
  for that instance. To change an instance's home, edit its manifest or run
  `create --force`.
- **Two instances cannot share one home.** A manifest whose `home:` is
  already another instance's home is refused, both at `create` and when the
  instance starts. Such a pair would silently share profiles and the merge
  base.
- **Paths must be absolute** (`~` is allowed). The only keys are `home` and
  `port`. Any other key is an error, so a typo does not silently fall back to
  sharing. A manifest written by an older version with a `config:` key is
  refused with the path to copy the file to: move that file to
  `<home>/.claunch.yaml` and delete the key.
- A bad manifest stops every `claunch -L NAME` command with an error. It does
  not fall back to the shared home.
- A manifest changes nothing for a daemon that is **already running**. The
  daemon picks it up the next time it starts.

#### A separate git identity per instance

Sessions run `git` with the environment of their profile. An instance that has
its own config file can therefore commit under its own author. Point git's
global config at a per-instance file with `GIT_CONFIG_GLOBAL` (git 2.32 or
later), set in the profile's common `env` (see
[Per-profile environment variables](#per-profile-environment-variables)):

```ini
# ~/.gitconfig-team — the team instance's global git config
[include]
	path = ~/.gitconfig          # keep the shared settings (aliases, credentials)
[user]
	name = team-bot
	email = team-bot@example.com
# [core]
# 	sshCommand = ssh -i ~/.ssh/id_team -o IdentitiesOnly=yes   # separate push key
```

```yaml
# ~/.claude-launcher-team/.claunch.yaml (the instance's config file)
template:
  env:
    GIT_CONFIG_GLOBAL: /home/me/.gitconfig-team
```

Do the same in the default config file with its own file (for example
`~/.gitconfig-main`) when the default daemon's sessions should also commit
under a fixed identity.

- The template's `env` applies under every profile of that config file and
  reaches every harness (Claude, Pi, Codex, ...), so this one entry is enough.
- A profile that should not use it writes the key with no value
  (`claunch -L team env work --clear GIT_CONFIG_GLOBAL`); one that needs
  another identity sets its own value.
- The value is read when a session starts. Sessions that are already running
  keep their old environment until they are restarted. A daemon restart is not
  needed.
- Commands you run in your own shell are unaffected and keep using
  `~/.gitconfig`.
- Check the result from inside a session with `git config user.email`.

### Who may restart or stop the daemon

`claunch daemon restart` and `claunch daemon stop` are **operator commands**.
A restart takes every attached terminal and every managed session down with
the daemon, so **an agent session has no authority to run either command on
its own** — it asks the operator instead, and this holds however the agent
comes across the command (this README, `--help`, a hint printed by another
`claunch` command). The CLI enforces the split for `restart`: run from inside
a managed session (`CLAUNCH_SESSION` set) it restarts nothing on the spot and
files a **restart request** that the operator approves or rejects in the web
UI; an unanswered request counts as approved after its timeout
(`daemon/restart_gate.py`). `stop` is not gated, so an agent must not run it
at all. A cflow step that declares a `restart:` script (this repository's
`tools/restart_live.*`) is the one sanctioned path from a workflow: the
daemon's RestartClock runs the script, not the agent's shell.

The gate is enforced in the CLI, by design: an operator's shell keeps its
immediate `claunch daemon restart`, and the daemon does not try to tell a
human's Bearer token from a session's. That leaves ways around the gate that
are technically open and **off-limits to an agent all the same**: running the
command with `CLAUNCH_SESSION` unset, running `claunch daemon stop`, posting to
`/api/daemon/shutdown` or `/api/daemon/restart` with the token, or wrapping the
command in a script. Each of them is the operator's call, and an agent that
needs a restart asks for one.

Instances make multi-endpoint setups testable on one machine: two named
instances are two full daemons that can join the same mesh through a relay,
exactly like two hosts would (`tests/test_multi_daemon_mesh.py` drives that
end-to-end).

### The machine test window (`claunch window`)

All test runs on one machine queue for one window held by the daemon:
targeted runs share it as far as `window_worker_budget` has workers left
(one grant per session, `window_targeted_per_session`), a sweep runs alone,
and the xdist width each grant may use comes out of the same budget.
pytest takes the window by itself (the `claunch_window` plugin, or this
repository's `tests/conftest.py`). Any other test command runs under
`claunch window run [--workers N] -- <command>`, and the granted width is in
`$CLAUNCH_WINDOW_ADVISORY_N` for the command's own concurrency option (node
`--test-concurrency`, cargo `--test-threads`, ...). When the daemon cannot be
reached the acquisition fails; there is no file-lock fallback.

`claunch window run --no-lend` waits for this machine's window: the request
is never lent to the worker pool or a peer. In a session, a `window run` is
kept in the session's open windows (`window.json` `open_windows`, kept across
a daemon restart), and its place in the queue is kept while the session lives
-- past the 300 s a broken long-poll otherwise keeps it. The same session
calling the same command (fingerprint of its argv) in the same cwd takes that
place back instead of queueing again, and says which commit the result
measures, with a warning when HEAD moved since the request. Two or more such
places are not chosen between: `window run` exits 87 and lists them, and
`claunch window wait <request_id>` takes one (or shows the result of one that
ended). A live client's place is never taken. The session's reminder and the
restart notice carry an `open window:` line per record; an ended record is
told once, then dropped (claunch-yoqw5).

`claunch window run --detach -- <command>` hands the run to the daemon and
prints its id (`wd-` and 12 hex digits) at once (claunch-0wuyj). On Windows
a session's own children cannot leave the session's kill-on-close job, so a
plain `window run` ends when the harness exits or the daemon restarts; the
daemon starts the detached run's task process outside every session job
instead. The task process waits for the window, runs the command and keeps
its record in the session's directory (`sessions/<session>/window-tasks/`:
`<id>.json`, the command's output in `<id>.out`, at most 64 MiB with the
front cut, and `<id>.lock`, held while the task lives). `claunch window wait
<id>` follows a live run's output to its end and exits with its code, or
prints a finished run's; a dead run exits 70. With no daemon answering,
`--detach` and the run's own calls to the daemon (the window, the result, the
release) are tried again for `daemon.window_detach_retry` seconds (180) and
`--detach` exits 69 when none takes the run. The same session, cwd and
command while a run is live answer that run instead of starting another
(two: exit 87). A session kill, archive or remove ends the run's whole tree
(the task's named job on Windows, its process group and process walk
elsewhere), off the daemon's event loop. The run carries
`daemon.session_memory_hard_limit_mb` on a limit of its own (its named job on
Windows, a systemd scope elsewhere), so the harness's tree and the run's may
together hold twice it. It does not join the harness's memory job: that job
nests inside the session's kill-on-close job, and a member of a nested job is
a member of every job above it, so the run would end with the harness. The
session memory watch counts the run in the session's tree and ends the run
as a whole when it picks a process inside it; it is what holds the sum. Variables whose name looks like a
secret (`TOKEN`, `KEY`, `SECRET`, `PASSWORD`, ...) reach the command and no
file. A task process that finds itself in a kill-on-close job it did not make
refuses to run and files the run as `not_durable`.

A run can prepare its tree before it asks for the window (claunch-fdb2r,
`daemon.window_setup`, off by default; the Settings page has the switch,
`GET/PUT /api/window-setup-setting`). `claunch window run` and
`tools/changed_tests.py` then compare a stamp in the checkout's git dir
(`claunch-setup-stamp.json`) with the hashes of `.claunch/pool.yaml`,
`uv.lock`, `pyproject.toml`, `package-lock.json` and `pnpm-lock.yaml` and with
the presence of `.venv`/`node_modules`. When they differ, the run executes the
pool's setup plan for that tree (the file's `setup`, else the lockfile rule;
`pool_setup.plan_for`) and writes a new stamp. Setup holds an exclusive lock
(`claunch-setup.lock`) and a test run holds a shared one for its whole life,
so one tree's setup never runs under another session's tests. The daemon's own
checkout is skipped. `--no-setup` or `CLAUNCH_WINDOW_SETUP=0` skips the check
for one run; `claunch window setup [tree] [--json]` runs only the check.
`changed_tests.py` calls the installed `claunch window setup`, so it needs
a claunch that has the subcommand. Without one, it skips setup.

A grant's width is fixed when it is made and does not grow when workers free
up later. A request may therefore name a floor (`min_workers`) and how long
the floor holds (`min_wait`, seconds): the request waits for that width until
`min_wait` runs out, then takes what is free like any other run
(claunch-xavjh.9). `tools/changed_tests.py` sends both for a targeted
selection of `WIDE_SELECTION` (20) modules or more: floor = its requested
width (at most 4), `min_wait` = `WIDE_WAIT` (120 s). Observed before this
rule: a 268-module selection granted one worker at a busy moment ran on one
worker for 40+ minutes.

The post-merge (delayed) sweep runs in `DEFAULT_SHARDS` (4) shards
(claunch-xavjh.3). `tools/sweep.py` splits the tracked `tests/test_*.py`
files into fixed shards by file size (largest file onto the lightest shard;
the split depends on the commit's tree alone), and `run --shard I/K` runs one
shard under its own grant and files `<sweeps>/<repo>/shards/<sha>.<I>of<K>.json`.
Between two shards the window is free for other runs. The runner
(`delayed_sweep.run_shards`) skips a shard already green at the sha, so an
automatic remeasure or a requeue runs only the shards still missing, and
reports the job failed as soon as a shard fails. `sweep.py assemble` writes the
commit receipt `<sha>.json` from the shard receipts in the one-piece format
(counts summed, failures joined, `shards` listing each part, `incomplete` the
shards that never ran), so `check` and the queue read it unchanged. A job with
its own `command`, or a snapshot whose `sweep.py` has no `assemble`, runs as
one sweep. The running job's `detail` says `shard I/K`.

A queued run keeps its place across a daemon restart. The client
(`test_window.acquire`, used by the pytest plugin and `claunch window run`)
sends an id it made itself (`request_id`). When its long-poll breaks, the
daemon keeps the entry in the queue as *detached* (`detached_at` in
`claunch window status`) for 300 s (`REATTACH_GRACE`) as long as the client
process lives; a detached entry is not granted and does not hold up the
entries behind it. The client prints `lost the daemon while waiting ...`,
reconnects every 3 s for up to 240 s and sends the same id; the daemon
returns the entry to the wait, or the grant if one was made before the break.
A waiter whose client never comes back ends as `disconnected` in the history.

Four checks catch runs that skip the window (2026-11-17: a session ran node
and Playwright suites in five workspaces at once outside the window, the
machine went into swap and the daemon stopped answering):

| Check | What it does | Switch |
|---|---|---|
| Opening pack | `non-pytest-project` goes into every opening of a workspace whose root shows it tests without pytest (see [Prompt packs](#prompt-packs-guidance-installed-per-workspace-chosen-per-session)) | `prompt_packs.default_packs: {non-pytest-project: false}` |
| Bash hook | A PreToolUse hook (`claunch window guard`, `daemon/window_guard.py`) refuses a test runner started in a managed session without a grant (`npm test`, `tsx --test`, `node --test`, playwright, vitest, jest, cargo/go/dotnet test, ...) and shows the `claunch window run` form. It looks through `timeout`, `env`, `nohup`, `setsid`, pipes and `bash -c`; a runner behind a script file or `make` is not seen. Blocks are kept in `<session dir>/window-guard-blocks.jsonl`. Sessions started before the hook existed do not have it | `daemon.window_guard` |
| Runner start | Every managed session's environment carries a node preload (`NODE_OPTIONS=--require .../window_preload.cjs`) and a pytest plugin (`PYTEST_PLUGINS=claunch_window_guard`, its directory last on `PYTHONPATH`; `window_enforce.py`). Without `CLAUNCH_WINDOW_GRANT_ID`, `node --test` (also through tsx), `playwright test`, vitest, jest, mocha, and a pytest that claunch's own plugin does not cover (a venv without claunch, `-p no:claunch_window`, `CLAUNCH_WINDOW_PLUGIN=0`) end at start with exit 4 and say how to wrap the command. A repository tool that drops the window therefore fails instead of running outside it. Refusals are kept in `<session dir>/window-enforce-blocks.jsonl`. `session_env.scrub` takes both out for a child that leaves the session. New sessions only | `daemon.window_enforce` |
| Process scan | Every `window_unwindowed_scan` seconds (default 30, off the event loop) the daemon reads `/proc` for test processes that carry `CLAUNCH_SESSION` but no grant, groups them by session, shows them in `claunch window status` and on the Window page (live / held / orphan), tells a live session once, and charges them against the worker budget so new grants wait. The wait reason names the session. Linux only | `daemon.window_unwindowed_scan: 0`, `daemon.window_charge_unwindowed: false` |

The four switches are also on the web UI's Settings page (card "Test window
enforcement", `GET/PUT /api/window-enforcement`); none needs a daemon restart.

A test tree detached with `setsid`/`nohup` keeps running after its session is
killed; the scan keeps charging it as an orphan until someone ends it.

### Memory limits (session trees and new starts)

One runaway process can take the whole machine down: on 2026-12-11 a
session's `node tests/web/threadspane_check.js` reached 37 GB in 17 seconds
(a failed `assert.equal` on two fake DOM nodes diffed the whole page against
itself) and the WSL VM stopped answering, four times, because the session ran
the same command again each time it was restored. The daemon now holds memory
at three levels:

| Level | What it does | Setting (default) |
|---|---|---|
| New starts | At or above this share of physical memory in use, no new session, restore or sweep is started. A restart's sessions are restored one at a time: each waits until the previous one's harness is ready (its screen settled, or a turn running; at most 180 s), then `restore_stagger_seconds` more | `daemon.memory_admit_pct` (90), `daemon.restore_stagger_seconds` (1) |
| Session watch | Once a second, on a thread of its own, every live session's process tree (its harness, every descendant and, on Linux, every process in its memory scope, which keeps one that detached from its parent) is measured. A tree over the per-session limit loses its largest process other than the harness, with that process's children (SIGTERM, SIGKILL after 1 s). At or above the machine share, the largest tree loses its largest process, if that holds at least 512 MB. The harness itself is never ended: a tree over its limit by the harness alone is reported, not cut. After an action the session is left alone for 10 s. The session gets a message naming the pid, the command and the reason; every action is logged and appended to `<daemon dir>/session-memory-events.jsonl`. Switched off, the watch still measures (current and peak per session) but ends nothing | `daemon.session_memory_watch` (true), `daemon.session_memory_limit_mb` (8192), `daemon.session_memory_system_pct` (90) |
| Hard limit | The operating system's own limit on a session's whole tree, set when the session starts, as the backstop behind the watch (a watch that polls once a second lets a fast process overshoot by about its growth per second). 0 turns it off; it must be 0 or at least the per-session limit | `daemon.session_memory_hard_limit_mb` (16384) |

How the hard limit is set depends on the platform (`daemon/memory_limit.py`):

| Platform | Mechanism | At the limit |
|---|---|---|
| Linux with a systemd user manager | The harness starts as `systemd-run --user --scope -p MemoryMax=<limit> -p MemorySwapMax=0 -- <harness>` (the pid stays the harness's). At boot the daemon probes once that a user scope can be made and that it enforces `MemoryMax` (the memory controller is delegated); if not, it starts sessions without the scope and says why on the Settings page | The kernel's OOM killer ends the largest process in the scope. Swap is closed to the scope, so the tree is ended rather than pushed out to swap |
| Windows | The harness is put in a job object with `JOB_OBJECT_LIMIT_JOB_MEMORY` right after it starts; its later children are in the job | An allocation that would pass the limit fails |
| macOS, Linux without systemd | None | The session watch alone holds the tree |

The process table with each process's resident memory is read per platform
too (`daemon/proc_memory.py`): psutil when installed, else `/proc/<pid>/stat`
on Linux, Toolhelp and `K32GetProcessMemoryInfo` on Windows, `ps -axo
pid=,ppid=,rss=` on macOS and the BSDs.

All of these are on the web UI's Settings page (cards "Memory limit for new
sessions" and "Session memory watch", `GET/PUT /api/memory-admit-setting` and
`GET/PUT /api/session-memory-setting`), which also shows the hard limit's
mechanism on this machine, the largest session trees now and at their peak,
and the last processes the watch ended. No change needs a daemon restart; a
new hard limit applies to sessions started after it.

### When the daemon stops answering (capturing a stall)

Collect evidence **before** asking the operator to restart: a restart replaces
the process and the evidence goes with it.

```bash
tools/capture_daemon_stall.sh [PID]        # PID defaults to daemon.json's
sudo tools/capture_daemon_stall.sh [PID]   # also reads the kernel stacks
```

The output goes to `~/.claude-launcher/daemon/stall-captures/<time>-<pid>/`:

| File | Content | Needs |
|---|---|---|
| `summary.txt` | command line, load average, memory, CPU/IO/memory pressure, which steps failed | - |
| `threads.txt` | per thread: name, state, `wchan`, CPU ticks, sampled twice 3 s apart | - |
| `kstack/<tid>` | kernel stack of each thread | root |
| `gdb.txt` | `thread apply all bt` of every thread (C level) | `gdb`, and `kernel.yama.ptrace_scope=0` or root |
| `pyspy.txt` | `py-spy dump` | see below |

Run it from an operator terminal: a sandboxed agent shell (Claude Code's
Bash sandbox) is in another user namespace and can read neither the threads'
`wchan` nor attach gdb; the script says so in `summary.txt`
(`traceable from this shell: 0`). The script neither stops nor restarts the daemon; gdb pauses it while it is
attached. Python-level stacks are not available on the free-threaded build:
py-spy 0.4.2 and 0.4.3 both fail against CPython 3.14.7t (0.4.3: "Failed to
find a python interpreter in the .data section"), and the loop-lag sampler
(`StallSampler`, SIGPROF) cannot run while the loop thread waits inside C.
To let gdb attach without root:

```bash
sudo apt install -y gdb
echo 'kernel.yama.ptrace_scope = 0' | sudo tee /etc/sysctl.d/99-claunch-ptrace.conf
sudo sysctl -w kernel.yama.ptrace_scope=0
```

`ptrace_scope=0` lets any process of the same user attach a debugger to any
other; leave it at `1` on machines where that matters.

### Reaching the daemon from outside the LAN (relay uplink)

The web UI normally binds loopback. To reach it from your phone or another
network without opening an inbound port, the daemon can dial an outbound
WebSocket to a [mux-relay](https://github.com/inosphe/mux-relay) and register
itself as a named backend. A browser then logs into the relay and opens
`https://relay.example.com/t/<name>/` to get this daemon's full web UI. Because
the daemon only ever dials **loopback**, the tunnel can't widen its network
exposure, and its own token/cookie auth still applies — the relay login is a
second, outer gate.

```powershell
# on each machine running the daemon:
claunch daemon relay url wss://relay.example.com
claunch daemon relay name work-pc          # directory label (default: hostname)
$env:CLAUNCH_RELAY_TOKEN = "<backend_token>"   # matches relay.toml backend_token
#   (or persist it: claunch daemon relay token <backend_token>)
claunch daemon restart
```

The daemon starts the uplink automatically once `url` and a token are set, so a
plain `claunch daemon restart` brings it online — no separate process to run.
Then, from anywhere, open the relay, sign in, and pick the machine by its `name`
from the directory (`/dir`) — or go straight to
`https://relay.example.com/t/<name>/` for its full web UI. Every machine you
configure this way appears in the same directory, so one relay fronts many
daemons. This requires a running
[mux-relay](https://github.com/inosphe/mux-relay) with a `backend_token`; the
relay writes one into its `relay.toml` on first start if none is set.

The `backend_token` is a machine secret set on the relay (its `relay.toml`),
**separate** from the browser login password. Prefer the `CLAUNCH_RELAY_TOKEN`
env var so it need not live in `~/.claude-launcher/.claunch.yaml`. For a self-signed relay,
`claunch daemon relay verify_tls false` accepts its certificate. The uplink
reconnects on its own (keepalive ping, receive watchdog, backoff+jitter); while
the relay is down the local daemon is unaffected.

#### Several relays at once

One daemon can register with more than one relay — a work relay and a home
relay, say — so a mesh member on either side reaches it without you choosing
between them. Give each one a **handle**, which is how the CLI addresses it
(distinct from `name`, the label the relay's directory shows; two relays may
show this daemon under the same `name`):

```powershell
claunch daemon relay --relay home url wss://home.example.com
$env:CLAUNCH_RELAY_TOKEN_HOME = "<home backend_token>"
#   (or persist it: claunch daemon relay --relay home token <backend_token>)
claunch daemon relay                       # lists every configured relay
claunch daemon relay --remove home         # drops one
```

The config file follows. A single relay stays the `daemon.relay` block it
always was; adding a second moves both into a `daemon.relays` list:

```yaml
daemon:
  relays:
    - url: wss://work.example.com
      token: <work backend_token>
    - id: home
      url: wss://home.example.com
      token: <home backend_token>
```

A relay row also carries `allow_boards`, the list of beads boards it may hand
out, and `allow_writes`, the subset of those it may also WRITE to; absent or
empty, each grants none. `allow_boards` is the gate
[Settings ▸ Beads](#handing-a-board-out-over-a-relay--off-by-default) writes,
and it is not edited through `claunch daemon relay` — that command owns the
uplink, not what travels over it.

With several relays the bare `CLAUNCH_RELAY_URL` / `_TOKEN` / `_NAME` names are
ambiguous — one value cannot mean three uplinks — so they are read only when a
single relay is configured. Use the per-relay form instead, which always wins:
`CLAUNCH_RELAY_TOKEN_HOME` for the relay whose handle is `home`.

A backend is still addressed by its `name`; the daemon works out which relay
currently carries that name and sends the request there. `relay: connected`
means **at least one** relay is up, so the CLI line and the web badge add a
count (`1/2`) and the per-relay state, and the badge turns amber when some but
not all of them are registered.

Beside the relay badge the web UI shows the two round trips a slow reply can
be spent in: `web 12ms · relay 45ms`. `web` is this browser to the daemon,
measured every 5s as a ping on the page's control socket (through the relay
tunnel when the page is opened as `/t/<name>/`); `relay` is the daemon's
uplink to the relay, measured by the uplink's own keepalive PING/PONG and
reported per relay in the `rtt_ms` / `rtt_age` / `pending_ms` fields of the
`relay` status rows (the badge shows the slowest connected one). Amber is
≥150ms, red ≥500ms, and a probe still unanswered shows as `≥` its age, so a
stalled link reads as stalled before its answer arrives. The tooltip has the
last/median/max of recent samples and each relay's value, and the daemon
event loop's longest stall in the last 30s (`loop` in the pong and in
`GET /api/daemon`: `lag_ms`, `max_ms`, `window_s`) -- every request and
terminal waits on that loop, so a large value there means the daemon was
busy rather than the network slow.

Under the `web` line the tooltip splits the last round trip. `daemon` is how
long the ping was inside the daemon, from its frame being read to its answer
being written, queue included (`daemon_ms` in the pong). Through the tunnel,
`relay ↔ daemon` is the uplink's round trip and `browser ↔ relay` is what is
left: `web` minus the other two, shown with `≈` because nothing times that
path on its own (the relay answers PINGs only on its own room legs). A relay
behind a proxy such as Cloudflare adds its hop to both relay legs, so the
tunnel's round trip is at least twice the `relay` value.

The daemon keeps its small frames ahead of its large ones on both shared
connections. The page's control socket writes read answers in a lane behind
terminal output and pongs; a page that sends `"parts": true` on its reads
gets a large answer as `read_part` frames it acknowledges with `read_ack`,
and at most 256K characters of parts are unacknowledged at a time, so a
1.2MB rail listing no longer holds a keystroke's echo for the time it takes
to cross the tunnel. The relay uplink writes control frames (PING/PONG,
stream open/end) before stream data and takes stream data one frame per
stream in turn. Both hold bulk back while their socket has more than 64KB
buffered (`daemon/sendq.py`).

### Idle detection

Raw output never goes quiet under a TUI (claude animates a spinner and a
clock), so the daemon renders every session's output through a terminal
emulator and samples the *screen content*: rows that flap on most samples are
classified as animation and ignored; the session is **idle** once no other row
has changed for `idle_threshold` seconds (default 2.0; per-call override with
`wait-for --idle-threshold`). For cautious automation against claude, ~4s is a
good threshold.

### Scripted workflows (blocking, sequential)

Every session command is designed to be scripted: they **block until done and
report success in their exit code**, so plain `bat`/`sh` scripts (or a
Makefile, or CI) can chain steps with `&&` / `||` — no polling loops needed.

| Command | Blocks until | Exit code |
| ------- | ------------ | --------- |
| `new-session` | the daemon is up and the PTY is spawned | `0` created / non-zero on error |
| `send-keys`   | the bytes are written to the PTY | `0` written / non-zero on error |
| `wait-for --idle` | screen quiet for `--idle-threshold` secs (or session exit) | `0` reached / `1` timeout |
| `wait-for --exited` | the process exits | `0` exited / `1` timeout |
| `capture-pane` | output printed to stdout | `0` / non-zero on error |

The basic building block is the **send → wait → capture** loop:

```sh
claunch send-keys work "run the tests and fix failures" Enter
sleep 2                                                        # see "robustness" below
claunch wait-for work --idle --timeout 1800 --idle-threshold 5
claunch capture-pane work > step1.txt
```

#### Multi-step example (sh)

```sh
#!/usr/bin/env sh
set -e                       # abort the workflow on any failed step/timeout
S=wf1

claunch new-session -s "$S" --profile work -c ~/proj
claunch wait-for "$S" --idle --timeout 60          # wait for the TUI to boot

step() {                     # send a prompt, wait for the answer, dump it
  claunch send-keys "$S" "$1" Enter
  sleep 2
  claunch wait-for "$S" --idle --timeout 1800 --idle-threshold 5
  claunch capture-pane "$S"
}

step "run the tests and fix any failures"       > step1.txt
step "now update the README for those changes"  > step2.txt
step "summarize what you changed in one line"   > step3.txt

claunch kill-session "$S"
```

#### Multi-step example (bat)

```bat
@echo off
set S=wf1

claunch new-session -s %S% --profile work -c C:\proj || exit /b 1
claunch wait-for %S% --idle --timeout 60 || exit /b 1

claunch send-keys %S% "run the tests and fix any failures" Enter || exit /b 1
timeout /t 2 /nobreak >nul
claunch wait-for %S% --idle --timeout 1800 --idle-threshold 5 || exit /b 1
claunch capture-pane %S% > step1.txt

claunch send-keys %S% "now update the README for those changes" Enter || exit /b 1
timeout /t 2 /nobreak >nul
claunch wait-for %S% --idle --timeout 600 --idle-threshold 5 || exit /b 1
claunch capture-pane %S% > step2.txt

claunch kill-session %S%
```

#### One-shot jobs: prefer `--exited`

For batch prompts that don't need an interactive session, pass the prompt to
the harness itself (everything after the session options is forwarded) and
wait for **process exit** — this skips the idle heuristic entirely, so there
is nothing to misjudge:

```sh
claunch new-session -s job1 --profile work -- -p "summarize this repo"
claunch wait-for job1 --exited --timeout 600
claunch capture-pane job1 --history > result.txt   # include scrolled-off lines
claunch clear-sessions                             # drop the exited record afterwards
```

Several one-shot jobs can fan out in parallel and then be joined one by one —
each `wait-for` simply returns immediately once its session is already done:

```sh
for i in 1 2 3; do
  claunch new-session -s "job$i" --profile work -- -p "task $i ..."
done
for i in 1 2 3; do
  claunch wait-for "job$i" --exited --timeout 900
  claunch capture-pane "job$i" --history > "result$i.txt"
done
claunch clear-sessions
```

#### Robustness notes

- **Don't `wait-for --idle` in the same instant as `send-keys`.** Between
  pressing Enter and the harness starting to render its answer there is a
  short quiet gap; with a small threshold that gap can be misread as idle.
  A `sleep 2` after `send-keys` plus `--idle-threshold 5` closes it in
  practice.
- **Idle means "stopped painting", not "succeeded".** For decisions, inspect
  the capture: ask the prompt to end with a marker and grep for it —

  ```sh
  claunch send-keys "$S" "... reply DONE-OK on success or DONE-FAIL" Enter
  sleep 2
  claunch wait-for "$S" --idle --timeout 900 --idle-threshold 5
  claunch capture-pane "$S" | grep -q "DONE-OK" || exit 1
  ```

  or parse `capture-pane --json` (`lines`, `cursor`, `status`) from a real
  scripting language. The same loop over the [HTTP API](#web-ui--http-api)
  (`/keys`, `/wait`, `/capture`) avoids shelling out entirely.
- **`wait-for --idle` also returns when the session exits** (so a crashed
  harness doesn't hang the script); check `claunch sessions` or the `--json`
  status if you need to tell the two apart.
- **Timeouts end the wait, not the session.** After a `wait-for` timeout the
  harness keeps running — decide in the script whether to keep waiting,
  capture what's there, or `kill-session`.

### Projects (the tier above meshes and sessions)

A **project** is a name meshes and sessions are filed under, so one daemon
carrying dozens of meshes and hundreds of sessions still answers "the
sessions for *this* piece of work":

```bash
claunch project add launcher --default-workspace claude-launcher
claunch project ls
claunch project set-workspace launcher hq   # '' clears the default
claunch project set-mesh launcher room      # --none: no mesh; --unset: never set
claunch project rm launcher                 # records keep the name; nothing is killed

claunch new-session --profile nc --project launcher   # filed under it, started in its default workspace
claunch spawn --project launcher --task "..."          # a child may be filed elsewhere than its parent
claunch sessions --project launcher
claunch mesh create --project launcher room
claunch mesh ls --project launcher
```

- Every session and mesh belongs to exactly one project. The `default`
  project always exists and cannot be removed: every record written before
  projects existed reads as its, so nothing on disk is migrated.
- A managed session is told its project: `CLAUNCH_PROJECT` is exported next
  to `CLAUNCH_SESSION`, and the mesh join briefing carries a `project:` line.
  Inside such a session `claunch sessions` shows that project only and ends
  with a line saying how many rows other projects hold; `--project all`
  widens it, `--project NAME` picks another. At a person's own shell nothing
  narrows.
- Meshes span projects. A mesh's project is a filing tag, not a boundary:
  sessions of any project join the same mesh and message each other, and
  `claunch mesh ls` lists every mesh inside a session too (`--project NAME`
  still picks one when asked).
- A project's **default workspace** is a registered [workspace](#workspaces-where-a-session-may-be-spawned)
  name. A session created in the project with no directory of its own starts
  there — a default only; `-c`, `--workspace`, `--worktree` and the form's
  Directory row still win, and a session in the project may sit anywhere.
- A project's **default mesh** is the mesh the web UI's new-session form and
  the `new-session` wizard pick in their Mesh row when that project is
  chosen (by the Directory row's rule: never over a mesh picked by hand, and
  not for a child, whose empty row means its parent's mesh). It has three
  states: *unset* (no `default_mesh` key; every project made before the
  setting existed reads this way, and the API leaves the field out), *none*
  (`default_mesh: null`) and a mesh name. `claunch project set-mesh NAME
  MESH | --none | --unset` writes them, as do `project add --default-mesh /
  --no-default-mesh`, the Projects card and `PATCH /api/projects/NAME` with
  `default_mesh` (a name or null) or `default_mesh_unset: true`. The CLI's
  `new-session` and the create API do not join it on their own: `--mesh` is
  still how a session is put in a mesh there.
- Workspaces are not filed under projects: two projects may point at the
  same directory.
- The web UI's rail has a **Project** selector that narrows the session
  list and files what the create form and the mesh form make. The mesh list
  shows every project's meshes, tagging those outside the default project.
  `?project=` on `/api/sessions` and `/api/mesh` narrows an API read. The
  registry itself is `/api/projects` and the Projects card on the settings
  page. Config lives under `projects:` in `~/.claude-launcher/.claunch.yaml`, machine-local
  like `workspaces`.

### Workspaces (where a session may be spawned)

A **workspace** is a directory you have vouched for once, on this machine:

```bash
claunch workspace add .                  # register the current directory
claunch workspace add D:\works\hq --name hq
claunch workspace ls
claunch workspace rm hq                  # unregisters; the directory stays
```

The registry lives under `workspaces:` in `~/.claude-launcher/.claunch.yaml` (name → path) and
is read live, so a workspace added in a terminal shows up in an open browser
tab within a couple of seconds. It is **machine-local by default** — absolute
paths mean nothing on another machine, so `workspaces` is deliberately absent
from the [synced sections](#profile-sync-server); add it to `sync.sections`
if your machines really do share a layout.

`add` refuses a directory that is not there, which is the whole point: **the
web UI's Directory field is a picker over the registry, not a text box.** A
working directory typed free-hand is the easiest thing in the create form to
get wrong — a typo, a stale path, the wrong drive — and it used to fail late,
as `could not spawn 'claude'`. A session's directory is now checked before
anything spawns either way, so even `new-session -c` reports the bad path
instead of blaming the harness.

The CLI's `-c/--cwd` still takes **any** directory: it is typed by someone
already standing in the filesystem, with a shell that completes paths. The
registry is what the *browser* offers, which has neither. The daemon's own
directory is always available in the picker as `(daemon cwd)`, so the form
works before you register anything.

The browser can edit the registry too, on the
[`#/workspaces` page](#web-ui--http-api) — and that is not a contradiction of
the picker. A path is typed **once**, at registration, where the daemon checks
it against the filesystem and answers immediately; what the registry removes
is the same path being retyped at every spawn, where a typo surfaces late.
Vouching has to be spellable somewhere. The point is that nowhere else is.

An **agent** spawning a child is in the browser's position, not the shell's,
so it gets the picker too, and registering a directory is what puts it within
reach of one — see
[`spawn.allow_workspace`](#agents-that-build-their-own-team-spawn--hierarchy--member-graph),
which is on unless you turn it off.

**A [worktree](#running-in-a-git-worktree) is not a second workspace.** A
session launched with `--worktree` sits in `<repo>/.claude/worktrees/<name>`,
which is the repository you already vouched for with another branch checked
out — so it is *attributed* to the enclosing workspace and shown as `in
workspace hq / .claude/worktrees/review`, not as a directory nobody approved.
Containment is how a directory is described, never how one is chosen: what the
browser offers and what an agent may name stays exactly the list you
registered. To make a worktree itself pickable — so a child can be spawned
straight into it — register it like any other directory:

```bash
claunch workspace add .claude/worktrees/review --name review
```

### Syncing a repository across machines (`claunch reposync`)

Two machines often hold clones of one repository under different workspace
names and different remote names — this machine's `github.ncsoft.com` remote
and another machine's `origin` can be the same URL. `reposync` ties them by the
remote's *address* (`host/owner/repo`, no credentials), and each machine syncs
its own half through that shared remote: fetch, bring the local branch onto
it, push. Run it on A, then B, then A again and all three refs agree. Nothing
writes to the other machine; a peer's clones are only *read*, over the relay
(`/peer/repos`: workspace names, address keys, branch tips).

```bash
claunch reposync status [WORKSPACE]          # remotes here, peers sharing them, what a sync would do
claunch reposync master [WORKSPACE] --dry-run
claunch reposync master [WORKSPACE]          # ff, or rebase --rebase-merges when both moved; then push
claunch reposync branch push s875-x          # -> <this machine>/s875-x on the shared remote
claunch reposync branch pull shared-daemon-main s120-y   # ff only
```

How master is brought onto the remote: work-unit branches still land with
`--no-ff`; master itself stays on one line — fast-forward when one side moved,
`git rebase --rebase-merges` when both did (the landing merges are recreated,
no sync merge commit is made). A rebase rewrites the unpushed commits, so the
result lists every local branch still built on the old ones with the
`git rebase --onto` that would move it (it moves none), and comments
`REBASED <old> -> <new>` on board issues whose close reason cited a rewritten
merge. A conflict aborts with nothing moved; when the only conflict is the
board export `.beads/issues.jsonl`, untrack it (the repository's board lives
on the shared Dolt server, not in that file) or merge the boards with
`claunch beads sync --merge`.

A push waits for a person by default (`daemon.reposync_push: ask`): at your
own terminal you answer y/N (or pass `--yes`); an agent session's push files
its plan as an approval card in the web UI, bound to the plan's tips, and an
unanswered card expires as a refusal. `claunch daemon config reposync_push
auto` lifts the gate — from your own shell; an agent session cannot change
it. Agents use the MCP tool `repo_sync` (`status` / `plan` / `sync` /
`branch_push` / `branch_pull`); its push answers `waiting_approval` with a
request id and is carried out by a second call once approved.

`status` reports, beside the plan, the three things the Sync panel below
shows: each peer's master tip against ours (`same`, `ahead`, `behind`,
`diverged` with the commits on each side, or `unknown` when its tip is not in
this clone), the branches other machines published on the planned remote as
`<machine>/<branch>` with how the local branch of that name stands, and the
local branches the remote's master does not hold yet, with the session that
stamped each tip. In `--json` (and in the MCP answer) they are each peer's
`distance`, `shared` and `unmerged`. The CLI fetches first unless
`--no-fetch`; the MCP `status` does not fetch (its `plan` action does), so its
answer is as of the last fetch.

The same operations are on the web UI's **Workspaces** page (`#/workspaces`):
each workspace row has a **Sync** button that opens a panel with its remotes,
the relay peers whose clones share an address with it (their master tip
against the remote, and their unpushed count as they last fetched), and the
master plan with one button for its action (Fast-forward / Push /
Rebase & push). The request carries the two tips the panel showed; if the
local branch or the remote moved in between, nothing runs and the fresh plan
is shown instead. A push from the panel goes through the same approval card
a session's push does (`daemon.reposync_push`): the button files the card,
the panel waits, and the push runs only after a person approves the card and
only if the tips still match. The button itself approves nothing, since
anything holding the daemon token can call these routes. A fast-forward
pushes nothing and runs at once. The panel also pushes a local work branch
as `<this machine>/<branch>` (behind the same card; a force-with-lease is
approved separately from a plain push) and pulls another machine's
(fast-forward only, no card). Peers are advisory throughout: with no
relay, or a peer whose daemon predates reposync, the panel says so and still
plans against the shared remote. HTTP: `GET
/api/reposync/workspaces/<name>/status[?fetch=0][&remotes=<a,b>&basis=<a>]`,
`POST .../sync`
(`{remote, branch, local, upstream[, basis][, request]}`), `POST .../branch-push`
(`{branch, force_with_lease[, request]}`), `POST .../branch-pull`
(`{machine, branch[, remote]}`). A push without `request` answers 202 with the id of
the card it filed; the same body with that `request` runs once the card is
approved (`GET /api/reposync/requests/<id>` says when), and answers 409 when
the card was rejected or expired or the tips moved after the approval.

The Workspaces → Sync **Sync master** section ends with one row per configured
remote (including aliases, each with its address), comparing the local sync
branch with the same branch there.
Ahead and behind are local commit counts: ahead means the remote can
fast-forward; behind means the local branch can fast-forward; both means
histories diverged. Unrelated histories and missing tracking refs are shown
separately. Opening the panel uses cached refs; **Refresh (fetch)** fetches
each remote. A failed fetch retains an explicit error and marks its comparison
as cached, while the other remotes remain visible. This analysis does not
rebase, push, or change the selected sync remote.

**Target remotes** checks which remotes every fetch, comparison and Sync in
the panel touches; at least one stays checked, and the set is remembered per
workspace in this browser. With two or more checked, the panel also picks a
**basis**: the remote whose tip the local branch is brought onto first
(fast-forward or rebase), after which the same branch is pushed to the rest in
the order the daemon computed from the tips. A remote whose tip is not an
ancestor of another's cannot share one local branch; the panel names the pair
and refuses before anything runs, and a basis chosen behind another remote is
refused for the same reason. With Run commands here the steps run one request
at a time, each push keeping its own approval card, and a failure names the
remotes already updated. Delegating passes the same set, basis and order to
the child. The status answer carries `plans` (one row per checked remote),
`selected_remotes`, `basis`, `sync_order`, `basis_error` and `incompatible`;
an unchecked remote is neither fetched nor compared. Without `remotes` the
panel picks one remote as before, which is what the CLI and MCP `repo_sync`
still do.

**How Sync and Push run** selects how the panel performs master sync and
work-branch push; the line under the picker says what the chosen mode does:

- **Run commands here** keeps the existing behavior and is the default.
- **Delegate to an agent** starts a child session to perform the sync or push.
  The child runs `reposync-merge-push-v2`; its `prepare` repairs a conflict
  through the procedure `reposync-conflict-v2`, and the candidate goes through
  the run's review and approval (docs/local-sync.md). After a failed command
  run, switch to this mode and press the button again to hand the same plan to
  an agent; the failure output is not passed on.

The former third mode, "Run commands, agent on failure" (`agent_mode:
on_failure`), was removed; a request that still sends it gets HTTP 400 naming
the remaining modes.

To delegate, choose a live or held **parent session**. When a mesh leader works
in this repository, only its leaders are offered: while the child's
`reposync-merge-push-v2` run stands in `prepare` through `execute`, ordinary
merges into the repository pause (`claunch delayed-sweep admit` refuses every
candidate but the sync's own issue, naming the sync session and its base local
commit). The pause ends at `receipt`, when the run ends or is aborted, or when
the child session ends; it lasts at most until the approval card's deadline
plus 10 minutes, and before any card until the run's last report plus
`daemon.reposync_pause_precard_s` (default 1800 seconds). With no leader for
the repository, only sessions in no mesh are offered, marked "no merge pause".
The child inherits its settings,
uses the normal spawn policy and board onboarding, and gets a new worktree
based on the selected local commit. Its task includes the repository, remote,
source and destination, and recorded tips. The panel
links to the child and reports the synchronization as pending. While that
session remains active, another sync or push from the panel is blocked;
follow up in the existing session or end it before starting another assignment.
Starting an agent grants no push approval: its final resolved tips use the
existing approval flow. If the child cannot start, the panel shows the
creation error.

**Preview sync prompt** and **Preview push prompt** show the assignment for
the current selection, generated by the same function used when the child
starts. Previewing does not fetch, execute Git changes or create a session.
The assignment explicitly requires `git rebase --rebase-merges`. **Sent agent
prompt** shows the stored assignment afterward, including after reloading
the page while the child remains active. Standard parent and mesh instructions
are added separately at launch.

These modes are specific to the Workspaces panel (`agent_mode: commands |
agent`, with `agent_parent` for agent, on the sync and branch-push
requests). CLI behavior is unchanged. MCP `repo_sync` leaves diagnosis,
conflict resolution, verification and final reporting with the calling agent;
it does not spawn a recovery session.

Each row also carries badges read from local git without opening the panel:
the checked-out branch (its tooltip names the upstream), `↑ahead ↓behind`
against that upstream when either is non-zero, and `N changed` for tracked
files with uncommitted changes (untracked files are not scanned). Nothing is
fetched for them, so ahead/behind is as of the last fetch; the panel's
Refresh fetches. They are read when the page opens and after a sync runs,
not on the two-second workspace poll. HTTP: `GET
/api/reposync/workspaces/summary` answers `{workspaces: {<name>: {branch,
detached, upstream, ahead, behind, changed, worktrees} | {error}}}` for every
registered workspace that is present.

A row whose repository has linked worktrees also carries an `N worktrees`
toggle (folded by default; a busy repository has dozens). Opened, each
worktree is a line with its path, its branch or detached HEAD, a mark when
its directory is gone, and the sessions whose directory it is, linked to
their pages. The workspace itself is never in its own list. When it is
registered at a linked worktree, the repository's main checkout is one of the
others and is marked **main checkout**. `worktrees` in the summary is
`[{path, branch, detached, head, prunable, main}]`.

A present workspace's row has a **New session** button: it opens the same
new-session form as the New session page, in its dialog, with that
workspace already picked as the directory (the Beads detail's Start block
seeds it the same way).

**Refresh all (fetch)**, under the Registered heading, does what each Sync
panel's Refresh does for every present workspace: fetch, then re-read the
sync status. Each fetch talks to a remote, so two run at a time; every row
shows where it is in the run (queued, fetching…, refreshed, or refresh
failed with git's error as the tooltip), the bar counts the finished and the
failed, and once all are through the row badges above are read again. A
press while a run is going does nothing.

A present workspace's row also shows its disk usage: the repository and all
of its linked worktrees, as `3.2 GB · 5m ago`, with each checkout's size and
when it was measured in the tooltip. Walking a large checkout takes seconds to
tens of seconds on Windows, so nothing is measured until the button is
pressed (**Measure size**, or the size itself to measure again); the daemon
walks in the background (`POST /api/workspaces/<name>/usage`, one walk per
workspace at a time) while the row says measuring…, and keeps the answer
with its time in `workspace-usage.json` in the daemon directory, so it
survives a restart (`GET /api/workspaces/usage` reads it). A worktree under
another checkout's directory is counted once, on its own line; symlinks and
junctions count as links and are not followed. A failed walk keeps the last
size and says it failed.

Under **Work branches** the panel lists the branches other machines published
on the planned remote as `<machine>/<branch>`, newest commit first, read from
the remote-tracking refs (so as of the last fetch until Refresh fetches).
Each row shows where the local branch of that name stands (not here yet, up
to date, a pull fast-forwards it, or it has commits of its own and a pull
would refuse) and has a **Pull** that runs the same branch pull with the
planned remote. This machine's own prefix is left out, and a prefix that is
not a relay peer sharing the address (a remote's own `feature/x` branches)
is folded away separately. The status answer carries them as `shared:
[{machine, branch, ref, sha, date, subject, peer, local, state}]`.

The panel's **Waiting to land** section lists the local branches the
remote's master does not hold yet (as the plan read it, so a branch counts
as landed once the shared master has it, whatever the local master says),
newest commit first: how many commits each has beyond that master, how long
ago it last moved (the full time on hover), and the session stamped on its
tip commit (the `Claunch-Session` trailer), linked to that session. One line
counts them first (made by a session / unstamped); the newest five are
shown and the rest open under **Show N more**. The status answer
carries them as `unmerged: [{branch, sha, date, subject, ahead, session}]`.

The peers are a table, one row per peer clone of the same repository: its
master tip (against the remote and with its unpushed count, as it last
fetched) and how that tip stands against our master, measured from local
git only: same, ahead or behind by N, diverged, or not in this clone yet
(the peer's tip never reached the shared remote, or we have not fetched
since). A peer that did not answer is a row marked unreadable. Peers are
asked when the panel opens and on Refresh, one round trip each, never on
page load. The status answer carries `distance: {state, theirs_only,
ours_only}` on each peer row and the silent peers as `unreadable`.

The panel ends with the repository's **History**: what this machine synced,
pushed and pulled in it, newest first (the last 30) -- when, from which tip
to which, who ran it (a session, linked; the Sync panel; or a terminal) and
how a push was let through (the approval card and who answered it, `auto`,
or a person at their own terminal). The Sync panel, `claunch reposync` and
the MCP tool `repo_sync` each append a line when an operation runs, failures
included with git's refusal, to `reposync-history.jsonl` in the daemon
directory; a refused or expired card ran nothing and is not there (the
approval cards themselves are kept in memory only). Lines are matched per
repository, so every worktree of one shows the same history. Writers take
`reposync-history.jsonl.lock` around the append and the trim to the newest
1000 lines, so a line another process adds while the file is trimmed is
kept; a writer that waits 5s for the lock drops its line, and the operation
itself is unaffected. The status
answer carries them as `history: [{at, kind, workspace, remote, branch, ref,
action, before, after, pushed, by, approval, ok, error}]`.

### VS Code in the browser (one code-server per workspace and worktree)

The daemon can run [code-server](https://github.com/coder/code-server) next to
the sessions and serve it at `/vscode/<key>/`, behind the dashboard's own login:

| Target | Key | Opens |
|---|---|---|
| a registered workspace | `<workspace>` | its root |
| a linked worktree under it | `<workspace>~<name>` | `<root>/.claude/worktrees/<name>` |
| a session directory outside every workspace | `adhoc-<hash>` | that directory (only from the session's panel) |

Each target is its own code-server process. It starts when first opened and
stops after `vscode.idle_timeout` seconds without an open connection; the next
open starts it again. Extensions and `User/settings.json`·`keybindings.json`
are shared by every server; each server keeps its own state (open editors,
unsaved-buffer backups) under `~/.claude-launcher/vscode/servers/`.

- **Opening**: the VS Code button on each row of the Workspaces page (with a
  picker for that workspace's worktrees), the VS Code block of a session's
  panel, or `claunch workspace code <workspace> [--worktree NAME]`, which
  prints the URL. With no workspace it lists the running servers.
- **Installing**: code-server is not bundled. The first open asks, then the
  daemon downloads the pinned release (about 220 MB), checks its published
  sha256 and unpacks it under `~/.claude-launcher/vscode/code-server/`.
  `claunch workspace code <ws> --install` does the same from a shell.
- **Auth**: code-server runs with `--auth none` on a unix socket (mode 0600).
  The only gate is the daemon's Bearer token or login cookie, which the
  middleware applies to `/vscode/` exactly as to `/api/`. The proxy removes
  `Authorization` and the `claunch_session`/`relay_session` cookies before a
  request reaches code-server.
- **Relay**: through a relay the same server is at
  `/t/<name>/vscode/<key>/`; code-server builds its URLs relative to the page,
  and WebSockets pass through.
- **Same origin**: the editor runs on the dashboard's origin (a relay cannot
  give it another). Scripts in it — extensions, webviews — can call the
  daemon's API with the browser's login, which is the same reach a terminal
  of the daemon already has.
- **Port forwarding** (code-server's `/proxy/<port>/`) is off: servers start
  with `--disable-proxy` and the proxy refuses those paths.
- **Not on a Windows daemon** (code-server needs Linux, macOS or WSL).

Settings → VS Code shows and edits the `vscode:` block, the install and the
running servers (with Stop):

```yaml
vscode:
  enabled: true        # serve /vscode/ at all
  idle_timeout: 1800   # seconds without a connection before a server stops
  port_proxy: false    # code-server's /proxy/<port>/; applies to servers started after
  command: null        # a code-server to run instead of the installed one
```

### Each workspace's issue board

A workspace has **one issue board**, and the board's data lives in a Dolt
database — in this machine's **shared Dolt server** for a board that has been
migrated onto it, or locally in `.beads/embeddeddolt/` for an embedded bd
board. `.beads/` itself holds no SQLite file:

```
<workspace>/.beads/embeddeddolt/     # an EMBEDDED board's database lives here
<workspace>/.beads/metadata.json     # dolt_mode, dolt_database (the board's name)
<workspace>/.beads/config.yaml       # dolt.shared-server: true once migrated
<workspace>/.beads/issues.jsonl      # an export, not the store
```

An older board (br/`beads_rust`) was a **SQLite file** at `.beads/beads.db`;
that file is never the store now, and a shared-server board keeps no SQLite
file at all. `claunch beads where` and `claunch beads migrate <board> --dry-run`
tell you which shape a board is in, and
[docs/beads-shared-server-migration.md](docs/beads-shared-server-migration.md)
covers moving either kind onto the shared server.

What is per workspace is the choice and the identity: **Settings ▸ Beads**
(`#/settings/beads`) lists one row per registered workspace and lets you
point any of them at a different database.

That tab is the one place a board's identity is set up and checked. A board's
identity is three separate keys, and the tab reads and writes all three
together: which file it is (`beads.boards.<name>`), which machine holds it
(`beads.remote.<name>`), and which relays on this daemon may hand it out or
write to it (`daemon.relays[].allow_boards` and its subset
`daemon.relays[].allow_writes`). A collapsed row is the board's name and one
state chip (`local default`, `path set`, `remote @machine`, `problem`); clicking
it (or pressing Enter on it) opens the row, which then carries the location, the
host, a **Check connection** probe and the per-relay hand-out boxes — a read
column and a write column, with each board's write box unavailable until its
read box is on. A **only
what differs from the default** box hides
the rows that are where they would be anyway. The `bd serve` block at the
bottom reports the machine-level address and token file, which are environment
variables (`CLAUNCH_BEADS_SERVE_ADDR`, `CLAUNCH_BEADS_SERVE_TOKEN_FILE`) and
whose token is never returned to the page — only whether one is set. Below
them comes one row per board, and the row shows what the serve is *answering*,
not just whether a process exists: `ready`, `slow` (it answered, and late),
`not answering`, or `unknown` before anything was tried, with the round trip
in milliseconds, the pid, the start time and — when a start failed —
upstream's own sentence. A board is served because it is a server-mode board
(its `metadata.json` and `config.yaml` both say so), which the daemon starts at
boot and whenever a board is set up; there is no per-board on/off setting. Each
local row carries a **Restart** button that restarts that board's `bd serve`
alone — the daemon and every session keep running. The
[Workspaces page](#workspaces-where-a-session-may-be-spawned) keeps a one-line
pointer and a link, so the two pages cannot answer the same question
differently.

The tab reads from a cache the daemon fills in the background: reading every
board costs one `bd` call per board, and doing that inside the request took
20.9 s and 10.8 s on five boards — past the page's own 30 s limit, so the tab
drew `AbortError`. A read now answers immediately with the last value and
says how old it is (`computed just now`, `computed 12s ago`); on the first
read after a start, or right after a save, it says **calculating** and asks
again a moment later, so an empty list never reads as "no boards". The same
holds for the boards card under Settings ▸ Workspaces (`/api/beads/settings`,
9.9 s before).

#### Handing a board out over a relay — off by default

`allow_boards` on a relay row is the READ gate. A relay row with no
`allow_boards`, or an empty one, hands out **nothing**; the key is absent from
every existing configuration and nothing leaves the machine until an operator
ticks a board. Widening the route table to registered workspaces (a board with
no `beads.boards` override used to be refused) and this gate land together,
because a widening that ran ahead of the gate would publish every workspace
board to every machine.

Writing over the relay is a SECOND key, `allow_writes`, and it defaults closed
too. Its value is always a subset of `allow_boards`: a board can be readable
and still not writable, and a board can never be writable while it is
unreadable. The subset is enforced rather than assumed — `store.set_allow_writes`
refuses a board the row does not also hand out for reading and names it, and
both the normalizer and the readers intersect the two lists, so a config file
edited by hand cannot leave a write grant on an unreadable board. The five
operations it opens are `create`, `update`, `close`, `comment.add` and
`dep.add`; `delete` is refused by the call policy and has no entry in the
relay's table.

An inbound write is stamped with the machine the link admitted, not with
whatever actor the caller sent: the relay overwrites it. `comment.add` carries
that value as `author` rather than `actor`, which is the name bd's
`AddCommentRequest` declares — the other four use `actor`. bd refuses request
members it does not declare, by name, so the field name is part of the
contract and not a cosmetic choice. The write bodies themselves are per
operation and are the caller's to shape; `beads_relay.WRITE_OPERATIONS`
records what each one accepts, as measured against a live `bd serve`.

One limit is by construction, not by omission: an inbound `/peer/beads` call
does not carry which relay it arrived on — the relay bridge delivers plain
HTTP with no uplink identity — so the daemon can only ask whether *some* row
allows a board. Turning a board off on one relay while another still ticks it
therefore keeps it going out; to stop it leaving the machine, untick it
everywhere. The same holds for `allow_writes`: the write gate is the union
across rows, so a board stays writable while any row grants it. The tab's copy
says this beside the boxes.

A board name given to a remote host is checked when it is declared, and the
three outcomes are distinct. The host answers and does not serve that board:
the save is refused (`400`), because storing it would make every later call
refuse. The host cannot be reached: the declaration is stored and the row
shows an **unverified** chip. The host serves it: the declaration is stored and
that chip is absent. The test is whether the host *has* the board (its route
table names it), not whether the board answers right now, so a momentary `bd`
outage does not read as a wrong name. If the host changes afterwards, the chip
carries the reason the daemon's own vocabulary has (`not_ready`, `unreachable`,
`unknown_board`, `refused`, and the rest of
:data:`claude_launcher.daemon.beads_relay.REASONS`).

Two rules decide what a declaration does to the daemon that holds it
(claunch-jydvt). A board declared remote is **not handed out** by this
daemon's relay: its files are on the other machine, so the local path the
registry would otherwise compute is the one the declaration said to stop
using. The route is refused with the wire reason `remote_board` — not
`unknown_board`, which would send an operator to check their spelling rather
than to the host that has the board — and the board is left out of the list
the connection probe answers with. Declaring it again as local (an empty
`remote`) brings the route back; nothing is cached across the setting.
Separately, **`inbox` cannot be declared remote**: it is this machine's
local-only board, and every machine has its own, so
`PUT /api/beads/settings/inbox {"remote": "..."}` answers `400`.
Clearing a `remote` that is already stored on it is still allowed — that is how
a declaration made by an older build is undone.

The field names **the `.db` file itself**, not a directory holding it. A
directory would leave the filename inside it to be guessed, and a wrong guess
is silent — what you would see is an empty board rather than an error. So a
path is checked before it is stored, and four things are refused: a relative
path, a name that does not end in `.db`, a path that is a directory, and a
parent directory that does not exist. A path with no file at it yet is
accepted: the board is created on first use, or now with the row's **Create**
button (`br init`, under the workspace's name as the issue prefix).

`br` 0.7 needs two files beside the database that `br init` does not write.
`.beads/policy.yaml` has to declare the statuses claunch's workflows use
beyond br's own (`in_ready`, `in_review`); without it, br refuses a
`--status` filter naming one of them while no issue is in it. `.beads/.gitignore`
has to list the files br 0.7's engine writes next to the database, or they
turn up untracked in `git status`. Setting a board up makes all three,
each only if it is missing, and never touches an existing database:

```bash
claunch beads init --workspace gds6          # or the workspace's directory
claunch beads init --workspace gds6 --json   # what was made, for a script
```

The row's **Create** button runs the same thing. A board made before br 0.7
shows *not set up for br 0.7* and a **Set up** button that adds what it lacks.
A checkout that carries `issues.jsonl` but no database, such as a fresh clone,
is rebuilt from the JSONL under the prefix its ids already use. The daemon and
`claunch beads` also declare the statuses on their own on a board's next call.
The `.gitignore` is a tracked file, so it changes only when someone asks. Plain
`claunch beads init`, without `--workspace`, is still br's own `init`.

| Row | What it is |
| --- | --- |
| a workspace's name | the board sessions in that directory file on, and the board its issues are listed under on the Beads page |
| `inbox` | the local-only board outside every repository (`<launcher home>/boards/inbox`), listed once it is pinned |

The `claunch-default` row is retired (claunch-58gv7). It was pinned at every
daemon start to the board the daemon was already using, which on every machine
that had one was a registered workspace's own board — the same store under a
second name. The first daemon start after the upgrade removes that pin
(`beads.boards.claunch-default`) and its `beads.bd_serve.claunch-default` entry
once, but only when the pin names a registered workspace's database; a pin
naming anything else is kept and logged for a person to decide. The issues
stay on the workspace's board, where they already were.

Resolution, for a session's directory or for `claunch beads` run anywhere:

1. the **registered workspace** the directory lives in (a
   [worktree](#running-in-a-git-worktree) resolves to the repository that was
   registered, so it shares that board);
2. failing that, a **git checkout that already holds a board** — a repository
   nobody registered keeps the board it has.

A directory that matches neither has no board, and a session started there
files no issues. That is what a scratch directory or a checkout of an
unrelated project got before boards were per workspace. The `inbox` board is
reached by name, not by where the caller stands: making it the fallback would
file every such directory's issues into one board. Register the directory as
a workspace to give it a board of its own.

Rule 1 is first, and not git, because a workspace registered *inside* another
checkout is a separate body of work: asking git would hand both of them the
outer repository's board. Two boards that read one file (a `beads.boards`
override pointing at another board's database) are named to each other on
the card, on both rows.

The registry lives under `beads.boards` in `~/.claude-launcher/.claunch.yaml` (board name →
`.db` path) and is machine-local for the same reason `workspaces` is: the
values are absolute paths.

### Prompt packs (guidance installed per workspace, chosen per session)

claunch ships agent guidance as Markdown files under
`src/claude_launcher/prompt_packs/` — one file per pack, with a small YAML
header (`title`, `description`). Shipped today:

| Pack | Content |
|---|---|
| `common` | A workspace's common working rules (scratch files, daemon restarts, reporting). Meant to be edited after install. |
| `beads` | Driving the board through `claunch beads`, issue writing rules, and picking work with `bv --robot-*` (never the bare TUI). Agent Mail is not covered. |
| `unreal-runtime` | Driving the Unreal editor, UBT builds and PIE directly: one UE process at a time, never closing an editor the agent did not start, PIE net mode by `-ini` override, unity-build name clashes, judging results from `Saved/Logs`, new worktrees, the editor MCP and fixing its plugin from the source repository. Project-specific values (build targets, `-MaxParallelActions`, driver names) stay in the project's own docs. |
| `unreal-operator` | Handing to a person, as `--assignee operator` issues, the Unreal editor work the project's unattended tooling cannot do: choices that need a person's judgement and visual checks. |
| `non-pytest-project` | For repositories whose tests or builds are not pytest (npm, cargo, go, make, scripts): run them under `claunch window run -- <command>` so they queue for the machine's test window. The daemon adds it to every opening in a workspace whose root holds `package.json`, `Cargo.toml`, `go.mod`, `CMakeLists.txt`, `Makefile`, `build.gradle(.kts)`, `pom.xml`, `Package.swift`, `*.sln` or `*.uproject` (`prompt_packs.detected_for`; the opening header names the file it found). Stating it `false` in `prompt_packs.default_packs` turns that off. Elsewhere add it with `--prompt-pack non-pytest-project` or a workspace install. `common` and the `improv-worker-v2` canonical only point at it. |
| `code-engineering` | Code structure: prefer explicit type matching or `if`/`switch` branches over an early abstraction, and keep specialized code together (locality) instead of one file per case. Not a default; tick it at creation or add it with `--prompt-pack code-engineering`. |
| `thread-reporting` | Report significant progress, findings, changes, waits and outcomes in topic-appropriate user threads. Optional; tick it at creation or add `--prompt-pack thread-reporting`. |
| `role-<name>` | One per packaged mesh role (`role-leader`, `role-worker`, `role-reviewer`, `role-pm`, `role-operator`, `role-specialist`, `role-analyst`, `role-free`, `role-merger`): the role's working rules. The role's stance keeps one or two sentences; the rest is here. |
| `mcp-<family>` | The guidance for one claunch MCP tool family (`mcp-threads`, `mcp-qa`, `mcp-sim`), ticked by default. The MCP server instructions keep one pointer per family because clients cut them short (Claude Code keeps 4096 characters); ticking one at creation is optional: a session whose opening lacks a pack loads it on demand, like a skill, with the MCP `rebrief` tool's `pack` argument (`claunch rebrief --pack`), which serves the copy an opening would carry under the same text id (the MCP `prompt_pack` tool still reads any pack). `mcp-threads` also says to keep each thread to one topic (content that diverged from a thread's title goes to a new `thread_open` thread) and when and how to alert the user in a thread when they must act now. |
| `retrospective` | **On-demand** (see below): the session reviews its own work from the records (transcript, run journal, board, commits, mesh) and then the cflow definition it followed, ending in change proposals posted as a `RETRO @ <run>` comment on its issue. |

A new pack is a new `.md` file in that directory; nothing else lists them.

The workflow has two steps:

1. **Install into a workspace.** Settings ▸ Install ▸ *Prompt packs* shows one
   cell per workspace × pack. Install copies the pack to
   `<workspace>/.claunch/prompts/<id>.md`. A profile is never a target: a pack
   describes one repository's working rules. Each copy is compared with the
   package and with what was last written (`.seeded.json` beside the copies):
   *installed*, *update available* (the package moved on and the copy is
   untouched), *edited here* (Overwrite/Remove ask first), and *local pack*
   (a `.md` the workspace wrote itself, which is offered at creation too).
2. **Choose at session creation.** The create and spawn forms offer every pack
   as a chip you click on or off: the ones installed in the session's
   workspace first, then every pack claunch ships that the workspace has not
   installed, badged "claunch copy" (an installed one is badged
   "workspace"; the badge's tooltip says which workspace, and for claunch's
   copy that installing it in Settings ▸ Install makes it editable there).
   A default pack carries a "default" mark.
   The chips sit in three groups, **General**, **MCP** (the `mcp-*` packs)
   and **Roles** (the `role-*` packs); a role pack that is neither ticked nor required is folded behind
   a "+N more" button. Every chip has a **view** button that shows the pack's
   text under the chips, read the same way the opening would read it (the
   workspace's copy with its edits, else claunch's) and saying which it is.
   Any of them can be ticked, whatever the role and with no
   mesh at all. The ticked packs go into the opening, after the score goal
   and before the mesh/workflow briefing, so the opening still ends with the
   task. The workspace's copy is read when it has one, so a workspace that
   edited its copy gets its edit, and the shipped copy otherwise. The text is
   recorded in the session definition, and each block carries a `text id`
   that `rebrief` answers after a compaction.

From the CLI: `claunch new-session --prompt-pack beads --prompt-pack common`
(also on `claunch spawn`), and `prompt_packs` on the MCP `spawn` tool. A pack
the workspace has not installed goes in as claunch's copy and the create
response lists it under `prompt_packs_shipped`; one that exists in neither
place refuses the create with a 400 and nothing is staged.

### Sending a pack to a running session

The **↻ rebrief** button in a session's terminal toolbar opens the packs pane
on the right (`web/static/packs-pane.js`, `daemon/session_packs.py`). It
lists the briefing, the packs the session's opening carried (with why each is
there, its text id, and "file edited since" when the file it came from has
changed), the packs the opening did not carry, and a log of what was sent from
the pane. Every row has **view** (the exact block a send types) and **send**,
which types that block into the terminal once, after a confirm:

- a pack the opening carried is sent as its recorded opening block, so it
  keeps its text id;
- an `mcp-*` pack is sent as the block `rebrief --pack` loads;
- an on-demand pack (`retrospective`) is sent as the block `claunch retro` sends;
- any other pack goes in under a header saying it was sent by a person, not
  part of the opening.

The session definition is not changed. A delivered `mcp-*` or other pack is
instead *held* in the session's `packs-sent.json`, text included: the session
reminder's Prompt packs section names it with "(sent)" and `rebrief` with its
text id serves it back after a compaction, the text as it was sent. **drop**
stops holding it; on-demand packs are not held. Routes:
`GET /api/sessions/{name}/packs` (the view; `?pack=<id>` for one block),
`POST` with `{"pack": "<id>"}` to send, `DELETE ?pack=<id>` to drop.

### Handing a session its opening again

A session's opening — the prompt packs, the task, and the machine-generated
blocks for a parent, a mesh join, a cflow run and a board issue — is composed
once and typed into the harness once, at creation. Nothing replays it. When
that one delivery does not land (the TUI was not reading yet, or the paste's
separately written Enter was swallowed) the agent sits with no idea what it
exists for, and nothing in the dashboard offered to hand the block over again.

The detail panel's **Opening task** section now carries two buttons under the
task (`web/static/app.js` `sessOpeningActions`, `daemon/session_opening.py`):

- **Re-inject opening** sends the same text through `Session.deliver` with
  `force` — the press is a person's, and waiting for a clear composer is the
  wrong wait when the opening is exactly what never arrived. An unsent line
  in the composer is submitted first, never typed over. Images the opening
  carried are not re-sent; the receipt says how many there were.
- **Copy opening** puts the same text on this computer's clipboard: paste it
  into the terminal by hand when the daemon's delivery is what keeps failing,
  or read it while working out why it did not land.

One text backs both buttons, so they cannot drift. The daemon records the
block it is about to hand over in `<session dir>/opening.json` at creation
(text, time, image count); a session created before that record existed
answers `recomposed` instead — built from its definition's score-goal line,
recorded prompt packs and opening task — and both the panel and the reply say
so, because a reconstruction is not evidence of what the session received.
Nothing is written to the session definition by either call.

Routes: `GET /api/sessions/{name}/opening` returns `{source, text, chars,
images, recorded_at, transport}` (`source` is `recorded`, `recomposed` or
`none`; `transport: "argv"` means the harness took the opening as a
command-line argument, so re-injecting types a second copy and the panel asks
first); `POST` delivers the same block and answers `{ok, delivered, source,
chars, images, reason}`, with `reason` saying why when it did not land (not
running, or no delivery was confirmed within 90s).

**A session with no opening task is asked about** (claunch-1g84z). The
Opening task row is what the session is told once it boots, and the opening is
delivered exactly once — a restore does not replay it. Yet the daemon accepts
a create whose task is blank without a word: `onboard.arrange` appends the task
block only `if plan.task`, so the block simply ends earlier and the session
starts its first turn with no instruction in it. So the #new-session form (New
session and Spawn child are one form, and the check is before either goes out)
asks once when that row is blank:

- **Back to the form** — nothing is sent. The rows keep what was typed and
  `#create-error` stays empty, because this is not an error. Escape and a
  press outside the box are the same answer.
- **Create without an opening task** — the create goes out as it stands.

A box holding only spaces or newlines counts as blank: it reaches the daemon
as no task at all, so it is asked about like an empty one. The agents' MCP
`spawn` tool has no such question — it is the caller's own request, and a spawn
with no task is a normal shape there.

**Context items** (gds6-bfu7). The create form's Opening task (New session
and Spawn child are one form) takes separate context items under the task box
— **+ Add context** adds a title and a text box per item — so an error log or a
spec excerpt is attached as its own piece instead of being pasted under the
request. The agents' MCP `spawn` tool takes the same list as
`opening_contexts: [{title, text}]`. The daemon checks them before anything is
arranged (at most 20 items, 256 KiB each, 384 KiB together, none blank —
larger logs go in as files), writes each to
`<session dir>/contexts/NN-<slug>.txt` with an `index.json`, and ends the
opening — after the task, ahead of uploaded files — with one line per item:

```
[claunch context] 1. pytest log (12.3 KiB, 240 lines) /…/sessions/<name>/contexts/01-pytest-log.txt
```

under a note that names the MCP tools `context_list` / `context_read`
(`claude_launcher/contexts_mcp.py`), which read the items through the daemon
for a harness that cannot open that path. The session definition keeps no copy
of their text. The detail panel lists them under the Opening task and opens
one on a press; they are read-only once the session exists and live as long
as its state directory.

Under the task text the section also shows what the opening carried besides
it (claunch-5lro4): images as thumbnails that open full size, uploaded files
as download links with their size. Both come from what `opening.json` names:
the images are its `image_names` that are still in the session's
`opening-images/` folder; the files are its `files: [{id, name, bytes}]`,
because the session's `uploads/` folder also takes files sent later from the
session line. A record written before `image_names` was kept lists the
`opening-images/` folder instead, and one written before `files` existed shows
no files.
Routes: `GET /api/sessions/{name}/opening/attachments` returns `{images:
[{name, type}], files: [{id, name, bytes, missing?}]}`;
`GET .../opening/images/{image}` and `GET .../opening/files/{fid}/{fname}`
serve the bytes (404 for anything the opening did not carry).

Two settings sit under the matrix, stored in `~/.claude-launcher/.claunch.yaml` under
`prompt_packs`:

- **Default packs** (`default_packs`): packs New session and Spawn child
  tick every time they open. Unticking one in the form leaves it out of that
  one session only — the next opening ticks it again, and a "Spawn same
  setup" seed that left it out does not untick it; take it off the list to
  stop. Installed or not makes no difference: a session gets the workspace's
  copy, or claunch's when the workspace has not installed it, and the form
  says which. Each pack's own header says whether it starts ticked
  (`check_default: true`; the seven shipped packs that say so are
  `asking-the-user`, `common`, `korean-replies`, `mcp-qa`, `mcp-sim`,
  `mcp-threads` and `obvious-decisions`), and the setting holds **one statement per pack**
  (`{pack id: true|false}`) that wins over that header for the packs it
  names. A pack the setting does not mention keeps its header's answer, so a
  pack added to the package later starts ticked without anyone editing this
  file; a workspace copy whose header says something wins over both for its
  own id, so a tick here does not reach a workspace whose copy states its own
  answer — the Settings card marks such a row and names the workspace. The
  form saves **only the rows an operator changed**: a row left as the pack
  answered is not written, so it keeps following the header (and a workspace
  copy's header keeps winning there). A list of ids is still read as "these
  are ticked and the other shipped defaults are not". Only the web form reads
  it: `--prompt-pack` on the CLI and `prompt_packs` on MCP `spawn` take
  exactly the packs named.
- **Required by role** (`role_packs`): role → packs. A session whose primary
  role or one of whose subroles is listed gets those packs whether ticked or
  not; the form shows them ticked and locked with a 🔒 <role> badge. The
  setting overrides **one row at a time**: a role it names takes its own
  list, and a role it does not name keeps the package's packs — so a role the
  package adds later is not hidden by a config written before it existed
  (claunch-imo9c.3). `{"worker": []}` states that a role requires no pack;
  leaving the row out does not. A
  required pack needs no install: the workspace's copy is used when it has
  one (an edit there wins), and the copy claunch ships otherwise — the form
  badges it "claunch", the opening block says "shipped with claunch" and
  why it is there ("required by role <role>", else "ticked at session
  creation"), and the create response lists it under `prompt_packs_shipped`. Only a
  mapped pack that exists in neither place refuses the create, with the role
  named. Roles are matched by canonical name on the joined mesh, so aliases and
  a role inferred from the handle count too. The default maps every packaged
  role to its `role-<name>` pack, and the `unreal` role (a domain subrole in
  the packaged role set, held beside a primary role:
  `--role worker --subrole unreal`) to `unreal-runtime` and `unreal-operator`.
- The `merger` role is a capability subrole: a member holding it (in the
  worker's mesh) may take other workers' landing requests on a landing queue
  it drives (`daemon/landing_route.py`). A `leader` always counts as holding
  it, and a member that joins as, spawns as, or is changed to `leader` is
  given `merger` as a subrole that cannot be removed while it leads; the
  create form shows it ticked and fixed, and the wizard summary prints
  `leader (+merger)` (when the mesh's vocabulary has `merger`). A session
  that drives a run holding a landing queue (a v1 `landing_queue:` run, the
  `stack` sub run, a v2 `landing` collection) is given `merger` by the daemon
  within a minute (claunch-nie6o). That grant is shown: the session is typed a
  role-change notice with the reason, `claunch mesh subroles <mesh> <handle>`
  prints it, and the web roster and session panel mark it `auto: merger`. A
  person takes it back with `claunch mesh subroles <mesh> <handle> --remove
  merger` or by unticking it in the session's role editor; the daemon then
  does not grant it again until a person adds it back.

The create and spawn forms end the Prompt packs row with one line naming
every pack the opening will carry and why, one chip each (default, ticked, or the role
that requires it, and whose copy: the workspace's, or claunch's because it is not installed
there). When the Role row is blank it says
which role the handle will resolve to, since that role decides the packs.

The join briefing prints the role's short stance and a `role prompt packs:`
line naming the packs its roles require. `claunch mesh stance <mesh>` prints
the stance followed by the text of those packs (the copy installed in the
current directory's workspace, or claunch's), which is how a member that
joined by hand, without a create-time opening, reads them.

HTTP: `GET /api/prompt-packs` (catalog, per-workspace status, both settings,
`shipped_default_packs` — what the packs' headers say —,
`saved_default_packs` — the per-pack overrides the config states — and
`saved_role_packs` — the role rows the config states, apart from the merged
answer, so a card can tell an operator's row from the package's; each
workspace row carries `copy_check_default`, what that workspace's copy states
about starting ticked, which is the value that wins there),
`GET /api/prompt-packs/offer?cwd=` (what the form offers there),
`GET /api/prompt-packs/text?id=&cwd=` (one pack's text as a session there
would get it, with `source` — `workspace` or `package` — and for a workspace
copy its `status`: `current`, `stale`, `edited` or `local`; 404 for an id
that is neither installed nor shipped),
`POST /api/prompt-packs/install|remove` (`{workspace, pack, force}`),
`PUT /api/prompt-packs/role-packs` (`{role_packs?, default_packs?}`; each
overrides item by item, `default_packs` takes `{pack id: bool}` or a list of
ids, `null` clears that setting so its defaults answer again, and a bad id or
value in either saves neither).

#### Workspace prompt (every session created in a workspace)

A workspace copy whose header says `delivery: always` is that workspace's own
prompt: every session created there gets it — the create form, `claunch
new-session` and a spawn alike, whatever was ticked and whatever the role,
right after the daemon's prompt and before the ticked packs. A worktree under
the workspace (`.claude/worktrees/<name>`) counts as the workspace. Put a
Markdown file in `<workspace>/.claunch/prompts/` with that header; nothing
needs installing or ticking. Only the workspace's copy decides — claunch's own
copy of a pack is never always — and a shipped on-demand id stays out. It is
on by default and one session can leave it out: untick its chip on the form
(the box starts ticked on every opening), `--no-workspace-prompt` on
`claunch new-session`/`claunch spawn`, `no_workspace_prompt` on the MCP spawn,
or `workspace_prompt: false` in the request body. Turning it off leaves out
every `delivery: always` pack of that workspace; one ticked anyway goes in as
an ordinary pack. The opening header
says "this workspace's own prompt", and the session record keeps `always`
through reminders, rebriefs and daemon restarts. A session created before the
file appeared does not get it. This repository's is
`.claunch/prompts/test-isolation.md`.

#### On-demand packs (sent to a running session, never in an opening)

A pack whose header says `delivery: on-demand` is not chosen at creation: it
is typed into a session that is already running, when it is asked for. The
shipped one is `retrospective`. It is kept out of everything that builds an
opening, by one rule (`prompt_packs.offerable`) applied in every place: the
create form does not offer it, ticking it (`--prompt-pack`, `prompt_packs`)
refuses the create with a 400, and neither setting may name it — saving it as
a default pack or a role's requirement is a 400, and a saved setting that
already names one is read without it. It still installs like any pack, so a
workspace can edit its text; which kind a shipped pack is follows claunch's
header, whatever the workspace copy says.

- `claunch retro [SESSION]` (default `$CLAUNCH_SESSION`) types the
  retrospective into the session — the person's door for a session whose
  cflow run did not end normally. The terminal header's **retro** button does
  the same. `--print` writes the text to stdout instead and touches nothing;
  `--pack <id>` names another on-demand pack. The block the daemon types is
  headed by the line `retrospection: trigger=manual, auto record=true`, so the
  retrospective is recorded at once; `--review` sends `auto record=false`
  instead, and the record waits as a wrap-up draft for the person to confirm.
- improv-worker-v2 asks for it itself: its `settle` procedure runs the
  `retrospective` node after the settlement and before the end decision, and
  that node has the agent run `claunch retro --print`. The node gives the pack
  `trigger: run`, the run id, the workflow, the issue and `auto` from the run
  input `retrospection_auto_record` (default true). A failed retrospective
  does not hold up the end decision.
- Both paths end with the pack's recording step (claunch-lmnlv): the agent
  files `wrapup_draft kind=retrospection` with `auto`. `auto: true` is
  confirmed by the daemon at once (actor `auto`, `settled_by: auto`); `auto:
  false` leaves the draft in the session's wrap-up pane (Retrospection tab)
  for the person to edit, discard or confirm. `auto` is accepted for this kind
  only. A confirmed draft becomes a record in
  `<launcher home>/retrospection.sqlite3`, listed on the dashboard's
  **Retrospection** page (`#/retrospection`, read only: workspace, session and
  text filters) and served by `GET /api/retrospection`
  (`?workspace=&session=&q=&limit=`, newest first, body cut to an excerpt),
  `GET /api/retrospection/facets` and `GET /api/retrospection/{id}`.
- The text is sent, not recorded on the session definition, so session
  reminders do not restate it.
- HTTP: `GET /api/sessions/{name}/retrospective` (`{block}`),
  `POST` the same path (types it, `{delivered, auto_record}`; `?auto=0`
  heads it with `auto record=false`), `?pack=` for another
  on-demand pack (an opening pack is a 400). `GET /api/prompt-packs` lists the
  on-demand ids under `on_demand_packs`.

### The daemon prompt (one text every session of this daemon gets)

Each daemon instance can hold one prompt of its own that it puts into the
opening of **every** session it starts, whatever the role or mesh, as the
first prompt pack (id `@daemon`, header `-- this daemon's own prompt`; no pack
file can have that id, so a workspace's own `daemon.md` is a separate pack). It is
daemon configuration, not source code and not a workspace file: it lives in
the instance's state directory, `~/.claude-launcher/daemon/daemon-prompt.md`
for the default daemon and `daemons/<name>/daemon-prompt.md` for `-L <name>`,
so two daemons on one machine never read or show each other's. Empty (or no
file) means the daemon has none.

Edit it under **Settings ▸ Install ▸ Daemon prompt**. The create form shows it
as the first chip of the Prompt packs row (badged "daemon", its **view** shows
the text), ticked; untick it to leave it out of
one session (`daemon_prompt: false` in the body, `--no-daemon-prompt` on
`claunch new-session`/`spawn`, `no_daemon_prompt` on the MCP `spawn` tool). A
change reaches new sessions in their opening and running ones that took it as
a new text id in the session reminder (emptying it releases it from them).

Agents see and change it through the session MCP tool `daemon_prompt`
(`op: get`, or `op: set` with the whole new `text`; empty turns it off). Every
save, from the web or an agent, keeps the text it replaced in
`daemon-prompt.prev.md` and appends `{at, by, chars, previous_chars}` to
`daemon-prompt.log.jsonl` beside it, so a bad edit can be traced and undone.
The text is limited to 32,000 characters.

HTTP: `GET /api/daemon-prompt` (instance, path, text, size), `PUT
/api/daemon-prompt` (`{text, by?}`); `GET /api/prompt-packs/offer` carries it
as `daemon_prompt`.

### Joining with a role, or opening another session's conversation

Two creation-time choices sit beside each other in the form. A **role** is the
new session's membership in a mesh and works with every harness. **Resume**
selects a Claude conversation and therefore remains Claude-specific:

```bash
claunch new-session -s rev --profile work --mesh team --role reviewer
claunch new-session -s side --profile work --resume rev --fork-session
claunch new-session -s pick --profile work --resume         # claude's own picker
```

**`--role NAME`** requires `--mesh` and resolves against that mesh's current
vocabulary — packaged roles such as `leader`, `worker` and `reviewer`, or a
custom role the mesh authority installed. The join briefing carries the full
stance and a content id before the first task. Later session reminders name
that id; when the attached text is no longer in the conversation, `rebrief`
or `recall` returns the current stance. Claude, Codex and declared harnesses
therefore receive the same role text through the same path. Unknown names are
refused before the session is built. `GET /api/roles` serves the packaged
preview and `GET /api/mesh/<mesh>/roles` serves the selected membership's
authoritative options.

**`--resume [SESSION|UUID]`** opens an existing conversation instead of a new
one. Name a session this daemon knows and the registry maps it to that
session's pinned conversation; pass a uuid and it goes through as-is; pass the
flag bare and claude opens its interactive picker. **`--fork-session`** (a
checkbox in the web form, and claude's own flag) resumes into a *copy*: the
original conversation is left untouched, and the copy is minted at an id
claunch pins — so the fork restores and respawns like any other session. Both
are refused alongside raw args that already steer the conversation, rather
than silently letting one win.

Resuming *without* a fork means the two sessions share one conversation, which
is the point when you are picking up an exited session's work elsewhere — and
a footgun if the source is still running. The web picker shows each session's
status next to its name for exactly that reason.

A fork is only offered once the source has actually spoken. Claude writes the
transcript on a session's first turn, so a session started seconds ago has a
pinned id and an empty or missing jsonl behind it, and `--resume` of one kills
the child on startup. Both the offer and the refusal read the same answer, so
the row greys instead of inviting a spawn that dies. The check stops at
whether there are bytes there: a transcript that exists but cannot be read
(corrupt, permission-denied, held by another process) is still offered, and
fails loudly in the child, because a wrong refusal would take the fork away
with a reason that is not true.

### quick-fork and merge — a scratch copy that reports back

The fork above is a creation-time choice with a form around it. **quick-fork**
is the one-press version, and it comes with its way back:

Quick-fork supports both Claude and Codex sessions once their conversation ID
and transcript are available. Codex uses `codex fork <SESSION_ID>`; claunch
records the copy's new ID and uses `codex resume <COPY_ID>` on restart. Both
harnesses keep the copy in the origin's working directory.

```bash
claunch quick-fork A                    # start A-qf1: a copy of A's conversation
claunch quick-fork A --task "try the other approach" -a
claunch quick-fork A --mesh . --workflow .   # ...and give it A's mesh and A's child run
claunch quick-fork A --mesh . --role worker --sibling   # beside A, as a worker
claunch quick-fork merge -f wrap.md     # from inside the copy: hand the wrap-up in
```

The copy is a **child** of `A` (spawned with `fork`, so it restores and
respawns like any child) whose conversation is `A`'s up to this moment, with
one block on top — *`--- forked from here ---`*, naming the origin, the copy
and a marker id. Everything above the marker is `A`'s; everything below is
the copy's. By default it joins no mesh, drives no run and mints no board
issue: it is a branch of one session's conversation, and the work it does is
the origin's. The web UI has it as the terminal header's **⑂ fork** button
(and `q` on a rail card), which opens a form with four rows and then the
copy: **Placement** (as a child of `A`, or as a sibling under `A`'s parent —
a root when `A` is one), **Mesh**, **Role** and **Workflow**. Each row
preselects what the copy would inherit, marked *(recommended)*, and each can
be set to anything else.

That default is a judgement and not a limit. A copy given a job of its own
has to be able to report it, so `--mesh` and `--workflow` (body fields
`mesh` and `workflow`) take it the other way, and **`.`** means *the
origin's* — resolved by the daemon, so you never type a name. For the
workflow, *the origin's* is the run its own run hands a child
(`default_child_cflow`): a copy of an `improv-leader` session inherits
`improv-worker`. One corner is worth knowing: `--mesh .` on an origin that is
in **no** mesh follows spawn's usual rule and **opens** one between the two.

**Role.** `--role` (body `role`) is the copy's role in its mesh. A mesh has
one live holder of an exclusive role, so a copy of a leader cannot be a
leader there: the form disables the row's `leader` entry with its holder
named and preselects the origin's role, or `worker` when that is taken; the
daemon refuses the same request with a 400. Because the conversation above
the marker was held under the origin's role, the marker block carries a
`role:` line — and when the two differ it says `role: CHANGED`, that the
origin's role and its duties stay with the origin, and which stance to read.

**The copy shares the origin's checkout, and cannot be given one of its
own.** This is the shared fork policy for both harnesses. Claude keeps
transcripts per working directory, so its conversation must open there;
`fork` together with `worktree` is refused. The two sessions then
edit the same files with one shared git state and no lock between them. The
marker block says so in the copy's first screen, and the CLI prints it on
every fork, because the only defence is that both sessions know: keep them to
different areas, or settle the boundary through a merge before writing to a
file the other may be holding.

**merge** is only offered on a session that *is* a quick-fork (its record
carries `quick_fork_of`), and it goes back to that one session. It has two
halves. The operator's press — the header's **↩ merge**, or `claunch
quick-fork merge -t A-qf1` — types a request into the copy: write a wrap-up
of everything since the marker and hand it in. The row reads `merging…` until
it does, and a second press is the plain kill. The agent's completion — the
MCP `handoff` tool with `text`, or `claunch quick-fork merge -f FILE` from
inside — is what actually moves: the daemon types the wrap-up into `A` as a
fenced block (*merged from A-qf1*, marker and fork time on it) and **then**
ends the copy. In that order, always: a delivery that fails or times out
(`daemon.handoff_deliver_timeout`, 120 s — the origin's keyboard may be busy)
keeps the copy alive and says so, because the wrap-up is the only thing of
the copy that survives. Nothing reads the transcript; the agent writes the
wrap-up, since it is the one that knows what since-the-marker meant.

**A copy can be quick-forked again.** A copy has both buttons, **⑂ fork**
and **↩ merge**, so `A` → `A-qf1` → `A-qf1-qf1` is a chain, and each copy
merges back to the one it was copied from. When that origin has ended by the
time the merge comes, the merge is **delegated** to the nearest live session
above it: from each session the walk goes to its own origin when it is a
copy, otherwise to its parent, and a record that was removed is stepped over
(its children were already moved up to its parent). The request and the
delivered block both carry a `delegated:` line naming the origin that ended,
and the detail panel's **Merge back to …** button names the session it will
actually reach. With **no** live session above the copy, the operator's
press is refused with the chain it checked. A copy hands its wrap-up in
only after that press (or when it may merge on its own), so the other case
is a copy whose press was accepted and whose sessions above all ended
before it handed in; that completion is answered rather than refused: the wrap-up is saved as
`merge-undelivered-<time>.md` in the copy's session directory, the copy is
**not** ended, its viewers get a notice, and the reply (`undelivered: true`,
`saved`, `note`) tells the agent to tell the user — who resumes one of those
sessions and merges again, hands the work off to a live session, or ends
the copy. A `deep_think` copy is the exception: its answer belongs to the
session that asked, so it is never delegated past it. Nesting still counts
against `spawn.max_depth`.

### deep_think — a session asks itself, a copy answers

The MCP `deep_think` tool is the quick-fork pressed by the agent itself, for
one question. `deep_think {question}` forks the asking session into
`A-dt<n>` (the copy holds A's whole conversation, so the question may lean
on it), puts the question on top as a *deep-think: QUESTION* block, and
**returns at once**. The answer is not in the reply: the copy explores,
reasons, and hands its answer in with the `handoff` tool — a merge — which
types it into A as a *deep-think: ANSWER from A-dt<n>* block in a later turn,
and ends the copy. What A saves is context: the exploration is spent in the
copy's window, and only the answer comes back.

- **Edits.** The copy stands in A's checkout and may edit; before and after
  it writes, it says what with `deep_think {op: notify, text}`, typed into A
  as a *NOTE* block.
- **Message log.** Notes and the answer are also written into the log of
  every mesh A belongs to (and this daemon owns), from `deep-think:A-dt<n>`,
  addressed to nobody — the record of the room, not a second delivery.
- **Record.** Question and answer are kept as a search record of the copy,
  so `search` finds them after it is gone.
- **Model and effort.** `model` / `effort` run the copy differently, under
  the spawn policy like any child's.
- **Limits.** At most `daemon.deep_think_max` (3) copies per session run at
  once. Each has a deadline (`minutes`, default `daemon.deep_think_timeout`,
  30 min). Past it A is asked to `extend` or `cancel`; if it does neither
  within `daemon.deep_think_grace` (5 min) the copy is asked to hand in what
  it has, and after one more grace it is ended and A is told no answer is
  coming. `deep_think {op: status}` lists what is running.

### handoff — the same relay between any two sessions

Take the fork away and what is left is a session handing its work to another
and ending: **handoff**. `D` writes what is done, what is left and where it
is; the daemon types it into `C` (*handoff from D*) and ends `D`. Any live
session can be the target, which is why it needs a picker and lives only in
the session's **detail panel** (the *Hand off* box, with a select of the
other live sessions), not in the header.

```bash
claunch handoff -t D --to C             # the operator's request: D is asked to write one
claunch handoff --to C -f handoff.md    # from inside D: hand it in, D ends
claunch handoff --cancel                # withdraw a pending request
```

Same two halves, same order, same route (`POST /api/sessions/{name}/handoff`
without `text` requests, with `text` completes; `DELETE` withdraws), same
rule that a kill clears a pending request. A quick-fork may hand off to a
third session too (`to` names it); only *merge* is fixed to the origin.

### Created with a job (mesh · workflow · opening task)

A session is rarely wanted on its own. It is wanted **in** a mesh, driving a
particular run, with an opening instruction — and until all three have landed
it is a terminal nobody is listening to, or an agent that does not know why it
exists. So they are options on the create call, not three steps after it:

```bash
claunch new-session -s w1 --role worker \
    --mesh dev --as worker_1 \
    --workflow feature-dev --context "the export path" \
    --task "take the API half; report when the design note is up"
```

The same keys on `POST /api/sessions`, the same fields in the web form's
**Start it working** box (mesh and workflow are pickers, not text boxes), and
the same set an agent's [`spawn`](#agents-that-build-their-own-team-spawn--hierarchy--member-graph)
tool has always had — that path composed these from the start, and this is
that composition shared rather than a second one.

Two properties are worth knowing:

- **Nothing is built until the request is known to be honourable.** A mesh
  that is not here, a handle already taken, a workflow not declared in that
  directory: each is a `400` with no session left behind, instead of a live
  session whose join failed after the fact. (It has to work this way — the
  system prompt is fixed when the PTY starts, so anything going into it must
  be known before the session exists.)
- **One opening block, not three.** The mesh briefing, the workflow assignment
  and the task arrive as a single message. They used to be three independently
  idle-gated pastes racing into the same terminal, which needed a settle
  constant tuned against the paste-Enter delay to keep the task from being
  glued onto the briefing's closing fence.
- **It is not typed in at all.** The join and the run happen while the session
  is registered but not yet started, so the block they compose is handed to
  `claude` as its positional prompt (`claude [options] [prompt]`) and *is* the
  first turn. A TUI spends about ten seconds between going quiet and being
  able to accept a submit — long enough that an opening message typed into it
  reliably ended up in the composer, unsent. A message on the command line is
  read before the process reads a key, so that window does not exist. Harnesses
  with no such argument are still typed into, and `Session.deliver` waits them
  out (see [docs/mesh-design.md](docs/mesh-design.md#why-delivery-is-always-send-keys)).

What goes in the **system prompt** versus the opening block follows what is
true for how long. The handle this session answers to and the run it drives
hold for its whole life, so they are appended to claude's system prompt beside
the role stance and survive compaction and restore. Who it can reach right now
does *not*: `connect`/`disconnect` rewire the member graph mid-session, and a
frozen roster would have the agent addressing peers it cannot reach and
reading the refusal as a bug. That half stays in the briefing, which is
re-derived every time it is sent. Only claude has `--append-system-prompt`, so
the briefing is the channel that must be sufficient on its own; the system
prompt is the reinforcement where there is one.

### Restore on daemon restart

Sessions die with the daemon (the tmux model), but their *definitions* persist.
On the next daemon start, sessions created with `--restore` (the default; flip
with `daemon config restore false`) are relaunched. A claude session's
conversation id is pinned at creation (`--session-id <uuid>`, recorded in the
definition), and a restore reopens exactly that conversation with
`--resume <uuid>` — never `--continue`, which would grab whatever conversation
in the same cwd + profile happens to be the most recent (and can belong to a
different session). If the session's own args already pick a conversation
(`--resume`/`--continue`/`--session-id`), they win and nothing is pinned. Raw
output logs survive under `~/.claude-launcher/daemon/sessions/<name>/` either
way.

**Keeping sessions across a restart (PTY host).** With the daemon setting
`pty_host` on (`claunch daemon config pty_host true`, or the "Keep sessions
across a daemon restart (PTY host)" card on the web UI's Settings page; POSIX
only, off by default, read when the daemon starts), the session PTYs and their programs belong to a separate PTY host
process instead of the daemon. A plain `claunch daemon restart` then keeps
them: the daemon lets go of each session, the host keeps it running and keeps
its output in a 1 MiB ring, and the next daemon takes it over as it is -- same
process, same screen, the output it missed appended to its log, nothing
resumed and nothing queued. That includes a session created `--no-restore`:
the flag says whether an ended program is relaunched, and a kept one never
ended. A daemon that crashed or was killed leaves its
sessions running the same way (their logs can then miss what was written
while no daemon was attached). `claunch daemon restart --with-pty-host` ends
the sessions and the host too, and the new daemon relaunches them on a new
host as described above -- use it when the PTY host's own code changed (a
kept host goes on running the old code; the workflow `restart:` script
`tools/restart_live.py` adds the flag by itself in that case). The web UI's
daemon card has both buttons, and a session's gated restart request carries
the choice to the approval card. `claunch daemon stop` always ends the
sessions and the host. A starting daemon that finds a host it cannot talk to
(another protocol version, or a token that no longer matches) ends that host
and its sessions with SIGTERM before it relaunches them, so no conversation
runs twice; if the host cannot be ended, the sessions it runs are left there,
are not relaunched, and the daemon log says so.

**Waiting for a restart from inside a session.** The MCP tool
`await_daemon_restart` is one call that returns when a different daemon is
serving (`restarted: true`, with the new `boot_id` and start time, once that
daemon has finished restoring its sessions) or says `restarted: false,
reason: "timeout"` when none did in time. It only waits: restarting and
stopping the daemon stay the user's commands and the tool starts neither. The
timeout is the call's `timeout` (30 to 86400 seconds) or the daemon setting
`restart_wait_timeout` (`claunch daemon config restart_wait_timeout 1800`,
the default; also on Settings ▸ Session usage, claunch-2ybw3.16). The call can only outlive the restart where the session does,
so it needs `pty_host` on and a restart that keeps sessions: a session whose
process a restart would end is answered `supported: false` with the reason at
once, and hears of the restart through the resume notice as before. A session
that waits in the tool and is kept is left off that notice, because the tool's
result already tells it; one that was relaunched after all (`--with-pty-host`,
`daemon stop` then `start`, a host that died) lost the call and gets the
notice. While it waits the tool sends MCP progress notifications once a
minute, which is what keeps Claude Code from ending a call that has been
silent for 1800 seconds (`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT`).
Known limit: the record that leaves a session off the resume notice lasts
until the call's deadline and is removed only by a timeout or a cancel
notification that reaches a running daemon. A call that ends any other way
(the harness drops it without a cancel notification, or it is cancelled while
the daemon is down) leaves the record in place, and a kept restart inside the
remaining time then gives that session neither the tool result nor the resume
notice. A shorter `timeout` shortens that interval.

**A profiled restart.** The web UI's daemon card has a third button,
*Restart with profiling*, and a session's gated restart request offers
*Approve, with profiling* beside Approve. Either one restarts exactly as its
plain counterpart does, with one difference: the successor attaches
`py-spy record` to itself by pid once it is up (Linux only; py-spy must be on
PATH or in `~/.local/bin`). The daemon is not launched *under* the profiler:
py-spy kills a command it started when the capture window ends, so a daemon
spawned that way would die ten minutes after the restart and take every
session's PTY with it. Instead the daemon allows a tracer with
`prctl(PR_SET_PTRACER)` — the `ptrace_scope=1` gate is about who may attach,
and a process may name its own tracer, which an outside `py-spy dump` cannot
do (that is why the 2026-11-12 restart investigation could not see what
stalled the event loop) — starts the profiler as its own child, and narrows
the allowance to that pid once the profiler is past its first second. Before
the capture starts, a `py-spy dump --nonblocking` probe checks that py-spy can
read this interpreter's stacks; when it reads no Python frame, no capture
starts and the reason goes to the daemon log, to `profiling.failure` on
`GET /api/daemon` and to the daemon card (claunch-tjpx5: py-spy 0.4.2 records
only empty stacks from a free-threaded 3.14 daemon). The capture runs with
`--nonblocking` at 20 Hz for ten minutes — blocking sampling stops the daemon
for every sample, and at 100 Hz it held a 109-thread daemon stopped for 502s
of 12 minutes — and is written to
`~/.claude-launcher/daemon/profiles/daemon-<UTC minute>.raw` (py-spy's raw
format; render it with `flamegraph.pl` or a speedscope import), with py-spy's
own output beside it as `<capture>.log`. `GET /api/daemon` reports whether
this boot is the profiled one (`profiling.active` and its path). The profiler
exits when its window ends and the daemon keeps running. The PTY host is
untouched by profiling — `keep`/`full` still decide its fate — and a host that
cannot run py-spy disables the button and answers a request with the reason
(409) instead of restarting into a capture that never starts. A free-threaded
daemon (`Py_GIL_DISABLED`) counts as such a host while its py-spy is 0.4.2 or
older, or reports no version.

**The port answers while the fleet is restored.** A new daemon binds its port
before it takes sessions over, and reports what it is doing on `GET
/api/health` and `GET /api/daemon` as `boot: {"phase": "restoring", "done":
N, "total": M}` (`"ready"` afterwards). Restoring 30-odd sessions is mostly
the pyte replay that rebuilds each one's screen, about a quarter of a second
apiece; the alternative was holding the port until it finished, which left
every client looking at a dead daemon for the whole stretch. The dashboard
shows the progress as "Restarting the daemon -- restoring sessions N/M", and
a terminal whose socket drops because of a restart is told so by the
`shutdown` frame (`{"type": "shutdown", "restart": true}`) rather than left
to infer it from silence.

**A PTY host on older code.** A kept host goes on running the code it read at
its start, so the host reports a code id in its hello -- `p<protocol>-<16 hex>`,
a hash over `daemon/ptyhost/*.py` and `daemon/pty_backend.py` -- and the
daemon compares it twice. Against the code the daemon itself loaded: a
mismatch is a *stale* host, shown by `claunch daemon status` (the `pty host:`
line), by the yellow badge in the web UI's sidebar header (the badge is grey
with the setting off, green with a connected host, red when the setting is on
and no host is reachable; its tooltip gives pid, protocol, code, sessions and
uptime) and by a line on the daemon card. Against the code on disk now, which
is what the next daemon will load: a keep restart with a mismatch is
refused, with the changed files and two ways forward --
`claunch daemon restart --with-pty-host` replaces the host (the sessions are
relaunched) and `claunch daemon restart --keep-stale-host` keeps the old host
anyway. The refusal exits 2; it applies to `--all` instance by instance and to
`--force` on an answering daemon. The API answers a keep restart or shutdown
with 409 unless the body says `"keep_stale": true`, and
`GET /api/daemon/restart-check` gives the same check read-only. On a
session's gated request the approval card shows the refusal and offers
"Restart with PTY host" and "Keep anyway" in place of Approve; an unanswered
stale request is settled as rejected at its deadline (the clock does not
choose between ending the sessions and keeping old code), and the asking CLI
prints why. `tools/restart_live.py` asks the daemon the same question before
it falls back to comparing the git trees. A host from before the code id
reports none and counts as stale.

**A restart that cannot finish is refused before it stops anything.** The
dashboard's CLI tab runs in a shell the daemon ends as part of its own
shutdown, so a restart typed there is handed to a process in a session of its
own and the tab prints that it did. On a platform where that child stays
inside the daemon's job, and for flag combinations the command cannot honour
(`--all` with `--force`, `--with-pty-host` with `--keep-stale-host`), it
prints why and exits 3 without touching the daemon — a restart that stopped it
and then could not start a successor would leave nothing running.

**A restart never loses a session.** Whatever is *not* relaunched — it had
already exited, it was created `--no-restore`, or its relaunch failed — comes
back as an **exited record** rather than being forgotten: still listed, still
carrying its pinned conversation, so `claunch respawn <name>` (or the web UI's
resume) revives it days later. Attaching to such a record shows the final
screen it left behind, replayed from its log.

Records therefore accumulate, and only you drop them:

```bash
claunch clear-sessions      # drop every exited record; running sessions stay
claunch clear-sessions --logs   # ...and delete their session directories (output, scratch, uploads)
```

Dropping a record is the one thing that makes a session unresumable, which is
why nothing does it automatically. Auto-generated names (`s0`, `s1`, ...) skip
anything still taken — including exited records and the session directories
left on disk — so a name is never silently recycled onto another session's
log; `--logs` is what frees those numbers again.

### Other harnesses (codex, pi, ...)

Which harnesses exist is **declared, not hard-coded**. The packaged set ships
`claude`, `codex`, `pi`, `kimi` and Cursor's `agent`; `claunch harnesses` shows
whether this machine can actually run each one.

The packaged source is `claude_launcher/harnesses.yaml`. It carries command,
storage, auth mode, shared-token route and conflicting-key rules together and is
included in the wheel alongside the existing packaged workflow YAML files.

For example:

```
$ claunch harnesses
declared harnesses:
  claude     [ready        ] profile-managed
  codex      [ready        ] codex
  pi         [not installed] pi
  kimi       [ready        ] kimi
  agent      [ready        ] agent
```

**Declared is not installed.** `pi` ships in the set whether or not you have
it. `claunch harnesses` reports availability, and a session form shows the
selected profile's missing harness as unavailable without offering an
alternative picker. Spawning one that is not installed is refused up front,
naming the program it looked for, instead of failing later as `could not spawn`.

`~/.claude-launcher/.claunch.yaml` overrides or extends the set. Overriding is **per harness,
not per field** — a name in the config replaces that harness's whole
definition, so a half-merged declaration (new command, inherited flags) cannot
happen:

```yaml
harnesses:
  codex:
    command: codex          # string or argv list
    args: []                # optional, before the session's own args
    env: {KEY: VALUE}       # optional overrides
    home_env: CODEX_HOME     # optional isolated per-profile home
    auth: oauth              # claude, oauth, api-key, or none
    clear_env:               # variables forbidden by this auth mode
      - OPENAI_API_KEY
    empty_env: []            # variables forced to the empty string
    login_args: [login]      # optional interactive login argv
    image_paste_transport: clipboard # clipboard (default) or path
    image_paste_path_format: uri     # uri (default) or native; for path transport
    copy_transport: terminal # terminal (default): its copy writes OSC 52,
                             # which the web terminal puts on the browser
                             # computer's clipboard. host: it writes only
                             # the daemon machine's clipboard; after an
                             # Enter or Ctrl+O in that session the web page
                             # copies what the daemon's clipboard history
                             # gained in the next few seconds.
    image_paste_keys: [M-v]  # optional; the key this harness reads a
                             # clipboard image with, in tmux key names.
                             # Alt+V on the terminal and a paste onto it
                             # deliver at once; the session line's Alt+V,
                             # Ctrl+V and image-file picker upload from the
                             # browser and deliver when its send goes out,
                             # filling the daemon machine's clipboard and
                             # sending this. Undeclared means images are
                             # not handed over (and Alt+V stays the
                             # terminal's Meta-v).
    description: "..."      # optional, shown in status surfaces
  pi: null                  # a tombstone: drop a packaged harness
```

An `auth: api-key` declaration must add `token_env: SOME_API_KEY`; this is the
destination of the profile's shared `set-token`, not another stored secret.
The packaged Pi declaration also sets `provider_adapter: pi`; this adapter is
valid only with `auth: api-key` and projects a selected claunch provider into
Pi's native provider/model registration.

Every new user-facing session requires a **profile selector**, and that
selector is the only source of its harness. A bare profile uses the
`harness:` default stored under `profiles.<name>` in `~/.claude-launcher/.claunch.yaml`
(or inherits it, then defaults to Claude). An explicit
`PROFILE:HARNESS` selects a harness for that execution without changing the
YAML. Managed sessions resolve either form once and persist the canonical
`PROFILE:HARNESS`, so later default changes do not reinterpret a restore:

```bash
claunch create ds4 --no-seed
claunch set-harness ds4 claude       # writes profiles.ds4.harness in YAML
claunch run ds4                      # uses that stored default
claunch run ds4:pi                   # one-run override; YAML is unchanged
claunch login ds4:codex              # OAuth in ds4/codex/
claunch new-session -s pi --profile ds4:pi -c ~/proj
```

### Restricting harnesses by profile or provider

Both profiles and providers accept an optional `allowed_harnesses` list:

```yaml
providers:
  kimi-api:
    allowed_harnesses: [claude]
    env:
      ANTHROPIC_BASE_URL: "https://api.kimi.example/"

profiles:
  account:
    allowed_harnesses: [claude, pi]
  ds4:
    parent: account
    provider: kimi-api
    # Intersects account + kimi-api, so ds4 effectively allows only claude.
    allowed_harnesses: [claude, kimi]
```

The field being absent means unrestricted. An explicit `[]` allows no
harnesses. Profile constraints are intersected from the root ancestor through
the selected profile, then intersected with the effective provider's list
(own → ancestor → global → default). Unknown future harness names may remain in
the list, but only currently declared harnesses are offered.

The rule is enforced for bare defaults, explicit `PROFILE:HARNESS`, provider
overrides, `set-harness`, direct runs, managed creation/spawn, restore and
borrowed auth (the lender must also allow the consuming harness). API and UI
selector lists omit denied combinations; `profile_details[].harness_policy`
retains the denial reason for diagnostics.

The Web create form and Spawn modal show linked **Profile** and **Harness**
pickers: each base profile appears once, and changing it rebuilds Harness from
that profile's policy-filtered choices. The browser submits their combination
as canonical `PROFILE:HARNESS`, such as `ds4:pi`. The terminal
`new --wizard` and `spawn --wizard` forms show the same choices in one
`Profile : Harness` picker, labelled `PROFILE/HARNESS`, such as `ds4/pi`.
The effective default and every non-default alternative go through the same
profile/provider `allowed_harnesses` intersection. Denied combinations are
omitted, so a `codex` profile restricted to `[codex]` offers only `codex` in
its Harness picker. Sending a separate `harness` field/flag to the API is
rejected. A session saves the canonical selector, so
`ds4:pi` restores as Pi even if `profiles.ds4.harness` later changes.
The colon is logical only and never becomes part of a Windows path.

The same creation surfaces offer a **Model** picker. Claude declares
`haiku`, `sonnet`, `opus`, and `fable`; Codex declares `luna`, `terra`,
`sol`, and `astra`. The selected alias is saved with the session and launched as
`--model=<alias>`. A profile's `.claunch.yaml` `env` remains authoritative,
so Claude aliases can continue to resolve through values such as
`ANTHROPIC_DEFAULT_OPUS_MODEL`. Omitting Model uses the harness default. A
child inherits its parent's selection; changing or clearing it is governed
by `spawn.allow_args`.

Each choice is shown with the backend model id it reaches, where the
launcher can name one: the daemon resolves the alias out of the profile's
own environment on Claude (`ANTHROPIC_DEFAULT_SONNET_MODEL` and its
siblings, published as `profile_details[].model_ids`) and out of the
harness's declared `model_aliases` elsewhere, so the row reads
`sonnet (deepseek-flash[1m])`. An alias nothing here resolves — a plain
Anthropic profile picks its own latest sonnet inside Claude Code — keeps
its name alone, and the ids are dropped rather than shown wrong while a
borrow puts the launch on another profile's backend.

`claude` is the one harness whose executable is `CLAUDE_LAUNCHER_BIN`; it uses
the profile root as `CLAUDE_CONFIG_DIR` for backwards compatibility. Other
packaged harnesses receive a namespaced home/config path below that root when
their CLI documents an override. The external CLI decides exactly which files
follow that variable (Cursor documents it for CLI config, not every credential):

| Harness | Authentication | Profile-specific path |
| --- | --- | --- |
| Claude Code | launcher token / Claude provider | profile root (`CLAUDE_CONFIG_DIR`) |
| Codex | `codex login` OAuth | `codex/` (`CODEX_HOME`) |
| Pi | `claunch set-token PROFILE` → packaged `ANTHROPIC_API_KEY`; selected custom provider → process-local Pi provider | `pi/` (`PI_CODING_AGENT_DIR`) |
| Kimi harness | `kimi login` OAuth | `kimi/` (`KIMI_CODE_HOME`) |
| Cursor agent | `agent login` OAuth | `agent/` (`CURSOR_CONFIG_DIR`, CLI config) |

There is one launcher-managed secret per base profile:
`<profile>/.launcher-token`, written by `set-token`. The packaged harness
document owns its projection. A non-default Claude provider routes it to
`ANTHROPIC_AUTH_TOKEN`; Pi routes the same value to
`ANTHROPIC_API_KEY` and, when its `provider_adapter: pi` is active, registers
the selected custom endpoint and models without storing the token in Pi
configuration. Claude always forces `ANTHROPIC_API_KEY=""`, after provider,
profile and session env have been layered. A custom API-key harness declares
its own `token_env`; OAuth harnesses declare no token route and instead remove
ambient API-key variables. There is no `set-key`, separate API-key file or
per-profile env-route metadata.

Upgrade note: a short-lived build wrote `.launcher-api-key`. If that file is
the profile's only launcher secret, the next bootstrap atomically moves it to
`.launcher-token`. If both files exist, `.launcher-token` is authoritative
and the old file is left untouched for manual review rather than deleting one
of two different secrets.

Kimi has two deliberately separate uses. `ds4:kimi` runs the Kimi CLI with
its own OAuth home. `ds4:claude` may use a Kimi-compatible API endpoint
through the existing Claude provider mechanism (`ANTHROPIC_*` and
`CLAUDE_CODE_*`); in that route the shared profile token becomes
`ANTHROPIC_AUTH_TOKEN`. The latter remains Claude Code, not the Kimi
harness.

Codex/Kimi/Cursor never receive the launcher token. Existing Claude-oriented
`ANTHROPIC_*` and `CLAUDE_CODE_*` profile values remain intact for Claude, but
are filtered from non-Claude harness environments. Each harness then receives
the translation of the selected provider's description (see
[API providers](#api-providers-third-party-backends)): Pi's adapter registers
a process-local provider from `endpoints.openai`, `models` and
`context_window` under launcher-owned `CLAUNCH_PI_*` names, Codex gets its
`-c` overrides, and `harness_options.<harness>.env` is the declared way to
hand such a harness a raw variable. A provider that only declares its
Anthropic-compatible endpoint cannot launch Pi and says so before spawning.

Every Pi session claunch launches also loads a packaged tools extension
(`pi_tools.mjs`) with claunch's builtin tools, whatever provider it runs on:

- `full_read` -- return a whole file with 1-based line numbers, never
  truncated (Pi's built-in `read` caps its output). Text files only; a
  directory, a missing file or a binary is refused with a reason, and the
  header names the line and byte counts so the model can see what it just
  spent.
- `flow_status`, `flow_select`, `flow_report` -- the cflow v2 agent tools,
  so a Pi session can drive its own run.

The names are `pi_provider.BUILTIN_TOOLS`, and the `pi` entry of
`harnesses.yaml` declares the same list (a test keeps them equal), so each
one can be named in a session's `tools` or switched off per profile.

Which builtin tools a session gets is decided in two layers:

- **Per profile (the default):** `harness_options.pi.tools: {full_read: false}`
  in `~/.claude-launcher/.claunch.yaml`, or `claunch tools PROFILE --off full_read` /
  `--on full_read`, which writes that block for you and prints the current
  defaults.
- **Per session (an override):** `--tools full_read,…` or `--tools none` on
  `claunch run PROFILE:pi`, `claunch new-session` and `claunch spawn`; the
  wizard's *Pi tools* row; and the web form's / spawn modal's *Pi tools*
  panel, which are pre-checked from the profile default and send `tools`
  only when you change them. A spawned child inherits its parent's choice
  and may change it only under `spawn.allow_args`, like `model`/`effort`.
  The choice is stored on the session record (`tools`) and survives a
  daemon restart.

For the claude harness, which MCP servers a session attaches is decided the
same two ways:

- **Per profile (the default):** `profiles.<name>.mcp_servers_exclude:
  [varco-sound]` in `~/.claude-launcher/.claunch.yaml`, or
  `claunch mcp-servers PROFILE --exclude NAME` / `--include NAME` / `--clear`,
  which writes that list for you and prints the current defaults. Servers
  come from the profile's `.claude.json` `mcpServers` (and the project's
  `.mcp.json`); every server not excluded is attached. Leaving the key out
  keeps the previous behaviour (all declared servers attached).
- **Per session (an override):** `--mcp-servers NAME,…` or `--mcp-servers
  none` on `claunch new-session` and `claunch spawn`; the web form's / spawn
  modal's *MCP servers* checkboxes; and the `spawn` MCP tool's `mcp_servers`
  field. The web checkboxes are pre-checked from the profile default and send
  `mcp_servers` only when changed; a child inherits its parent's choice and
  may change it only under `spawn.allow_args`. When a selection or profile
  exclusion is active the launch writes the chosen server definitions to
  `<session dir>/mcp-config.json` and passes `--mcp-config <that file>
  --strict-mcp-config` to Claude; the choice is stored on the session record
  (`mcp_servers`) and survives a daemon restart.

The key an API-key harness receives is the profile's `set-token` secret;
without one, the profile's `api_key`, then the provider's `api_key`, is used, so a provider configured once
authenticates every harness. This prevents changing a profile's harness from
silently carrying a Claude backend or OAuth token into another CLI.

Sessions inherit the **daemon's** environment (tmux-server semantics), then the
harness/profile safe env and the session's `--env`. Auth and home boundaries
are re-applied last. Every session also
gets `CLAUNCH_SESSION=<name>` (tmux's `$TMUX` equivalent) — child processes
can tell which session they live in, and [cflow](#cflow-declarative-agent-workflows)
keys its run state by it. The claude harness
builds its environment exactly like `claunch run` (profile config dir,
provider, token) and additionally strips nested-session markers so a claude
launched from inside another claude session still persists transcripts.

## Toolkit commands (what an agent gets)

Everything an agent can drive — workflows, mesh messaging, creating and wiring
up child sessions — arrives in **one install**:

```bash
claunch install                    # this project: .mcp.json + .claude/skills
claunch install --global           # the user: ~/.claude/skills + user-scope MCP
claunch install --profile work     # or a profile's config dir
claunch install --all-profile      # every existing profile (alias: --all)
```

Profile installation follows the selected harness. Claude uses the profile
root, Codex uses `codex/config.toml`, Kimi Code uses `kimi/mcp.json`, and
Cursor Agent uses `agent/mcp.json`; skills are written below each harness
home. Codex hands an MCP server only a base environment plus the variables its
entry lists in `env_vars`, so the Codex entry lists the session and instance
variables (`CLAUNCH_SESSION`, `CLAUNCH_DAEMON`, …); a Codex profile installed
by an earlier version needs `claunch install --profile P` again, and its
running sessions need a restart. Pi receives the skills, but its install
reports that MCP is unavailable because Pi does not provide an MCP client. A one-off harness selection is also
supported, for example `claunch install --profile work:kimi`.

| Command | Description |
| ------- | ----------- |
| `install [--project [DIR] \| --global \| --profile P \| --all-profile]` | Register the MCP server and write the `/cflow`, `/cflow-author`, `/mesh`, `commit-stamp`, `claunch-artifact` and `work-spec` skills into one scope: a project (the default), the user globally, or a profile. `--all-profile` (alias `--all`) is a profile install into every profile that exists — profiles are isolated config dirs, so a global install never reaches them; it does not touch the user's global setup. `--global`, `--profile` and `--all-profile` also seed the global workflow layer. Supersedes the separate `cflow`/`mesh` server entries an earlier version registered — they are removed, not left running alongside. Restart claude afterwards. |
| `mcp` | The stdio MCP server itself (spawned by claude, not by hand): `start`/`report`/`next`/`select`/`status` from cflow, `send`/`members`/`history` plus `spawn`/`children`/`connect`/`disconnect` from mesh. |

| Skill | Triggers on | Teaches |
| ----- | ----------- | ------- |
| `/cflow` | running or resuming a workflow | the execution protocol: one step at a time, report before advance, and every way a run can stop — including answering a decision put to *you* by somebody else's run |
| `/cflow-author` | writing or revising a workflow file | how to choose control points: the weakest one that holds, and the decisions the driving agent must never be the one to answer |
| `/mesh` | joining a mesh, or needing another agent | the member protocol, and the only correct way to create a session from inside one |
| `commit-stamp` | being about to `git commit` inside a managed session | ending every commit message with `Claunch-Session:` / `Claunch-Worktree:` trailers, so `git log` says which agent made each commit and in which checkout |
| `claunch-artifact` | being asked for an HTML page (an artifact, a write-up) for a person, at any point of a round | filing it with `claunch report path --name <purpose> [--issue <id>]` in the session's report store beside the round report, where the daemon indexes and serves it; with no beads board the page is filed as `no-issue` and found through the session rail and the Reports page, and `claunch report check` without `--name` still counts only the round report |
| `work-spec` | being asked to draft or fix a work spec (the YAML that sets up a mesh, its agents and its issues in one import) | the loop `claunch spec check` (each error as `<file>:<line>:`) → `claunch spec preview` (the sessions and the work in start order) → `claunch spec plan`, the rules the validator enforces, and a template that passes; the import itself stays the person's |

**One server, several skills** — the asymmetry is deliberate. A skill's body is
loaded whole when it triggers, so merging them would make every session
running a workflow carry messaging rules it will never use (and authoring
rules it needs only when writing YAML), and each `description` would have to
cover enough ground to stop triggering precisely. The server has no such cost
(its tool schemas are in context either way), and splitting it had a real one:
the team-building tools ride with mesh, so a cflow-only install used to leave
an agent with no way to create a helper at all.

`cflow install` / `cflow mcp` and `mesh install` / `mesh mcp` still work —
the first two now install everything, and the `mcp` pair keeps serving its own
half so an install written before the merge is not broken by an upgrade.

## Mesh (session-to-session messaging)

Group sessions into a **mesh** and let the agents inside them message each
other. Delivery is the daemon **typing into the recipient's terminal**
(bracketed paste + Enter, coalesced while the recipient is mid-turn using the
idle tracker) — receivers need no watcher, no polling, no hooks and no MCP
server; arrival *is* the wake-up. Any harness works. Design notes:
`docs/mesh-design.md`.

```bash
claunch mesh create dev
claunch mesh join dev --session alpha --as leader     # or from inside a
claunch mesh join dev --as worker_1                   # session: $CLAUNCH_SESSION
claunch mesh send dev '*' "kickoff: read the plan in docs/"   # broadcast
claunch mesh send dev worker_1 "build the thing"              # direct
claunch mesh send dev leader "done" --type ack --reply-to msg-a1b2c3d4e5f6
claunch mesh send dev worker_1,worker_2 "sprint goal"     --section worker_1="you take the login API"     --section worker_2="you take token refresh"  # batch: each gets own slice
claunch mesh members dev          # members + peers + reachability
claunch mesh history dev          # ids, [type] tags, [re <id>] threading
claunch mesh policy dev --set heartbeat.enabled=true   # nudge policies
claunch mesh roles dev            # the vocabulary its handles resolve into
claunch mesh roles dev --yaml > roles.yaml   # edit, then --file roles.yaml
claunch mesh stance dev           # what your role is on this mesh
claunch mesh join dev@work-pc     # cross-machine: join the mesh owned there
claunch mesh requests             # ...pending joins: inbound and outbound
claunch mesh approve dev req-3f2a # ...the owner admits (or 'deny')
claunch mesh add dev              # owner-side wizard: pick a relay daemon ->
                                  #   pick its session -> enrolled, no codes
claunch mesh peers                # the other daemons registered on the relay
claunch mesh peers dev            # ...or this mesh's daemons in RANK order
claunch mesh ops file dev worker_1 src/app.py      # read a member's file, here or
claunch mesh ops git dev worker_1 status           #   over the relay (read-only:
claunch mesh ops git dev worker_1 diff --base master --stat   # status/diff/log/show/branch)
claunch mesh ops file dev s244 src/app.py          # ...name the member by handle OR
claunch mesh ops file dev pc-b/s244 src/app.py     #   session; qualify when two
                                  #   daemons run a session of that name
claunch mesh lease dev acquire path:src/app.py --note "refactor"  # one holder at a
claunch mesh lease dev ls                          #   time, mesh-wide; exit 2 = held
claunch mesh lease dev release path:src/app.py
claunch lock ls                   # every mesh's locks: holder, queue, token, state
claunch lock acquire dev ue-heavy@pc1 --wait --bind-pid 4242  # queue; told on grant
claunch lock force-release dev ue-heavy@pc1 --reason "build done"  # parent/person
claunch mesh rank dev laptop 0    # move a peer; position 0 hands it authority
claunch mesh cut dev laptop pc-b  # drop one direct link (falls back to rank 0)
claunch spawn --mesh dev --as worker_2 --role worker --task "take the API"
                                  # ...an agent can do this itself (MCP 'spawn')
claunch mesh connect dev worker_1 worker_2      # let two MEMBERS talk directly
claunch mesh disconnect dev worker_1 worker_2   # ...or stop them (send refused)
claunch mesh wire-requests dev    # ...who was refused a peer and is waiting on
                                  # you; 'connect' grants one, --decline says no
claunch mesh urgent dev s26-qf1 "build is red, stop pushing" --reason "release freeze, no shared mesh"
                                  # EXCEPTION: one message to one member you are
                                  # not connected to, in this mesh or any other
                                  # mesh on this daemon. Leader or operator only;
                                  # --reason (12+ chars) is required and written
                                  # into both meshes' logs (ref.urgent). Opens no
                                  # connection, files no wire request, takes no
                                  # '*'/@selector/list. Agents: 3/hour/sender and
                                  # 1 per target per 10 min (MCP 'urgent_send').
                                  # A target on another machine is refused.
                                  # Limit, not enforced: the daemon cannot tell an
                                  # agent's HTTP call from the operator's, so a
                                  # call with no session is the unlimited
                                  # operator. Agents must never do that; the CLI
                                  # sends $CLAUNCH_SESSION, and the audit records
                                  # authority: operator so misuse is visible.
claunch mesh invite dev           # optional ticket that pre-approves one join
claunch mesh join dev@work-pc --code <ticket>   # ...admitted without waiting
claunch mesh revoke dev other-pc  # unlink a guest machine (persistent until then)
claunch mesh visibility dev public # list it to every daemon on the relays
claunch mesh offer dev other-pc   # ...or offer it to one daemon (no approval)
claunch mesh discover             # meshes published/offered to THIS daemon
claunch mesh attach dev@work-pc   # attach this whole daemon (no member yet);
claunch mesh join dev             #   its sessions then join by the bare name
claunch mesh detach dev           # ...leave with every session hosted here
claunch mesh project dev@work-pc gds6  # file a mesh under a project here
claunch mesh rename-peer pc-b pc-b2  # a relay daemon was renamed: migrate
                                  #   every reference (dev@pc-b -> dev@pc-b2)
claunch install                   # MCP tools + the /mesh and /cflow skills
                                  # (and /cflow-author, for writing workflows)
```

- Inside a session, `join`/`send`/`leave` need no identity flags —
  `$CLAUNCH_SESSION` names the caller. Handles default to the session name;
  roles are inferred from the handle's leading word (`worker_1` → worker,
  `moderator` → leader).
- The recipient sees one fenced YAML block per burst (marked
  `machine-generated, not typed by the user`) listing sender, body and how to
  reply. Undelivered messages persist (per-member cursors survive daemon
  restarts) and land after `respawn` if the member's session was down.
  Delivery waits for the recipient's turn to end — and for its *keyboard* to
  go quiet: a human typing in that terminal (attach, web) parks the injection
  until no keystroke has landed for `CLAUNCH_TYPING_GUARD` seconds (default
  5), so a delivery never submits a message someone was mid-composing. The
  web terminal reports keys an IME is still composing (Hangul, a phone
  keyboard mid-word) as well, so the hold covers typing that has not become
  bytes yet; and `send-keys` with *text* (`claunch send-keys s "do X" Enter`
  from a script or another agent) queues behind the keyboard the same way —
  bare keys (`Enter`, `C-c`, `Escape`, arrows) never wait.
- The web UI has a **Mesh** panel. Sidebar: create a mesh, or type
  `mesh@machine` (or paste an invite code — it is decoded in place) to join
  a remote one with a session/handle picker; meshes carry a `mirror` badge
  and a pending join-request count, and your own outbound requests are
  listed with a cancel. Mesh page: enrol sessions with handle/role, watch
  per-member reachability and pending counts, read the log, send as the
  human operator — and, on a mesh you own, **invite a remote session**
  (pick a daemon on the relay, pick one of its live sessions — the web
  equivalent of `claunch mesh add`, with nothing to copy by hand),
  approve/deny join requests, mint invite tickets for unattended joins, and
  revoke guest machines; a mirror shows its primary and keeps roster/policy
  controls read-only.
- Every session/mesh command prints a **relay status** line
  (`relay: connected as 'work-pc'` / `relay: DISCONNECTED ...`), because a
  mesh can only span machines while the relay uplink is registered.
- **Message intents** (ported from interconnect): `--type say` (default) or
  `ask` invite a reply; `fyi` / `ack` do not — the delivery block then says
  `needs_reply: false` / "no reply expected", which is what stops every agent
  from politely answering every utterance. fyi/ack deliveries also never arm
  the heartbeat nudge, and stall warnings go out as `fyi`. Unknown types are
  accepted but draw an advisory (a role name in `type` silently invites
  reply-all). Available on the CLI (`--type`), MCP `send`, the web send box,
  and the API (`type` field).
- **Batch sections** (ported from interconnect): one send can carry a shared
  preamble (`body`) plus per-recipient addenda — each recipient's terminal
  receives only the shared part and *its own* slice, never another member's
  instructions, while history keeps one composite message (one id). A section
  may override the intent per recipient (`fyi` for the peer who only needs to
  know, `ask` for the one who must act). CLI: repeatable
  `--section HANDLE=TEXT`; MCP/API: a `sections` object (`{handle: text}` or
  `{handle: {text, type}}`). Sending an un-batched body that @-addresses
  several recipients draws an advisory suggesting a batch. Every message also
  carries an **id** (shown in delivery blocks and history), and `--reply-to
  MSGID` / the `reply_to` field threads an answer to it.
- **Join briefing**: newly enrolled members get an idle-gated briefing block
  typed into their terminal (mesh, their handle/role, member list, how to
  send) — so a session enrolled from the web knows it joined something. It
  points at `claunch mesh stance <mesh>` rather than pasting the stance, so
  the member always reads the *current* one.
- **Roles**: a role is what a member **is** — its stance, who hears about a
  stall (`stall_watch`), its task-poll wording. The packaged vocabulary is
  interconnect's (`leader`/`operator`/`worker`/`reviewer`/`specialist`, plus
  `free-role` and `oneshot`; aliases work, so `coder1` is a worker and `mod`
  leads, and
  anything unrecognised defaults to `free-role` — no role's powers, but free
  to carry out the task its creator gave it). `oneshot` is the child a
  workflow's `session` delegation spawns for one job: the workflow names it
  in `default_role` (`oneshot-job-v2` does) and the spawn carries that name,
  so the child does not fall to the default role it never chose. Each mesh
  may upload its own YAML — `claunch mesh roles <mesh> --file roles.yaml`,
  `PUT /api/mesh/{mesh}/roles`, or the web panel. A role in the upload
  replaces that role whole, `<name>: null` deletes one, `replace: true`
  swaps the lot; the **authority owns it** (a mirror's edit is forwarded) so
  every daemon reads the same handle the same way. **Uploads are not
  retroactive**: members keep the role they joined with, and one holding a
  role the new set dropped is surfaced as an *orphan* rather than migrated.
- **MCP tools + /mesh skill**: `claunch install` (`--project [DIR]` or
  `--profile NAME`) registers the stdio MCP server — whose mesh half is
  `send`/`members`/`history` (deliberately no receive tool: incoming messages
  arrive by injection) plus the team-building `spawn`/`children`/`connect`/
  `disconnect` (see [Agents that build their own
  team](#agents-that-build-their-own-team-spawn--hierarchy--member-graph)) —
  and writes the `/mesh` skill, the member protocol: idempotent join, how to
  read delivery blocks (`needs_reply`, intents, ids), sending discipline
  (direct over broadcast, batch sections for fan-outs, reply threading),
  role stances, growing a team, and membership recovery after a context
  compaction. The join briefing the daemon types into a new member's terminal
  tells the agent to activate this skill.
- **Cross-machine meshes (primary/mirror)**: every mesh has ONE owner — the
  daemon that created it is its **primary**, holding the authoritative
  roster, the single message log, the policy engine and invite minting.
  With both daemons registered on the same relay (and
  `allow_backend_peering` enabled on it), a session elsewhere joins by
  **address**: `claunch mesh join dev@work-pc`. Its daemon becomes a
  **guest** holding a *mirror* — a synced copy of roster + history for its
  UI and agents. Guest members are secondary: their joins,
  leaves and sends (even a DM between two members of the same guest daemon)
  are forwarded to the primary, which decides, sequences and fans out — so
  every daemon's history is identical. Credentials are mesh-scoped
  tokens (never daemon API tokens); members show as `work-pc/s0`-style
  addresses. If the primary is unreachable, the mirror stays readable,
  sends queue durably in its outbox (senders see `queued` immediately) and
  drain in order on reconnect; joins fail fast — membership is an
  authoritative decision.
- **The daemons form a graph, not a star**: `claunch mesh peers dev` lists
  them in **rank** order, and the order *is* the authority — `peers[0]`
  sequences the log, owns the roster and runs the policy engine, with no
  per-link role to declare anywhere. Every pair is linked directly (the
  authority brokers each edge's credentials, so no two daemons ever have to
  trust an unauthenticated first contact), and every link is duplex. When
  the authority is unreachable a send still goes **straight** to the daemons
  hosting its recipients — it reaches their terminals immediately and is
  folded into the log at its authoritative position once sequencing catches
  up — so an outage stops the record, not the conversation. Move the
  authority with `claunch mesh rank dev <machine> 0`; cut a single edge with
  `claunch mesh cut` (its traffic falls back to the authority's fanout).
  An edge belongs to both its ends, so **either end may cut or restore it**
  from its own CLI, while an edge between two other daemons stays the
  authority's call. The dashboard does not cut them at all: the peer graph is
  meant to be a full interconnect, so the mesh page shows it as a status
  board — linked, queued, unreachable — with a Restore button on any edge
  somebody cut, and spends its editing on the graph that *is* somebody's
  decision, the member one. Each daemon on that ring is drawn as a **cluster
  holding its agents**, arranged as the tree of who spawned whom, so one
  picture answers all three questions a mesh raises: which daemons are
  linked, who reports to whom, and who may message whom. The last of those
  is drawn as the pairs that **can** talk (a join wires a member to its
  parent and to whatever the mesh's rules match, and leaves the rest shut),
  clicking an agent lights up everyone it can currently reach — and, with
  one selected, every other agent wears a ⊕/⊗ that connects or disconnects
  the pair, mirrored row by row in a **Connections** list below.
- **Joining is asking to be admitted**: the first join from a machine is a
  *request* the mesh's owner sees in `claunch mesh requests` (and in the web
  UI) and answers with `approve`/`deny`; the grant is delivered back over
  the relay to the **claimed machine name**, so only the daemon actually
  registered under it can complete the join. `claunch mesh invite dev` mints
  an optional single-use ticket (24h) that pre-approves exactly one join —
  the unattended path, for automation that cannot wait for a human. Once a
  machine is admitted its link is **persistent**: further sessions there
  join with no ceremony, a lost mirror is re-granted automatically, and the
  owner ends it with `claunch mesh revoke dev <machine>`, which drops that
  machine's members and its mirror.
- **Owner-initiated invitations** (`claunch mesh add dev`): the mesh's owner
  can also *pull* a remote session in with no code changing hands — the
  wizard lists the other daemons registered on the relay (`mesh peers`,
  needs a PEER_LIST-capable relay), browses the chosen daemon's sessions,
  and pushes an invitation carrying an embedded one-shot ticket; the remote
  daemon validates its session and joins back through the ordinary
  join-by-address path. Trust model: one relay = one operator's machines
  (a single backend token), so the remote side does not re-confirm. On the
  web, pasting an invite code into the sidebar's mesh field decodes it in
  place and turns the form into a ready-made join.
- **Daemon attach** (`claunch mesh attach dev@work-pc`): a daemon can join a
  remote mesh *as a daemon*, with no member of its own — the mirror and the
  link are made, and every session there then joins by the bare name
  (`claunch mesh join dev`) with no further approval. The owner decides who
  sees the mesh per mesh with `claunch mesh visibility dev
  private|public|invited`: `public` lists it to every daemon on every relay
  the owner is connected to (attaching still waits for approval), and
  `claunch mesh offer dev <machine>` pushes it to one named daemon with a
  token that attaches it without approval (a private mesh becomes
  `invited` by being offered). `claunch mesh discover` — and the sidebar's
  **Remote meshes** list — shows the union over all of this daemon's relays
  of what their daemons publish or offer here, one hop only: a daemon lists
  the meshes it owns, never a mirror it holds. `claunch mesh detach dev`
  leaves with every session hosted here. The session-level
  `join dev@work-pc` is unchanged.
- **Mesh addresses**: a mesh is `name@creator`. Your own meshes keep their
  bare names (`dev` is `dev@local`); a mirror is keyed by its address, so a
  local `dev` and `dev@work-pc` (and `dev@other-pc`) live side by side. A
  bare name means your own mesh, else the only mirror of that name, else an
  error listing the candidates — every name written before addresses still
  works. When a daemon's relay name changes it tells its linked peers
  itself on reconnect (they re-key `dev@old` to `dev@new`); if it could
  not, `claunch mesh rename-peer OLD NEW` (or **Rename…** on the mesh
  page) migrates by hand.

### Agents that build their own team (spawn · hierarchy · member graph)

An agent inside a session can create **more** sessions, enrol them in its
mesh, decide who they may talk to, and re-draw the tree it built — via the
`spawn`, `children`, `connect`, `disconnect` and `reparent` MCP tools, or
`claunch spawn` / `claunch reparent` by hand. Two skills carry the
procedure for the re-drawing: `mesh-wire` (when to connect two peers who
keep needing each other through you) and `mesh-delegate` (spawn a nested
worker for a crowded area and `reparent` that area's workers under it, so
their branches land on its stack as a stacked pull request and the lead
integrates one branch per landing — the nested worker runs `improv-worker`
with a `stack` sub run beside it).

- **`spawn` is the door from inside a session; `new-session` is yours.**
  They build the same thing by different rights: `new-session` spells every
  field out, inherits nothing, records no lineage and obeys no policy —
  because the caller is the person who owns the machine. `spawn` gives the
  child its parent's program, its parent's mesh, a place in the tree, and a
  budget. Run from inside a managed session (`$CLAUNCH_SESSION` set),
  `new-session` is **refused** and prints the `spawn` command it would have
  been, flags translated — including `-c DIR` into the `--workspace` name
  that stands for it. The daemon cannot enforce this (an HTTP request carries
  no caller environment, and the web UI uses the same endpoint), so the CLI
  does. `--detached` creates one anyway, as nobody's child.
- **A child inherits what it runs** — harness, profile, working directory,
  args, env — from the session that spawned it. The agent chooses *who* it
  is: name, mesh handle, role, an opening `task`, optionally a `workflow`
  (a cflow run scoped to the child's own session). Each inherited field has
  its own unlock in `~/.claude-launcher/.claunch.yaml`, alongside the limits:

  ```yaml
  spawn:
    max_depth: 3             # root session = depth 0 -- hard
    allow_workspace: true    # ...the one that starts open (see below)
    allow_cwd: false         # ...allow_profile / allow_args / allow_env too
  ```

  `allow_profile` unlocks both `--profile` and `--borrow` — the same
  question, whose login does the child hold — and when it is open the
  `children` report names the profiles, since an agent cannot read that
  registry. `--null` (spawn a child logged out) is never gated: it takes a
  credential away rather than granting one. A child otherwise
  **authenticates the way its parent does**, a parent's borrow included.
  Harness itself has no spawn unlock: it is derived from the inherited or
  allowed replacement profile. If that profile changes the harness, inherited
  args, model selection and Claude-only auth choices are dropped because they
  belonged to the parent's program. The selector is `PROFILE[:HARNESS]`;
  `:HARNESS` alone keeps the parent's profile and changes only the harness
  (it is still a profile choice, so it needs `allow_profile` too).
- **A child may be sent to another directory — by name, not by path.**
  `allow_workspace` lets the agent pass a `workspace` from your
  [registry](#workspaces-where-a-session-may-be-spawned); `allow_cwd` lets it
  pass a raw path. Separate unlocks, because they are separate risks — and
  the first is the **only one that defaults to on**. Every other field lets an
  agent invent a value; this one only lets it pick from a list you vouched
  for, an unknown name is refused *with the known ones* rather than spawning
  somewhere nobody chose, a directory that is not mounted right now is caught
  in the policy instead of surfacing three layers down as a harness that
  could not start — and if you have registered nothing, there is nowhere to
  send a child and the parent's directory is inherited as before. It is the
  picker the web UI's Directory field already is, handed to an agent, which
  has neither a filesystem in front of it nor a shell that completes paths.

  What it does widen is **reach**: a child can be sent into another
  registered repository and will edit the files there. If you registered your
  workspaces for the browser and would rather agents stayed put, set
  `allow_workspace: false`.

  An agent cannot read the registry, so the names come to it: `children`
  reports them alongside its budget.

  ```bash
  claunch spawn --workspace hq --task "port the API client"
  ```

  This is a **surface, not a sandbox**: an agent holds the daemon's API
  token, so the limits are blast-radius protection against runaway recursion
  and fan-out loops, not a boundary against a hostile session.
- **Sessions form a tree.** `claunch sessions` and the web sidebar both
  indent children under the session that spawned them. Authority runs *down*
  the tree only: a session may act on its descendants, never its parent and
  never its siblings. Children are restored on daemon restart like any other
  session, inheriting their parent's `restore` — so `--no-restore` on a root
  marks its whole subtree ephemeral.
- **A child lands in its parent's mesh without being asked to.** Naming no
  `mesh` on a spawn means *the parent's own*; a parent that is in none gets
  one opened for the pair, named after it, so the whole subtree ends up in
  one room. A parent in several has to say which — guessing there does not
  fail, it broadcasts, and the child would report its work to strangers.
  `--mesh -` starts a child in no mesh at all.

  The child is then told **whose it is**, on both channels: its system prompt
  carries the parent's name and handle (so it survives a compaction), and its
  opening block leads with the same fact plus the exact `claunch mesh send`
  that answers it. A child that does not know who is waiting reports to
  nobody, which is indistinguishable from having done nothing.
- **A spawned child starts connected to its parent and nobody else**, and
  the parent wires it up from there. This member graph is a different thing
  from the peer-daemon links `cut`/`uncut` edit: members are never routed,
  so a disconnected pair simply **cannot speak** — a direct send is refused
  and `'*'` skips them. `claunch mesh members dev` lists the disconnected
  pairs; the join briefing tells a member only who it can actually reach.

  ```
  lead spawns w1, w2  ->        lead            then: mesh connect dev w1 w2
                               /    \                        lead
                             w1      w2                     /    \
                          (w1 and w2 cannot talk)         w1 ---- w2
  ```

- **`reparent` re-draws the tree after the fact.** A lead whose workers
  crowded into one area spawns a nested worker for it and moves those
  workers under it — `reparent` (MCP, scoped to the caller's own subtree)
  or `claunch reparent S PARENT` (the operator's, unscoped). The moved
  session keeps its terminal, conversation, handle, worktree and cflow run;
  its edge to the new parent is opened in every shared mesh, its edge to
  the old one is left for the mover to cut. Refused for a cycle, an exited
  parent, or any moved session landing past `spawn.max_depth`.

  ```
  lead spawns w1, w2, w3 (all on app.js)     then: spawn mid; reparent w1..w3 -> mid
                lead                                      lead
             /   |   \                                     |
           w1   w2    w3                                  mid  (lands w1..w3 on its branch as a stack)
        (three branches, three sweeps)                  / | \
                                                      w1 w2  w3
  ```

- **A direct parent and child always reach each other** (claunch-mz09h).
  In a mesh both are in, their pair is connected even over a recorded cut.
  Named by session name from a mesh the other is not in (another mesh,
  another project), a send is carried on the pair's own channel — a mesh
  they already share, or a private two-member one opened on first use —
  and the answer names it under `rerouted`. One generation only: a
  grandparent is not covered. `detach` (MCP, scoped) or `claunch detach S`
  ends the relation, and with it this exception. The web rail likewise
  keeps a visible session's descendants in sight across the project pick
  and the mesh tabs, marked with a purple edge.

- **The nested worker keeps a stack: a stacked pull request in a sub run.**
  It runs `improv-worker` like any worker and stands a `stack` sub run
  beside it (`start` with `workflow: stack`, `sub: stack`). The stack
  branch `<mid>-stack` lives as long as the session and takes merge commits
  only; each child branch declares a base (the stack branch, or a sibling's
  when it builds on that sibling), requests integration from the mid
  measured against that base, and lands with one `--no-ff` in order — after
  each landing the stack run sends the rest a restack notice (`git rebase
  <base>`; commits already on the base are skipped). Children the mid
  spawns start on the stack via `spawn`'s `rebase_onto: <mid>-stack`. The
  two runs meet only at milestones: when the mid lands, its run asks the
  stack for a cut (children still working go to the next cut), merges the
  cut into its round branch once, and sends the lead ONE request carrying
  the stack table; the lead merges it with one `--no-ff`. After the landing
  the stack moves onto the new master with `git rebase --rebase-merges` (a
  plain rebase would flatten it). Landing a child on the stack is the mid's
  call, as master is the lead's.

- **A worker whose landing is a pull request runs `improv-worker-remote`.**
  It is a *layer* over `improv-worker` (`extends: improv-worker`), so the
  round has the same shape and the same gates; what changes is the medium.
  A `remote-setup` step after `branch-setup` reads the remote from
  `git config claunch.pr.remote` (and the base from `claunch.pr.base`,
  default `master`), checks `gh auth status --hostname <host>` — a private
  GitHub Enterprise host is just a hostname to `gh` — and points the branch's
  upstream at `<remote>/<base>`, which is how the unchanged
  `merge_ready.py` / `claunch gate landed-check --target @{upstream}` gates come to
  measure against the remote. After peer review a `pr-open` step pushes the
  reviewed tip with an explicit refspec (a bare `git push` is forbidden for
  the round) and opens the PR with `gh pr create -R <host>/<owner>/<repo>`;
  the landing request's marker carries `pr: <url>`, and the `landed`
  checklist fetches before asking whether the remote base contains the tip.
  The lead's `improv-leader` reads a `pr:` row as one more candidate in the
  same integration table: same `merge_ready` screening, same 5-minute window,
  same one sweep per batch — it merges it with `gh pr merge --merge
  --match-head-commit <tip>` instead of a local `--no-ff`, fast-forwards
  master from the remote, and pushes master back so the remote base stays the
  push copy of master. Spawn it explicitly (`workflow: improv-worker-remote`);
  it does not volunteer for the worker role, so the wizard keeps picking the
  local variant by default.

### Delivery policies (heartbeat · task-poll · stall warnings · backpressure)

Per-mesh policies evaluated roughly **once a second** — on the mesh's
**primary daemon only** (a mirror's engine is a guarded no-op; its policy
copy is read-only). Local members are observed through their sessions
directly; remote (guest) members through the activity reports their daemons
piggyback on sync acks, and their nudges are shipped as fanout instructions
the guest daemon injects (re-checking idleness at fire time). The observable
state per member is: whether its session is *idle* (the screen-quiet
tracker), when the daemon last **delivered** into its terminal
(`last_delivered`), when the member last **sent** a mesh message
(`last_sent`), and how many messages are still *pending* injection. Two
derived states drive everything:

- **unanswered** — something was delivered and the member has sent nothing
  since (`last_sent < last_delivered`);
- **caught up** — not unanswered *and* nothing pending.

| policy | fires when | first fire | action |
| ------ | ---------- | ---------- | ------ |
| **heartbeat** | member is *unanswered* **and** its session is idle (a busy member is presumed working) | `last_delivered` + `interval` (default 180s) | injects a `kind: heartbeat` block into that member's terminal — never logged; for a guest member it ships as a fanout instruction that member's daemon injects |
| **task-poll** | member is idle **and** *caught up* **and** its role is in `roles` (default `worker` — leaders/reviewers have no queue to pull from) | last activity + `interval` (default 600s) | injects a `kind: task-poll` block whose text is `bodies[role]` (this mesh's override) → the **role set's** `task_poll` → a `{role}`-interpolated fallback |
| **stall warning** | a member the vocabulary does not mark `stall_watch` has held one state for `warn_secs` (default 600s): either *idle-stalled* (idle + caught up that long) or *behind* (pending messages whose injection never lands because the session never goes idle) | after `warn_secs` | sends a **real mesh message** from the external `policy` sender to every member whose role **is** `stall_watch` (the leader by default) — it enters the log, is delivered by injection, and **crosses machines over federation**; needs at least one such member to exist |

Each policy repeats with a per-member **doubling backoff** (`interval` → 2× →
4× … capped at `max_interval`; stall warnings double from `warn_secs`), and
resets the moment the trigger clears — a heartbeat stops as soon as the member
sends anything, a task-poll stops when work arrives, a stall warning stops
when the member becomes active. Example with heartbeat on (`interval` 180):
delivery at 10:00, member stays silent → nudges at 10:03, 10:09, 10:21, …
converging to one per `max_interval`; the first `claunch mesh send` from the
member ends the series.

All three nudges are **off by default**: unlike interconnect's socket appends,
every nudge is a terminal injection that consumes the recipient agent's turn,
so enabling is a deliberate choice. Timers are in-memory (they restart with the
daemon); only the config persists, in `mesh.json`. There is no escalation
tier by design — delivery already *is* the escalation. Edit in the web mesh
view ("Delivery policy"), via
`claunch mesh policy <mesh> --set heartbeat.enabled=true ...`, or
`PUT /api/mesh/{mesh}/policy`.

**Backpressure** is the fourth section and the odd one out — not a nudge, but
the gate that bounds what the three above (and every member's traffic) can
hand a terminal. A fan-in of a dozen children at one leader had nothing
holding it: every `send` was accepted, the backlog only grew, and `busy_hold`
guaranteed that after a minute the daemon typed into the running turn anyway,
so twelve reports cost twelve interruptions and each sender was told `sent`.

- **the door** — a recipient whose undelivered backlog has reached
  `inbox_max` (default 4) stops *accepting*. The send is **refused, not
  queued**, and the sender is told so synchronously: refused for every
  recipient is `429` with `Retry-After` (`MeshBusy`; the CLI and MCP surface
  its sentence), refused for some is an ordinary send naming them in
  `deferred`. A partial refusal also narrows the address it stores — the log
  keeps the *address* and delivery re-derives recipients from it, so a `"*"`
  left intact would reach the refused member on the next tick and make the
  bounce a lie.
- **pacing** — at most one block typed into one terminal per `min_gap`
  (default 15s). Last of the automatic delivery gates, so it still binds
  after `busy_hold` has given up; the wait costs nothing, because arrivals
  in the meantime join the next block instead of interrupting separately.

Two carve-outs: an **external** send is the human at the dashboard (not the
fan-in this bounds, and they already have "deliver now"), and a send that
arrived over the wire carrying an id has already been accepted somewhere —
refusing it would lose it rather than un-send it.

Unlike the nudges this ships **on**: those *spend* a recipient's turn, so
switching one on is a choice; this is the only thing that stops a fan-in from
spending them for it. `inbox_max: 0` or `enabled: false` restores the old
unbounded queue.

Which backlog the cap is weighed against depends on whether that backlog can
drain. A recipient that is reading is weighed on recent traffic only: mail
older than `ack_timeout.door_secs` stops counting, because its queue drains
and old mail is pressure that has already gone. A recipient that cannot read
at all — an explicit delivery hold, or a session that has exited or left the
registry — is weighed on its **full** depth, because nothing consumes that
queue, so the aging reopened the door once per `door_secs` with no end and
the backlog had no ceiling (a paused session was found holding 45 messages
under a cap of 4, all of which a respawn would have typed into that terminal
in one block). Refusals for those name the state in `reason`
(`delivery_hold`, `exited`, `missing`) and carry no retry-after: waiting is
not what opens them. A refusal leaves no message anywhere — not in the log, not
in a queue — so it is counted on the recipient instead, and that count is
what the terminal header's delivery chip and the session panel's
**Mesh backpressure** box read: past the cap the backlog *stops growing*,
which looks exactly like calm on every other field.

The web mesh view's **Unanswered** box lists the same debt per message, and
lets an operator act on a row without waiting for a timer: **nudge** sends the
heartbeat's block to that member now (idleness is not re-checked — you are
looking at the row, and the automatic heartbeat's next fire is pushed out so
it does not pile on), and **dismiss** writes mail off that is never going to
be answered, one message or the lot. A dismissal is the only closure that is
not a reply: the message stays in the log, it just stops counting as a debt —
and it settles the heartbeat with it, so the row and the nudger never
disagree. A member hosted on another daemon can be nudged (its own daemon
injects) but is dismissed there, where its mail is counted.

## Web UI & HTTP API

- A session's **rail card** is drawn at one of three densities, because the
  rail is read as a list of many sessions at once. A **one-line** card is the
  dot, the name and its role — what a `reviewer` or `oneshot` session gets,
  since a fleet holds many of them and their cards differ only in the name. A
  **compact** card (everything else) adds the briefing's one-line job
  description and the row's buttons. An **expanded** card draws every line the
  row has — worktree, context gauge, attention line, cflow badges — and the
  whole briefing. Expanded is the card the reader is on: the terminal on
  screen, the detail panel's subject, or a pinned session; clicking a card
  opens its session, which is what expands it. There is no fold to open a
  briefing with any more — the compact card's one-line already says what the
  session is doing, and the full text comes with the expanded card. A role's
  pill is coloured by its family (leader, operator, worker, reviewer, oneshot,
  specialist, free), and a child session's row is drawn as a card resting on
  its parent's with a spine at its depth.

**Session line sync.** The **type for this session** line is local-only by
default: what one browser types stays in that browser until Enter. The
**Sync** button beside it switches the *session* to remote-sync, and every
browser showing that session follows: the line becomes one text they all
type into, each edit carried to the others over the terminal socket, and
the daemon keeps it in memory until it restarts — close the window, come
back, and the line is where it was left. Removing the session's record
(`DELETE /api/sessions/{name}`, or the clear of ended sessions) drops the
line with it, so a session later created under the same name opens local
and empty. What a browser had typed locally
when sync came on stays beside the shared line read-only, to copy from, and
returns to the field when sync is switched off. Concurrent edits are last
writer wins; the clear after a send is conditional, so a line someone else
started meanwhile is not wiped (`daemon/line_sync.py`).

**User score goal** is optional in **New session** and **Spawn child**.
It starts with independent reward and penalty counts at zero and carries the
goal text at the head of the session's opening message. Later session reminders
include the goal and current counts as ordinary prompt text, including
sessions without a workflow. Each send from **type for this session** can
carry one point of operator feedback: the **none/reward/penalty** radio
buttons beside the input (shown only while the feature is on) add one point
to the matching count when the send lands, then reset to none. No count stops the
goal reminders — they repeat while the feature is enabled; other reminder
sources retain their settings. Selection and counts survive daemon restart
and session resume; the goal text rides the opening only on creation.

The checkbox ships unchecked. **Settings → User score goal** changes the default
for future sessions and children (`daemon.score_goal_default`); each creation
form can override it. A child starts at zero independently of its parent's counts.
Periodic goal reminders use the machine's `cflow_reminder_interval` (600 seconds
when unset or zero) and the session reminder pause/skip controls.

**Operators** are bot sessions that watch other sessions for you. Create as
many as you like in the Observer page's **Operator** dock — the header's
**Operator ▸** button (the top bar's **Operator** on a phone) opens it as a
right-hand column held on screen while the page scrolls, with tabs, the
conversation and an input row; closed, the cards take the full width. The
choice is kept per browser (`localStorage` key
`claunch-observer-operator-dock`) and starts closed. Each operator has
a name and a project scope — tick one project, several, or *all projects* —
and its own threads, bound session and watch switch, so two operators over
overlapping projects never share a conversation. The conversation is a set of
threads (owner `operator:<id>` in the daemon's thread store, kept out of the
session rail and thread history): the thread list and the selected thread sit
side by side when the conversation column is at least 640px wide and take
turns below that. **New thread** opens one with a title and a first message;
the bot opens one with `opv2_thread_open`. A message you type can carry
images (the 🖼 button, paste or drop), which the bot reads from `opv2_inbox`
as file paths. A post, ask or dispatch report lands in the thread its call
names, else in the thread of what it answers, else in the most recently
active thread. On first read after upgrading, an operator's old single feed
moves into one thread titled 「이전 대화」 and the original record is kept as
`<id>.feed-backup.json` beside it; the move runs once and a repeat changes
nothing. **Start** picks a profile
(and the model and effort when its harness declares them) and creates one
session running the workflow its record names — the bundled `operator-v2`
unless the form picked another — with the operator's id as its input;
**Stop** ends it (an agent may not stop an operator — that is
the user's). **Workflow** starts the operator on `gds-operator-v2` instead
for a project built with gds6: that one reads the project's planning and
realization ledger (`/api/plane/progress`, `frames/summary`, `delivery`,
`beads`, `/api/scan`) and posts a single next action with the value that
makes it next, a review of what finished since its last pass, and the
questions it cannot answer itself. Its **gds6 server** row names the address
(default `http://localhost:8888`), and **세션 QA도 함께 쓰기** keeps `qa_*` on
its surface beside the Operator view, for a question you work through in the
QA pane. It reads the ledger and never writes to it; the stage order, the
nudge and review shapes, and the three question channels are in
`docs/gds6-operator.md`. The same conversation opens as a dialog over any
page from the Operator segment of the floating dock at the bottom right, or
**Alt+O** (Escape, the × button or a click on the dimmed backdrop around it
closes it); the
dialog preselects an operator whose scope covers the session on screen, and
its management lives on the Observer page. Above the conversation, in the
dock and the dialog alike, a session line that does not scroll names the
selected operator, the session it runs in with that session's state, and
links to that session's page. Drag the dialog's edges or corners to resize
it: it grows on both sides and stays centred, and the size is kept in the
browser's localStorage (`claunch-fab-operator-size`) for the next time; a
double click on an edge returns it to the default size, and on a phone the
dialog takes the whole screen. The scope is enforced by the
daemon on every read and write the bot makes: a session outside it is not
in its poll and answers 403. The bot polls with `opv2_poll`, posts only what
changes what you do next with `opv2_post`, and asks for decisions with
`opv2_ask` (approve/deny, a choice, or text; the badge counts what you have
not seen). Message bodies — the bot's posts and asks, what you type, and the
text of your answers — are rendered as markdown by the page's renderer, which
builds elements and never parses HTML, so raw HTML in a message shows as
text; code blocks and tables wrap inside the conversation column. With the
watch switch off it only answers what you ask. Ask it
about work — what a session in its scope is doing or did, its issue, its
commits, where something was said — and it answers from the record with
`opv2_sessions`, `opv2_session`, `opv2_issue`, `opv2_commits`,
`opv2_transcript_search` and `opv2_history`; `opv2_landing` answers in one
call where each session's work stands — issue status, branch, recorded PRs
and a `landed` verdict read off the PR state, since a squash merge leaves the
branch's commits off master. What you type reaches the bot
through `opv2_inbox`, never its terminal, which only gets a one-line nudge;
it may type into another session of its scope with `opv2_dispatch` only to
relay an instruction of yours (the call names the message or answered ask it
carries). HTTP: `GET/POST /api/operators`, `GET/PATCH/DELETE
/api/operators/{id}`, `POST /api/operators/{id}/start`, `…/stop`,
`…/message {text, thread?, images?}`, `…/threads {title, text, images?}`,
`…/threads/{thread}/close|reopen|title`, `…/asks/{entry}/answer`, `…/seen`
(`GET /api/operators/{id}?thread=<id>` returns that thread's messages); the bot's own calls
live under `/api/operators/agent/{session}/…` and are refused to any session
that is not that operator's bound session. (Operator v1 — one bot per
project on its own page — was removed in claunch-iw5i8.6.)

**Chat** is where the *people* on a mesh's daemons talk to each other. The
**Chat** tab next to Mesh (`#/chat`, `#/chat/<mesh>`) and the Chat button (✉)
beside the Operator's in the same floating dock open one room per mesh this daemon owns
or mirrors. A person is a browser: the page mints a random key into
localStorage the first time it loads and keeps it with a display name the
header lets you change (it applies to messages sent after the change), so a
second browser on the same daemon — or a private window — is a second person.
The key identifies; it does not authenticate. New messages raise the badge on
the tab and on the button (unread counts are this browser's own; a room's
history at first sight counts as read), a toast you can reply from without
opening the room, a desktop notification while the tab is hidden, and a short
tone — the last two can be switched off in the header. Chat never reaches an
agent: the room is its own log, `chat.jsonl` in the mesh directory, beside the
agents' `log.jsonl`. The mesh's authority numbers the room's messages; a post
on a guest daemon is forwarded to it (`/peer/chat/send`) and refused with 503
when it cannot be reached (nothing is queued), the authority pushes each new
message to its peers (`/peer/chat/sync`), and a peer that missed a push pulls
the tail when its page polls (`/peer/chat/pull`); peer calls carry the mesh's
link tokens. Routes: `GET /api/chat/rooms`,
`GET /api/chat/rooms/{mesh}/messages?after=N&limit=N`,
`POST /api/chat/rooms/{mesh}/messages {key, name, body}`.

The daemon doubles as a web server. `claunch web --open` prints/opens the UI:
a session list (status badges, create/kill) plus a **live xterm.js terminal**
attached over WebSocket — full input and output, multiple viewers allowed.

That socket **repairs itself**. A daemon restart, a laptop waking up or a
relay dropping its tunnel takes the terminal's connection with it, and the tab
goes and gets another one: a chip in the header counts the attempts down while
it retries on a backoff, and each attempt first asks the open `/api/health`
endpoint whether the daemon is even back — which also renews the login cookie,
since those live in the daemon's memory and die with it. Reconnecting is
cheap and lossless because every socket opens with a full repaint, so the
screen comes back as it now *is*, scrollback intact. Keystrokes typed while it
was down are held and replayed, but only into the same child — a session
relaunched under the same name gets a clean prompt and a note saying so.
The retries are bounded rather than endless: when they run out the chip says
`disconnected` and waits, and pressing it (or the network coming back, or the
daemon answering with a boot id the page has not seen) tries again. The rail's
version readout says `daemon offline` for as long as nothing answers, so a
list of sessions is never mistaken for a list of *current* sessions.

**Profile** and **Harness** are linked execution pickers in the Web create and
Spawn forms. Profile lists each base name once; Harness reflects its default
and allowed explicit alternatives. The browser combines them into the API's
single canonical profile selector. Configure the default with
`claunch set-harness`. The terminal wizards present the same source as one
`Profile : Harness` picker. The adjacent **Model** picker follows the selected
harness and is available in the create form and both Spawn forms.

The create form's **Directory** is a picker over your
[workspaces](#workspaces-where-a-session-may-be-spawned) — free-text paths are
deliberately not accepted here, since a mistyped one is both easy and
expensive. The **manage** link beside the field opens `#/workspaces`, the
**Workspaces** page (its own entry in the rail; `#/settings/workspaces`, where
it used to be a Settings tab, opens it too), which edits that registry: register a directory (checked against the *daemon's*
filesystem before it is stored, so a bad path is refused with the reason
instead of failing later at spawn), see which entries are missing right now
and how many sessions are running in each, and unregister one — the directory
itself is never touched, and sessions already in it keep running. The list
refreshes in place, so a `claunch workspace add` in a terminal shows up here
too, and `(daemon cwd)` is always available in the picker.

The Workspaces page also carries one of the two things keyed by the registry,
projects, and each row's **Sync** panel
([repository sync](#syncing-a-repository-across-machines-claunch-reposync)).
The other one, each workspace's beads board, is set up on
[Settings ▸ Beads](#each-workspaces-issue-board); the page keeps a one-line
pointer to it rather than a second editor.

The Settings page has six sections. **General** is the machine's own
settings.
**Profiles** (`#/settings/profiles`) is the profile manager: one row per
profile with its harness, provider, reasoning effort, config directory and
permission mode, and the control for that mode — which is the one profile
setting every session feels before it does anything. A row whose value differs
from what claunch converges shows the move (`auto → plan`) rather than a
value, because that profile's convergence has not run yet; a profile on
another harness shows a dash, since the key is one Claude Code reads and that
harness never will.

The **Effort** cell is the default reasoning effort a launch of that profile
applies, resolved the way the launch resolves it. It distinguishes three
states because they answer different questions: `harness default` (no layer
sets one), the value alone (declared on this profile), and the value with
`(inherited)` (from the provider, the template or the profile's `env`). The
selector writes exactly one key, `profiles.<name>.reasoning_effort`, and offers
the levels the neutral provider spec carries (`low`, `medium`, `high`); a value
written by hand outside them stays visible and selectable so the next Save
cannot silently rewrite it. **Save** with `(harness default)` removes the key
and lets the provider — or the harness — decide again. The value applies to
new sessions; an effort chosen when a session was created wins for that one.
A profile whose harness has no translation for the field shows why its launch
will be refused instead of a value (`reasoning_effort_problem`).

Permission mode supports a **shared default and per-profile overrides** — see
[Keys claunch defaults](#keys-claunch-defaults). **Apply shared default** saves
the common declaration and immediately updates existing Claude profiles that
use it. New profiles use the common default too. **Apply to profile** saves
an override and updates only that profile. **Use shared default** removes its
override and applies the current common value. Overrides are stored under
`profiles.<name>.settings.permissions.defaultMode` in `~/.claude-launcher/.claunch.yaml` (the
setting name `permissions.defaultMode` is a dotted key) and survive subsequent
shared changes and `claunch apply`. These overrides belong to the named profile
and are not inherited through its parent profile.

Both buttons write the profile's native `settings.json`; the page does not
restart running sessions or send them a mode-change command. Launch a new
session to use the saved setting. Previously, the single **Apply** button
changed the common declaration and wrote the value into every existing Claude
profile; its scope included both existing profiles and future profile creation.

General also carries a **Briefing model** card, which chooses the backend that
writes the session briefings (the card an expanded rail row draws, and the
header's `briefing` pane). Several backends
can be saved as **presets**, and the top of the card is a radio list — one row
per saved preset plus **custom**. Selecting is the whole switch: selecting a
preset and saving points the briefing at it, and selecting **custom** is how you
use none of them, in which case the fields are the block's own backend exactly
as a fresh install has them. A preset is **read-only** — name included — until
**Edit preset** opens it, and **Save preset** writes it; a locked field refuses
typing, so nothing rewrites a stored backend on the way past. Unsaved changes
are discarded only after a confirmation, and a cancelled confirmation leaves the
card on the preset it was editing. **Add preset** starts a nameless row from
what the fields show and does not save it: the name is decided at Save, so a
preset no longer has to be named before it can be added. Saving an unnamed row
is refused on the card with the box opened, and a row abandoned by **Cancel** or
by selecting another backend disappears. **Delete preset** drops a saved row and
clears the pointer; the row carries the name it was stored under, so a rename
keeps the preset's key rather than dropping it. A `preset:` naming a row that is
no longer saved falls back to the block's fields and says so on the card.

Inside a preset (or the block), picking a
**profile** reuses that profile's backend: its provider already records an
OpenAI-compatible endpoint (`endpoints.openai`), the key that opens it (the
profile's `set-token` secret, else the provider's `api_key`) and the model ids
it serves. Choosing one moves three fields together: the **endpoint** box
shows that profile's URL read-only, the **model** becomes that profile's
default (its other ids stay on offer beside the field, and you can type
another), and the save deletes the block's own endpoint and key, which a call
under a profile never reads. Before, a profile changed only which credential
went out while both boxes went on showing the backend typed in before. The
endpoint you typed survives in the form, so a profile tried and abandoned
costs nothing — it is the save that drops it. An empty model under a profile
means that profile's `models.default`. When the chosen profile holds a pool
of keys, a **Profile key** picker appears under the profile and chooses
which pool key the briefing call authenticates with; the default is the key
the profile's token file holds, and switching profiles drops the pin, which
named a key of the previous profile's pool. The token budget is the block's, not a
preset's: changing which backend answers must not change what the call may
spend. The key is
never returned to the page: the field shows `stored · blank keeps it`, and
**Remove stored key** is the one way to take it back out — of the backend the
card is editing, block or preset, and no other. **Test connection** sends one
minimal call to whatever the fields show right now, saved or not, and reports
connected or failed on the card with the upstream's status and a snippet of
its reply. It goes out through the same headers a briefing does, so a provider
that refuses a briefing without its own session header refuses this too — and
that is the point: see the failure here rather than wait for one. The probe
spends a fixed small budget, not the token budget, and it saves nothing. The
card writes the
`llm:` block of `~/.claude-launcher/.claunch.yaml` (`GET`/`PUT /api/briefing/llm`:
`presets:` and `preset:` beside the four backend fields), which is
still hand-editable; saving a different backend retires the cached briefings
so the next card is written by the model just chosen, while the rail keeps
each old one-liner in italics until then. Each session's briefing is kept in
its own directory (`sessions/<name>/briefing.json`), and a failed request is
kept beside it so the row reads "Summary failed" instead of nothing. While endpoint, model and
key are not all present the feature is off, and every briefing control says so
and names this card. See [docs/briefing-model-presets.md](docs/briefing-model-presets.md)
for the stored shape and the resolution rules.

The same Settings page carries a **GitHub CLI (gh)** card, the machine side
of the [PR-landing worker](#workflows-cflow): whether `gh` resolves on the
*daemon's* PATH (a spawned worker inherits that environment, not the
browser's), the `gh auth status` verdict for every GitHub host the
registered repositories push to, and whether each repository names its
pull-request remote in `git config claunch.pr.remote`. Hosts are never
guessed from `origin`: a repository with the key unset lists every remote
and says the choice is still yours. Whatever is missing becomes a **What to
run** list — the platform's install command, `gh auth login --hostname
<host>` (or `GH_ENTERPRISE_TOKEN` in the daemon's environment for an
unattended daemon), the `git config` line — because a worker that reaches
`remote-setup` without them can only stop and ask. The card is read-only
and never shows a token; **Re-check** asks the daemon again after you have
acted. The JSON behind it is `GET /api/tools/gh`.

A session's detail panel carries an **Open PR** button for the other side of
that: push what the session's *directory* holds under a new branch and open
the pull request with `gh`, from a small wizard (remote, base, branch name,
title, draft). The daemon never touches the session's checkout -- no branch
is switched, nothing is committed on the one it is on: the push is
`git push <remote> <sha>:refs/heads/<name>`, and when *include uncommitted
changes* is on the `<sha>` is a commit built through a scratch index on top
of HEAD, on no local branch. Two checkboxes are about the session rather
than the push: **report** types one machine-generated block (branch, tip,
PR url, and the line that its checkout was not changed) into the session's
terminal, and **monitor** (only under a ticked report) spawns a child
session on the bundled `improv-worker-pr-monitor` workflow that watches the
PR with `gh pr view` and reports back to the session: deltas in checks,
review, mergeable state and head as fyi, a conflict as an ask (rebasing is
the parent's job -- the monitor never touches the branch or the
directory's checkout), and the merge as a final fyi plus a one-line
`PR MONITOR:` comment on the session's issue. It is report-only and ends on
its own (timer budget 48h, then `kill-on-end`). The child is spawned by the
daemon with the tree's depth and child-count limits lifted for that one
request -- a keyword the daemon passes itself, never a request field -- so
a worker at the bottom of its tree can still have its PR watched. The
checkbox is greyed until the workflow is *declared* where the session
works (the bundle is not a search layer: `claunch cflow update` installs
it into the global layer). The wizard shows the daemon's step list
(inspect, snapshot, push, pr) whatever happened, so a push that went
through before `gh` refused is a green row above a red one. Routes:
`GET /api/sessions/{name}/pr/preview`, `POST /api/sessions/{name}/pr`
(engine: `prflow.py`).

A **Start it working** box carries what the session is *for*: a mesh picker
(with a handle field once one is chosen), a workflow picker over the runs
declared in the chosen directory, and an opening task — all applied in the
same call that creates it, so the agent's first turn already knows its mesh
identity and its run. See
[Created with a job](#created-with-a-job-mesh--workflow--opening-task).

The form otherwise spawns sessions the same way the CLI does, including the
two choices that can only be made at spawn (see
[Spawning with a role…](#spawning-with-a-role-or-from-another-sessions-conversation)):
a **Role** picker that shows the stance it would inject before you commit to
it, and a **Resume** picker offering claude's own conversation picker or any
session this daemon knows — exited ones included, since their conversations
outlive them — with **`--fork-session`** as a checkbox that only unlocks once
there is something to fork.

An **exited** session is not a dead end in the browser either: open it and the
header offers **resume**, the `claunch respawn` of the UI — the session comes
back under its own name, claude with `--resume` of its pinned conversation, and
the tab reattaches to the new terminal (a resume done elsewhere, from the CLI
or another tab, is followed automatically). There `kill` becomes **remove**,
which only drops the daemon's record — it asks first, since that is what makes
the session unresumable.

The same four verbs are available for the *whole* rail at once, under the
session list: **■ stop N**, **▶ resume N**, **clear N exited** and
**✕ delete all N**. Each is labelled with what it would touch and is hidden
when that is nothing, so the bar reads as a summary of the rail rather than a
fixed row of controls. They differ in what survives, which is why there are
four and not two: `stop` ends the programs and keeps every record respawnable
(the whole fleet comes back with `resume`), while `clear` and `delete` are the
ones that make a session unresumable — those two ask first, and a record a
mesh row still names is kept back and reported rather than dropped. `delete`
stops the running sessions and *waits them out* before forgetting anything,
which is why it is one call (`DELETE /api/sessions?running=1`) and not a stop
followed by a clear: a session that has just been signalled is not yet
`exited`, and a clear sent straight after would skip exactly the sessions it
was meant to remove.

Every session row carries an **ⓘ** (and the terminal header a **details**
button) that opens the session's own page (`#/s/<name>`) — what the session
*is*, as opposed to what it is printing: harness, profile, role (with the
stance it injects), directory and the workspace it belongs to, pinned
conversation, resume/fork, size, pid and timestamps, the meshes it is a
member of — and its **workflow**. That last one is exact rather than
guessed: a cflow run is keyed by (directory, scope) and the scope *is* the
session name, so the page shows the one slot this session owns — the live
run's step and latest reports (with a link to the run page), or, when it is
idle, the picker that starts one. See
[Who starts a run](#who-starts-a-run--two-paths-one-writer) for why the
picker offers *Ask the agent to start* and *Start directly* as two different
buttons.

Above the memberships the same panel carries a **Send message** box: the
[mesh](#mesh-session-to-session-messaging) send with the recipient already
answered, since the panel knows which session it is about. Pick the mesh (a
session is called something different in each one it joined) and the intent —
`say`, `ask` (which puts the answer on the sender's ledger), `fyi`, `ack` —
and it goes in as a message from you, the operator: sequenced into that mesh's
log and typed into the agent's terminal by the daemon between turns, rather
than pasted blind into the terminal beside it. A session in no mesh has
nothing to carry a message, and the box says so instead of offering a dead
form.

Beside the memberships sits **Message trace**, which opens the third reading
of a session (`#/msg/<name>`, one tab per mesh it is in): not what it is doing
and not how far its run has got, but who it has been working *with*, drawn as
a sequence — a lane per party, the operator's lane beside the members rather
than among them, and time down the page. It is the whole room, not this
session's mailbox: a question from `lead` to `reviewer` is often why the next
message arrived here, so traffic this session is not a party to is faded
rather than dropped. Each arrow says where it got to — a filled head and a
filled mark per recipient for a message typed into that terminal, a dashed
line and hollow marks for one still queued, and a distinct mark for a
recipient on another daemon, whose consumption only that daemon can report. An
`ask` nobody answered carries a **⚠ n unanswered** chip in the right-hand
margin, and the same **Unanswered** box the mesh page shows sits above the
diagram with its nudge and dismiss buttons — but only while something is
owed. Runs of silence longer than five minutes fold into
one `⋯ 14m quiet ⋯` marker, each member's arrival opens its lane (with who
spawned it), and this session's own [cflow](#cflow-declarative-agent-workflows)
steps and reports are marked on its lane, so "it answered and then moved on to
review" is one thing to read rather than two pages. Click a message to unfold
its whole body. Only what travelled *through* the mesh is there — words typed
straight into a terminal leave no record, and the page says so rather than
implying it has everything.

The sidebar also shows a **Workflows** panel monitoring every
[cflow](#cflow-declarative-agent-workflows) run started on this machine
(each `start` registers its directory; managed sessions running in that
directory are listed alongside). Clicking a run opens its **dashboard page**
(`#/wf/<dir>`): a live diagram of the workflow graph (current step
highlighted, visit counts, gate/verify/select markers, cycle back-edges),
the run's step **reports** with details, the journal, links to attach the
session's terminal — and action buttons: **Approve** for gates and loop
limits, and the option buttons for user-chooser selections. Web actions go
through the same authenticated human channel as the CLI; the agent still
has no way to approve. A slot with a pending start request is listed there
too, so the wait between asking and the agent picking it up is visible.

A mesh's page (`#/mesh/<name>`) is a set of lists: **Connections** (who may
message whom, edited per agent), **Daemon order** (which daemon holds rank 0,
the authority, and the order the rest stand in — move a daemon up or down; a
mirror points at the authority instead), **Peer links**, and the roster. It
used to lead with a topology diagram; at a mesh of a hundred-odd members that
was a canvas of hairlines at a few percent zoom, so it was removed
(claunch-5rlvv). Its **flow view** link opens the mesh as a picture
(`#/mesh/<name>/flows`), a cluster per daemon on the rank ring where every agent is a card
carrying its whole [cflow](#cflow-declarative-agent-workflows) run as a
track: one pip per step in the run page's own order, visited behind it, a
haloed pip where it is now, hollow ahead; a diamond for a branch, bars either
side of a pip for the gate you must be let through and the verify you must
pass to leave, and an arc under the rail wherever the workflow loops back.

What it is *for* decides its styling: an agent waiting on a **human** is the
loudest thing on the page, and those cards are repeated in a **Waiting on
you** strip above the canvas with the Approve and option buttons that clear
them, so the answer is in the same place as the question. An agent-chooser
select is deliberately not in that strip — that branch is the agent's own
call — and neither is a **delegated** decision, which is stopped but on a
peer rather than on you: it gets its own colour and its own word, so the
strip stays a list of things you actually have to do. Clicking a card opens the full state machine underneath it, unchanged
from the run page, alongside who spawned it, who it may message and a link to
the run. Members with no run say so rather than showing an empty track, and
members on another daemon say that their state lives over there.

**Embedding a terminal.** `/?embed=1#/s/<name>` shows that session's terminal
alone — the rail, the phone bars and the detail column are hidden — for another
page to hold in an iframe (issue-gen's board does this for its agent panel).
It is a display mode only: auth, routing and the socket are unchanged, and the
parent page picks the session by rewriting the hash. The login cookie is
per host name, so open both pages under the same name.

- **Auth is mandatory** (even on loopback): the CLI reads the token from
  `~/.claude-launcher/daemon/token` automatically; the browser asks once for
  `claunch daemon token` and stores an HttpOnly cookie. API clients send
  `Authorization: Bearer <token>`. Tokens never appear in URLs.
- **How long a browser login lasts** is `daemon.web_login_lifetime_days`
  (Settings ▸ Browser login lifetime, or `claunch daemon config
  web_login_lifetime_days 7`). The default `0` is what the daemon always
  did: a browser-session cookie with no `Max-Age`, valid until the browser
  forgets it or the daemon restarts (logins live in the daemon's memory). A
  positive number of days puts that `Max-Age` on the cookie and makes the
  daemon refuse a login older than that on every request — a daemon that
  stays up for weeks stops honouring a login it handed out weeks ago. The
  value is read live, so it applies from the next login with no restart.
  Lowering it also ends a login already handed out: the age is compared
  against the current setting on every request, so a shorter lifetime expires
  existing logins once they are older than it. The
  login screen states the rule in force (read from `/api/health`, which needs
  no credential, and read again each time the screen opens, so a lifetime
  changed in another tab is not shown stale).
- **Binding** defaults to `127.0.0.1`. For LAN/phone access:
  `claunch daemon config host 0.0.0.0` then `claunch daemon restart` (the
  token is then the only barrier — prefer a TLS reverse proxy on hostile
  networks).

REST endpoints (JSON, `Bearer` or cookie auth; `/api/health` is open):

| Method | Path | Purpose |
| ------ | ---- | ------- |
| GET    | `/api/health`                  | liveness + `boot_id` (unauthenticated — a client whose login died in a restart can still tell "not back yet" from "back, log in again"); also `login` = the rule a login minted now would get (`{days, max_age, setting}`) |
| POST   | `/api/auth/session`            | token → HttpOnly cookie (browser login); answers `login` with the same rule, and the cookie carries that `Max-Age` (none when 0) |
| GET/PUT | `/api/login-lifetime`          | `daemon.web_login_lifetime_days` for the Settings card (`{days}`; `null` restores the default `0`; 0 = never expires) |
| GET    | `/api/daemon`                  | version/`boot_id`/uptime/session count |
| POST   | `/api/daemon/shutdown`         | graceful stop — operator only; an agent session has no authority to call it (nor `/api/daemon/restart`), see *Who may restart or stop the daemon* |
| POST   | `/api/daemon/restart`          | stop and hand the port to a fresh daemon — operator only, same rule as `shutdown` |
| GET/POST | `/api/daemon/restart-request` | the approval gate a managed session's `claunch daemon restart [--reason TEXT]` files into (body `session`, optional `reason` shown on the card); `…/approve` and `…/reject` are the web UI's answers, `…/extend` adds 5 minutes and may be pressed any number of times |
| GET/POST | `/api/resume-requests`    | an agent's request to relaunch an **exited** session (MCP `resume_session`; body `session`, `target`, `reason`), held for a person with **no deadline** and kept on disk across daemon restarts (the daemon's own reviewer recycle, `daemon/reviewer_recycle.py`, files with `timeout` 300 s: unanswered by its `deadline` it is approved, `decided_by: timeout`, and the deadline is re-armed at daemon start); `…/{id}/approve` (respawns the target as `/api/sessions/{name}/respawn` does) and `…/{id}/reject` are the web UI notification card's answers, `…/{id}/withdraw` (body `session`) is the asker's. Every settlement is typed into the asking session as a `[claunch resume-request <id>]` block |
| GET/POST | `/api/sessions`              | list / create (`profile` is required and owns the harness; a submitted `harness` is refused; session fields include `{name?, cwd?, args?, env?, resume?, fork_session?}`). Onboarding is optional and composed in the same call: `{mesh?, handle?, role?, connect?, workflow?, context?, task?}` — checked before anything is built, and reported per leg beside the session's own fields |
| DELETE | `/api/sessions`                | clear all exited records (`?logs=1` deletes their logs; `?running=1` first shuts down and waits out every running session, so this drops *all* of them — `stopped` names what it ended). Records a mesh still names are kept back and reported in `kept` |
| POST   | `/api/sessions/kill`           | stop every running session (`?force=1`). Records stay, so all of them are still respawnable; `killed`/`failed` name both halves |
| POST   | `/api/sessions/respawn`        | relaunch every exited session under its own name, in creation order; `respawned`/`failed` |
| GET    | `/api/session-faults`          | the harness faults the daemon has read off the bottom of session screens (MCP `session_faults`): an exhausted usage plan, a suspended account, a rejected login, an API status error, a network outage, a policy refusal. `?session=`, `?active=` (`active` by default, `inactive`, `all`), `?kind=`, `?harness=`, `?limit=`; each row is `{session, harness, kind, label, action, message, code, reset, since, last_seen, until, active}`. Detection and lifetime: [docs/session-faults.md](docs/session-faults.md) |
| GET/DELETE | `/api/sessions/{name}`     | info / kill (`?force=1`) |
| GET    | `/api/sessions/{name}/meta`    | everything known *about* one session: definition, workspace, harness, role stance, mesh memberships, its cflow slot and the workflows startable in it; borrowed sessions also include a secret-free live `borrowed_auth` validation |
| GET    | `/api/sessions/{name}/stats`   | the Stats page (`#/stats/<name>`): the current conversation's token usage in `?unit=hour\|day\|week` buckets (local time), and every input it received sorted by origin (typed by a person, claunch notice by header, mesh message by sender, opening task, harness) with estimated tokens, the requests each input triggered and the text it carried as context; `partial` while the transcript is still being read; read in the stats worker process, off the daemon's event loop (`reader`: `worker`, or `thread` when the worker cannot answer) |
| GET    | `/api/sessions/{name}/token-series` | the terminal overlay's token timeline: `?window=cap\|full` (default `cap`: the conversation's last 200 requests; `full`: the whole conversation) and `?points=` (default 600, at most 2000) — one point per request in order (`n` = its number from the start of the conversation, `t` = its time, `count` = how many requests the point stands for: 1, or the size of a group once the requests outnumber `points`, when the point is the largest context of its group) with that request's fresh input, cache read, cache write and output tokens (the chart draws only the three context parts and leaves subagent requests out; `output` rides along so the overlay can price the request at Settings → Model prices), `totals` summing the four components over the window's requests — all of them, not only the drawn points, which past `points` are the largest of their group; the span (`start`, `until`, epoch seconds), `requests` in the conversation and `count` in the window, the `compactions` inside it and the `swaps` (borrow changes from the session's event history: `at`, `from`, `to`, with `(none)` for a `--null` session); `available: false` with a `reason` when there is no transcript; read in the stats worker like `/stats` |
| GET    | `/api/stats/compare`           | the Stats page's compare mode (`#/compare/<a,b,c>`): `?sessions=a,b,c&unit=…` (at most 12) — per figure (requests, tokens, tokens per request, cache read share, active buckets, input and triggered shares by origin, ...) every session's value, the mean, median, sample standard deviation, min and max across the set, and each session's z-score and rank; the origin shares; and the sessions' tokens on one bucket timeline. Descriptive statistics only |
| GET    | `/api/stats/overview`          | the Stats page's default reading (`#/stats`): `?window=today\|week\|month` (local days, today included), and `?killed=1` / `?archived=1` to keep the killed or archived sessions the page holds out by default (each box admits its own category; `?ended=1` still means both, which is the older spelling) — per session its usage in the window read from the metering ledger (fresh input, cache read, cache write, output, requests), split per provider (resolved from the upstream that answered each request), its per-day totals, and every provider/model change the ledger proves inside the window with its time, plus every profile change (`kind: "profile"`) the session's own event history records — a reborrow onto another profile's credentials leaves no provider change behind when both profiles reach the same upstream, so that axis comes from `session-events` rather than the ledger; plus the window totals, the cache share, per-provider totals (`providers`: each provider's sessions, fresh input, cache read, cache write, output, total, requests and cache share — the Stats page's provider filter swaps these in for the window's summary tiles; a `source: "transcript"` row has no ledger split, so it is counted under the provider its profile declares and the card's `declared` says how many sessions were counted that way), `models` — the same figures one provider and model at a time (fresh input, cache read, cache write, output, total, requests, sessions, and each row's `cost`, `priced_tokens` and `unpriced_tokens` when the daemon read the Settings price table: a model with no price row there is reported as unpriced, never as costing 0; a transcript row has no model, so its tokens ride its declared provider under `model: ""` and stay unpriced), `estimate` (the window's `cost`, `priced_tokens` and `unpriced_tokens` summed over those rows), `currency` (the symbol `estimate` and the rows are written in), and `ledger_since` — the day metering starts, past which the ledger cannot speak. A session on an OAuth route (Anthropic's subscription, a Codex login) writes no ledger line: its window figures are read from its own transcript — the same `sessionstats` reading its detail panel shows — and the row carries `source: "transcript"` with its harness, and its `first_at` / `last_at` stay null because a transcript reading is bucketed by day — a bucket's start is a day boundary, not a time anything happened; when there is no transcript to read the row is `source: "none"` with no figure, never a zero. `counts` splits `metered`, `transcript`, `unmetered` and `transcript_skipped` (the per-request transcript cap), and `ended_excluded` breaks into `killed_excluded` / `archived_excluded`, the rows each box is holding out; `include_killed` / `include_archived` echo what the request asked for, and `partial` is true while a transcript reading is still being caught up. Read off the event loop (`daemon/statsboard.py`) |
| GET    | `/api/stats/llm-usage`         | the Stats page's "Daemon LLM calls" section: the calls the daemon makes to models itself, outside any session and outside the routing shim — `briefing` (a session's card, and `probe`, the Settings connection test), `observer` (one pass over a session), `embedding` (search index `index`, a search's `query`, the connection test `probe`), `rerank`, `jev` (purpose `qa_nudge` / `megathread` / `ctxsum` / `ctxsum_tree`, the last being the session tree's topic judgments) and `ctxsum` (a context summary's `segment`, `session` and `bundle` calls, `bundle` being a tree group's summary, `docs/context-summary.md`). `?window=today\|week\|month` (local days, today included), `?provider=` and `?session=` narrow every figure; `all_providers` keeps the unnarrowed list for the page's filter. Per window: `totals` (calls, failed calls, calls whose provider reported no token count, fresh input, cache read, cache write, output, total), `features` (with their purposes), `providers` (with their models and features), `sessions` (the session each call was about, `""` for none; an index embedding request is shared over its documents' sessions by text length) and `days`. Calls are counted per request: an embedding request shared over several sessions is one call in `totals`, `features`, `providers` and `days`, while each `sessions` row counts every request that session took part in, so the session rows can add up to more calls than the total — their tokens add up to it. A call with no reported count is counted as a call and carries no figure, never a zero. The ledger is `<daemon dir>/llm-usage/YYYY-MM.jsonl`, one line per call and, for a shared request, one line per session with every line after the first marked `extra` (`daemon/llm_usage.py`, claunch-60y0d); calls made before it existed are not in it. Every row also carries `cost`, `priced_tokens` and `unpriced_tokens`: each call is priced at the Settings → Model prices row (`daemon.model_prices`) for the model that answered it — the provider's row, then `'*'`, then a row keyed by model id at the top of the table (`llm_usage.rate_for`) — with an unset cache-write rate taken as the input rate, and `currency` is `daemon.model_price_currency`. A call whose model has no row adds its tokens to `unpriced_tokens` and nothing to `cost`, so the page shows `—` for a row with no priced call and marks a partly priced one (claunch-60y0d.1) |
| GET    | `/api/stats/series`            | the Chart page's token series (`#/chart`): `?window=24h\|7d\|30d\|all` and the same `?project=` / `?killed=1` / `?archived=1` narrowing as the page's rows — one point per bucket, and each point is the **sum** of the four components (fresh input, cache read, cache write, output), the total and the request count in that bucket. `t`, `start` and `until` are epoch **seconds** (`time.time()`), while the page's axis is milliseconds — the model converts once at that boundary (claunch-mlrga). The bucket width is chosen from the window (`bucket_s`, 5 minutes at the narrowest) so one answer is at most `SERIES_MAX_POINTS` points, and starts are aligned to multiples of that width so consecutive polls draw the same boundaries. The page draws `total / bucket_s` as a rate on the timeline's own axis, which makes a column's area (width x height) the tokens spent in its bucket and the area under the curve the window's total — the same reading the terminal overlay's throughput line gives for a single call (claunch-x15q5). `totals` and `cache_share` are the window's, `sessions` / `unmetered` count what the ledger or a transcript could and could not speak for, and `ledger_since` is the day metering starts. A session the ledger has never seen (an OAuth route — Anthropic's subscription, a Codex login — writes no ledger line) is filled from its own transcript on the same five-minute grid (claunch-gbj4h): the daemon keeps one `statsboard.TranscriptBins`, whose file side is the `tokenusage` follower the Stats page also reads (a transcript is parsed once, then only from where the last read stopped) and whose bins remember how many of each reader's requests they have folded, so a poll costs only what was appended. Only sessions the window can have touched are read, at most `MAX_TRANSCRIPTS` per call — `transcript_sessions` counts those filled, `transcript_skipped` those left unmetered by the cap, and `partial` is true while a transcript is still being caught up in the background. `by_session` carries each listed session's own four components, total and request count over the same window and filters, and its `source` (`ledger` or `transcript`) — the figure the page's token column prints for the row, from the same read, so the row and the chart cannot disagree; a session measured but idle inside the window is a zero there, and one neither source can speak for is absent, which the page draws as a dash (never a zero, claunch-ha2s9). Each `by_session` entry also lists `points`: the buckets that session spent anything in, as `[t, total, requests]` (sparse, time-ordered) on the ledger's own five-minute grid whatever the window's bucket — `points_bucket_s` names that width, so one request on a 7-day window is one five-minute column, not a whole hour (claunch-9n7g1). The page draws them as columns over the row's bar in the bar's status colour, so the stretches of a live bar with no column are the time the session was up and idle, and the row's hover card reports the share of busy buckets and the time since the last request (claunch-58pvy). Read off the event loop (`daemon/statsboard.py`) |
| POST   | `/api/sessions/{name}/respawn` | relaunch an exited session (claude resumes its conversation) |
| POST   | `/api/sessions/{name}/quick-fork` | copy this session's conversation into a child marked `--- forked from here ---` (`{name?, task?, mesh?, workflow?, role?, sibling?}`; joins no mesh and drives no run unless named, and `"."` means this session's mesh, or the workflow its run pairs a child with; `role` is refused for an exclusive role a live member holds; `sibling: true` records the copy under this session's parent, or as a root). 201 with the child, `origin`, `marker`, `forked_at`, and `quick_fork` — `{mesh, workflow, role, sibling, parent, cwd, shared_checkout}`, what the copy actually ended up in. A fork always stands in the origin's checkout; it cannot be given a worktree |
| POST/DELETE | `/api/sessions/{name}/handoff` | POST without `text`: ask this session for its wrap-up (`kind: merge`, quick-forks only, back to the origin — or the nearest live session above it when the origin has ended, `delegated: true`; 400 when none is live) or handoff (`to`), recorded as pending on its row; POST with `text`: the completion — delivered to the target as a fenced block, then this session ends, in that order. A merge with no live session above answers 200 with `completed: false`, `undelivered: true`, `saved` (the wrap-up's file) and `note`, and the session is kept. DELETE withdraws a pending request |
| POST   | `/api/sessions/{name}/migrate` | move to another checkout: exactly one of `{worktree: NAME-or-""}` / `{cwd: DIR}`; `{children: true}` moves the descendants standing in the same directory. The claude transcript is carried to the new directory's slug |
| POST   | `/api/sessions/{name}/reborrow` | restart on another answer to "whose token", and/or another profile and model, in **one** relaunch: `{borrow: NAME-or-null, null_token?, profile?, model?, disable_artifact_tool?}` — picking an auth answer clears the others; `profile` must run this session's own harness (a `harness` key is a 400: a restart cannot change the harness), `model` is `""` for the harness default and an omitted key keeps the current choice; the session is relaunched, the directory untouched |
| POST   | `/api/sessions/{name}/skip-permissions` | restart with permission prompts toggled: `{skip: true|false}` adds/removes `--dangerously-skip-permissions` in the definition's args and relaunches |
| POST   | `/api/sessions/{name}/keys`    | raw keyboard: `{keys: [...], literal}` — send-keys; or `{paste, enter}` — one bracketed paste (multiline-safe). Text (and any paste) waits out a human typing at that terminal (`CLAUNCH_TYPING_GUARD` quiet, bounded by `CLAUNCH_TYPING_HOLD_TIMEOUT`); bare keys go through at once. `force` (the operator pressing the web session line) submits an open draft instead of waiting out the full hold, and `input_id` makes a resend the same submission rather than a second one — both hold for `keys` and for `paste`. `images` (claunch-wxmcw) names staged paste images of this session — only files `paste-image?stage=1` wrote into its `pastes/` folder, up to `opening_images.MAX_IMAGES`; each is attached to the composer ahead of the text (the same paste series an opening with images uses), and the answer carries `images_failed: [{name, path, reason}]` for the ones that were not handed over |
| POST   | `/api/sessions/{name}/paste-image` | the body IS the image, its media type in `Content-Type` (png, jpeg, gif, webp; up to 24 MiB). Stored under the session's state directory, then delivered using `image_paste_transport`: `path` sends one bracketed paste without Enter (Claude: native absolute path; Codex: file URI), while `clipboard` writes the daemon machine's clipboard and sends `image_paste_keys`. `image_paste_path_format` selects `uri` (default) or `native`. Answered as `{path, bytes, delivered, keys, reason}`; `delivered` describes terminal delivery, not acknowledgement that the harness attached the image. An unsupported harness or failed delivery returns `delivered: false` with a reason. The image always comes from the browser as bytes, including remote and relay browsers. The page intercepts Alt+V in both the terminal and session line — on the line it stages, on the terminal it delivers. Clipboard transports space consecutive images by `PASTE_SETTLE_SECONDS` (3s) after each key. `?stage=1` (claunch-wxmcw) stores the file and hands over nothing, answering `{path, name, bytes, staged: true}`: the session line holds an image pasted, picked or Alt+V'd into it and names it in `images` on the send, so the picture and the text reach the composer together. A paste onto the terminal itself, and its Alt+V, still deliver at once — the terminal has no send step |
| GET    | `/api/sessions/{name}/pastes/{file}` | one stored paste image, served to the dashboard's session input journal (the `<img src>` cannot carry an authorization header, so it rides the login cookie). Only the names `paste-image` writes are opened; anything else is 404. Answered `private, max-age=31536000, immutable` |
| POST   | `/api/uploads?name=NAME` | the body IS a file of any kind (claunch-5gpcf), streamed to disk up to `daemon.upload_max_bytes` (default 2 GiB). Staged under `<daemon dir>/uploads/<id>/` for 24 h and answered `{id, name, bytes, max_bytes}`; a create request names ids in `opening_files` (moved to `<session dir>/uploads/`, the opening ends with one `[claunch attachment] <name> (<size>) <path>` line per file), a thread post in `files` (kept 30 days) |
| POST   | `/api/sessions/{name}/uploads?name=NAME` | the session line's 📎: the body IS a file, written straight into `<session dir>/uploads/<id>/`; answered with its `path` and the `line` the page puts in the session line. Nothing is typed into the session |
| POST   | `/api/sessions/{name}/deliver` | `{text}` — hand the agent a message (paste + separately-written Enter). What every automated sender uses; `/keys` is for a human at a keyboard |
| GET/POST | `/api/sessions/{name}/opening` | the block this session was created with: GET returns `{source, text, chars, images, recorded_at, transport}` (`recorded` = the text handed over at creation, `recomposed` = rebuilt from the definition for a session older than the record, `none`; `transport: "argv"` = the harness took it as an argument, so a re-inject is a second copy and the panel confirms first), POST types the same text in again with `force` and answers `{ok, delivered, source, chars, images, reason}` — the detail panel's **Re-inject opening** / **Copy opening** buttons (`daemon/session_opening.py`) |
| GET    | `/api/sessions/{name}/contexts` | the context items this session was created with beside its task (gds6-bfu7): `{session, items: [{n, title, file, bytes, chars, lines, path, missing?}]}` — the detail panel's **Context items** list and MCP `context_list` (`daemon/opening_contexts.py`) |
| GET    | `/api/sessions/{name}/contexts/{n}?offset=&max_chars=` | one item's text, a window at a time (default 60000 characters): `{…item, text, offset, total_chars, truncated, next_offset}`; 404 for an item that is not there — MCP `context_read` |
| GET | `/api/sessions/{name}/opening/attachments`, `/api/sessions/{name}/opening/images/{image}`, `/api/sessions/{name}/opening/files/{fid}/{fname}` | what the opening carried besides its text: the list `{images: [{name, type}], files: [{id, name, bytes, missing?}]}`, then each image (inline) and file (download); only files `opening.json` names are served — the detail panel's Opening task section shows them under the task (claunch-5lro4) |
| GET    | `/api/sessions/{name}/pr/preview` | the PR wizard's preview of the session's directory: checkout branch, HEAD, uncommitted counts, remotes (with `claunch.pr.remote` / `claunch.pr.base` honoured), `gh` install + per-host auth, `blockers` -- what would stop the push -- and `monitor_available` (whether `improv-worker-pr-monitor` is declared for that directory) |
| POST   | `/api/sessions/{name}/pr` | push what the session's directory holds under a NEW branch and open the pull request with `gh` -- never touching its checkout. Body `{remote, base, branch, title, body, draft, include_uncommitted, force, report, monitor}`; `report` types the outcome into the session's terminal; `monitor` (needs `report`, and an opened PR) spawns a report-only child on `improv-worker-pr-monitor` with the depth/child caps lifted, answered as `monitor: {session, workflow, run_started}` or a `monitor:` warning. Always 200 with `ok` and a `steps` list (`failed`/`error` name a refused step) |
| GET    | `/api/sessions/{name}/capture` | `?history=1&format=json&trim=0` |
| GET    | `/api/sessions/{name}/wait`    | long-poll `?state=idle\|exited&timeout=&threshold=` |
| POST   | `/api/sessions/{name}/resize`  | `{cols, rows}` |
| GET    | `/api/sessions/{name}/line-sync` | the session line's sync state: `{mode: local\|remote, text, rev, at, client}` (memory only; gone on a daemon restart) |
| POST   | `/api/sessions/{name}/line-sync` | `{mode}` switches the session (every viewer follows); `{text, if_text?, client}` replaces the shared text (409 while `local`; `if_text` makes it conditional). Each change goes to every attached viewer as a `line_sync` frame |
| GET    | `/api/sessions/{name}/ws`      | terminal WebSocket (binary = PTY bytes, text = JSON control) |
| GET    | `/api/profiles`                | base profile names, policy-filtered execution selectors, labelled default options, and diagnostic selector details (each profile's own row also carries `directory`, `permission_mode` when it runs Claude, that profile's `harness_policy`, `reasoning_effort` — the effort a launch applies — and `reasoning_effort_declared`; the payload also publishes `reasoning_effort_choices`) |
| POST   | `/api/profiles/reasoning-effort` | declare a profile's default reasoning effort: `{"profile": "work", "effort": "medium"}` (any of `low`, `medium`, `high`), or `{"effort": null}` to remove the key and let the provider or the harness decide; `400` on an unknown level or profile, before anything is written |
| POST   | `/api/profiles/permission-mode` | declare claunch's default permission mode and converge: `{"mode": "auto"}` (any of `default`, `manual`, `acceptEdits`, `plan`, `auto`, `bypassPermissions`), or `{"mode": null}` to undeclare and fall back to the packaged default; `400` on an unknown mode, before anything is written |
| GET    | `/api/borrow-options`          | `?profile=PROFILE[:HARNESS]` — secret-free lender validation; returns every base-profile option, including the runtime base profile, with policy/credential status and `selectable` |
| GET    | `/api/roles`                   | packaged role preview (name, aliases, stance); a selected mesh's `/roles` resource is authoritative |
| GET    | `/api/workspaces`              | registered directories, for the create form's picker and the manage page |
| POST   | `/api/workspaces`              | register one — `{"path": "...", "name": "..."}`; `400` (with the reason) if the directory is not there |
| DELETE | `/api/workspaces/{name}`       | unregister one; the directory itself is untouched |
| GET    | `/api/harnesses`               | declared harnesses, each with `available` (is it installed on this machine) and `builtin` |
| GET/POST | `/api/mesh`                  | the mesh index — one row per mesh (name, project, `member_count`, `messages`, `last_activity`, `def_rev`, `rev`) + relay status, no roster; `?since=<stamp>` answers only the meshes changed since that answer (`partial`, `removed`), `ETag`/`If-None-Match` answers 304 / create `{name}` |
| GET/DELETE | `/api/mesh/{mesh}`         | members + reachability / remove |
| GET    | `/api/mesh/{mesh}/members`     | the roster a page at a time: `?state=` (default `current`), `?limit=` (default 200, at most 500), `?cursor=` (the previous page's `next_cursor`); `?usage=1` adds `pending`/`owed`, `?links=1` each row's reachable members; the first page carries `mesh` and `relay` |
| POST   | `/api/mesh/{mesh}/members`     | `{session, handle?, role?, code?}` — enrol a session; `{mesh}` may be `mesh@machine` (201 admitted, 202 pending approval) |
| DELETE | `/api/mesh/{mesh}/members/{handle}` | remove a member |
| GET/POST | `/api/mesh/{mesh}/messages`  | history (`?limit=`) / send `{from, to, body, external?}` |
| GET    | `/api/mesh/{mesh}/flows`       | every member's cflow run, plus the workflow graphs behind them (deduplicated per `workflow@cwd`) — the roster/run join the flow view is drawn from |
| GET    | `/api/mesh/{mesh}/owed`        | unanswered mail per member: who was asked what, and how long ago |
| POST   | `/api/mesh/{mesh}/members/{handle}/nudge` | ask that member about it now (`{body?}` overrides the heartbeat's wording) |
| DELETE | `/api/mesh/{mesh}/members/{handle}/owed[/{id}]` | dismiss its unanswered mail — one message, or all of it |
| GET/PUT | `/api/mesh/{mesh}/policy`     | read / edit the mesh's delivery policy (heartbeat, task-poll, stall warnings, backpressure) |
| GET/PUT | `/api/mesh/{mesh}/roles`      | read / upload the mesh's role set (`{yaml}` or `{roles}`; either null resets to the packaged vocabulary) |
| POST   | `/api/mesh/{mesh}/invite`      | mint a single-use ticket pre-approving one join |
| GET/DELETE | `/api/mesh/{mesh}/invites[/{prefix}]` | list / revoke outstanding tickets |
| POST   | `/api/mesh/{mesh}/requests/{id}/approve\|deny` | decide a pending join request |
| DELETE | `/api/mesh/{mesh}/guests/{machine}` | unlink a guest machine (drops its members + mirror) |
| DELETE | `/api/mesh/outgoing/{id}`      | forget one of our own pending join requests |
| POST   | `/api/mesh/{mesh}/invitations` | `{machine, session, handle?, role?}` — owner pushes an invitation to a relay peer's session |
| GET    | `/api/relay/peers`             | the other daemons registered on the relay (PEER_LIST) |
| GET    | `/api/relay/peers/{machine}/sessions` | that daemon's live session names (proxied over the bridge) |
| POST   | `/peer/mesh/*`                 | daemon↔daemon federation (join_request/grant/invite/unlink/join/leave/send/sync) — authenticated by per-link mesh tokens, not the API token |
| POST   | `/peer/sessions`               | live session names for same-relay peers (wizard browsing) |
| GET    | `/api/cflow`                   | all registered cflow runs, keyed (cwd, scope), with status + step reports; `?cwd=[&scope=]` inspects explicitly |
| GET    | `/api/cflow/run`               | `?cwd=&scope=` — run detail: status, workflow graph, reports, journal |
| POST   | `/api/cflow/request`           | `{cwd, scope, workflow, context?}` — **ask** the scope's agent to start a workflow (records the request + nudges; the agent runs the start) |
| POST   | `/api/cflow/request/cancel`    | `{cwd, scope}` — withdraw a pending start request |
| POST   | `/api/cflow/start`             | `{cwd, scope, workflow, context?}` — start a run **directly** (the fallback: no live session to ask) |
| POST   | `/api/cflow/approve`           | `{cwd, scope}` — approve the entry approval / extend the loop limit / override a decline |
| POST   | `/api/cflow/select`            | `{cwd, scope, option, reason?}` — confirm a user-chooser branch |
| POST   | `/api/cflow/nudge`             | `{cwd, scope}` — re-type the resume line into the run's own session |
| POST   | `/api/cflow/goto`              | `{cwd, scope, step, reason?}` — force the current step (`end` finishes) + nudge |
| GET    | `/api/cflow/reminder`          | the reminder clock's machine defaults (`{defaults: {enabled, interval}}`) |
| PUT    | `/api/cflow/reminder`          | `{enabled?, interval?}` — set those defaults; the clock re-reads them every tick, so this applies without a restart |
| POST   | `/api/cflow/reminder`          | `{cwd, scope, enabled?, interval?}` or `{cwd, scope, clear: true}` — one run's override, stored (and archived) with the run |
| POST   | `/api/cflow/reminder/skip`     | `{cwd, scope}` — let ONE of that run's reminders go by: re-arms the clock's timer (and drops one held for a stopped session) without writing an override. Answers `{skipped}`; `false` = the clock was keeping no timer there |
| GET    | `/api/sessions/{name}/reminder` | the session-level pause and Role-source timer shown in the attached terminal header |
| POST   | `/api/sessions/{name}/reminder` | `{paused: bool}` — pause/resume this session's repeating Role, Prompt pack, Cflow and Score goal reminder deliveries; persisted with the session |
| POST   | `/api/sessions/{name}/reminder/skip` | re-arm this session's active Role, Prompt pack, Cflow and Score goal reminder sources for one interval without changing their settings |

**Session reminders.** One service coordinates independent sources per
session. The Role source is keyed by `(mesh, role, stance id)` and remains
active without a cflow run. The Cflow source is keyed by
`(run, status, step, visit)` and becomes due after that position stops moving.
When both are due, one terminal delivery carries peer `## Role` and
`## Cflow` sections; each source advances only after the delivery succeeds.
Mutable situation data (owed replies, open decisions, children and parent)
is recomputed at delivery time and appears in its own section.

The first Cflow reminder at a position carries the step text, while repeats
carry its content id and recovery command. The Role section always carries
the current membership and stance id; its longer `cflow_reminder` correction
appears on the first Cflow fire at that position. Progress resets only the
Cflow timer. A role or stance update resets only the Role timer. Reminders are
typed only while the session is **working** (busy); a due reminder for an idle
or suspended session is held until it is working again. Defaults:
`claunch daemon config cflow_reminder true|false` /
`cflow_reminder_interval 600` — these two keys are read live, no restart —
with a per-run override on the run's web page (or the POST above). Role uses
`role_reminder true|false` / `role_reminder_interval 600`.

A session given prompt packs has a third source with its own key and timer:
`prompt_pack_reminder true|false` / `prompt_pack_reminder_interval 600`. Its
`## Prompt packs` section names each pack by text id only (the text went into
the opening beside that id; `rebrief` with the id serves it again), so it also
reaches a session with no role and no run, and the `## Context` line names
only the task. The daemon also keeps each running session's packs in step
with the copy they follow: a workspace copy follows the workspace's
`.claunch/prompts/<id>.md` only; claunch's copy follows claunch's file and the
workspace, and once the workspace installs its own it follows that alone; the
daemon prompt follows the daemon prompt. An edited copy replaces the
session's record and is due at once with a `changed:` line giving the new id
(the old id then answers `stale_id`); a copy that is gone (no fallback to
claunch's) releases the pack from the session with a `removed:` line. The
record is kept in step even with the reminder switched off; switching it off
also leaves no reminder naming the pack ids, since the Context line no longer
does. A workspace that cannot be confirmed (unregistered, or its lookup
fails) releases nothing. On a role-bearing
session, the terminal header's pause/resume control gates both repeating
sources at their shared delivery boundary, and **⏭** re-arms both active
source timers for one interval. Cflow signals and stall pings remain active.
The pause survives daemon restart and respawn. A Cflow-only session retains
the original per-run Cflow pause and skip controls.

**Resuming what a restart stopped.** A daemon restart brings restorable
sessions back (`--resume` of the pinned conversation), but a restored session
is *alive and idle*: the turn it was in the middle of died with the old
daemon, and nothing starts the next one — an agent only acts when something is
put in front of it. So the daemon puts something there. The sessions that were
**working** in the moment before shutdown (recorded alongside `was_running` in
`sessions.json`) are told, once, that the gap in their conversation was a
restart and to carry on. Two things narrow it: a session that was idle before
the restart hears nothing (its agent had finished — "continue" would invent
work), and neither does one whose cflow run is parked behind a human gate, a
user's selection or somebody else's answer (the run is stopped exactly where
the workflow wants it, and the agent cannot open that guardrail anyway). A run
on a `step` or `select` — and a session with no run at all — is nudged. The
nudge also waits for the TUI to be able to take it, and is dropped if the
session starts working on its own first. Operator sessions (bound to an
Operator v2, or holding the mesh `operator` role) are the exception: their
runs park on purpose, so every restored operator hears a restart notice of
its own whatever it was doing and wherever its run stands, and one already
working is waited for rather than dropped. `claunch daemon config resume_nudge
true|false` (read at restore, so an edit applies to the next restart).

**QA nudges (Jev).** A session that ends its turn by asking the user
something in plain text, instead of putting the question in its QA pane with
`qa_ask`, can be told to use the pane. When a session goes busy -> idle, the
daemon reads the turn's final reply from the transcript and, unless the turn
already used `qa_ask`, the session has no claunch MCP, or it was nudged and no
person has typed since, asks [Jev](https://docs.typesafe.ai/introduction)
(TypeSafe's System One model) one Choice over the nudge actions
(`none` | `use_qa`; more are added in `daemon/qa_nudge.py`). `use_qa` at or
above `qa_nudge_min_confidence` types the nudge. Only the final reply is sent,
clipped to `qa_nudge_max_chars` characters. Off by default
(`claunch daemon config qa_nudge true`, or Settings ▸ General ▸ QA nudges);
the API key is saved from that card into a 0600 file beside the daemon, or
read from the environment variable `jev_api_key_env` names
(`TYPESAFE_API_KEY`). Every judgment is logged to
`~/.claude-launcher/daemon/qa_nudge.jsonl`.

Daemon settings live under `daemon:` in `~/.claude-launcher/.claunch.yaml`
(`host`, `port`, `idle_threshold`, `scrollback_lines`, `restore`,
`cflow_reminder`, `cflow_reminder_interval`, `role_reminder`,
`role_reminder_interval`, `prompt_pack_reminder`,
`prompt_pack_reminder_interval`, `resume_nudge`, `jev_model`,
`jev_model_qa_nudge`, `jev_model_megathread`, `megathread_threshold_ratio`,
`megathread_jev_budget_tokens`, `megathread_draft_budget_tokens`,
`megathread_max_chars`,
`megathread_concurrency`); runtime
state (pid/port file, auth token, session logs) stays machine-local under
`~/.claude-launcher/daemon/`.

## Test worker pool

The daemon serializes test runs per machine (the test window). A **test worker**
is another machine — or another checkout on this one — that registers with the
daemon and takes queued runs, so a sweep does not have to wait for the window.
Nothing changes for a session: it asks for the window as before, and the daemon
decides whether the request runs locally or on a worker. This section is the
setup procedure; the protocol, the scheduler rules and the receipts are in
[`docs/test-worker-pool.md`](docs/test-worker-pool.md).

### Set up a worker

On the worker machine:

1. Install `git` and [`uv`](https://docs.astral.sh/uv/). A worker prepares each
   checkout with `uv sync` (with `--extra test` when the project has it), so it
   needs a way to reach the package index.
2. Tell the worker which clone runs which workspace. The name must be the name
   the daemon knows the workspace by (`claunch workspace ls` on the daemon
   machine; `claunch workspace add [path]` registers one):

   ```
   claunch worker workspace add claunch ~/src/claunch
   claunch worker workspace add claunch ~/src/claunch --clone <git-url>   # clone it first
   ```

   An existing clone is fine. The worker only fetches into it and runs each
   lease in a detached worktree it keeps for the workspace (a checkout slot,
   see "Checkout reuse" below).
   `--setup`, `--python` and `--remote` override the prepare command, the
   interpreter and the fetch remote (see
   [Overriding the prepare command](#overriding-the-prepare-command) below).
3. Connect it to a daemon, then start it:

   ```
   claunch worker add-daemon http://<daemon-host>:8378
   claunch worker add-daemon --relay <relay-ws-url> --relay-token <token> --backend <name>
   claunch worker run [--name build-pc-3]
   ```

   TLS certificate verification is on by default. For a self-signed relay
   (`wss://`) or an `https://` LAN daemon, add `--no-verify-tls` to the
   `add-daemon` command. That turns verification off for that daemon, so a
   man-in-the-middle can impersonate the daemon; turn it back on with
   `claunch worker config daemon-verify-tls <name> on`. A daemon cannot change
   this setting remotely. See `docs/test-worker-pool.md` section 1.3.

   The daemon listens on `127.0.0.1` by default. For a worker on another machine
   set `daemon.host` in `~/.claude-launcher/.claunch.yaml` to a LAN address (or
   use a relay) and restart the daemon. `claunch worker daemons` lists the
   daemons and their connection state.
4. Approve it in the web UI, **Window ▸ Test workers**. A new worker shows as
   `pending` until a person approves it there; a session cannot approve, reject
   or revoke a worker. Only an approved, online worker that lists the workspace
   receives work.
5. Tune it from the worker machine: `claunch worker settings` opens a
   localhost-only settings page (`--no-open` prints the URL), and
   `claunch worker config set KEY VALUE ...` changes `mode`
   (`dedicated`, `workstation`, `disabled`), the idle and free-memory/CPU
   thresholds and the `budget.total|sweep_width|targeted_width` limits.
   `claunch worker config daemon-edit <daemon> on|off` allows or refuses edits
   requested from that daemon's web UI.
6. `claunch window run -- <command>` sends a command that runs pytest
   (`pytest …`, `python -m pytest …`, `uv run [uv options] pytest …`) to the pool
   as a pytest job, whatever the next setting says: it goes only to a worker
   whose baseline run for that platform is ready, and keeps every failure. A
   `uv run` option that changes the environment (`--extra`, `--with`,
   `--python`, `--group`, `--env-file`) keeps the run local; a pytest wrapped in
   a script or `bash -c` is not recognised and is sent as a command. A worker
   runs any other command (for example an npm repository's test runner) while
   its `allow_commands` setting is true, which is the default:
   `claunch worker config set allow_commands false`, the Commands box on
   the settings page, or the same box in the daemon's policy form (needs
   remote editing allowed) turns it off. The daemon sends such a request only to
   a worker that allows commands, and the worker refuses one when it does not.
   An older worker's `command_workspaces` list keeps its meaning for that
   worker; a worker that reports neither is not sent commands. The command is
   the requester's own code: turn the setting off if you do not trust every
   commit that may be sent to this worker. Before the command the
   worker prepares the checkout: the workspace's `setup` setting, else the
   checkout's `.claunch/pool.yaml` (`setup.steps`, each step any of `windows:`,
   `linux:`, `macos:` and the fallback `default:`), else the lockfile (`uv sync`, `npm ci`,
   `pnpm install --frozen-lockfile`); see `docs/test-worker-pool.md` 11.3a.
   Files the command writes stay in the worker's checkout: only its output and
   exit come back. A command whose arguments hold a path of the requesting
   machine (`bash -c '... > /home/x/o.txt'`, `OUT=/abs`) or an environment
   variable (`$CLAUNCH_SCRATCH`) is not sent and runs locally
   (`docs/test-worker-pool.md` 10.1b). If the `npm ci` prepare step fails on a
   certificate error, see [Network and certificates](#network-and-certificates).

**Checkout reuse.** A worker keeps a checkout slot per concurrent lease and
workspace under `<launcher home>/worker/slots/<workspace>/<n>/`. A lease takes
a free slot, sets it to the leased commit (`git checkout --detach -f`, then
`git clean -fdx` that keeps every `.venv` and `node_modules`), compares the
tree hash as before, and runs the prepare steps only when the stamp the last
prepare left no longer holds: the hashes of `.claunch/pool.yaml`, `uv.lock`,
`pyproject.toml`, `package-lock.json` and `pnpm-lock.yaml`, the platform, the
prepare steps (so a changed `--setup` counts) and the `.venv`/`node_modules`
directories that existed afterwards, at any depth. The result's `setup` records
`skipped`, `reason` (`stamp holds`, or why it ran: `no stamp`,
`input files changed`, `plan changed`, `platform changed`,
`environment directory missing`) and `slot`. A lease that was cancelled, timed
out or had its processes killed removes its slot, so the next lease builds it
from nothing; a slot that cannot be reset or removed (on Windows, a file a
finished process still maps) is marked discarded, the lease goes on in the next
slot, and the next `claunch worker run` removes it. The baseline run of a
platform does not use a slot: it runs in a new checkout and prepares it from
nothing. `claunch worker workspace remove NAME` removes the workspace's slots.
The stamp does not see a file inside an environment directory that a test
changed; a worker whose environments drift can delete `<launcher home>/worker/slots`
while it is stopped.

#### Overriding the prepare command

`claunch worker workspace add NAME PATH --setup "<command>"` sets the command
that prepares the checkout of workspace `NAME` on this worker. It takes
precedence over the checkout's `.claunch/pool.yaml` and over the lockfile rule
(`docs/test-worker-pool.md` 11.3a). The worker splits the string into arguments
and starts the program directly, without a shell. A Windows program that is a
`.cmd` file, such as `npm` or `pnpm`, must therefore be wrapped in `cmd /c`:

```
claunch worker workspace add claunch ~/src/claunch --setup "npm ci --ignore-scripts"
claunch worker workspace add claunch C:\src\claunch --setup "cmd /c npm ci --ignore-scripts"
```

`--ignore-scripts` stops npm from running the install script of every package,
not only the one that fails to build. Use it only when the lockfile shows that
no needed package depends on its install script. A native module that ships
prebuilt binaries is the usual case: npm runs `node-gyp rebuild` for it, which
needs Python and the MSVC toolchain on Windows, and the flag skips that step.
Check `hasInstallScript` in `package-lock.json` before you use it.

Running `worker workspace add` again with the same name replaces the whole
workspace entry. `--clone`, `--setup`, `--python` and `--remote` are not kept
from the earlier entry, so pass each one that you still need. To remove the
override, register the workspace again without `--setup`.

The worker reads its settings file again when the file's modification time or
size changes. The workspace entry is read at each lease, so a changed `--setup`
applies from the next lease: the stamp in "Checkout reuse" above counts the
prepare steps, so that lease runs them again. The worker does not need a
restart.

### A worker takes jobs only after its baseline is ready

Before the first job of a workspace, the daemon runs the default branch once on
each worker platform (`<os>[-wsl]-py<major.minor>`, for example `windows-py3.12`)
and records the tests that already fail there. Later results on that platform
count only failures outside that list. Until the baseline is `ready`, the worker
receives only the baseline job; the requests run locally or on another platform
meanwhile. If it ends `failed`, the platform stays blocked until a person
requests it again (rerun, in the web UI's pool baselines list). Read the failure
reason there before rerunning.

The wait applies to pytest runs only. A command job (`claunch window run --
<command>`, see step 6 of the setup above) does not wait for the baseline: the
worker runs it without comparing its result with a baseline, and the daemon
does not judge it against one (`docs/test-worker-pool.md` 10.1b). Such a job
can therefore reach a worker before the platform's baseline is `ready`.

### When a change reaches a worker

A worker runs code from two places, and each takes effect at a different time.

- **Test code and repository code** (the tests, the project's source): the
  worker fetches the commit of each lease and runs it in a new detached
  worktree (`git worktree add --detach`, `src/claude_launcher/worker_lease.py`).
  A change merged to master reaches the next lease. No restart or update is
  needed.
- **Worker program code** (`claunch worker` and the modules it runs, such as
  `worker_process.py`, `worker_lease.py` and `test_exec.py`, in the worker
  machine's own `claunch` install): the worker keeps the modules it loaded at
  start. Update the `claunch` checkout on the worker machine, then restart
  `claunch worker run`.
- **Policy settings** (`claunch worker config set`, the settings page, or a
  daemon's request applied on the worker): the worker reads the settings file
  on each scheduling decision (`worker_process.py`, "Settings changed by another
  process ... are picked up without a restart"). The change applies to the next
  lease. A running lease is not cancelled.
- **Environment variables**: a lease's environment is a copy of the worker
  process's environment when the lease starts (`worker_lease.py`, `env =
  dict(os.environ)`). A changed variable reaches leases only after the worker
  process restarts.

The daemon does not learn which commit a worker runs its program code from.
The registration and heartbeat payloads carry `version`, which is the constant
`__version__` (`0.1.0`, `src/claude_launcher/__init__.py`) and does not change
between commits. To check the commit on a worker machine, run
`git log -1 --format=%h` in the `claunch` checkout that the worker runs from.
If the worker was installed from a package rather than a checkout, this command
does not apply; compare the installed version with the release that contains
the change instead.

### What goes to a worker

Every kind of run (sweeps and their shards, targeted runs, preview tests,
merge-train prefixes) follows one ordered list of slots, `pool_dispatch_order`
(`local` and worker ids; edit it in the web UI's WORKER screen). A run takes the
first slot in the list that has room for it, without waiting; a full slot is
skipped. An empty list means local first, then the workers in registration
order; a worker the list does not name follows it, and local is last when the
list leaves it out. The WORKER screen keeps the last placements with why each
slot was taken or skipped.

A request stays local when it has no **measuring ref** to hand over (a worker
fetches a commit, it does not receive files): a checkout whose own code predates
the measuring ref reports none — rebase it onto a current master to get one —
as does `CLAUNCH_WINDOW_REF=0`, `CLAUNCH_WINDOW_POOL=0`, a repository that is no
registered workspace, and a dirty tree with untracked files while
`pool_snapshot_untracked` is off. When a worker run ends in an infrastructure
failure (lease lost, fetch failed, setup failed), the request returns to the
window queue and runs locally.

Each waiting row in the web UI's window queue carries a `pool: <reason>` tag that
says why it is not on a worker yet. The common reasons: `no approved worker allows
workspace <name>`, `no allowed worker is online`, `every online worker's policy
refuses work now`, `waiting for the baseline of <platform>`, and `every worker
slot is busy`. A receipt of a worker run records `remote.worker`, the platform,
the job and how many known failures were excluded.

### Measuring refs

For a request handed to a worker, the daemon pushes the commit under
`refs/claunch/pool/<job id>` (never your branch, never forced) and deletes it
when the job ends; the local side uses `refs/claunch/window/<token>`. A crash can
leave orphans, which the daemon also sweeps after `pool_ref_grace` seconds.
To look at them or clean up by hand (listing works from any shell; `--clean`
deletes, so it is a person's command and is refused inside a managed session):

```
claunch window refs [--all]            # list; --all also shows the live ones
claunch window refs --clean            # dry run: what would be deleted
claunch window refs --clean --apply    # delete the orphans
```

#### Landing preview refs

A different namespace has a different owner: `refs/claunch/preview/<branch>` is
the merge `tools/preview_land.py` (or `tools/merge_ready.py`) measured, left for
the leader's landing checks to read. Nothing used to delete them; on 2026-12-03
this machine held 1,866 of them. `--preview` plans their cleanup, judged by the
daemon. `--older-than` defaults to **14 days**; the plan always prints the age it
used, so a wrong number is visible before anything is deleted:

```
claunch window refs --preview                            # the plan at the 14-day default; deletes nothing
claunch window refs --preview --older-than 30 --all      # another horizon, naming every kept ref and why
claunch window refs --preview --clean                    # dry run: what would be deleted
claunch window refs --preview --clean --apply            # delete them
```

Age is the commit's age (`%(committerdate:unix)`; a preview ref is a plain
commit), not when the ref was written. A ref is kept however old it is when
anything still reads it: a detached worktree's HEAD is an ancestor of its
commit (for such a checkout that ref is often the only evidence `claunch
worktree prune` has, and `cli_worktree._reachable` asks the same descendant
question), a live session works on its branch, or a landing row of a run that
has not finished reads it with that row still unsettled. Deletion is one `git
update-ref --stdin` transaction carrying the sha the plan read. A `prepare`
that refuses (a ref moved since the plan was read) leaves every ref where it
was and lists each candidate as failed — on a git with transactions (2.30 and
newer) the batch is all or nothing, and the one-at-a-time fallback is used only
on a git without `start`. The deletion is a person's, like `--clean`: the
daemon refuses it from a managed session, and it needs a daemon that has `GET
/api/preview-refs` (restart to load it).

### Stopping a lease that is stuck

A worker reports progress when it moves (fetch, checkout, setup, testing,
reporting), and every report and heartbeat extends its lease, so a run that
keeps heartbeating but makes no progress never lapses. A person stops one
lease without revoking the whole worker (which stops its other runs and asks
for approval again):

```
claunch window pool leases                       # what runs now: phase, worker, age, last progress
claunch window pool lease <id> return            # back to the window queue; this worker is kept off it
claunch window pool lease <id> skip              # back to the queue, one attempt counted
claunch window pool lease <id> reject            # run it here instead
claunch window pool job <id> skip                # a job no worker took yet: run it here
```

The same three buttons sit on each running lease in the Window page's pool
section, with a confirm dialog and the last-progress age next to them; a
waiting job has `Run here`. They are a person's: the daemon refuses them from
a managed session (`403 agent_refused`), like the worker's own approve/revoke.
The worker learns from its next report — the lease answers `410 lease_gone` and
the heartbeat lists it under `cancel` — and ends the run without sending a
result. A baseline run's skip or reject marks that platform's baseline failed;
a return asks for the baseline again. Who did it, when and why is kept on the
lease (`audit`) and listed by `claunch window pool leases --json`. Docs:
`docs/test-worker-pool.md` 4.5a and 10.7.

### Network and certificates

- Worker → daemon: outbound to the daemon port (`daemon.port`, default 8378), or
  to the relay's WebSocket URL when connected through a relay. Nothing connects
  from the daemon to a worker.
- Worker → git remote to fetch the measuring ref, and → the package index for
  `uv sync`. The worker fetches from its own clone's remote (the workspace's
  `remote` setting, default `origin`); the daemon pushes to its checkout's
  remote named by `pool_remotes: {<workspace>: <remote name>, "*": <the rest>}`
  (no entry and no `*`: `origin`). The two must name one
  repository: when they do not, the worker's release reason names both URLs
  (claunch-r1u0c).
- Daemon: inbound on the daemon port from the workers' network. A daemon inside
  WSL2 also needs the Windows host to forward that port to the WSL address.
- Behind a corporate TLS proxy, `uv sync` can fail the baseline with
  `invalid peer certificate: UnknownIssuer` and a hint to use `--system-certs`.
  Turn on the worker's `uv_system_certs` setting so the setup command (`uv sync`)
  runs with `UV_SYSTEM_CERTS=1` and `uv` uses the operating system's certificate
  store (the variable behind `uv --system-certs`; check the name against
  `uv sync --help` for your `uv` version). Three places change it:
  `claunch worker config set uv_system_certs true` on the worker, the "Use system
  certificates for uv setup" checkbox on the localhost settings page
  (`claunch worker settings`), or the same field in the worker's policy form in the
  daemon's web UI (needs remote editing allowed for that daemon). A lease reads the
  setting when it starts, so the change applies from the next lease: request the
  baseline again from the web UI afterwards. The setting reaches only the setup
  command, never the test run. A `UV_SYSTEM_CERTS` already in the worker's
  environment takes precedence over the setting.
- The `npm ci` prepare step (a workspace whose lockfile is `package-lock.json`, or
  a `default: npm ci` step in `.claunch/pool.yaml`) can fail the same way with
  `UNABLE_TO_GET_ISSUER_CERT_LOCALLY` or `SELF_SIGNED_CERT_IN_CHAIN`. The
  `uv_system_certs` setting does not help there: it sets `UV_SYSTEM_CERTS`, which
  Node and npm do not read. Fix it in the operating-system account that runs the
  worker, with one of these:
  - Use the operating system's certificate store: `NODE_OPTIONS=--use-system-ca`
    (Windows: `setx NODE_OPTIONS "<existing value> --use-system-ca"`, because
    `setx` overwrites the variable). Node documents the flag as added in v23.8.0
    and v22.15.0. The v23 line lists Linux support from v23.9.0, and the v22.15.0
    release notes include non-Windows support. The environment variable
    `NODE_USE_SYSTEM_CA=1` is documented as added in v22.19.0 and v24.6.0, so on
    the v22.15 to v22.18 lines use the flag, not the variable. An existing
    `NODE_OPTIONS` value stays: append the flag to it.
  - Point Node at the company CA file: `NODE_EXTRA_CA_CERTS=<path to the PEM file>`,
    or `npm config set cafile <path to the PEM file>` for npm only.
  - Point npm at the company registry: `npm config set registry <URL>`. If the
    registry needs a login, run `npm login --registry <URL>`.
  - Turn off certificate checks, as a last resort because it accepts traffic from
    any intermediary: `npm config set strict-ssl false` for npm only, or
    `NODE_TLS_REJECT_UNAUTHORIZED=0` for every Node program (Node prints a warning,
    and the warning reaches test output).

  `npm config set` writes the account's `.npmrc`, so the next `npm` run uses it
  without a worker restart. A variable set in the environment reaches the setup
  command only when the worker process starts, so start the worker again from a
  new console after setting it. To check the result, clone the repository into a
  temporary directory from the same account and run `npm ci` there.

## Usage reporting

`claunch usage <name[:harness]>` follows the profile selector. An explicit
selector always determines the harness. For a bare profile created before
harness selectors existed, claunch selects an initialized same-name usage
harness when the configured default has no usable usage credential. This lets
an existing `codex` profile resolve to `codex:codex` while preserving a
credentialed provider on a profile such as `kimi`.

The supported cases are deliberately narrow:

- `usage work:claude` queries Anthropic only when the profile's effective
  provider is `default`. A Kimi/other Claude-compatible provider is refused;
  claunch does not pretend Anthropic's counters describe that backend.
- A Claude-compatible profile whose effective endpoint is the managed Kimi
  Code service (`api.kimi.com/coding`) queries its authenticated `/v1/usages`
  endpoint. This covers existing Kimi profiles that run through Claude Code.
- A Claude-compatible profile whose endpoint is Fireworks (`api.fireworks.ai`)
  reports the account's spend: `monthly_spend` is the month to date from the
  `monthly-spend-usd` quota. The Fireworks API has no prepaid-balance endpoint,
  so the credit left is shown only when the configuration records the
  balance read from the console, on the provider or on a profile (a profile
  wins over its ancestors and the provider):

  ```yaml
  providers:
    fireworks:
      credit: {balance_usd: 500, as_of: 2026-10-01}
  ```

  The `credit` window is then that balance less the rated cost from the
  start of `as_of` through today (`billing/summary`).
- A Claude-compatible profile whose endpoint is OpenCode Go
  (`opencode.ai/zen/go`) reads the plan windows from `GET /zen/go/v1/usage`
  with the profile's API key: `five_hour` (rolling 5 hours), `weekly` and
  `monthly`, each a percentage with its reset time. The endpoint is not in
  OpenCode's published API docs; a reply without these windows is reported
  as an error.
- A profile whose provider declares an endpoint on Command Code
  (`api.commandcode.ai`, the OpenAI one a translated provider has or an
  Anthropic one) is read the way the `command-code` CLI reads `/usage`:
  `GET /alpha/whoami?limits=1` for the org, then `/alpha/billing/credits` and
  `/alpha/billing/subscriptions`, with the profile's API key. What it shows
  depends on the account's plan. A Provider-plan account has no rolling
  limits and reads one `monthly` window: the plan's monthly credits (plus any
  purchased or free credits) against what is left, in dollars, resetting at
  the end of the billing period. A plan with rolling limits (Go, Pro, Max,
  ...) adds `five_hour` and `weekly` before it. The output names the plan
  (`plan: Provider`). Without an active subscription, or with one whose plan
  the CLI's plan table does not name, the pool is what is left plus what the
  period has spent (`/alpha/usage/summary`).
- `usage work:codex` uses that profile's isolated `CODEX_HOME` and Codex
  app-server's documented `account/rateLimits/read` RPC.
- `usage work:kimi` starts the Kimi Code local server under that profile's
  isolated `KIMI_CODE_HOME`; the server refreshes OAuth and returns its managed
  account usage response.
- Pi and Cursor return an explicit unsupported-harness error.

Supported paths print per-window utilization:

```text
usage for profile 'work'
  five_hour          [##------------------]   9.0%  (resets in 4h34m)
  seven_day          [--------------------]   2.0%  (resets in 5h44m)
```

Add `--json` for the raw response. Each query uses only that profile's isolated
auth/home, so profiles cannot report another profile's account accidentally.

**setup-token note.** The free `/api/oauth/usage` endpoint requires the
`user:profile` scope, which `claude setup-token` tokens don't carry. For those
(the launcher's default), `usage` instead reads the `anthropic-ratelimit-unified-*`
headers from a minimal `claude` API call (1 output token) — the output is marked
`(via rate-limit headers)`. The throwaway model defaults to Haiku; override it
with `CLAUDE_LAUNCHER_USAGE_MODEL`.

## cflow (declarative agent workflows)

**cflow** runs an agent through a workflow you declare in YAML — N design
steps, M implementation steps, L test/review steps, then ship — **one step at
a time**, over MCP. The agent never sees the whole plan; it calls `cflow`
tools to receive each step, report results, and take branches, while humans
keep the controls that matter.

```bash
claunch install --global               # MCP server + /cflow skill + the shipped workflows
claunch cflow ls                       # what this directory can run, and from which file
# then, inside claude:
#   /cflow feature-dev add rate limiting to the API
```

The agent's loop (taught by the `/cflow` skill):
`start {workflow, context}` → work → `report {summary, details}` →
`next {}` → … → `done`. The **report is not optional**: `next` refuses to
advance until the step's completion report is filed, and a failed `verify`
discards the report (the outcome it described did not survive), so every
advance leaves an explicit, machine-checked account of what happened. Reports
land in `.cflow/journal.jsonl` and stream live to the
[web dashboard](#web-ui--http-api), so the finished run yields a full, honest
changelog (useful for the PR body).

Ready-to-copy workflow patterns (linear + verify, triage branching, review
loops, gated releases, unattended orchestration) live in the
[cflow cookbook](docs4users/cflow-cookbook.md).

### Workflow YAML: a graph, not a tree

Steps are defined **once** in a mapping and wired by id (`next` pointers), so
a workflow is a directed graph: branches can share steps without duplicating
content, and edges may point *backwards* — a cycle models iteration
("review → rework → review"), with a `select` as the loop's exit condition.

```yaml
name: feature-dev
description: design -> (triage) implement -> test -> review loop -> ship
start: design                     # optional (defaults to the first step)
max_visits: 25                    # optional loop guard, per step per run
steps:
  design:
    instructions: |
      Analyze the request and write a short design note before coding.
    next: triage

  triage:                         # a branch point
    select:
      prompt: Assess the risk of the planned change.
      chooser: user               # agent | user — who decides
      options:
        auto:  {description: low risk — go autonomous,  next: impl}
        human: {description: higher risk — human review, next: impl}

  impl:                           # shared by both options — defined once
    instructions: Implement the design (or address the latest feedback).
    next: test

  test:
    instructions: Run and extend the tests.
    verify: "uv run pytest -q"    # machine gate: next() refused until exit 0
    next: review

  review:
    ask:                          # approval to ENTER; re-required per visit
      prompt: the diff is up — allow the review pass?
    instructions: Relay the review feedback into follow-ups.
    next: verdict                 # no 'from' = nobody is asked: a human gate

  verdict:
    select:
      prompt: Ready, or another pass?
      chooser: user               # agent | user | a delegation (see below)
      options:
        ready:  {description: ship it,           next: ship}
        rework: {description: loop back,         next: impl}   # a cycle

  ship:
    ask:
      prompt: approve committing and opening a PR?
      from:                       # WHO is asked, in preference order
        - {role: reviewer}        # anyone reachable holding that role
        - {role: leader, scope: ancestor}   # ...else up the chain of command
      otherwise: human            # ...and if none of them answers: a person
      timeout: 900                # per group; then it moves down the list
      on_decline: impl            # where a refusal goes
    instructions: Commit and draft the PR from the run journal.
    next: end                     # explicit termination ('end' is reserved)
```

**Termination & cycles.** Omitting `next` (or writing `next: end`) ends the
run. Loading validates the graph: unknown targets are **errors**; a start
that can never reach a termination (only possible with cycles) is an
**error** — at least one reachable end must be described. Cycles themselves
are legal but **warned** (shown by `cflow show` and in the `start` payload),
as are steps trapped in never-ending regions and unreachable steps.

**Loops at runtime.** Every step's visit count is tracked (`cflow status`
shows `loops: impl x3`). Approvals and non-agent selections apply **per
visit** — a review approval inside a loop closes again on every pass, and a
delegated one is asked again (the second answer may differ from the first).
Arriving at a step beyond `max_visits` (default 25) pauses the run the same
way until a human extends it with `claunch cflow approve`, so an agent-driven
loop cannot spin forever.

**Service loops (`recur: true`).** A cycle models work that must *converge*;
a session whose rounds must **keep happening** (a leader's standing
A → B → C, again and again) declares top-level `recur: true` instead of a
back edge. Every round still reaches a real `end` — the reachability rule is
untouched — and a run that finishes normally files the start request for its
next round through the same channel a human's `claunch cflow request` uses:
the driving agent starts round N+1 itself, each round is its own run with its
own visit counters and journal (so `max_visits` keeps meaning the rework
budget *within* a round), and payloads carry `round: N` from the second pass
on. The agent cannot end the loop. A human stops it between rounds
(`claunch cflow request --cancel`, or the dashboard) or mid-round
(abort/archive) — an aborted run never recurs.

**Where workflows live.** Two layers, nearest first:

| | | |
|---|---|---|
| `<cwd>/.claunch/workflows/*.yaml` | project | this directory only; **wins** |
| `~/.claude-launcher/workflows/*.yaml` | global | every directory on the machine |

`claunch install --global` (or `--profile`) seeds the global layer with the
workflows that ship in the package (`feature-dev`, `delegated-dev`), and never
overwrites one you have edited — it says `kept; yours differs` and leaves it.
Put your own there with

```bash
claunch cflow add ./ops.yaml           # a file
claunch cflow add ecs-change           # or promote this project's copy
claunch cflow add ops --project        # the other direction: fork it locally
```

which parses the workflow before installing it, so a broken YAML is refused
where you are standing rather than in someone else's picker a week later.

A project only needs a file of its own when it wants to **differ**; that copy
then shadows the global one. Nothing about that is ambiguous — the project
always wins — but the loser is *named* everywhere the winner appears
(`claunch cflow ls`, the dashboard's start picker, and a running run's
header), because two copies of one workflow drift silently otherwise:

```
$ claunch cflow ls
ecs-change       15 steps  LSP recon -> ... -> ship  [F:\works\ShelterZero\.claunch\workflows\ecs-change.yaml]
                 project copy overrides [C:\Users\me\.claude-launcher\workflows\ecs-change.yaml]
```

**A project layer can be a *layer*, not a copy.** Shadowing is whole-file, and
that is the wrong shape when the two files are not two workflows: the prose,
the graph and the protocol are written once and ship everywhere, while what a
step *checks* names tools that exist in one repository. Give the project file
an `extends:` and it carries only what it changes:

```yaml
# .claunch/workflows/improv-worker.yaml — the whole file
extends: improv-worker          # the global copy of the same name
steps:
  review:
    verify: 'python tools/changed_tests.py --base master'
  landed:
    verify: 'python tools/landed_check.py'
```

Merging is per property, and there are three rules: two mappings merge
recursively (so naming one field of one step leaves the other thousand lines
alone), anything else replaces (a list replaces wholesale — a half-merged list
has no reading), and an explicit `null` **deletes** an inherited property,
which is how a layer says "no verify here" where omitting means "inherit".
A base is a workflow name — searched from the extending file's own layer
downward, so a project file may extend the global copy of *the same name*, and
a global workflow can never reach up into some project's file — or a
`.yaml`/`.yml` path, resolved against the extending file's own directory.
Chains are allowed; a cycle is named rather than followed.

`claunch cflow add <name> --project --overlay` writes the stub. `cflow ls`,
`cflow show`, the dashboard's picker and a run's own `status` say what a file
extends, and `start` snapshots the **merge**, so editing a base cannot move a
position that is already running.

Runs are keyed by **(directory,
session)**: the daemon exports `CLAUNCH_SESSION=<name>` into every managed
session (tmux's `$TMUX` equivalent), the claude → MCP chain inherits it, and
run state lands in `.cflow/runs/<session>/` — so three sessions in the same
project drive three independent runs, each 1:1 with its session. Outside a
managed session the scope falls back to `default` (one run per directory).
Human commands resolve the target the same way; from an unrelated terminal
pick one explicitly with `-t/--session` (ambiguity is an error, not a
guess). `start` snapshots the YAML, so editing it mid-run can't corrupt a
running position.

### Control points

| Mechanism | Who | Enforced how |
| --------- | --- | ------------ |
| `select` (`chooser: agent`) | the agent | picks an option with a journaled reason |
| `select` (`chooser: user`) | a human | the agent's pick is only a *proposal*; the run blocks until `claunch cflow select <option>` (or a dashboard option button) confirms — any option |
| `select` (`chooser: {from: …}`) | another agent, else a human | the run blocks until a responder calls `answer {ask, decision, reason}` with one of the declared options; the driving agent may not `select` at all |
| `ask:` | another agent, else whatever `otherwise` says | the step's instructions are withheld until an approval is recorded — by a responder's `answer`, or by `claunch cflow approve` |
| `gate:` | a human | **deprecated** spelling of `ask: {prompt: …}`; still works, and `cflow show` says where you still use it |
| `verify:` | a machine | the server runs the command on `next`; non-zero exit refuses to advance and returns the output |
| `report` | the agent | required before `next`; journaled, shown live on the web dashboard, discarded by a failed `verify` |

**Delegated decisions** have two independent axes. `from` is **who is
asked**: an ordered list of roles, read one group at a time. A group that
matches nobody is skipped with its reason; a group that matches several is
asked at once and the first valid answer wins; a group that runs out of
`timeout`, or whose members all answer `abstain`, hands on to the next.
`otherwise` is **what happens when that list is exhausted** — `human` (the
default: the run holds for `claunch cflow approve|select`) or `self` (the
driving agent carries on alone, journaled as *unanswered*, never as an
approval). A human is never an entry in `from`: nothing resolves them,
nothing notifies them, and they answer through a different door — so `ask:`
with no `from` at all is exactly a human gate, which is what `gate:`
deprecates into.

The responder answers with `answer {ask, decision, reason}` from its own
session — never receiving the asking step's instructions — and which session
that is comes from the environment the daemon set, not from the call's
arguments. The question itself arrives as a `decide` message on the mesh,
which is only a doorbell: it is recorded and answerable via `asks` whether or
not the message landed.

Three things make this an approval rather than a formality:

- **A candidate is never something the run made.** The pool is what the
  asking session can reach over the mesh, *minus itself and everything below
  it in the spawn tree*. It can spawn a child and wire itself to it; it can
  neither spawn a sibling nor wire itself to one (`connect` requires
  authority *over* both ends), so a sibling reviewer is as trustworthy as an
  ancestor — and is the common shape. `scope: ancestor` narrows to the chain
  of command when a workflow wants only that. `scope: root` names the
  sessions with no parent in the mesh — the ones the operator started —
  which are collateral to a run that has a parent of its own, and are
  therefore how a run sitting under a non-leader still reaches the leader
  (claunch-jdre5).
- **The answer set is closed** — the declared options plus `abstain` — so
  nothing is parsed out of an LLM's prose.
- **Nothing fails open.** No daemon, no mesh membership, an ambiguous mesh, a
  candidate on another machine, a member nobody wired you to, a decline with
  no declared route: each ends with the question in front of a human. The one
  exception is explicit, per-workflow and journaled as unanswered:
  `otherwise: self`.

`start` and `claunch cflow request` both report a `delegation_check` — what
each delegated step resolves to *right now* — without blocking on it: a
leader that has not spawned yet is legitimate, and the step may be an hour
away. Which mesh to resolve responders in is a property of the *run*, not the
workflow (`start {workflow, context, mesh}`), and is only needed when the
driving session belongs to more than one.

### Who starts a run — two paths, one writer

A run can be created from two places, and they are not symmetric:

- **the agent** calls the MCP `start` tool (`/cflow <workflow>`), or
- **a human** creates one from the dashboard / CLI.

Only the first is safe on its own: the agent that will drive the run is the
process that created it. If the dashboard wrote the run instead, the agent's
next `report`/`next` would land in a run it has never read — cflow's tools
name no run id, so nothing would notice.

So the human path is a **request**, not a write. `claunch cflow request <wf>`
(or the dashboard's *Ask the agent to start*) records
`.cflow/runs/<session>/request.json`, nudges the session, and stops. The
agent sees `pending_start` in its next `status` — the call the `/cflow`
protocol already makes it do after any nudge — and performs the `start`
itself, which consumes the request. One writer, and an agent that always
knows what it is running. Withdraw an unclaimed request with
`claunch cflow request --cancel` (or *Withdraw request* on the dashboard).

*Start directly* remains for the case with nobody to ask: a slot whose
session is not live (an agent that attaches later, an orchestrator script).
It writes the run and nudges whatever is there.

Underneath, three mechanisms keep the two writers — the agent's MCP server
and the daemon — from corrupting each other:

| Hazard | Guard |
| ------ | ----- |
| two starts interleaving (one workflow's snapshot, another's cursor) | every state transition holds the slot's `.cflow/runs/<scope>/.lock`; a lock left by a killed process is reclaimed after 2 minutes |
| a `verify` command (minutes to an hour) committing into a run a human moved meanwhile | verify runs **outside** the lock and commits only if run id / step / visit are unchanged — otherwise the result is discarded and journaled as `verify_discarded` |
| an agent writing into a run that was archived and replaced under it | the MCP server fences on the run id it last handed out: the call is refused, nothing is applied, and the agent is told to re-read `status` |

**A run never approves itself, by design.** For the run it drives, the MCP
surface is only `start` / `report` / `next` / `select` / `status` — there is
no approve tool, so an approval cannot be talked past. `asks` and `answer`
exist alongside them, but they act on *other* sessions' runs and refuse both
a request that was not put to this session and one from its own run: there is
no arrangement of tool calls that unblocks a step gated on the agent making
them. Humans approve through the CLI or the token-authenticated web
dashboard; both are outside the agent's reach. While blocked, the agent stops
its turn and tells you how to unblock; inside a chat session you can approve
without leaving:

```text
! claunch cflow approve
! claunch cflow select human
```

When the agent runs as a [managed session](#managed-sessions-tmux-style-daemon)
in the run's directory, approving/selecting (CLI or dashboard) also
**auto-nudges** it — a resume line is delivered into the session as a user
message, so the stopped agent picks the run back up on its own. The run page also has a
**Nudge session** button to re-send that line manually whenever the agent
stalls. Elsewhere (e.g. `!` inside the chat itself) nudge the agent with any
message. The same CLI works from
outside — a supervising script or another agent can watch
`claunch cflow status --json`, approve gates, and drive the worker session via
`claunch send-keys` for multi-agent orchestration.

### cflow commands

| Command | Description |
| ------- | ----------- |
| `cflow ls` / `show <wf>` | List workflows (with the file each name resolves to, and what it overrides) / print a workflow's step tree. |
| `cflow status [--json]`  | Active run: current step, state, how to unblock (plus any pending start request). |
| `cflow request <wf> [-c CTX]` / `--cancel` | Ask this session's agent to start a workflow / withdraw the request. The agent runs the `start` itself. On the dashboard: the session page's start picker. |
| `cflow approve`          | Approve the current entry approval or loop guard — including overriding a responder's decline, or taking a delegated question away from an agent that is stuck (human-only: CLI or web dashboard). |
| `cflow select <opt> [--reason]` | Confirm (or override) a user-chooser branch, or settle a delegated one. |
| `cflow asks [--session S]` | What decisions other runs are waiting on a session for (read-only; humans answer via `approve`/`select`, so an override is recorded as one). |
| `cflow goto <step> [--reason]` | Force the current step (`end` finishes; journaled, re-gates, auto-nudges). On the dashboard: click a diagram node. |
| `cflow journal [-n N]`   | Print the run journal (JSONL). |
| `cflow archive`          | Retire the run (finished or not) into `.cflow/.../archive/`, freeing the slot for a new start. Active runs are aborted first; a new `start` auto-archives finished runs. On the dashboard: the Archive button + start picker. |
| `cflow abort` / `reset`  | Abort the run / clear run state (journal kept). |
| `cflow example [name]`   | Scaffold the example workflow above into this project. |
| `cflow add <wf>... [--name N] [--global \| --project [DIR]] [--overlay] [--force]` | Install a workflow (a `.yaml` path, or a name findable from here) into the global layer (the default), so every directory can run it — `--project` installs into a project instead (DIR defaults to the current one). Parses it first; refuses to replace a different file without `--force`. `--overlay` writes a *layer* (`extends: <name>`) instead of a copy, for a project that only needs to change a property or two. |
| `cflow install` / `cflow mcp` | Aliases kept for installs written before the servers merged — see `install` and `mcp` in [Toolkit commands](#toolkit-commands-what-an-agent-gets). |

## How it works

- Profiles live under `~/.claude-launcher/profiles/<name>` (override the base
  with `CLAUDE_LAUNCHER_HOME`). `name:harness` is an execution selector,
  not another directory; all variants share that base root and token.
- Claude uses the root as `CLAUDE_CONFIG_DIR`; Codex, Pi, Kimi and Cursor
  receive a namespaced child directory through their documented home/config
  variable (the external harness determines which data follows it).
- `run` exports the profile's safe `env` plus the authentication appropriate
  to its harness. Claude keeps the existing `ANTHROPIC_*`/`CLAUDE_CODE_*`
  precedence; those namespaces are not copied to unrelated harnesses.
- Launcher config (`harness`, `env`, `parent`, Claude provider,
  templates/definitions) lives in `~/.claude-launcher/.claunch.yaml`. Secrets stay local.

A profile directory typically holds:

| File | Origin |
| ---- | ------ |
| `.claude.json`      | Seeded from your global config (onboarding flags, prefs). |
| `settings.json`     | Seeded global settings (and any migrated `mcpServers`). |
| `.launcher-token`   | The effective launcher token (`0600`); stored by `set-token`, or selected from the key pool at each launch. The harness declares its env projection. |
| `.launcher-keys.json` | The key pool and selection strategy, when the profile holds several tokens (`0600`; see [several keys per profile](#several-keys-per-profile)). |
| `.credentials.json` | Written by Claude Code itself after an interactive login. |
| `codex/`, `pi/`, `kimi/`, `agent/` | Non-Claude harness auth/config homes, created as needed. |

## Configuration

| Environment variable        | Purpose |
| --------------------------- | ------- |
| `CLAUDE_LAUNCHER_HOME`      | Base directory for profiles and the config file `<home>/.claunch.yaml` (default `~/.claude-launcher`). |
| `CLAUDE_LAUNCHER_BIN`       | Path/name of the `claude` executable (default `claude`). |
| `CLAUDE_LAUNCHER_USAGE_URL` | Usage endpoint (default `https://api.anthropic.com/api/oauth/usage`). |
| `CLAUDE_LAUNCHER_USAGE_MODEL` | Model for the setup-token usage fallback call (default Haiku). |
| `CLAUDE_LAUNCHER_SEED`      | Config dir new profiles seed from (default `CLAUDE_CONFIG_DIR` or `~/.claude`). |
| `CLAUNCH_SYNC_URL`          | [Sync server](#profile-sync-server) URL, overriding `sync.url`. |
| `CLAUNCH_SYNC_TOKEN`        | Sync auth token, overriding `sync.token` (the preferred place for it). |
| `CLAUNCH_SYNC_NAMESPACE`    | Synced document's namespace, overriding `sync.namespace`. |
| `CLAUNCH_SYNC_SERVER_DIR`   | Server side: documents + accounts (default `<launcher home>/sync-server`). |
| `CLAUNCH_DAEMON`            | The [named daemon instance](#named-daemon-instances-tmux--l) to target (same as `-L NAME`). |
| `CLAUNCH_DAEMON_PORT`       | Pin a named instance's port (default ephemeral; an instance manifest's `port:` sets it). |

An [instance manifest](#giving-an-instance-its-own-home-and-config) sets
`CLAUDE_LAUNCHER_HOME` and `CLAUNCH_DAEMON_PORT`
for everything run under `-L NAME`, over any value already in the environment.
The instance's sessions inherit these variables and `CLAUNCH_DAEMON`, so a
`claunch` command run inside one reaches its own instance without `-L`. The
exception is `CLAUNCH_DAEMON_PORT`: the daemon keeps it and starts its sessions
without it, so a daemon started from one of those shells (a test daemon,
another instance) does not try to bind the port the running instance holds.
The instance's own daemon started from such a shell reads the port from its
manifest.

### WSL: hiding reg.exe from sessions

`daemon.wsl_hide_reg_exe` (Settings ▸ General, "Hide reg.exe from new
sessions"; on by default, and it does nothing off WSL) is needed only when the
daemon runs under WSL.
Claude Code runs `/mnt/c/Windows/System32/reg.exe` twice on every launch to
look for a Windows registry policy. WSL 2.7.11's `wslhost.exe` occasionally
leaves a thread running a host CPU core at 100% after such a call, and those
threads stay until `wsl --shutdown`; a daemon that starts and restarts many
sessions collects them.

When on, each new session starts in a private user and mount namespace in
which `reg.exe` is replaced by a script that exits 1 (what `reg.exe query`
answers for a missing key), so no Windows process is started. The setting is
read at each spawn; running sessions are unchanged. In those sessions:

- `sudo` does not work: only the session's own uid is mapped in the
  namespace, so root-owned files such as `/etc/sudo.conf` appear owned by
  `nobody`.
- A Claude Code policy deployed through the Windows registry is not read.
- Other Windows programs (`cmd.exe`, `powershell.exe`) still run.

If the namespace cannot be created, the session's terminal shows one line
saying so and the session starts without the stub.

## License

MIT
