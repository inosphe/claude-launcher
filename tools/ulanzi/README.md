# claunch for Ulanzi Deck

A Ulanzi Studio plugin whose keys show what is waiting in claunch and drive
the dashboard in a browser (claunch-h2fou).

## Keys

| Key | Shows | Press |
|---|---|---|
| Waiting count | approvals waiting (pending and failed spawn requests), unanswered QA questions, or running sessions — chosen in the key's settings | opens the oldest approval's session, the oldest QA question, or the dashboard |
| Daemon | the active daemon | switches to the next local daemon that answers |
| Target browser | `Auto` or a browser's label | switches among `Auto` and the browsers with a dashboard tab open |
| Previous / Next session | the session a press goes to | steps through the target tab's recent sessions |
| Open pane | the pane and the session on screen | opens that pane (threads, run, qa, plan, wrapup) |

`Auto` sends a press to a browser on this PC only, the one focused last. When
none has the dashboard open, a press opens it in a new tab; previous/next
then do nothing, because a new tab has no recent sessions.

## How it reaches claunch

The plugin reads `daemon.json` and `token` from each daemon directory under
`~/.claude-launcher` (`daemon/` and `daemons/<name>/`) on every request and
calls the daemon's HTTP API with that token. Nothing secret is kept in the
plugin's settings. Browser control goes through the daemon:
`POST /api/ui/command` hands the request to a tab on its control socket
(`src/claude_launcher/daemon/ui_remote.py`, `web/static/ui-remote.js`).
Relay daemons are not supported yet (claunch-h2fou.1).

## Install

Quit Ulanzi Studio, then:

    powershell -ExecutionPolicy Bypass -File tools\ulanzi\install.ps1

It backs up `%APPDATA%\Ulanzi\UlanziDeck\ProfilesV2` to `...\bak\claunch-<time>`
and copies the plugin folder into `...\Plugins`. `-Uninstall` removes the
folder; `-Restore <backup folder>` puts the backed-up profiles back.

The daemon and the dashboard need the claunch version that has
`/api/ui/command`; the daemon picks it up when it restarts.

## Tests

`tests/test_ulanzi_plugin.py` runs `tests/web/ulanzi_plugin_logic.cjs`.
