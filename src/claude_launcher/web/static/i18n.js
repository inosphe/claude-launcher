/* Web UI message catalog (claunch-2ybw3.13).

   One table, key -> { en, ko }, and one lookup, tx(key, vars, fallback).
   The first surface on it is the Settings page's description text (the
   one-line note under a setting, a card's introduction, a help paragraph);
   row labels, buttons and the other pages still carry their own strings,
   and moving one of them here is adding its key below and calling tx.

   The display language is the viewer's, kept in this browser's
   localStorage like the theme (theme.js), and Korean when nothing is kept:
   a private window or a browser that refuses storage reads ko and keeps a
   choice for the open page only. The Language selector in the Settings
   page's header writes it.

   Lookup order: the chosen language's text, then en, then the fallback the
   call site passes (the original string of a data-table row), then the key
   itself, so a missing entry shows something instead of an empty line.
   `{name}` in a text is replaced by vars.name; a name vars does not carry
   stays as written. */
(function (root) {
  "use strict";

  const STORAGE_KEY = "claunch.uiLang";
  const LANGS = ["ko", "en"];
  const DEFAULT_LANG = "ko";
  /* The names the selector shows, each in its own language. */
  const LANG_NAMES = { ko: "한국어", en: "English" };

  const CATALOG = {
    "settings.beadsBackupCard.each-board-is-pushed": {
      en: "Each board is pushed one way to refs/dolt/data in its own git repository: ten minutes after its last write, plus a daily push even when nothing changed. Nothing is ever pulled back from there — recovery is a separate, manual act. A board with no Dolt remote registered is skipped, never adopted.",
      ko: "각 보드는 자기 git 저장소의 refs/dolt/data로 단방향 push됩니다: 마지막 쓰기 10분 뒤, 그리고 변경이 없어도 하루에 한 번 push합니다. 그 위치에서 데이터를 다시 가져오는 일은 없으며, 복구는 별도의 수동 작업입니다. Dolt remote가 등록되지 않은 보드는 건너뛰며, 자동으로 등록하지 않습니다.",
    },
    "settings.beadsBackupCard.loading-backup-state": {
      en: "loading backup state…",
      ko: "백업 상태를 불러오는 중…",
    },
    "settings.beadsBackupCard.no-shared-server-board": {
      en: "no shared-server board is registered, so there is nothing to back up. An embedded board has no data directory of its own to send.",
      ko: "등록된 shared-server 보드가 없으므로 백업할 대상이 없습니다. embedded 보드에는 전송할 자체 데이터 디렉터리가 없습니다.",
    },
    "settings.beadsBackupCard.off": {
      en: "off — no board is backed up. {why} Turn it on with daemon.backup_enabled, then restart the daemon.",
      ko: "꺼짐 — 어떤 보드도 백업하지 않습니다. {why} daemon.backup_enabled로 켠 뒤 데몬을 재기동하십시오.",
    },
    "settings.beadsBackupCard.this-asks-for-a": {
      en: "This asks for a sweep on the worker's next wake-up (within 30s) and answers immediately. The push itself runs bd and takes a moment, so the result appears on the next refresh — pressing again does not make it faster.",
      ko: "워커가 다음에 깨어날 때(30초 이내) 스윕을 실행하도록 요청하고 즉시 응답합니다. push 자체는 bd를 실행하므로 시간이 걸리며, 결과는 다음 새로 고침에 표시됩니다. 다시 눌러도 빨라지지 않습니다.",
    },
    "settings.beadsConnectionPanel.all-default": {
      en: "every board is on its default path, local. Uncheck the filter to see them all.",
      ko: "모든 보드가 기본 경로(로컬)에 있습니다. 전체를 보려면 필터 체크를 해제합니다.",
    },
    "settings.beadsConnectionPanel.computing-first": {
      en: "calculating — asking each board. This asks again as soon as it answers.",
      ko: "계산 중 — 각 보드에 조회하고 있습니다. 응답이 오는 즉시 다시 조회합니다.",
    },
    "settings.beadsConnectionPanel.computing-none": {
      en: "calculating — no board has been read yet. This asks again as soon as the daemon answers.",
      ko: "계산 중 — 아직 읽은 보드가 없습니다. 데몬이 응답하는 즉시 다시 조회합니다.",
    },
    "settings.beadsConnectionPanel.intro": {
      en: "Where each board lives, whose machine hosts it, and which relays may hand it out. A board goes out only when a relay below names it — that key is off by default. The local-only 'inbox' board can neither be moved to another machine nor handed out.",
      ko: "각 보드의 위치, 보드를 호스팅하는 머신, 보드를 내줄 수 있는 릴레이를 보여 줍니다. 아래 릴레이가 보드를 지정할 때만 보드가 나가며, 이 키는 기본값이 꺼짐입니다. 로컬 전용 'inbox' 보드는 다른 머신으로 옮길 수도, 내줄 수도 없습니다.",
    },
    "settings.beadsConnectionPanel.loading": {
      en: "loading boards…",
      ko: "보드를 불러오는 중…",
    },
    "settings.beadsConnectionPanel.no-boards": {
      en: "no boards yet — register a directory on the Workspaces page.",
      ko: "아직 보드가 없습니다 — Workspaces 페이지에서 디렉터리를 등록합니다.",
    },
    "settings.beadsConnectionRow.unverified": {
      en: "stored but not confirmed — press Check connection to ask {host}.",
      ko: "저장했지만 확인하지 않았습니다 — Check connection을 눌러 {host}에 확인하십시오.",
    },
    "settings.beadsGateCard.a-board-goes-out": {
      en: "A board goes out to a relay only when SOME relay on this list has it ticked — that is the check the daemon makes, and it is the union, not each row on its own. Nothing is ticked by default: before this setting existed a board went out only if its path was set, and every other workspace's board stayed home. A board nobody ticks is refused with 'refused by policy'.",
      ko: "목록의 릴레이 중 하나라도 보드를 체크한 경우에만 그 보드가 릴레이로 전송됩니다. 데몬은 모든 행의 체크를 합친 집합으로 검사합니다. 기본값은 아무것도 체크되지 않은 상태입니다: 이 설정이 생기기 전에는 경로가 설정된 보드만 전송되었고, 다른 모든 워크스페이스의 보드는 이 머신에 남았습니다. 아무 릴레이도 체크하지 않은 보드는 'refused by policy'로 거부됩니다.",
    },
    "settings.beadsGateCard.env-relay": {
      en: "declared by the environment ({reason}), so it has no settings row to hold this key — this relay cannot hand out boards. Give it a row on the relay settings card first.",
      ko: "환경변수로 선언되어({reason}) 이 키를 담을 설정 행이 없습니다 — 이 릴레이는 보드를 내줄 수 없습니다. 먼저 릴레이 설정 카드에서 행을 만드십시오.",
    },
    "settings.beadsGateCard.no-relay-uplink-is": {
      en: "no relay uplink is configured.",
      ko: "설정된 relay uplink가 없습니다.",
    },
    "settings.beadsGateCard.the-second-column-is": {
      en: "The second column is WRITING. Reading and writing are separate keys: a board can be readable and still not writable, and that is the normal state after this screen first appears. A board can never be writable while it is unreadable, so the write tick stays disabled until the read tick is on — untick reading first, and the write tick clears with it.",
      ko: "두 번째 열은 쓰기 권한입니다. 읽기와 쓰기는 별도의 키입니다: 보드는 읽기 가능하면서 쓰기 불가능할 수 있으며, 이 화면이 처음 나타난 뒤의 기본 상태가 그렇습니다. 읽기 불가능한 보드는 쓰기 가능할 수 없으므로, 읽기 체크가 켜지기 전까지 쓰기 체크는 비활성화됩니다. 읽기 체크를 해제하면 쓰기 체크도 함께 해제됩니다.",
    },
    "settings.beadsGateCard.turning-a-board-off": {
      en: "Turning a board off on ONE relay is not enforced yet: the daemon cannot tell which relay a call arrived on, so it goes out if any row still ticks it. To stop a board leaving this machine entirely, untick it on every relay.",
      ko: "하나의 릴레이에서만 보드를 끄는 것은 아직 강제되지 않습니다: 데몬은 호출이 어느 릴레이로 들어왔는지 구분할 수 없으므로, 어느 행이든 체크되어 있으면 전송합니다. 보드가 이 머신 밖으로 전송되지 않게 하려면 모든 릴레이에서 체크를 해제하십시오.",
    },
    "settings.beadsServeCard.hosted-by-another-machine": {
      en: "hosted by another machine — a serve here would read this machine's copy of the path, not the board.",
      ko: "다른 머신에서 호스팅됨 — 여기서 serve하면 보드 대신 이 머신에 있는 해당 경로의 사본을 읽게 됩니다.",
    },
    "settings.beadsServeCard.no-board-to-serve": {
      en: "no board to serve.",
      ko: "serve할 보드가 없습니다.",
    },
    "settings.beadsServeCard.readiness-is-get-v0": {
      en: "Readiness is GET /v0/beads/ready, never /healthz: a serve whose database went away still answers /healthz 200.",
      ko: "준비 상태는 GET /v0/beads/ready로 확인합니다. 데이터베이스가 사라진 serve도 /healthz에는 200으로 응답하기 때문입니다.",
    },
    "settings.beadsServeCard.the-address-and-token": {
      en: "The address and token file are environment variables on this host: claude reports them and does not store them — a bearer token in a settings file is a secret in a place settings get copied out of. The board switches below are different: they start and stop this daemon's own bd serve child.",
      ko: "주소와 토큰 파일은 이 호스트의 환경변수입니다: claude는 이 값을 표시하고 저장하지 않습니다 — 설정 파일에 들어간 bearer 토큰은 설정이 외부로 복사되는 위치에 놓인 비밀 값이기 때문입니다. 아래의 보드 스위치는 이와 다르게 이 데몬 자체의 bd serve 자식 프로세스를 시작하고 정지합니다.",
    },
    "settings.common.reading": {
      en: "reading…",
      ko: "읽는 중…",
    },
    "settings.daemonPromptCard.one-prompt-this-daemon": {
      en: "One prompt this daemon gives every session it starts, whatever the role: the create form shows it as the first prompt pack, ticked (it can be unticked per session). It is this daemon's configuration, kept in its own state directory; other daemons on this machine have their own. Empty means none. Agents can read and replace it with the MCP tool daemon_prompt; each save keeps the text it replaced. A change reaches sessions created after it.",
      ko: "이 데몬이 시작하는 모든 세션에 역할과 관계없이 전달하는 하나의 프롬프트입니다. 생성 폼에서는 첫 번째 prompt pack으로 체크된 상태로 표시됩니다(세션별로 체크를 해제할 수 있습니다). 이 데몬의 설정이며 데몬 자체의 상태 디렉터리에 보관됩니다. 이 머신의 다른 데몬은 각자의 값을 가집니다. 비어 있으면 프롬프트가 없습니다. 에이전트는 MCP 도구 daemon_prompt로 이 값을 읽고 교체할 수 있으며, 저장할 때마다 교체된 이전 텍스트가 보관됩니다. 변경 사항은 변경 이후에 생성된 세션에 적용됩니다.",
    },
    "settings.daemonPromptCard.reading-the-daemon-prompt": {
      en: "Reading the daemon prompt…",
      ko: "데몬 프롬프트를 읽는 중…",
    },
    "settings.faqCard.add-questions-that-every": {
      en: "Add questions that every briefing should answer from the session's current evidence.",
      ko: "모든 브리핑이 세션의 현재 근거로 답해야 하는 질문을 추가합니다.",
    },
    "settings.faqCard.no-faq-entries-registered": {
      en: "No FAQ entries registered.",
      ko: "등록된 FAQ 항목이 없습니다.",
    },
    "settings.fastshCell.install": {
      en: "Install",
      ko: "설치",
    },
    "settings.fastshCell.installed": {
      en: "installed",
      ko: "설치됨",
    },
    "settings.fastshCell.installed-notice": {
      en: "fastsh installed in {profile}. Restart sessions of this profile to pick up the MCP server and hook.",
      ko: "fastsh를 {profile}에 설치했습니다. MCP 서버와 hook을 적용하려면 이 프로필의 세션을 재시작하십시오.",
    },
    "settings.fastshCell.installing": {
      en: "Installing…",
      ko: "설치 중…",
    },
    "settings.fastshCell.not-installed": {
      en: "not installed",
      ko: "미설치",
    },
    "settings.fastshCell.uninstall": {
      en: "Uninstall",
      ko: "제거",
    },
    "settings.fastshCell.uninstalled-notice": {
      en: "fastsh removed from {profile}.",
      ko: "fastsh를 {profile}에서 제거했습니다.",
    },
    "settings.fastshCell.uninstalling": {
      en: "Uninstalling…",
      ko: "제거 중…",
    },
    "settings.ghCard.no-github-host-to": {
      en: "No GitHub host to sign in to: none of the registered repositories (nor the daemon's own directory) has a remote on one.",
      ko: "로그인할 GitHub 호스트가 없습니다. 등록된 저장소(및 데몬 자체 디렉터리) 중 GitHub 호스트에 remote를 둔 것이 없습니다.",
    },
    "settings.ghCard.nothing-to-run-yet": {
      en: "Nothing to run yet, but nothing to land to either: register a workspace whose repository has a GitHub remote.",
      ko: "아직 실행할 명령이 없지만 착지할 대상도 없습니다. GitHub remote가 있는 저장소의 워크스페이스를 등록하십시오.",
    },
    "settings.ghCard.what-a-worker-landing": {
      en: "What a worker landing through a pull request (improv-worker-remote) needs on this machine: gh on the daemon's PATH, a login on each GitHub host the registered repositories push to, and claunch.pr.remote naming which remote that is. Read-only — the commands below are yours to run.",
      ko: "pull request로 착지하는 워커(improv-worker-remote)가 이 머신에서 필요로 하는 항목입니다. 데몬의 PATH에 있는 gh, 등록된 저장소들이 push하는 각 GitHub 호스트의 로그인, 그리고 해당 remote를 지정하는 claunch.pr.remote가 필요합니다. 읽기 전용입니다 — 아래 명령은 사용자가 직접 실행합니다.",
    },
    "settings.installDetailCard.nothing-to-change-every": {
      en: "Nothing to change: every file is already what this command writes.",
      ko: "변경할 내용이 없습니다. 모든 파일이 이미 이 명령이 기록하는 내용과 같습니다.",
    },
    "settings.installPanel.preview-changes-before-installing": {
      en: "Preview changes before installing. Counts show files to create, update or delete. Changes apply to new sessions.",
      ko: "설치 전에 변경 사항을 미리 확인합니다. 숫자는 생성·갱신·삭제될 파일 수를 나타냅니다. 변경 사항은 새 세션에 적용됩니다.",
    },
    "settings.installPanel.reading-the-install-state": {
      en: "Reading the install state…",
      ko: "설치 상태를 읽는 중…",
    },
    "settings.keyHelp.chart.enter-space.what": {
      en: "open the session (rail) or select the row (#/chart)",
      ko: "세션 열기(rail) 또는 행 선택(#/chart)",
    },
    "settings.keyHelp.chart.enter-space.when": {
      en: "any row",
      ko: "모든 행",
    },
    "settings.keyHelp.page.escape.what": {
      en: "close the open dialog",
      ko: "열린 대화 상자 닫기",
    },
    "settings.keyHelp.page.escape.when": {
      en: "a spawn form or a confirmation is up",
      ko: "spawn 폼이나 확인 창이 떠 있을 때",
    },
    "settings.keyHelp.page.tab-shift-tab.what": {
      en: "move between rail cards",
      ko: "rail 카드 간 이동",
    },
    "settings.keyHelp.page.tab-shift-tab.when": {
      en: "the keyboard is on the rail — the ⌨ card chip says which row has it",
      ko: "키보드 포커스가 rail에 있을 때 — ⌨ 카드 칩이 포커스된 행을 표시",
    },
    "settings.keyHelp.rail.a.what": {
      en: "approve the run's waiting gate",
      ko: "런의 대기 중인 게이트 승인",
    },
    "settings.keyHelp.rail.a.when": {
      en: "a card whose cflow run is stopped on an approval; a run waiting on a choice needs a named option and is left alone",
      ko: "cflow 런이 승인 대기로 멈춘 카드; 선택지 대기 중인 런은 옵션 이름이 필요하므로 처리하지 않음",
    },
    "settings.keyHelp.rail.c.what": {
      en: "toggle card details",
      ko: "카드 상세 접기/펼치기",
    },
    "settings.keyHelp.rail.c.when": {
      en: "a card with Details available",
      ko: "Details가 있는 카드",
    },
    "settings.keyHelp.rail.e.what": {
      en: "archive the record",
      ko: "기록 보관(archive)",
    },
    "settings.keyHelp.rail.e.when": {
      en: "any session that is not already archived — a live one is ended by the same press, after a confirmation",
      ko: "아직 보관되지 않은 모든 세션 — 실행 중인 세션은 확인 후 같은 누름으로 종료",
    },
    "settings.keyHelp.rail.enter-space.what": {
      en: "open the session",
      ko: "세션 열기",
    },
    "settings.keyHelp.rail.enter-space.when": {
      en: "any card",
      ko: "모든 카드",
    },
    "settings.keyHelp.rail.f.what": {
      en: "pin or unpin the card",
      ko: "카드 고정 또는 고정 해제",
    },
    "settings.keyHelp.rail.f.when": {
      en: "any card, exited ones included — the reader may be waiting for one to come back",
      ko: "종료된 카드를 포함한 모든 카드 — 사용자가 그 카드의 복귀를 기다리는 경우가 있음",
    },
    "settings.keyHelp.rail.k.what": {
      en: "kill the session",
      ko: "세션 종료(kill)",
    },
    "settings.keyHelp.rail.k.when": {
      en: "a session that has not exited — the first press winds the board down, a second one stops it now; a paused one is filed as killed",
      ko: "종료되지 않은 세션 — 첫 번째 누름은 세션 정리 요청을 보내고, 두 번째 누름은 즉시 중지; 일시정지된 세션은 killed로 처리",
    },
    "settings.keyHelp.rail.p.what": {
      en: "pause the session",
      ko: "세션 일시정지",
    },
    "settings.keyHelp.rail.p.when": {
      en: "a session that has not exited — the record stays and resume brings it back",
      ko: "종료되지 않은 세션 — 기록은 유지되며 resume으로 복원",
    },
    "settings.keyHelp.rail.q.what": {
      en: "quick-fork the session",
      ko: "세션 빠른 포크",
    },
    "settings.keyHelp.rail.q.when": {
      en: "a live, held or paused Claude or Codex session with a conversation to copy — the copy opens, marked 'forked from here'",
      ko: "복사할 대화가 있는 실행 중·보류·일시정지 Claude 또는 Codex 세션 — 'forked from here' 표시가 붙은 사본이 열림",
    },
    "settings.keyHelpCard.rail-card-keys-act": {
      en: "Rail card keys act on the card the keyboard is on, which need not be the session on screen: focus a row with Tab or a click, then press. A key whose condition the card does not meet does nothing. Shortcuts are fixed and cannot be rebound.",
      ko: "레일 카드 단축키는 키보드 포커스가 있는 카드에 적용되며, 이 카드는 화면에 표시된 세션과 다를 수 있습니다. Tab 또는 클릭으로 행에 포커스를 둔 뒤 키를 누르십시오. 카드가 조건을 충족하지 않는 키는 동작하지 않습니다. 단축키는 고정되어 있으며 다시 지정할 수 없습니다.",
    },
    "settings.keySwitchSettingCard.range-0-10-1": {
      en: "Range 0-10. 1 (the default) means one switch per fault: if the second key also hits a limit, the session is paused instead of being restarted again.",
      ko: "범위 0-10. 1(기본값)은 오류당 한 번 전환을 뜻합니다. 두 번째 키도 한도에 도달하면 세션을 다시 재시작하지 않고 일시 정지합니다.",
    },
    "settings.keySwitchSettingCard.when-a-session-that": {
      en: "When a session that asked for it hits a usage limit, the daemon restarts it on another key of its profile's pool and types continue. The key is the usable one with the lowest usage, read across the 5-hour, weekly and monthly windows together; a key whose window is already spent is never chosen. This is how many switches one session may spend on the same fault — after that it is paused until the plan resets, which is the behaviour without this feature. Same setting as daemon.fault_key_switch_retries in ~/.claude-launcher/.claunch.yaml. 0 turns the switch off for every session; whether a session is switched at all is set per session (new-session form, spawn form, or the key modal).",
      ko: "이 기능을 요청한 세션이 사용량 한도에 도달하면, 데몬이 그 세션을 프로필 풀의 다른 키로 재시작하고 continue를 입력합니다. 선택되는 키는 사용 가능한 키 중 5시간·주간·월간 창을 함께 읽었을 때 사용량이 가장 낮은 키이며, 창이 이미 소진된 키는 선택되지 않습니다. 이 값은 한 세션이 같은 오류에 대해 사용할 수 있는 전환 횟수입니다. 그 횟수를 넘으면 플랜이 초기화될 때까지 일시 정지되며, 이는 이 기능이 없을 때의 동작과 같습니다. ~/.claude-launcher/.claunch.yaml의 daemon.fault_key_switch_retries와 같은 설정입니다. 0이면 모든 세션에서 전환을 끕니다. 세션을 전환할지 여부는 세션별로 설정합니다(new-session 폼, spawn 폼, 또는 key 모달).",
    },
    "settings.llmSettingsCard.no-profile-names-an": {
      en: "No profile names an OpenAI-compatible endpoint, so the list is empty — add providers.<provider>.endpoints.openai, or type an endpoint and key in above.",
      ko: "OpenAI 호환 엔드포인트를 지정한 프로필이 없어 목록이 비어 있습니다 — providers.<provider>.endpoints.openai를 추가하거나, 위에 엔드포인트와 키를 직접 입력하십시오.",
    },
    "settings.llmSettingsCard.presets-are-saved-backends": {
      en: "Presets are saved backends; the briefing call uses the one selected here. “custom” is the backend typed below, with no preset behind it. A preset is read-only until Edit opens it — Save writes it, Cancel puts back what is stored.",
      ko: "preset은 저장된 백엔드이며, 브리핑 호출은 여기서 선택된 preset을 사용합니다. “custom”은 아래에 입력한 백엔드이며 연결된 preset이 없습니다. preset은 Edit으로 열기 전까지 읽기 전용입니다 — Save는 저장하고, Cancel은 저장된 값으로 되돌립니다.",
    },
    "settings.llmSettingsCard.which-backend-writes-the": {
      en: "Which backend writes the session briefings (the ▸ card on a rail row). Save several backends as presets and switch between them by selecting one — the call follows that preset. Selecting “custom” uses no preset: the briefing calls the backend typed in below, which is also what a fresh install is. Inside a preset or in custom, pick a profile to reuse that profile's OpenAI-compatible endpoint, key and default model; the endpoint and key typed in are then dropped, since that backend does not use them. When that profile holds a pool of keys, the Profile key picker chooses which one the call authenticates with — with no pick, the key the profile's token file holds is used. Leave the profile empty to type them in.",
      ko: "세션 브리핑(레일 행의 ▸ 카드)을 작성할 백엔드를 지정합니다. 여러 백엔드를 preset으로 저장해 두고 하나를 선택하여 전환할 수 있으며, 호출은 선택된 preset을 사용합니다. “custom”을 선택하면 preset을 사용하지 않고 아래에 입력한 백엔드를 호출합니다. 새로 설치한 상태도 이와 같습니다. preset 안에서나 custom에서 프로필을 선택하면 그 프로필의 OpenAI 호환 엔드포인트, 키, 기본 모델을 재사용합니다. 이 경우 해당 백엔드는 입력한 엔드포인트와 키를 사용하지 않으므로 그 값은 버려집니다. 그 프로필에 키 풀이 있으면 Profile key 선택기로 호출 인증에 사용할 키를 고릅니다 — 선택하지 않으면 프로필의 토큰 파일에 있는 키가 사용됩니다. 직접 입력하려면 프로필을 비워 두십시오.",
    },
    "settings.loginLifetimeCard.expires": {
      en: "A login now ends {days} after it is made, and this browser shows that count on the login screen. Logins already made end once they are older than this value.",
      ko: "이제 로그인은 만든 뒤 {days}이 지나면 끝나고, 이 브라우저의 로그인 화면에 그 기간이 표시됩니다. 이미 만든 로그인도 이 값보다 오래되면 끝납니다.",
    },
    "settings.loginLifetimeCard.how-long-a-token": {
      en: "How long a token login to this dashboard lasts. The daemon puts the same lifetime on the login cookie and checks it on every request, so a daemon that stays up for weeks stops honouring a login it handed out weeks ago. A login never survives a daemon restart (logins live in its memory), whatever this says. Same setting as daemon.web_login_lifetime_days in ~/.claude-launcher/.claunch.yaml; a saved value applies from the next login, no restart needed. The lifetime is measured again on every request, so lowering it also ends logins already handed out once their age passes the new value.",
      ko: "이 대시보드에 대한 토큰 로그인의 유지 기간입니다. 데몬은 로그인 쿠키에 같은 유효 기간을 설정하고 요청마다 이를 검사하므로, 몇 주 동안 실행 중인 데몬은 몇 주 전에 발급한 로그인을 더 이상 인정하지 않습니다. 이 값과 관계없이 로그인은 데몬 재기동 후에는 유지되지 않습니다(로그인은 데몬 메모리에 보관됩니다). ~/.claude-launcher/.claunch.yaml의 daemon.web_login_lifetime_days와 같은 설정이며, 저장한 값은 다음 로그인부터 적용되고 재기동이 필요 없습니다. 유효 기간은 요청마다 다시 계산되므로, 값을 낮추면 이미 발급된 로그인도 경과 시간이 새 값을 넘는 시점에 종료됩니다.",
    },
    "settings.loginLifetimeCard.never": {
      en: "Logins do not expire. This is the behaviour the daemon always had: the cookie lives as long as the browser session, and a daemon restart ends every login. Pick a period to make the browser ask for the token again after it.",
      ko: "로그인이 만료되지 않습니다. 데몬의 기존 동작과 같습니다: 쿠키는 브라우저 세션 동안 유지되고, 데몬을 재기동하면 모든 로그인이 끝납니다. 기간을 고르면 그 기간이 지난 뒤 브라우저가 토큰을 다시 요구합니다.",
    },
    "settings.loopLagSettingCard.the-daemon-writes-an": {
      en: "The daemon writes an \"event loop stalled\" line to daemon.log when its event loop runs at least this many seconds late; 0 turns the log off. With the stall sampler on, it also reads the loop thread's stack during a stall and logs the most frequent stacks (\"event loop stall stacks\") when the stall ends. Same settings as daemon.loop_lag_log_s and daemon.loop_lag_sample; read when the daemon starts.",
      ko: "데몬의 event loop가 이 초 수 이상 지연되면 데몬이 daemon.log에 \"event loop stalled\" 줄을 기록합니다. 0이면 이 로그를 끕니다. stall sampler를 켜면 stall 동안 loop 스레드의 스택도 읽고, stall이 끝날 때 가장 빈번한 스택(\"event loop stall stacks\")을 기록합니다. daemon.loop_lag_log_s와 daemon.loop_lag_sample와 같은 설정이며, 데몬이 시작될 때 읽힙니다.",
    },
    "settings.loopLagSettingCard.the-sampler-runs-only": {
      en: "The sampler runs only while the stall log is on (threshold above 0).",
      ko: "sampler는 stall 로그가 켜져 있을 때(임곗값이 0보다 클 때)만 실행됩니다.",
    },
    "settings.slowRequestSettingCard.the-daemon-writes-one": {
      en: "The daemon writes one \"slow request\" line to daemon.log for each HTTP request that took longer than this many seconds; 0 turns the log off. The line names the method, the path with the query's key names only (never a value, a header or a token), the status, the time the request started, its duration, how much of it ran in a thread pool or waited for one, and whether a shared read served it. WebSockets, streams and long-polls are not measured. Same setting as daemon.slow_request_log_s; a saved value applies to the running daemon at once.",
      ko: "HTTP 요청 처리 시간이 이 초 수를 넘으면 데몬이 daemon.log에 \"slow request\" 줄을 한 줄 기록합니다. 0이면 이 로그를 끕니다. 줄에는 메서드, 경로(쿼리는 키 이름만 남기고 값·헤더·토큰은 기록하지 않음), 상태 코드, 요청 시작 시각, 소요 시간, 그중 스레드 풀에서 실행되거나 풀을 기다린 시간, 공유 읽기 캐시 응답 여부가 들어갑니다. WebSocket, 스트림, long-poll은 측정하지 않습니다. daemon.slow_request_log_s와 같은 설정이며, 저장한 값은 실행 중인 데몬에 바로 적용됩니다.",
    },
    "settings.megaThreadCard.a-mega-thread-is": {
      en: "A mega thread is one input box over several (session, thread) pairs. For each message Jev is asked whether it is for that thread (mine / not_mine); a single member above the threshold takes it alone, two or more go to the user to pick. Each member costs one Jev call.",
      ko: "mega thread는 여러 (세션, 스레드) 쌍을 하나의 입력 상자로 묶은 것입니다. 메시지마다 Jev에게 그 메시지가 해당 스레드에 대한 것인지(mine / not_mine) 묻습니다. 임계값을 넘는 멤버가 하나이면 그 멤버가 메시지를 단독으로 받고, 둘 이상이면 사용자가 선택합니다. 멤버마다 Jev 호출이 한 번씩 발생합니다.",
    },
    "settings.megaThreadCard.no-key": {
      en: "No Jev key: mega thread routing is refused until one is saved in the QA nudges card above.",
      ko: "Jev 키 없음: 위의 QA nudges 카드에 키를 저장할 때까지 mega thread 라우팅을 거절합니다.",
    },
    "settings.meshDeliveryStrategiesEditor.by-role": {
      en: "per-role tables (delivery.by_role) override these rows for: {roles} — edit them with claunch mesh policy {mesh} --set delivery.by_role.<role>.<type>.mode=…",
      ko: "다음 역할에는 역할별 표(delivery.by_role)가 이 행들보다 우선합니다: {roles} — claunch mesh policy {mesh} --set delivery.by_role.<role>.<type>.mode=…로 편집합니다.",
    },
    "settings.meshDeliveryStrategiesEditor.no-recorded-change": {
      en: "no recorded change",
      ko: "기록된 변경 없음",
    },
    "settings.meshDeliveryStrategiesEditor.no-recorded-delivery-policy": {
      en: "No recorded delivery policy change on this mesh — nothing to revert.",
      ko: "이 메시에는 기록된 전달 정책 변경이 없으므로 되돌릴 항목이 없습니다.",
    },
    "settings.meshDeliveryStrategiesEditor.revert-confirm": {
      en: "Revert puts back the mesh's delivery and reply blocks as they were before the last recorded change — {at} by {by}. That change may not be one made here:",
      ko: "Revert는 메시의 delivery·reply 블록을 마지막으로 기록된 변경({at}, {by}) 이전 상태로 되돌립니다. 그 변경은 이 화면에서 한 것이 아닐 수 있습니다:",
    },
    "settings.meshDeliveryStrategiesEditor.scope": {
      en: "How each message type reaches a member's terminal on mesh {mesh}. These values belong to this mesh only and apply from the next delivery without a daemon restart. Same table as claunch mesh policy {mesh} --set delivery.strategies.<type>.mode=…",
      ko: "메시 {mesh}에서 메시지 종류마다 멤버 터미널에 전달되는 방식입니다. 이 값은 이 메시에만 적용되고, 데몬 재기동 없이 다음 전달부터 적용됩니다. claunch mesh policy {mesh} --set delivery.strategies.<type>.mode=…와 같은 표입니다.",
    },
    "settings.meshStrategy.effect.default-row": {
      en: "uses the default row",
      ko: "기본 행을 사용",
    },
    "settings.meshStrategy.effect.forced": {
      en: "always typed in at once: a delayed question holds up whoever asked it",
      ko: "항상 즉시 입력: 질문이 지연되면 질문한 쪽이 대기하게 됨",
    },
    "settings.meshStrategy.effect.immediate": {
      en: "typed into the recipient's terminal as it arrives",
      ko: "도착하는 즉시 수신자의 터미널에 입력",
    },
    "settings.meshStrategy.effect.observe": {
      en: "typed in at once; the delivery log records what {as} would have done",
      ko: "즉시 입력; 전달 로그에 {as}였다면 어떻게 처리했을지를 기록",
    },
    "settings.meshStrategy.effect.receipt": {
      en: "acknowledgements are recorded by the daemon instead of typed in",
      ko: "확인 응답을 입력하지 않고 데몬이 기록",
    },
    "settings.meshStrategy.effect.receipt-fallback": {
      en: "not carried out for this type: typed in at once, recorded as fallback",
      ko: "이 유형에는 적용되지 않음: 즉시 입력하고 fallback으로 기록",
    },
    "settings.meshStrategy.effect.unsupported": {
      en: "{mode} is not carried out on the mesh: typed in at once, recorded as fallback",
      ko: "{mode}는 메시에서 적용되지 않음: 즉시 입력하고 fallback으로 기록",
    },
    "settings.meshStrategy.effect.window": {
      en: "held per recipient until the oldest message has waited window_secs, then typed in as one block",
      ko: "가장 오래된 메시지가 window_secs만큼 대기할 때까지 수신자별로 보류한 뒤 한 블록으로 입력",
    },
    "settings.meshStrategy.type.ack": {
      en: "an acknowledgement",
      ko: "확인 응답",
    },
    "settings.meshStrategy.type.ask": {
      en: "a question — whoever asked waits on it",
      ko: "질문 — 질문한 쪽이 응답을 대기",
    },
    "settings.meshStrategy.type.decide": {
      en: "a decision request recorded elsewhere",
      ko: "다른 곳에 기록되는 결정 요청",
    },
    "settings.meshStrategy.type.default": {
      en: "every type that has no row of its own",
      ko: "자체 행이 없는 모든 유형",
    },
    "settings.meshStrategy.type.fyi": {
      en: "information, no reply owed",
      ko: "정보 전달, 응답 불필요",
    },
    "settings.meshStrategy.type.nudge": {
      en: "a chaser about an earlier request",
      ko: "이전 요청에 대한 재촉",
    },
    "settings.meshStrategy.type.ping": {
      en: "a liveness check",
      ko: "생존 확인",
    },
    "settings.meshStrategy.type.say": {
      en: "a message that expects a reply",
      ko: "응답을 기대하는 메시지",
    },
    "settings.meshStrategySettingsCard.no-mesh-on-this": {
      en: "No mesh on this daemon.",
      ko: "이 데몬에 메시가 없습니다.",
    },
    "settings.meshStrategySettingsCard.per-mesh-how-each": {
      en: "Per mesh: how each message type is delivered. The same table the mesh page's Delivery policy section edits; a save on either page is read back by the other.",
      ko: "메시별 설정: 메시지 유형마다 전달 방식을 정합니다. 메시 페이지의 Delivery policy 섹션이 편집하는 것과 같은 표이며, 어느 페이지에서 저장해도 다른 페이지에 반영됩니다.",
    },
    "settings.modelChoicesCard.an-empty-list-keeps": {
      en: "An empty list keeps only the harness default option.",
      ko: "목록이 비어 있으면 하네스 기본값 옵션만 남습니다.",
    },
    "settings.modelChoicesCard.edit-the-model-choices": {
      en: "Edit the model choices for each harness. One choice = model-id per line. Use the same value on both sides when no alias is needed. Changes apply to new sessions; running sessions keep their current model.",
      ko: "하네스별 모델 선택지를 편집합니다. 한 줄에 하나씩 선택지 = model-id 형식으로 적습니다. 별칭이 필요 없으면 양쪽에 같은 값을 적습니다. 변경 사항은 새 세션에 적용되며, 실행 중인 세션은 현재 모델을 유지합니다.",
    },
    "settings.modelChoicesCard.model-choices-are-unavailable": {
      en: "Model choices are unavailable. Reload to try again.",
      ko: "모델 선택지를 사용할 수 없습니다. 다시 시도하려면 새로고침하십시오.",
    },
    "settings.modelPricesCard.per-1m-token-rates": {
      en: "Per-1M-token rates by provider and model id (the id the transcript records — the one in the gauge line's tooltip). A session is priced under the provider its profile resolves to (Settings → Providers; a borrowing session under its lender's), and a model with no row there takes the \"*\" provider's row. Where a row applies, the session card under the context gauge and the detail panel's last-request row estimate the cost of the latest request from these rates. A rate left empty counts as 0, except cache write, which is optional: left empty it takes the read rate. Emptying every rate drops the row.",
      ko: "프로바이더와 모델 id별 100만 토큰당 요금입니다(id는 트랜스크립트에 기록된 값으로, 게이지 줄의 툴팁에 표시되는 값입니다). 세션의 요금은 그 프로필이 해석되는 프로바이더 기준으로 계산되며(Settings → Providers, 차용 세션은 대여한 쪽 기준), 해당 프로바이더에 행이 없는 모델은 \"*\" 프로바이더의 행을 사용합니다. 적용되는 행이 있으면 컨텍스트 게이지 아래의 세션 카드와 상세 패널의 마지막 요청 행이 이 요금으로 최근 요청의 비용을 추정합니다. 비워 둔 요금은 0으로 계산됩니다. 단, cache write는 선택 항목이며 비워 두면 read 요금을 사용합니다. 모든 요금을 비우면 해당 행이 삭제됩니다.",
    },
    "settings.modelTierSection.no-models": {
      en: "The server listed no models for profile {profile} with harness {harness}: the entry runs the harness default model.",
      ko: "서버가 프로필 {profile}, harness {harness}에 대한 모델을 하나도 내놓지 않았습니다: 이 항목은 harness 기본 모델로 실행됩니다.",
    },
    "settings.modelTiersCard.intro": {
      en: "Named routing slots of ordered entries. The marked entry is what the tier resolves to; an empty harness or model takes the profile default. Edits save immediately.",
      ko: "순서가 있는 항목들로 이루어진 이름 붙은 라우팅 슬롯입니다. 표시된 항목이 그 tier가 해석되는 값입니다. harness나 model이 비어 있으면 프로필 기본값을 사용합니다. 편집 내용은 즉시 저장됩니다.",
    },
    "settings.modelTiersCard.no-tiers-defined": {
      en: "No tiers defined.",
      ko: "정의된 tier가 없습니다.",
    },
    "settings.modelTiersCard.source": {
      en: "Stored as the model_tiers: block of ~/.claude-launcher/.claunch.yaml.",
      ko: "~/.claude-launcher/.claunch.yaml의 model_tiers: 블록에 저장됩니다.",
    },
    "settings.modelTiersYamlPanel.paste-a-model-tiers": {
      en: "Paste a model_tiers block. It replaces every tier and is checked like an edit.",
      ko: "model_tiers 블록을 붙여 넣으십시오. 모든 tier를 대체하며, 편집과 같은 방식으로 검사됩니다.",
    },
    "settings.noticeDelivery.attach-max-delay-note": {
      en: "An attach notice waits for the session's next delivery at most this long, then goes in as a block of its own. A row's max_delay overrides it for that kind.",
      ko: "attach 알림은 세션의 다음 전달을 최대 이 시간까지 기다리고, 그 뒤에는 단독 블록으로 입력됩니다. 행의 max_delay가 있으면 그 종류에는 그 값을 씁니다.",
    },
    "settings.noticeDelivery.conflict": {
      en: "Not saved: the block changed after this screen read it (the CLI or another window wrote it). The current values were read again. Your unsaved changes are kept; check them against the new values and save again.",
      ko: "저장하지 않았습니다. 이 화면이 값을 읽은 뒤 블록이 바뀌었습니다(CLI 또는 다른 창에서 저장함). 현재 값을 다시 읽었습니다. 저장하지 않은 변경은 남아 있으니 새 값과 비교한 뒤 다시 저장하세요.",
    },
    "settings.noticeDelivery.enabled-note": {
      en: "Off: every notice is typed in at once, whatever the rows say.",
      ko: "끄면 행 설정과 관계없이 모든 알림을 즉시 입력합니다.",
    },
    "settings.noticeDelivery.intro": {
      en: "daemon.notice_delivery: how each kind of daemon notice (reminders, cflow events, timers) is typed into a session. The same block `claunch daemon notice-delivery` edits. A save sends only the rows this screen changed; a row set from the CLI and not touched here stays as it is.",
      ko: "daemon.notice_delivery: 데몬 알림(리마인더, cflow 이벤트, 타이머 등)을 종류별로 어떻게 세션에 입력할지 정합니다. `claunch daemon notice-delivery`가 편집하는 것과 같은 블록입니다. 저장할 때는 이 화면에서 바꾼 행만 보내며, CLI로 설정하고 이 화면에서 건드리지 않은 행은 그대로 남습니다.",
    },
    "settings.noticeDelivery.kind.cflow2_landing_routed": {
      en: "a landing request was routed",
      ko: "착지 요청이 전달됨",
    },
    "settings.noticeDelivery.kind.cflow2_next_round": {
      en: "the run started its next round",
      ko: "런이 다음 회차를 시작함",
    },
    "settings.noticeDelivery.kind.cflow2_reminder": {
      en: "the cflow v2 run reminder",
      ko: "cflow v2 런 리마인더",
    },
    "settings.noticeDelivery.kind.cflow2_renudge": {
      en: "the re-nudge when a cflow v2 run waits on its driver",
      ko: "cflow v2 런이 구동 세션을 기다릴 때의 재촉",
    },
    "settings.noticeDelivery.kind.cflow2_restart": {
      en: "the cflow v2 restart notice",
      ko: "cflow v2 재기동 알림",
    },
    "settings.noticeDelivery.kind.cflow2_restart_result": {
      en: "the result of a cflow v2 restart step",
      ko: "cflow v2 재기동 스텝의 결과",
    },
    "settings.noticeDelivery.kind.cflow2_session_ended": {
      en: "a session of the run ended",
      ko: "런의 세션이 종료됨",
    },
    "settings.noticeDelivery.kind.cflow_reminder": {
      en: "the cflow v1 run reminder",
      ko: "cflow v1 런 리마인더",
    },
    "settings.noticeDelivery.kind.cflow_run_event": {
      en: "a cflow v1 run event",
      ko: "cflow v1 런 이벤트",
    },
    "settings.noticeDelivery.kind.cflow_signal": {
      en: "a cflow signal",
      ko: "cflow 신호",
    },
    "settings.noticeDelivery.kind.cflow_stall_ping": {
      en: "the stall ping of a cflow v1 run",
      ko: "cflow v1 런의 정체 확인",
    },
    "settings.noticeDelivery.kind.cflow_timer": {
      en: "a cflow timer fired",
      ko: "cflow 타이머 만료",
    },
    "settings.noticeDelivery.kind.cflow_watch": {
      en: "a watched run moved (runs subscriptions)",
      ko: "구독한 런의 진행(runs 구독)",
    },
    "settings.noticeDelivery.kind.daemon_restart": {
      en: "the notice that the daemon restarted",
      ko: "데몬 재기동 알림",
    },
    "settings.noticeDelivery.kind.default": {
      en: "every kind that has no row of its own",
      ko: "자기 행이 없는 모든 종류",
    },
    "settings.noticeDelivery.kind.loops": {
      en: "what the session was waiting on (loops)",
      ko: "세션이 기다리던 항목(loops)",
    },
    "settings.noticeDelivery.kind.mesh_policy_nudge": {
      en: "the mesh policy's automated nudge",
      ko: "메시 정책의 자동 재촉",
    },
    "settings.noticeDelivery.kind.parent_gate": {
      en: "a child's run waiting on this session as its parent",
      ko: "자식 런이 부모인 이 세션을 기다림",
    },
    "settings.noticeDelivery.kind.session_reminder": {
      en: "the periodic session reminder (role, packs, context ids)",
      ko: "주기적인 세션 리마인더(역할, 프롬프트 팩, 컨텍스트 id)",
    },
    "settings.noticeDelivery.kind.session_resume": {
      en: "the resume block typed in after a session restarts",
      ko: "세션 재시작 뒤 입력되는 재개 블록",
    },
    "settings.noticeDelivery.kind.timer": {
      en: "a scheduled message the session set for itself",
      ko: "세션이 스스로 예약한 메시지",
    },
    "settings.noticeDelivery.kind.window_release": {
      en: "the reminder to release the test window",
      ko: "테스트 창 반납 리마인더",
    },
    "settings.deliveryPreset.title": {
      en: "Preset",
      ko: "프리셋",
    },
    "settings.deliveryPreset.name.performance": {
      en: "performance (default)",
      ko: "performance (기본)",
    },
    "settings.deliveryPreset.name.eco": {
      en: "eco",
      ko: "eco",
    },
    "settings.deliveryPreset.name.custom": {
      en: "custom",
      ko: "사용자 지정",
    },
    "settings.deliveryPreset.note": {
      en: "A preset replaces the whole table with fixed values. The rows it changes are shown before anything is written; the change is recorded in the history, and Revert undoes it. Applies without a restart.",
      ko: "프리셋은 표 전체를 고정값으로 바꿉니다. 쓰기 전에 바뀌는 항목을 먼저 보여 주고, 변경은 이력에 남으며 Revert로 되돌릴 수 있습니다. 재기동 없이 적용됩니다.",
    },
    "settings.deliveryPreset.confirm": {
      en: "Applying {name} changes {n} row(s):",
      ko: "{name}을(를) 적용하면 {n}개 항목이 바뀝니다:",
    },
    "settings.deliveryPreset.same": {
      en: "The current values already equal {name}. Nothing to change.",
      ko: "현재 값이 이미 {name}과(와) 같습니다. 바꿀 것이 없습니다.",
    },
    "settings.deliveryPreset.apply": {
      en: "Apply {name}",
      ko: "{name} 적용",
    },
    "settings.deliveryPreset.applied": {
      en: "Applied {name}. Applies to the next delivery; no restart.",
      ko: "{name}을(를) 적용했습니다. 다음 전달부터 적용되며 재기동은 필요 없습니다.",
    },
    "settings.deliveryPreset.conflict": {
      en: "Not applied: the delivery block changed after this screen read it (the CLI or another window wrote it). The current values were read again; press the preset again to apply it to them.",
      ko: "적용하지 않았습니다. 이 화면이 값을 읽은 뒤 delivery 블록이 바뀌었습니다(CLI 또는 다른 창에서 저장함). 현재 값을 다시 읽었습니다. 그 값에 적용하려면 프리셋을 다시 누르세요.",
    },
    "settings.deliveryPreset.unsaved": {
      en: "Save or discard the unsaved changes before applying a preset.",
      ko: "프리셋을 적용하기 전에 저장하지 않은 변경을 저장하거나 버리세요.",
    },
    "settings.noticeDelivery.live": {
      en: "applies without a restart",
      ko: "재기동 없이 적용",
    },
    "settings.noticeDelivery.no-history": {
      en: "No recorded notice_delivery change.",
      ko: "기록된 notice_delivery 변경이 없습니다.",
    },
    "settings.noticeDelivery.not-applied": {
      en: "{mode} is not carried out for this kind yet: it is still typed in at once and recorded as fallback.",
      ko: "이 종류에는 {mode}가 아직 적용되지 않습니다. 즉시 입력되며 기록에는 fallback으로 남습니다.",
    },
    "settings.noticeDelivery.old-daemon": {
      en: "This daemon has no notice_delivery endpoint; ask the operator to restart the daemon to pick up this version.",
      ko: "이 데몬에는 notice_delivery 엔드포인트가 없습니다. 이 버전을 적용하려면 운영자에게 데몬 재기동을 요청하세요.",
    },
    "settings.noticeDelivery.reverted": {
      en: "Reverted and read back. Applies from the next notice; no restart.",
      ko: "직전 변경을 되돌린 뒤 다시 읽었습니다. 다음 알림부터 적용되며 재기동은 필요 없습니다.",
    },
    "settings.noticeDelivery.saved": {
      en: "Saved and read back. Applies from the next notice; no restart.",
      ko: "저장한 뒤 다시 읽었습니다. 다음 알림부터 적용되며 재기동은 필요 없습니다.",
    },
    "settings.noticeDelivery.unreadable": {
      en: "The config file's block does not parse ({error}); the daemon delivers every notice immediately until it is replaced. A save here replaces it.",
      ko: "설정 파일의 블록을 해석할 수 없습니다({error}). 블록을 바꿀 때까지 데몬은 모든 알림을 즉시 입력합니다. 이 화면에서 저장하면 블록을 새 값으로 바꿉니다.",
    },
    "settings.permissionRulesCard.declared-shared": {
      en: "Declared shared -- {line} · a declaration reaches a profile through 'claunch apply', the guard through 'claunch install', and a profile can hold either without the other.",
      ko: "공유 선언 -- {line} · 선언은 'claunch apply'로, 가드는 'claunch install'로 프로필에 반영됩니다. 프로필은 둘 중 하나만 가질 수 있습니다.",
    },
    "settings.permissionRulesCard.gate-guard": {
      en: "The gate guard takes the cflow approve/select/goto/abort commands off the agent's shell and allows the claunch MCP server in the same file, so auto mode does not read the second as a way around the first. claunch install plants both: {allow} allow rule(s), {deny} deny rule(s).",
      ko: "게이트 가드는 에이전트 셸에서 cflow approve/select/goto/abort 명령을 막고, 같은 파일에서 claunch MCP 서버를 허용합니다. 그래서 auto 모드가 MCP 허용을 명령 차단의 우회 경로로 판정하지 않습니다. claunch install이 둘 다 설치합니다: allow 규칙 {allow}개, deny 규칙 {deny}개.",
    },
    "settings.permissionRulesCard.no-claude-code-profile": {
      en: "No Claude Code profile yet, so there is no settings.json for these rules to live in.",
      ko: "아직 Claude Code 프로필이 없으므로 이 규칙들을 저장할 settings.json이 없습니다.",
    },
    "settings.piTuiModeEditor.applies-to-new-sessions": {
      en: "Applies to new sessions; running sessions keep their mode.",
      ko: "새 세션에 적용됩니다. 실행 중인 세션은 현재 모드를 유지합니다.",
    },
    "settings.plannerTokenCard.the-gds6-machine-token": {
      en: "The gds6 machine token this daemon's sessions and workflows send to the planner server (Authorization: Bearer). Kept in this daemon's own directory, readable by its owner only. CLAUNCH_PLANNER_TOKEN, then CLAUNCH_PLANNER_TOKEN_FILE, win over the stored value when set. Only a masked form is ever shown.",
      ko: "이 데몬의 세션과 워크플로가 planner 서버로 보내는 gds6 머신 토큰입니다(Authorization: Bearer). 이 데몬의 자체 디렉터리에 보관되며 소유자만 읽을 수 있습니다. CLAUNCH_PLANNER_TOKEN, 그다음 CLAUNCH_PLANNER_TOKEN_FILE이 설정되어 있으면 저장된 값보다 우선합니다. 화면에는 마스킹된 형태만 표시됩니다.",
    },
    "settings.profileModeCard.apply-saves-the-shared": {
      en: "Apply saves the shared default and updates existing Claude Code profiles that use it. New profiles use this default too. Profile overrides below are preserved. Running sessions are not restarted.",
      ko: "Apply는 공유 기본값을 저장하고, 그 값을 사용하는 기존 Claude Code 프로필을 갱신합니다. 새 프로필도 이 기본값을 사용합니다. 아래의 프로필별 재정의는 유지됩니다. 실행 중인 세션은 재시작되지 않습니다.",
    },
    "settings.profileModeCard.no-claude-code-profile": {
      en: "No Claude Code profile yet, so there is no settings.json for this key to live in.",
      ko: "아직 Claude Code 프로필이 없으므로 이 키를 저장할 settings.json이 없습니다.",
    },
    "settings.profilesPanel.a-profile-is-one": {
      en: "A profile is one storage root — its own CLAUDE_CONFIG_DIR, its own token, its own settings.json. A session is launched on one, and the profile is what decides its harness, provider and settings.",
      ko: "프로필은 하나의 저장소 루트입니다 — 자체 CLAUDE_CONFIG_DIR, 자체 토큰, 자체 settings.json을 가집니다. 세션은 하나의 프로필 위에서 실행되며, 그 세션의 하네스·프로바이더·설정은 프로필이 정합니다.",
    },
    "settings.profilesPanel.apply-to-profile-saves": {
      en: "Apply to profile saves and writes only that profile's mode. Use shared default removes its override. Launch a new session to use the saved mode. This page does not restart sessions or send a mode-change command to running sessions.",
      ko: "Apply to profile은 해당 프로필의 모드만 저장하고 기록합니다. Use shared default는 그 프로필의 재정의를 제거합니다. 저장된 모드를 사용하려면 새 세션을 실행하십시오. 이 페이지는 세션을 재시작하지 않으며, 실행 중인 세션에 모드 변경 명령을 보내지 않습니다.",
    },
    "settings.profilesPanel.no-profiles-yet-create": {
      en: "No profiles yet. Create one with 'claunch create <name>' — a session needs one to run on.",
      ko: "아직 프로필이 없습니다. 'claunch create <name>'으로 하나를 만드십시오 — 세션을 실행하려면 프로필이 필요합니다.",
    },
    "settings.promptPackSettings.a-session-whose-role": {
      en: "A session whose role or one of whose subroles is listed here gets these packs whether ticked or not; the create form shows them locked on. A workspace that installed one gives its own copy; one that did not gets the copy claunch ships. The packaged roles keep a short stance and put their working rules in a role-<name> pack listed here.",
      ko: "역할 또는 하위 역할 중 하나가 여기에 나열된 세션은 체크 여부와 관계없이 이 pack들을 받습니다. 생성 폼에서는 이 pack들이 켜진 상태로 잠겨 표시됩니다. pack을 설치한 워크스페이스는 자체 사본을 제공하고, 설치하지 않은 워크스페이스는 claunch가 배포하는 사본을 받습니다. 패키지에 포함된 역할은 짧은 기본 지침만 두고, 작업 규칙은 여기에 나열된 role-<name> pack에 둡니다.",
    },
    "settings.promptPackSettings.default-packs": {
      en: "Packs New session and Spawn child tick every time they open. Unticking one in the form leaves it out of that one session only; take it off this list to stop ticking it. Each session gets its workspace's copy, or the copy claunch ships when the workspace has not installed it (the form says which). A pack states its own answer in its header; the shipped packs that say yes are: {shipped}. A tick you change here becomes an override for that one pack; a pack you leave as it is keeps following its header, and a workspace copy's header wins over this setting for its own workspace.",
      ko: "New session과 Spawn child 폼은 열릴 때마다 여기 있는 팩을 체크합니다. 폼에서 체크를 해제하면 그 세션 하나에서만 빠집니다. 계속 체크하지 않으려면 이 목록에서 빼십시오. 각 세션은 워크스페이스에 설치된 사본을 받고, 워크스페이스에 설치되지 않았으면 claunch가 배포하는 사본을 받습니다(폼에 어느 쪽인지 표시됩니다). 팩은 헤더에 기본 체크 여부를 적습니다. 배포 팩 가운데 기본 체크인 팩: {shipped}. 여기서 바꾼 체크는 그 팩 하나에 대한 override가 됩니다. 바꾸지 않은 팩은 계속 헤더를 따르고, 워크스페이스 사본의 헤더는 그 워크스페이스에서 이 설정보다 우선합니다.",
    },
    "settings.promptPackSettings.on-demand": {
      en: "Not listed here or below: {packs} — sent on demand to a running session, never in an opening.",
      ko: "여기와 아래 목록에 없는 팩: {packs} — 실행 중인 세션에 요청이 있을 때 보내며, 오프닝에는 넣지 않습니다.",
    },
    "settings.promptPackSettings.remove-states-that-the": {
      en: "Remove states that the role requires no pack; the row stays and shows nothing ticked. A role with no override row keeps the package's packs — including a role the package adds later.",
      ko: "Remove는 해당 역할에 필요한 pack이 없다고 지정합니다. 행은 남고 체크된 항목 없이 표시됩니다. 재정의 행이 없는 역할은 패키지의 pack을 유지합니다 — 패키지에 나중에 추가되는 역할도 마찬가지입니다.",
    },
    "settings.promptPacksCard.install-guidance-for-each": {
      en: "Install guidance for each workspace, then choose packs when creating a session. Install all adds missing packs and updates older copies. Edited and local packs are kept.",
      ko: "워크스페이스마다 지침을 설치한 뒤, 세션을 생성할 때 pack을 선택합니다. Install all은 없는 pack을 추가하고 오래된 사본을 갱신합니다. 편집된 pack과 로컬 pack은 유지됩니다.",
    },
    "settings.promptPacksCard.no-workspace-is-registered": {
      en: "No workspace is registered yet. Add one under Settings ▸ Workspaces first.",
      ko: "등록된 워크스페이스가 아직 없습니다. 먼저 Settings ▸ Workspaces에서 하나를 추가하십시오.",
    },
    "settings.promptPacksCard.reading-the-prompt-packs": {
      en: "Reading the prompt packs…",
      ko: "prompt pack을 읽는 중…",
    },
    "settings.promptPresetCard.create-messages-that-can": {
      en: "Create messages that can be inserted into the selected session's footer input.",
      ko: "선택한 세션의 하단 입력란에 삽입할 수 있는 메시지를 만듭니다.",
    },
    "settings.promptPresetCard.no-prompt-presets-registered": {
      en: "No prompt presets registered.",
      ko: "등록된 prompt preset이 없습니다.",
    },
    "settings.prompterSettingsCard.base-url-of-a": {
      en: "Base URL of a prompter server. Its prompt snippets are listed under the footer's prompt presets. Leave blank to turn it off; an unreachable server shows nothing.",
      ko: "prompter 서버의 기본 URL입니다. 서버의 프롬프트 스니펫은 하단의 prompt preset 아래에 나열됩니다. 비워 두면 꺼집니다. 서버에 연결할 수 없으면 아무것도 표시되지 않습니다.",
    },
    "settings.prompterSettingsCard.not-in-use": {
      en: "Not in use.",
      ko: "사용하지 않음.",
    },
    "settings.providerAffinityCard.for-backends-whose-prompt": {
      en: "For backends whose prompt cache lives on a single replica (Fireworks serverless is the case this exists for): send each session's name as the x-session-affinity header so its requests keep reaching the replica that holds its cache. Applies per provider, live — running sessions and shims pick a change up without a daemon restart. Same key as providers.<name>.session_affinity in ~/.claude-launcher/.claunch.yaml.",
      ko: "prompt cache가 단일 레플리카에 있는 백엔드용입니다(이 설정은 Fireworks serverless를 위해 만들어졌습니다): 각 세션의 이름을 x-session-affinity 헤더로 보내 그 세션의 요청이 캐시를 가진 레플리카로 계속 전달되도록 합니다. provider별로 즉시 적용되며, 실행 중인 세션과 shim은 데몬 재기동 없이 변경을 반영합니다. ~/.claude-launcher/.claunch.yaml의 providers.<name>.session_affinity와 같은 키입니다.",
    },
    "settings.providerAffinityCard.no-providers-configured": {
      en: "no providers configured",
      ko: "설정된 provider가 없습니다",
    },
    "settings.providerAffinityCard.no-shim": {
      en: "not fronted by a routing/metering shim — the flag has no effect",
      ko: "라우팅/미터링 shim을 거치지 않으므로 이 플래그는 효과가 없습니다",
    },
    "settings.providerAffinityCard.prompt-cache-ttl-is": {
      en: "Prompt cache TTL is the claude harness's own setting, per provider: it defaults to 1h on a Claude subscription and 5m on an API key, and CLAUDE_CODE_PROMPT_CACHE_TTL (or the harness's promptCacheTtl setting) overrides it. claunch sets neither; each row shows the value sessions inherit from the launcher's environment, otherwise the automatic value. A profile's own env or the harness's settings file can still differ.",
      ko: "Prompt cache TTL은 claude 하네스 자체의 provider별 설정입니다: Claude 구독에서는 기본값이 1h, API 키에서는 5m이며, CLAUDE_CODE_PROMPT_CACHE_TTL(또는 하네스의 promptCacheTtl 설정)이 이를 덮어씁니다. claunch는 둘 다 설정하지 않습니다. 각 행은 세션이 launcher의 환경에서 상속하는 값을 표시하고, 없으면 자동 값을 표시합니다. 프로필 자체의 env나 하네스의 설정 파일에 따라 값이 다를 수 있습니다.",
    },
    "settings.providerForm.note.allowed_harnesses": {
      en: "comma-separated; empty admits every harness",
      ko: "쉼표로 구분; 비우면 모든 harness 허용",
    },
    "settings.providerForm.note.anthropic_auth_header": {
      en: "move the Messages credential out of Authorization",
      ko: "Messages 자격 증명을 Authorization 밖으로 옮김",
    },
    "settings.providerForm.note.api_key": {
      en: "kept in this config file; leave empty to use a profile's set-token instead",
      ko: "이 설정 파일에 보관; 프로필의 set-token을 쓰려면 비워 둠",
    },
    "settings.providerForm.note.auto_compact_at": {
      en: "must not exceed context_window",
      ko: "context_window를 넘을 수 없음",
    },
    "settings.providerForm.note.endpoints.anthropic": {
      en: "the Messages protocol — ANTHROPIC_BASE_URL for the claude harness",
      ko: "Messages 프로토콜 — claude harness의 ANTHROPIC_BASE_URL",
    },
    "settings.providerForm.note.endpoints.openai": {
      en: "the OpenAI protocol, including any /v1 — used by codex, pi and the shim",
      ko: "OpenAI 프로토콜, /v1 포함 — codex, pi, shim이 사용",
    },
    "settings.providerForm.note.harness": {
      en: "the harness this provider is meant for",
      ko: "이 provider가 대상으로 하는 harness",
    },
    "settings.providerForm.note.harness_options.claude.model_tag": {
      en: "the [1m] decoration claunch appends to model ids; leave empty for the automatic rule",
      ko: "claunch가 모델 id 뒤에 붙이는 [1m] 표기; 자동 규칙을 쓰려면 비워 둠",
    },
    "settings.providerForm.note.models.default": {
      en: "empty: filled from medium",
      ko: "비워 두면 medium 값으로 채움",
    },
    "settings.providerForm.note.models.medium": {
      en: "the sonnet tier; empty: filled from default",
      ko: "sonnet 등급; 비워 두면 default 값으로 채움",
    },
    "settings.providerForm.note.models.subagent": {
      en: "defaults to small",
      ko: "기본값은 small",
    },
    "settings.providerForm.note.models.xlarge": {
      en: "defaults to large",
      ko: "기본값은 large",
    },
    "settings.providerForm.note.openai_reasoning_format": {
      en: "how the level is encoded: alone (openai) or with a thinking envelope (deepseek); none means reasoning_effort is not sent at all",
      ko: "수준의 인코딩 방식: 단독(openai) 또는 thinking envelope와 함께(deepseek); none이면 reasoning_effort를 전혀 보내지 않음",
    },
    "settings.providerForm.note.overloaded_retry_after": {
      en: "Retry-After seconds added to a 529 that has none; empty: 10, 0: off",
      ko: "Retry-After 헤더가 없는 529 응답에 더할 초; 비우면 10, 0이면 끔",
    },
    "settings.providerForm.note.reasoning_effort": {
      en: "the level a launch asks for; a Pi launch also needs the format below to send it",
      ko: "실행 시 요청하는 수준; Pi 실행은 이를 전송하려면 아래 형식도 필요",
    },
    "settings.providerForm.note.service": {
      en: "anthropic, custom, or a backend's own name",
      ko: "anthropic, custom 또는 백엔드 고유 이름",
    },
    "settings.providerForm.note.session_affinity": {
      en: "forward the session name as x-session-affinity (one-replica prompt caches)",
      ko: "세션 이름을 x-session-affinity로 전달(단일 레플리카 프롬프트 캐시)",
    },
    "settings.providerForm.note.session_header": {
      en: "a header name a backend requires a session id under",
      ko: "백엔드가 세션 id를 요구하는 헤더 이름",
    },
    "settings.providersPanel.a-provider-is-a": {
      en: "A provider is a backend in ~/.claude-launcher/.claunch.yaml: where it is, which models it serves, how much context they carry. Saving here writes that entry atomically — a refused entry changes nothing. Presets are starting values for this form, one YAML file per provider shipped with the package (the directory named below); a per-machine adjustment belongs in ~/.claude-launcher/.claunch.yaml, not in the preset. Leave the form empty to fill it in.",
      ko: "provider는 ~/.claude-launcher/.claunch.yaml에 있는 백엔드 항목입니다: 위치, 제공하는 모델, 모델의 context 크기를 담습니다. 여기서 저장하면 그 항목을 원자적으로 기록하며, 거부된 항목은 아무것도 변경하지 않습니다. preset은 이 폼의 시작 값으로, 패키지와 함께 배포되는 provider당 YAML 파일 하나입니다(아래에 표시된 디렉터리). 머신별 조정은 ~/.claude-launcher/.claunch.yaml에 둡니다. 직접 채우려면 폼을 비워 두십시오.",
    },
    "settings.providersPanel.checked-without-credential": {
      en: "checked without a credential — a backend that requires one will refuse this",
      ko: "자격 증명 없이 확인했습니다 — 자격 증명이 필요한 백엔드는 이 요청을 거절합니다",
    },
    "settings.providersPanel.kept": {
      en: "kept as they are (this form draws no control for them, so saving cannot remove them): {keys}",
      ko: "그대로 유지되는 항목(이 폼에 입력 칸이 없어 저장해도 지워지지 않습니다): {keys}",
    },
    "settings.providersPanel.key-stored": {
      en: "a key is stored for this provider and is never sent to this page — leave api_key empty to keep it, type a new one to replace it",
      ko: "이 provider의 키가 저장되어 있으며 이 페이지로는 전송되지 않습니다 — 유지하려면 api_key를 비워 두고, 교체하려면 새 키를 입력합니다",
    },
    "settings.providersPanel.no-preset-files-the": {
      en: "no preset files — the form is the whole entry",
      ko: "preset 파일 없음 — 폼이 항목 전체입니다",
    },
    "settings.providersPanel.no-providers-configured-yet": {
      en: "no providers configured yet",
      ko: "아직 설정된 provider가 없습니다",
    },
    "settings.providersPanel.optional-select-this-provider": {
      en: "optional: select this provider on that profile in the same write",
      ko: "선택 사항: 같은 기록에서 그 프로필에 이 provider를 선택합니다",
    },
    "settings.providersPanel.the-key-under-providers": {
      en: "the key under providers: — letters, digits, dot, dash, underscore",
      ko: "providers: 아래의 키 — 영문자, 숫자, 점, 대시, 밑줄",
    },
    "settings.ptyHostSettingCard.the-pty-host-runs": {
      en: "The PTY host runs on POSIX only; on Windows sessions always run in the daemon.",
      ko: "PTY host는 POSIX에서만 실행됩니다. Windows에서는 세션이 항상 데몬 안에서 실행됩니다.",
    },
    "settings.ptyHostSettingCard.when-on-session-terminals": {
      en: "When on, session terminals and their programs run in a separate PTY host process instead of the daemon. A plain daemon restart then keeps them running and the new daemon takes them over; \"Restart with PTY host\" ends the host too and relaunches them on a new one. Same setting as claunch daemon config pty_host.",
      ko: "켜면 세션 터미널과 그 프로그램이 데몬 대신 별도의 PTY host 프로세스에서 실행됩니다. 이 경우 일반 데몬 재기동은 그것들을 계속 실행된 상태로 두고 새 데몬이 넘겨받습니다. \"Restart with PTY host\"는 host도 종료하고 새 host에서 다시 실행합니다. claunch daemon config pty_host와 같은 설정입니다.",
    },
    "settings.qaNudgeCard.no-key": {
      en: "No key: judgments are skipped until one is saved here or the daemon's environment has it.",
      ko: "키 없음: 여기에 키를 저장하거나 데몬 환경변수에 키가 있을 때까지 판정을 건너뜁니다.",
    },
    "settings.qaNudgeCard.when-a-session-stops": {
      en: "When a session stops after asking the user something in plain text instead of with qa_ask, Jev classifies the turn and the daemon types a nudge to use the QA pane. Switched on, the turn's final reply (up to the character cap) is sent to the Jev endpoint. Every judgment is logged to qa_nudge.jsonl in the daemon directory.",
      ko: "세션이 qa_ask를 사용하지 않고 일반 텍스트로 사용자에게 질문한 뒤 멈추면, Jev가 그 턴을 분류하고 데몬이 QA 창을 사용하라는 안내를 입력합니다. 켜져 있으면 그 턴의 최종 응답(문자 수 상한까지)이 Jev 엔드포인트로 전송됩니다. 모든 판정은 데몬 디렉터리의 qa_nudge.jsonl에 기록됩니다.",
    },
    "settings.ragCard.no-index-placeholders": {
      en: "No index is open yet — the grey rows above are collections on disk.",
      ko: "열린 색인이 아직 없습니다 — 위의 회색 행이 디스크에 있는 컬렉션입니다.",
    },
    "settings.ragCard.no-index-yet": {
      en: "No index loaded yet — the first search builds one, or `claunch rag reindex`.",
      ko: "아직 불러온 색인이 없습니다 — 첫 검색이 색인을 만들거나 `claunch rag reindex`로 만듭니다.",
    },
    "settings.ragCard.text": {
      en: "Grey rows are collections that exist on disk but have not been opened yet — once a search or indexing touches one, it becomes a normal row.",
      ko: "회색 행은 디스크에 있지만 아직 열리지 않은 컬렉션입니다 — 검색·색인이 한 번 닿으면 정상 행이 됩니다.",
    },
    "settings.ragCard.the-search-boxes-on": {
      en: "The search boxes on the rail, the Beads page and the issue pickers ask an embedding endpoint to rank the board and the fleet by meaning. Manage the endpoint and models in Search settings below. Indexes update automatically.",
      ko: "레일, Beads 페이지, 이슈 선택기의 검색 상자는 embedding 엔드포인트를 호출하여 보드와 세션 목록을 의미 기준으로 순위를 매깁니다. 엔드포인트와 모델은 아래 Search settings에서 관리합니다. 색인은 자동으로 갱신됩니다.",
    },
    "settings.railStaleCard.how-long-since-seen": {
      en: "How long since seen / typed / moved before a session row's rail line (above) turns red. In minutes, remembered in this browser — not sent to the daemon, so each reader can set their own.",
      ko: "세션 행의 레일 줄(위)이 빨간색으로 바뀌기까지, 마지막으로 확인·입력·이동한 후 경과해야 하는 시간입니다. 단위는 분이며 이 브라우저에 저장됩니다 — 데몬으로 전송되지 않으므로 사용자마다 각자 설정할 수 있습니다.",
    },
    "settings.reasoningEffortEditor.applies-to-new-sessions": {
      en: "Applies to new sessions; an effort chosen when a session is created wins.",
      ko: "새 세션에 적용됩니다. 세션 생성 시 선택한 effort가 있으면 그 값이 우선합니다.",
    },
    "settings.reduceSettings.applies.next-use": {
      en: "Applies: from the next reminder, reply or re-nudge. No restart.",
      ko: "적용 시점: 다음 리마인더·응답·재촉부터 적용됩니다. 재기동은 필요 없습니다.",
    },
    "settings.reduceSettings.applies.thread-call": {
      en: "Applies: from the next thread_* tool call in every session. No restart.",
      ko: "적용 시점: 모든 세션의 다음 thread_* 도구 호출부터 적용됩니다. 재기동은 필요 없습니다.",
    },
    "settings.reduceSettings.applies.restart-wait": {
      en: "Applies: from the next await_daemon_restart call that names no timeout. No restart.",
      ko: "적용 시점: timeout을 지정하지 않은 다음 await_daemon_restart 호출부터 적용됩니다. 재기동은 필요 없습니다.",
    },
    "settings.reduceSettings.applies.sessions-list": {
      en: "Applies: from the next claunch sessions run. No restart.",
      ko: "적용 시점: 다음 claunch sessions 실행부터 적용됩니다. 재기동은 필요 없습니다.",
    },
    "settings.reduceSettings.label.flow_reply_schema": {
      en: "cflow v2 reply schema",
      ko: "cflow v2 응답 스키마",
    },
    "settings.reduceSettings.option.flow_reply_schema.v2": {
      en: "v2 — current reply format",
      ko: "v2 — 현재 응답 형식",
    },
    "settings.reduceSettings.option.flow_reply_schema.v3": {
      en: "v3 — versioned envelope (cflow2.mcp.v3)",
      ko: "v3 — 버전 봉투(cflow2.mcp.v3)",
    },
    "settings.reduceSettings.row.flow_reply_schema": {
      en: "The reply format the cflow v2 flow_* tools return. v2: the current reply. v3: a versioned envelope with schema, run, scope, status, next, as_of and changed_since_reference, and a receipt with next for writes. Applies from the next flow_* call. No restart.",
      ko: "cflow v2의 flow_* 도구가 돌려주는 응답 형식입니다. v2는 현재 응답을, v3는 schema·run·scope·status·next와 as_of·changed_since_reference를 싣는 버전 봉투와 쓰기 도구의 receipt·next를 돌려줍니다. 다음 flow_* 호출부터 적용되며 재기동은 필요 없습니다.",
    },
    "settings.reduceSettings.row.thread_reply_brief": {
      en: "thread_* tools answer with only what the next step uses unless the call passes full. Off: the daemon's whole answer unless the call passes full: false.",
      ko: "thread_* 도구는 호출이 full을 지정하지 않으면 다음 단계에 쓰이는 값만 돌려줍니다. 끄면 호출이 full: false를 지정하지 않는 한 데몬의 전체 응답을 돌려줍니다.",
    },
    "settings.reduceSettings.row.thread_read_context": {
      en: "A thread_read with no cursor shows this many already-read messages before the unread ones.",
      ko: "커서 없이 호출한 thread_read가 읽지 않은 메시지 앞에 보여 주는 이미 읽은 메시지 수입니다.",
    },
    "settings.reduceSettings.row.thread_guest_tail": {
      en: "A guest that has read nothing yet gets the newest this many messages.",
      ko: "아직 아무것도 읽지 않은 guest가 첫 thread_read에서 받는 최신 메시지 수입니다.",
    },
    "settings.reduceSettings.row.thread_guest_unread": {
      en: "A guest's later reads return at most this many unread messages; 'more' says the rest come next call.",
      ko: "guest의 이후 thread_read가 한 번에 돌려주는 읽지 않은 메시지의 최대 수입니다. 나머지가 있으면 'more'가 다음 호출에서 이어진다고 알립니다.",
    },
    "settings.reduceSettings.row.thread_list_excerpt": {
      en: "How much of each thread's last message thread_list shows.",
      ko: "thread_list가 각 스레드의 마지막 메시지에서 보여 주는 글자 수입니다.",
    },
    "settings.reduceSettings.row.restart_wait_timeout": {
      en: "How long await_daemon_restart waits for the daemon to restart when the call names no timeout.",
      ko: "호출이 timeout을 지정하지 않았을 때 await_daemon_restart가 데몬 재기동을 기다리는 시간입니다.",
    },
    "settings.reduceSettings.row.sessions_default_limit": {
      en: "How many sessions claunch sessions lists when --limit is not given.",
      ko: "--limit 없이 실행한 claunch sessions가 나열하는 세션 수입니다.",
    },
    "settings.threadToolSettingsCard.intro": {
      en: "What the thread MCP tools (thread_read, thread_list and the write tools) return by default. Each tool call reads these values from the settings file. Same settings as claunch daemon config.",
      ko: "스레드 MCP 도구(thread_read, thread_list, 쓰기 도구)가 기본으로 돌려주는 범위입니다. 각 도구 호출이 설정 파일에서 이 값을 읽습니다. claunch daemon config와 같은 설정입니다.",
    },
    "settings.toolLimitSettingsCard.intro": {
      en: "Default limits of an agent tool and a CLI list. A call or command that names its own value (timeout, --limit) keeps that value.",
      ko: "에이전트 도구와 CLI 목록의 기본 한도입니다. 호출이나 명령이 값(timeout, --limit)을 직접 지정하면 그 값을 씁니다.",
    },
    "settings.reduceSettings.row.cflow2_renudge_interval": {
      en: "How long a cflow v2 run waits on its driver before the daemon types a re-nudge. With notice_delivery.kinds.cflow2_renudge.backoff set, this is the first wait only.",
      ko: "cflow v2 런이 구동 세션을 기다릴 때, 데몬이 재촉 블록을 입력하기까지의 대기 시간입니다. notice_delivery.kinds.cflow2_renudge.backoff가 설정되어 있으면 첫 대기에만 이 값을 씁니다.",
    },
    "settings.reduceSettings.row.cflow2_fork_queue_max": {
      en: "How long a fork-mode call waits for a free place in its session's fork pool (3 running forks) before it runs inline at its call site. A call's queue_max may only shorten it.",
      ko: "fork 모드 호출이 세션의 fork 풀(실행 중 fork 3개)에서 자리를 기다리는 최대 시간입니다. 이 시간이 지나면 호출 자리에서 인라인으로 실행합니다. 호출의 queue_max는 이 값을 줄이기만 합니다.",
    },
    "settings.reduceSettings.row.cflow2_fork_callee_max": {
      en: "How long a fork-mode call stands on a live quick-fork copy before the daemon stops the copy and runs the callee inline. The clock journals the wait and the reason.",
      ko: "fork 모드 호출이 살아 있는 quick-fork 복사본을 기다리는 최대 시간입니다. 이 시간이 지나면 데몬이 복사본을 멈추고 callee를 인라인으로 이어 갑니다. 0이면 상한이 없고, 대기 시간과 사유는 저널에 남습니다.",
    },
    "settings.reduceSettings.row.compaction.ctx_cooltime": {
      en: "At most one context size read per session in this many seconds.",
      ko: "세션당 이 초 수마다 컨텍스트 크기를 최대 한 번 읽습니다.",
    },
    "settings.reduceSettings.row.compaction.ctx_drop": {
      en: "Drop against the largest reading since the last verdict.",
      ko: "직전 판정 이후 측정된 최대값을 기준으로 한 감소율입니다.",
    },
    "settings.reduceSettings.row.compaction.ctxsize": {
      en: "Count a drop of the context size by the fraction below as a compaction.",
      ko: "컨텍스트 크기가 아래 비율만큼 감소하면 compaction으로 집계합니다.",
    },
    "settings.reduceSettings.row.compaction.hook": {
      en: "Count the harness's SessionStart hook (compact or clear) as a compaction.",
      ko: "harness의 SessionStart 훅(compact 또는 clear)을 compaction으로 집계합니다.",
    },
    "settings.reduceSettings.row.compaction.measure": {
      en: "Read the context size for the detection-rate record even when no reduction rule is on. Changes no reminder.",
      ko: "축약 규칙이 하나도 켜져 있지 않아도 감지율 기록을 위해 컨텍스트 크기를 읽습니다. 리마인더는 바뀌지 않습니다.",
    },
    "settings.reduceSettings.row.compaction.pty": {
      en: "Count the compaction notice the harness paints into the terminal.",
      ko: "harness가 터미널에 출력하는 compaction 알림을 집계합니다.",
    },
    "settings.reduceSettings.row.flow_reply_full_every": {
      en: "With reduced replies on, every N-th reply goes out whole.",
      ko: "축약 응답이 켜져 있을 때 N번째 응답마다 전체를 보냅니다.",
    },
    "settings.reduceSettings.row.flow_reply_reduce": {
      en: "A flow_* reply names what the driver already got instead of repeating it. Off: every reply whole.",
      ko: "flow_* 응답이 드라이버가 이미 받은 내용을 반복하지 않고 그 항목을 지칭만 합니다. 끄면 모든 응답을 전체로 보냅니다.",
    },
    "settings.reduceSettings.row.session_reminder_full_every": {
      en: "With the reduced body on, every N-th reminder is sent in full.",
      ko: "축약 본문이 켜져 있을 때 N번째 리마인더마다 전체 본문을 보냅니다.",
    },
    "settings.reduceSettings.row.session_reminder_reduce": {
      en: "A session reminder restates only the sections that changed since the last one. Off: the full body every time.",
      ko: "세션 리마인더가 직전 리마인더 이후 바뀐 절만 다시 싣습니다. 끄면 매번 전체 본문을 보냅니다.",
    },
    "settings.reduceSettingsCard.shorter-session-reminders-and": {
      en: "Shorter session reminders and cflow v2 replies, and the signals that count as a compaction (after one, the next reminder and reply go out in full). Same settings as claunch daemon config.",
      ko: "세션 리마인더와 cflow v2 응답을 짧게 줄이는 설정과, compaction으로 간주하는 신호입니다(compaction이 감지되면 다음 리마인더와 응답은 전체 길이로 전송됩니다). claunch daemon config와 같은 설정입니다.",
    },
    "settings.relaySettingsCard.connect-this-daemon-to": {
      en: "Connect this daemon to multiple relay servers. Save & connect applies immediately. Use the same backend name on each server for mesh access.",
      ko: "이 데몬을 여러 릴레이 서버에 연결합니다. Save & connect는 즉시 적용됩니다. mesh에 접근하려면 각 서버에서 같은 백엔드 이름을 사용하십시오.",
    },
    "settings.roleWorkflowsCard.loading": {
      en: "Loading…",
      ko: "불러오는 중…",
    },
    "settings.roleWorkflowsCard.the-workflow-a-new": {
      en: "The workflow a new session's Workflow row picks on its own when a role is chosen (web form and CLI wizard). A workflow the session's directory does not declare falls back to the default. A child spawned by a parent running a workflow still takes that workflow's pair.",
      ko: "역할을 선택하면 새 세션의 Workflow 행이 자동으로 선택하는 워크플로입니다(웹 폼과 CLI 위저드). 세션 디렉터리에 선언되지 않은 워크플로는 기본값으로 대체됩니다. 워크플로를 실행 중인 부모가 생성한 자식 세션은 여전히 그 워크플로의 쌍을 사용합니다.",
    },
    "settings.routingSlotRow.start-input": {
      en: "A run's start input {input} (tier:<id> or PROFILE[:HARNESS][@MODEL]) takes precedence.",
      ko: "런의 시작 입력 {input}(tier:<id> 또는 PROFILE[:HARNESS][@MODEL])이 우선합니다.",
    },
    "settings.routingSlotsCard.no-installed-workflow-declares": {
      en: "no installed workflow declares a routing slot",
      ko: "routing slot을 선언한 설치된 워크플로가 없습니다",
    },
    "settings.routingSlotsCard.where-workflows-spawn-sessions": {
      en: "Where workflows spawn sessions, and which profile each gets: the declared default, one profile, the slot's own tier, or a global model tier it inherits. Strategies: manual (the active entry), rotation (the next usable entry), random. Entries that do not launch or whose cached quota reading is spent are skipped first. Same as claunch route-slot list / resolve.",
      ko: "워크플로가 세션을 생성하는 위치와 각 세션에 주어지는 프로필입니다: 선언된 기본값, 단일 프로필, 슬롯 자체의 tier, 또는 상속하는 전역 model tier. 전략: manual(활성 항목), rotation(사용 가능한 다음 항목), random. 실행되지 않는 항목이나 캐시된 할당량 값이 소진된 항목은 먼저 건너뜁니다. claunch route-slot list / resolve와 같습니다.",
    },
    "settings.scoreGoalSettingsCard.both-counts-start-at": {
      en: "Both counts start at 0. Each input sent from the session line can carry one reward or penalty point. Goal reminders repeat while enabled.",
      ko: "두 카운트 모두 0에서 시작합니다. 세션 줄에서 보내는 각 입력에는 보상 또는 벌점 1점을 붙일 수 있습니다. 목표 알림은 활성화되어 있는 동안 반복됩니다.",
    },
    "settings.search.actions-hint": {
      en: "‘저장하고 활성화’ overwrites the preset being edited with the values on screen and makes it the active preset. If the connection type, address, Embedding model or DB changes, the index is rebuilt. ‘연결 테스트’ only checks the connection with the values on screen, without saving. ‘Selftest’ checks that sample documents can be found in the active preset's index.",
      ko: "‘저장하고 활성화’는 편집 중인 프리셋을 화면의 값으로 덮어쓰고 활성 프리셋으로 바꿉니다. 연결 방식, 주소, Embedding 모델, DB가 바뀌면 색인을 다시 구성합니다. ‘연결 테스트’는 저장하지 않고 화면의 값으로 접속만 확인합니다. ‘Selftest’는 활성 프리셋의 색인에서 표본 문서가 검색되는지 확인합니다.",
    },
    "settings.search.active-none": {
      en: "None — saving a preset makes it active.",
      ko: "없음 — 프리셋을 저장하면 그 프리셋이 활성화됩니다.",
    },
    "settings.search.api-key-note": {
      en: "Leave empty to keep using the key saved in this preset.",
      ko: "입력하지 않으면 이 프리셋에 저장된 key를 그대로 씁니다.",
    },
    "settings.search.base-url-note": {
      en: "e.g. https://host/v1 — if the address does not end in a version path such as /v1, /v1 is appended to requests.",
      ko: "예: https://host/v1 — 주소가 /v1 같은 버전 경로로 끝나지 않으면 요청할 때 /v1을 붙입니다.",
    },
    "settings.search.batch-note": {
      en: "Number of documents sent in one embedding request (1–10000).",
      ko: "embedding 요청 한 번에 보내는 문서 수입니다(1–10000).",
    },
    "settings.search.candidates-note": {
      en: "Number of results fetched first by the vector search (1–10000).",
      ko: "벡터 검색에서 먼저 가져오는 결과 수입니다(1–10000).",
    },
    "settings.search.create-rule": {
      en: "Creates a new preset from the values currently in the fields below and makes it the active preset right away. The naming rule is the same as above; up to {max} presets can be saved.",
      ko: "지금 아래 칸에 있는 값으로 새 프리셋을 만들고 바로 활성 프리셋으로 바꿉니다. 이름 규칙은 위와 같고, 프리셋은 {max}개까지 저장됩니다.",
    },
    "settings.search.db-empty": {
      en: "No DBs are saved. Saving a preset creates its DB.",
      ko: "저장된 DB가 없습니다. 프리셋을 저장하면 그 DB가 만들어집니다.",
    },
    "settings.search.db-name-hint": {
      en: "On save, only lowercase letters, digits and hyphens are kept and other characters become hyphens (up to 48 characters). To use an existing DB, click its name in the list below. Choosing a DB built by a model with a different dimension count makes the save fail.",
      ko: "저장할 때 영문 소문자·숫자·하이픈만 남기고 나머지는 하이픈으로 바꿉니다(최대 48자). 이미 있는 DB를 쓰려면 아래 목록에서 이름을 누르세요. 차원 수가 다른 모델의 DB를 고르면 저장이 거절됩니다.",
    },
    "settings.search.db-rename-hint": {
      en: "Moves every collection of this DB to the new name and updates the DB name of the presets that read it. Search and indexing pause briefly during the move.",
      ko: "이 DB의 모든 컬렉션을 새 이름으로 옮기고, 이 DB를 읽는 프리셋의 DB 이름도 함께 바꿉니다. 옮기는 동안 검색과 색인이 잠시 멈춥니다.",
    },
    "settings.search.db-table-hint": {
      en: "Each row is one collection. A preset adopts one collection per corpus, so rows of the same DB list the same presets. For rows whose corpus is beads, the name is a per-board identifier; ‘이전 형식’ marks a collection created before presets were introduced.",
      ko: "한 행이 컬렉션 하나입니다. 프리셋은 corpus마다 컬렉션을 하나씩 채택하므로 같은 DB의 행들이 같은 프리셋을 적습니다. corpus가 beads인 행의 이름은 보드별 식별자이고, ‘이전 형식’은 프리셋 도입 전에 만든 컬렉션입니다.",
    },
    "settings.search.embedding-model-note": {
      en: "The dimension count is read from the model's response. If you change the model and leave the DB name below empty, indexing moves to a DB named after the new model and existing documents are re-embedded from scratch.",
      ko: "차원 수는 모델 응답에서 자동으로 읽습니다. 모델을 바꾸고 아래 DB 이름을 비워 두면 새 모델 이름의 DB로 옮겨 기존 문서를 처음부터 다시 임베딩합니다.",
    },
    "settings.search.intro": {
      en: "Saves the embedding and rerank connections used by semantic search as presets. Search and indexing use only the one active preset.",
      ko: "의미 검색에 쓰는 embedding·rerank 연결을 프리셋으로 저장합니다. 검색과 색인에는 활성 프리셋 하나만 쓰입니다.",
    },
    "settings.search.preset-note-active": {
      en: "Editing the preset currently in use. Saving applies the changes immediately.",
      ko: "지금 쓰이는 프리셋을 편집합니다. 저장하면 바로 반영됩니다.",
    },
    "settings.search.preset-note-empty": {
      en: "No presets are saved. Enter connection values in the fields below and use ‘새 프리셋으로 저장’ to create the first preset.",
      ko: "저장된 프리셋이 없습니다. 아래 칸에 연결 값을 입력하고 ‘새 프리셋으로 저장’으로 첫 프리셋을 만드세요.",
    },
    "settings.search.preset-note-inactive": {
      en: "{id}, the preset being edited, is not the active preset. Saving makes it the active preset.",
      ko: "편집 중인 {id}은 활성 프리셋이 아닙니다. 저장하면 이 프리셋이 활성 프리셋으로 바뀝니다.",
    },
    "settings.search.preset-select-hint": {
      en: "Picking a preset fills its values into the fields below. The server settings do not change until you press ‘저장하고 활성화’. Picking another preset discards unsaved edits.",
      ko: "프리셋을 고르면 그 값이 아래 칸에 채워집니다. ‘저장하고 활성화’를 누르기 전에는 서버 설정이 바뀌지 않습니다. 다른 프리셋을 고르면 저장하지 않은 수정 내용은 사라집니다.",
    },
    "settings.search.profile-list-hint": {
      en: "Only profiles with an OpenAI-compatible endpoint are listed. Profiles marked ‘API key 없음’ fail to connect.",
      ko: "목록에는 OpenAI 호환 endpoint가 있는 프로필만 나옵니다. ‘API key 없음’ 프로필은 연결에 실패합니다.",
    },
    "settings.search.rename-rule": {
      en: "Starts with a lowercase letter or digit and uses only lowercase letters, digits and hyphens (up to 32 characters). The saved API key, connection values and DB are kept, and whether the preset is active does not change.",
      ko: "영문 소문자·숫자로 시작하고 영문 소문자·숫자·하이픈만 씁니다(최대 32자). 저장된 API key, 연결 값, DB는 그대로 유지되고 활성 여부도 바뀌지 않습니다.",
    },
    "settings.search.rerank-model-note": {
      en: "Leave empty to sort by vector similarity only, without rerank.",
      ko: "비워 두면 rerank 없이 벡터 유사도 순서로만 정렬합니다.",
    },
    "settings.search.rerank-top-note": {
      en: "Number of top candidates sent to the rerank model (1–10000).",
      ko: "후보 중 rerank 모델에 보내는 상위 결과 수입니다(1–10000).",
    },
    "settings.search.root-serving-note": {
      en: "When on, /v1 is not appended; /embeddings and /rerank are called directly under the address entered.",
      ko: "켜면 /v1을 붙이지 않고 입력한 주소 바로 아래의 /embeddings, /rerank를 호출합니다.",
    },
    "settings.search.source-custom-note": {
      en: "Enter an OpenAI-compatible address and API key directly (oMLX, TEI, etc.).",
      ko: "OpenAI 호환 주소와 API key를 직접 입력합니다(oMLX, TEI 등).",
    },
    "settings.search.source-profile-note": {
      en: "Uses the address and API key of a provider registered in a claunch profile.",
      ko: "claunch 프로필에 등록된 provider의 주소와 API key를 씁니다.",
    },
    "settings.search.timeout-note": {
      en: "Maximum time to wait for a single embedding or rerank request.",
      ko: "embedding·rerank 요청 하나를 기다리는 최대 시간입니다.",
    },
    "settings.search.verify-tls-note": {
      en: "Turn off only for endpoints that use a self-signed certificate.",
      ko: "자체 서명 인증서를 쓰는 endpoint에서만 끕니다.",
    },
    "settings.search.index-comments-note": {
      en: "When on, the unified corpus indexes each issue's comments as passages of their own. The corpus cache and the first index get larger.",
      ko: "켜면 통합 코퍼스가 각 이슈의 코멘트를 따로 색인합니다. 코퍼스 캐시와 첫 색인 시간이 늘어납니다.",
    },
    "settings.search.watch-interval-note": {
      en: "Interval for checking the board and sessions for changes. 0 turns off periodic checks.",
      ko: "보드와 세션의 변경을 확인하는 간격입니다. 0이면 주기 확인을 하지 않습니다.",
    },
    "settings.sessionUsage.intro": {
      en: "Settings that cut how many turns and tokens claunch's own typing costs a session: the delivery summary, reminder and reply reduction, thread tool answers, tool and list limits, daemon notice delivery and the per-mesh delivery strategies. Every value is read when it is used, so a save applies without a restart; each row says from which use.",
      ko: "claunch가 세션 터미널에 입력하는 블록으로 생기는 턴 수와 토큰을 줄이는 설정을 모은 화면입니다. 전달 요약, 리마인더·응답 축약, 스레드 도구 응답, 도구·목록 한도, 데몬 알림 전달, 메시별 전달 전략이 있습니다. 각 값은 사용하는 시점에 읽으므로 저장한 값은 재기동 없이 적용되며, 적용되는 시점은 행마다 적혀 있습니다.",
    },
    "settings.sessionUsage.moved": {
      en: "Reminder and reply reduction and the mesh delivery strategies are on the Session usage tab, together with daemon notice delivery.",
      ko: "리마인더·응답 축약 설정과 메시 전달 전략은 Session usage 탭으로 옮겼습니다. 데몬 알림 전달 설정도 같은 탭에 있습니다.",
    },
    "settings.sessionUsage.stats-empty": {
      en: "No delivery was recorded in the last 7 days.",
      ko: "최근 7일 동안 기록된 전달이 없습니다.",
    },
    "settings.sessionUsage.stats-intro": {
      en: "What claunch typed into session terminals in the last 7 days, read from the delivery log (GET /api/stats/delivery). One delivery starts one turn. Tokens per turn come from the transcripts that could be matched; — means none could. Read only; the Stats page has the full tables.",
      ko: "최근 7일 동안 claunch가 세션 터미널에 입력한 블록을 전달 기록(GET /api/stats/delivery)에서 읽은 값입니다. 전달 1건은 턴 1회입니다. 턴당 토큰은 대조할 수 있었던 트랜스크립트에서 계산하며, —는 대조한 트랜스크립트가 없다는 뜻입니다. 읽기 전용이며, 전체 표는 Stats 페이지에 있습니다.",
    },
    "settings.sessionUsage.stats-saved": {
      en: "Turns not started: {receipts} ack blocks recorded as receipts, {carried} notices carried on another delivery (attach).",
      ko: "시작되지 않은 턴: 수신 기록으로 남긴 ack 블록 {receipts}건, 다른 전달에 함께 실린 알림(attach) {carried}건.",
    },
    "settings.simDefaultsCard.no-profile-can-launch": {
      en: "No profile can launch the pi harness on this machine.",
      ko: "이 머신에는 pi 하네스를 실행할 수 있는 프로필이 없습니다.",
    },
    "settings.simDefaultsCard.the-judge-uses-the": {
      en: "The judge uses the interpreter's model: its judgement is not independent.",
      ko: "판정자가 해석자의 모델을 사용합니다. 판정이 독립적이지 않습니다.",
    },
    "settings.simDefaultsCard.the-models-a-new": {
      en: "The models a new simulation interprets (B) and judges (C) with, until its own form picks others. Only profiles that can launch the pi harness are offered; a judge without a profile of its own runs on the interpreter's. Pick a different judge model from the interpreter's, or the judgement is not independent.",
      ko: "새 시뮬레이션이 자체 폼에서 다른 모델을 고르기 전까지 해석(B)과 판정(C)에 사용하는 모델입니다. pi 하네스를 실행할 수 있는 프로필만 표시됩니다. 자체 프로필이 없는 판정자는 해석자의 프로필로 실행됩니다. 판정자 모델은 해석자와 다른 모델을 선택하십시오. 같은 모델이면 판정이 독립적이지 않습니다.",
    },
    "settings.statusCheckCard.named-y-n-checks": {
      en: "Named Y/N checks that agents report directly through MCP. Values remain per session.",
      ko: "에이전트가 MCP로 직접 보고하는 이름 있는 Y/N 점검 항목입니다. 값은 세션별로 유지됩니다.",
    },
    "settings.statusCheckCard.no-status-checks-registered": {
      en: "No status checks registered.",
      ko: "등록된 status check가 없습니다.",
    },
    "settings.sweepBatchSettingCard.after-a-merge-reaches": {
      en: "After a merge reaches master the daemon queues a sweep (the full test run, about 8 minutes). It starts while lane B of the test window has a free worker and holds lane B, so targeted runs keep lanes A and C. A waiting sweep past the queue's cap or age limit is cancelled with a reason instead of run (daemon.delayed_sweep_queue_max / delayed_sweep_max_age). Merges queued close together are grouped: the sweep runs once on the newest merge of the group and covers the older ones. A group closes when it holds 'Batch size' merges, or when its oldest merge has waited 'Settle time'. Neither value delays a merge or the next leader round, which does not wait for sweeps; they decide when the sweep starts and how many merges one sweep covers. Same settings as daemon.delayed_sweep_batch_size / delayed_sweep_batch_settle in ~/.claude-launcher/.claunch.yaml. A saved value applies from the next sweep clock tick (within 15 seconds), no restart needed.",
      ko: "머지가 master에 반영되면 데몬이 스윕(전체 테스트 실행, 약 8분)을 대기열에 넣습니다. 스윕은 테스트 창의 lane B에 빈 자리가 있을 때 시작하고 lane B를 점유하므로, 표적 실행은 lane A와 C를 계속 사용합니다. 대기 중인 스윕이 큐 상한이나 최대 대기 시간을 넘기면 실행되지 않고 사유와 함께 취소됩니다(daemon.delayed_sweep_queue_max / delayed_sweep_max_age). 가까운 시점에 대기열에 들어온 머지는 묶입니다. 스윕은 그 묶음의 가장 최근 머지에서 한 번 실행되며 이전 머지도 포함합니다. 묶음은 'Batch size'개의 머지를 담거나, 가장 오래된 머지의 대기 시간이 'Settle time'에 도달하면 닫힙니다. 두 값 모두 머지나 다음 리더 회차를 지연시키지 않습니다(리더 회차는 스윕을 기다리지 않습니다). 두 값은 스윕의 시작 시점과 스윕 한 번이 포함하는 머지 수를 정합니다. ~/.claude-launcher/.claunch.yaml의 daemon.delayed_sweep_batch_size / delayed_sweep_batch_settle와 같은 설정입니다. 저장한 값은 다음 스윕 클록 틱(15초 이내)부터 적용되며 재기동이 필요 없습니다.",
    },
    "settings.sweepBatchSettingCard.settle-detail": {
      en: "How long the oldest queued merge waits for company before its group is closed with fewer merges than the batch size. Raising it delays the sweep result by the same amount, and lets more merges share one sweep; the sweep also starts later, which can keep it out of the way of a leader preview requested in between. Lowering it gets results sooner and sweeps more often. 0 closes a group at the next tick. Range 0-86400.",
      ko: "대기열에서 가장 오래된 머지가 다른 머지를 기다리는 시간입니다. 이 시간이 지나면 배치 크기보다 적은 머지로 그룹을 닫습니다. 값을 올리면 스윕 결과가 같은 시간만큼 늦어지고, 더 많은 머지가 스윕 하나를 공유합니다. 스윕 시작도 늦어지므로 그 사이에 요청된 리더 미리보기와 겹치지 않을 수 있습니다. 값을 내리면 결과를 더 빨리 얻고 스윕이 더 자주 실행됩니다. 0이면 다음 tick에 그룹을 닫습니다. 범위 0-86400.",
    },
    "settings.sweepBatchSettingCard.size-detail": {
      en: "Largest group of merges one sweep covers; a group this large closes at once. Raising it means fewer sweeps (less test-window time) but a failed sweep implicates more merges, and the failed batch has to be split (claunch delayed-sweep unbatch) to find the merge. 0 turns batching off: every merge is swept alone. Range 0-100.",
      ko: "스윕 한 번이 다루는 머지 그룹의 최대 크기입니다. 그룹이 이 크기에 도달하면 즉시 닫힙니다. 값을 올리면 스윕 횟수가 줄지만(테스트 창 사용 시간 감소) 실패한 스윕에 연루되는 머지가 늘어나고, 원인 머지를 찾으려면 실패한 배치를 분할해야 합니다(claunch delayed-sweep unbatch). 0이면 배치를 끕니다: 모든 머지를 각각 따로 스윕합니다. 범위 0-100.",
    },
    "settings.testOutputDirCard.a-intro": {
      en: "Microsoft's recommendation: put the root on a trusted Dev Drive (ReFS). There Defender scans files asynchronously (performance mode) instead of being switched off.",
      ko: "Microsoft 권장 방식입니다. 루트를 신뢰할 수 있는 Dev Drive(ReFS)에 두면 Defender가 검사를 끄지 않고, 파일 검사를 비동기로 실행합니다(성능 모드).",
    },
    "settings.testOutputDirCard.a-notes": {
      en: "Notes: performance mode applies only to a volume created as a Dev Drive — a plain ReFS volume does not get it. An existing volume cannot be converted without formatting (formatting erases it). C: cannot be a Dev Drive. Requires Windows 11 (build 10.0.22621.2338 or later). Putting the repository checkout and worktrees on the Dev Drive as well applies the same to git operations.",
      ko: "참고: 성능 모드는 Dev Drive로 만든 볼륨에만 적용되며, 일반 ReFS 볼륨에는 적용되지 않습니다. 기존 볼륨은 포맷 없이 Dev Drive로 바꿀 수 없습니다(포맷하면 내용이 지워집니다). C:는 Dev Drive가 될 수 없습니다. Windows 11(빌드 10.0.22621.2338 이상)이 필요합니다. 저장소 체크아웃과 워크트리도 Dev Drive에 두면 git 작업에도 같은 효과가 적용됩니다.",
    },
    "settings.testOutputDirCard.a-step-perf": {
      en: "3. Check performance mode (Get-MpPreference reports PerformanceModeStatus 1 when enabled, 0 when disabled):",
      ko: "3. 성능 모드 확인(Get-MpPreference는 켜져 있으면 PerformanceModeStatus 1, 꺼져 있으면 0을 표시합니다):",
    },
    "settings.testOutputDirCard.a-step-perf-set": {
      en: "   Turn it on (administrator PowerShell). The same switch is in Windows Security → Virus & threat protection → Manage settings → Dev Drive protection:",
      ko: "   켜기(관리자 PowerShell). 같은 설정이 Windows 보안 → 바이러스 및 위협 방지 → 설정 관리 → Dev Drive 보호에 있습니다:",
    },
    "settings.testOutputDirCard.a-step-query": {
      en: "1. Check the volume — whether it is a Dev Drive, whether it is trusted, and the attached filters (WdFilter staying attached is normal):",
      ko: "1. 볼륨 확인 — Dev Drive인지, 신뢰 지정이 되어 있는지, 연결된 필터(WdFilter가 남아 있는 것은 정상)를 봅니다:",
    },
    "settings.testOutputDirCard.a-step-root": {
      en: "5. Point the root at the Dev Drive: the field above, or daemon.test_output_dir in ~/.claude-launcher/.claunch.yaml. Keep the path short (Windows 260-character path limit):",
      ko: "5. 루트를 Dev Drive로 지정합니다: 위 입력란 또는 ~/.claude-launcher/.claunch.yaml의 daemon.test_output_dir. 경로는 짧게 둡니다(Windows 경로 260자 제한):",
    },
    "settings.testOutputDirCard.a-step-rtp": {
      en: "4. Performance mode needs real-time protection on:",
      ko: "4. 성능 모드는 실시간 보호가 켜져 있어야 동작합니다:",
    },
    "settings.testOutputDirCard.a-step-trust": {
      en: "2. Mark it trusted (administrator prompt):",
      ko: "2. 신뢰 지정(관리자 권한 프롬프트):",
    },
    "settings.testOutputDirCard.a-title": {
      en: "A. Recommended: Dev Drive + Defender performance mode",
      ko: "A. 권장: Dev Drive + Defender 성능 모드",
    },
    "settings.testOutputDirCard.applies": {
      en: "Saving applies to the next test run and to sessions started after it, with no daemon restart. A session already running keeps the $CLAUNCH_TEST_DIR it was started with. Nothing under the old root is moved or deleted, and the reaper looks only under the current root, so what is left under the old root stays there until removed by hand.",
      ko: "저장하면 다음 테스트 실행과 그 뒤에 시작하는 세션에 적용되며 데몬 재기동은 필요하지 않습니다. 이미 실행 중인 세션은 시작할 때 받은 $CLAUNCH_TEST_DIR를 그대로 씁니다. 이전 루트 아래의 내용은 옮기거나 지우지 않으며, 회수기는 현재 루트만 보므로 이전 루트에 남은 것은 손으로 지울 때까지 남습니다.",
    },
    "settings.testOutputDirCard.b-add": {
      en: "Add (administrator PowerShell):",
      ko: "추가(관리자 PowerShell):",
    },
    "settings.testOutputDirCard.b-get": {
      en: "Check:",
      ko: "확인:",
    },
    "settings.testOutputDirCard.b-intro": {
      en: "Use this when a Dev Drive is not available. Files under {path} are then not scanned at all. Adding an exclusion needs administrator rights and may be blocked by your organization's policy.",
      ko: "Dev Drive를 쓸 수 없을 때 사용합니다. 제외하면 {path} 아래 파일은 검사를 받지 않습니다. 제외 추가에는 관리자 권한이 필요하며, 조직 정책으로 막혀 있을 수 있습니다.",
    },
    "settings.testOutputDirCard.b-remove": {
      en: "Remove:",
      ko: "해제:",
    },
    "settings.testOutputDirCard.b-title": {
      en: "B. Fallback: exclude the root from Defender scanning",
      ko: "B. 대안: 루트를 Defender 검사에서 제외",
    },
    "settings.testOutputDirCard.copied": {
      en: "Copied",
      ko: "복사됨",
    },
    "settings.testOutputDirCard.copy": {
      en: "Copy",
      ko: "복사",
    },
    "settings.testOutputDirCard.copy-failed": {
      en: "Copy failed — select the text",
      ko: "복사 실패 — 텍스트를 직접 선택하십시오",
    },
    "settings.testOutputDirCard.devdrive-no": {
      en: "Drive {drive} is not a Dev Drive.",
      ko: "드라이브 {drive}는 Dev Drive가 아닙니다.",
    },
    "settings.testOutputDirCard.devdrive-trusted": {
      en: "Drive {drive} is a trusted Dev Drive.",
      ko: "드라이브 {drive}는 신뢰할 수 있는 Dev Drive입니다.",
    },
    "settings.testOutputDirCard.devdrive-unknown": {
      en: "Whether drive {drive} is a Dev Drive could not be determined — run the query below yourself.",
      ko: "드라이브 {drive}가 Dev Drive인지 확인하지 못했습니다(확인 불가). 아래 조회 명령을 직접 실행하십시오.",
    },
    "settings.testOutputDirCard.docs": {
      en: "Microsoft documentation:",
      ko: "Microsoft 문서:",
    },
    "settings.testOutputDirCard.placeholder": {
      en: "empty = the built-in default root",
      ko: "비우면 기본 루트",
    },
    "settings.testOutputDirCard.restore-default": {
      en: "Restore default",
      ko: "기본값으로",
    },
    "settings.testOutputDirCard.root-every-session-s": {
      en: "Root every session's test outputs are written under: pytest's basetemp and $CLAUNCH_TEST_DIR (<root>/<session>, reaped when the session ends). Same setting as daemon.test_output_dir in ~/.claude-launcher/.claunch.yaml; an absolute path, or one relative to the launcher home.",
      ko: "모든 세션의 테스트 산출물이 기록되는 루트입니다: pytest의 basetemp와 $CLAUNCH_TEST_DIR(<root>/<session>, 세션이 끝나면 회수됨). ~/.claude-launcher/.claunch.yaml의 daemon.test_output_dir와 같은 설정입니다. 절대 경로나 런처 홈 기준 상대 경로를 씁니다.",
    },
    "settings.testOutputDirCard.save": {
      en: "Save",
      ko: "저장",
    },
    "settings.testOutputDirCard.win-summary": {
      en: "Windows: reduce Microsoft Defender's cost on this root (the daemon runs none of these commands)",
      ko: "Windows: 이 루트에서 Microsoft Defender 검사 부담 줄이기(데몬은 아래 명령을 실행하지 않습니다)",
    },
    "settings.vscodePanel.command-note": {
      en: "a code-server executable to run instead of the installed one",
      ko: "설치된 실행 파일 대신 실행할 code-server 실행 파일입니다",
    },
    "settings.vscodePanel.idle-timeout-note": {
      en: "stop a server after this long with no open connection",
      ko: "열린 연결이 없는 상태로 이 시간이 지나면 서버를 중지합니다",
    },
    "settings.vscodePanel.loading": {
      en: "loading…",
      ko: "불러오는 중…",
    },
    "settings.vscodePanel.none-started-since-the": {
      en: "none started since the daemon came up",
      ko: "데몬이 시작된 이후 시작된 서버 없음",
    },
    "settings.vscodePanel.not-installed": {
      en: "not installed. Opening any workspace offers to download code-server {version} (about 220 MB, sha256-checked) into the daemon's home.",
      ko: "설치되지 않았습니다. 워크스페이스를 열면 code-server {version}(약 220 MB, sha256 검사)을 데몬 홈에 내려받을지 묻습니다.",
    },
    "settings.vscodePanel.one-code-server-per": {
      en: "One code-server per registered workspace, per worktree under it, and per session directory outside the registry. Servers start when opened and stop after the idle timeout; they are served at vscode/<key>/ behind this dashboard's login, also through a relay.",
      ko: "등록된 워크스페이스마다, 그 아래의 워크트리마다, 그리고 레지스트리 밖의 세션 디렉터리마다 code-server가 하나씩 할당됩니다. 서버는 열 때 시작되고 유휴 시간 제한이 지나면 중지됩니다. 이 대시보드의 로그인 뒤에서 vscode/<key>/ 경로로 제공되며, 릴레이를 통해서도 제공됩니다.",
    },
    "settings.vscodePanel.port-proxy-note": {
      en: "code-server's /proxy/<port>/: exposes this machine's local ports through the dashboard and the relay. Applies to servers started after the change.",
      ko: "code-server의 /proxy/<port>/: 이 머신의 로컬 포트를 대시보드와 릴레이를 통해 노출합니다. 변경 이후에 시작한 서버에 적용됩니다.",
    },
    "settings.webdebugEnvNote.env-set": {
      en: "{name} is set in the daemon's environment. It decides this value; the saved value applies once that variable is unset for the daemon.",
      ko: "데몬 환경변수에 {name}이 설정되어 있어 그 값이 이 설정을 정합니다. 데몬에서 그 변수를 지우면 저장한 값이 적용됩니다.",
    },
    "settings.webdebugSettingCard.insecure-tls-detail": {
      en: "A dev server on https with a self-signed certificate fails every navigation with ERR_CERT_AUTHORITY_INVALID. This is the DEFAULT for a newly opened window: that window accepts any certificate through its own CDP page, so a self-signed site opens without disarming the check for every other window. The top bar of each window has a switch that overrides this for that window alone. The environment variable of the same name is different: it is a browser flag covering every window, and no window can narrow it.",
      ko: "자체 서명 인증서를 쓰는 https 개발 서버는 모든 탐색이 ERR_CERT_AUTHORITY_INVALID로 실패합니다. 이 설정은 새로 여는 창의 기본값입니다: 그 창은 자신의 CDP 페이지를 통해 모든 인증서를 수락하므로, 다른 창의 검사를 해제하지 않고 자체 서명 사이트를 열 수 있습니다. 각 창의 상단 막대에 있는 스위치로 그 창에 한해 이 값을 재정의할 수 있습니다. 같은 이름의 환경변수는 다르게 동작합니다: 그것은 모든 창에 적용되는 브라우저 플래그이며, 어떤 창도 그 범위를 좁힐 수 없습니다.",
    },
    "settings.webdebugSettingCard.max-windows": {
      en: "Windows the debug browser keeps alive at once; opening one more closes the oldest. One page costs about 1.3 GiB across the browser's process tree (measured 2026-10-27, Chrome for Testing 156, headless, 1280x800, streaming). Range 1-8.",
      ko: "디버그 브라우저가 동시에 유지하는 창 수입니다. 하나를 더 열면 가장 오래된 창을 닫습니다. 페이지 하나는 브라우저 프로세스 트리 전체에서 약 1.3 GiB를 씁니다(2026-10-27 측정, Chrome for Testing 156, headless, 1280x800, streaming). 범위 1-8.",
    },
    "settings.webdebugSettingCard.no-sandbox-detail": {
      en: "Chrome's sandbox stays on by default: this browser renders whatever page a user or agent names, so without it a renderer bug is code execution as the daemon's user. Turn it off only where it cannot work (some containers and older kernels have no user namespaces). Read at browser start, which is the next window opened after the idle stop.",
      ko: "Chrome의 샌드박스는 기본으로 켜져 있습니다. 이 브라우저는 사용자나 에이전트가 지정한 어떤 페이지든 렌더링하므로, 샌드박스가 없으면 렌더러 버그가 데몬 사용자 권한의 코드 실행으로 이어집니다. 샌드박스가 동작할 수 없는 환경에서만 끕니다(일부 컨테이너와 오래된 커널에는 user namespace가 없습니다). 브라우저 시작 시점에 읽으며, 그 시점은 유휴 정지 이후 처음 열리는 창입니다.",
    },
    "settings.webdebugSettingCard.the-browser-behind-webdebug": {
      en: "The browser behind /webdebug (the 'web' button in a session's terminal header) and the webdebug_* tools. These three used to be environment-only, so changing one meant editing the daemon's environment and restarting it; the variables still win where they are set. All three are read when a window is opened, so a saved value applies to the next window without a restart. Same settings as daemon.webdebug_max_windows / webdebug_no_sandbox / webdebug_insecure_tls in ~/.claude-launcher/.claunch.yaml.",
      ko: "/webdebug(세션 터미널 헤더의 'web' 버튼)와 webdebug_* 도구가 사용하는 브라우저입니다. 이 세 값은 이전에는 환경변수로만 설정할 수 있어서, 하나를 바꾸려면 데몬의 환경을 편집하고 데몬을 재기동해야 했습니다. 환경변수가 설정된 곳에서는 여전히 환경변수가 우선합니다. 세 값 모두 창을 열 때 읽히므로, 저장한 값은 재기동 없이 다음 창부터 적용됩니다. ~/.claude-launcher/.claunch.yaml의 daemon.webdebug_max_windows / webdebug_no_sandbox / webdebug_insecure_tls와 같은 설정입니다.",
    },
    "settings.windowEnforcement.row.window_charge_unwindowed": {
      en: "New grants wait while such load runs, and a sweep waits until it is gone. Off: the load is only shown. Applies from the next scan.",
      ko: "그런 부하가 실행되는 동안 새 할당은 대기하고, 스윕은 부하가 사라질 때까지 대기합니다. 끄면 부하를 표시만 합니다. 다음 검사부터 적용됩니다.",
    },
    "settings.windowEnforcement.row.window_enforce": {
      en: "A managed session's node --test (also through tsx), playwright test, vitest, jest, mocha and a pytest without claunch's plugin end at start (exit 4) when no window grant is set. Applies to sessions started from now on.",
      ko: "관리 세션의 node --test(tsx를 통한 실행 포함), playwright test, vitest, jest, mocha, 그리고 claunch 플러그인 없는 pytest는 window 할당이 없으면 시작 시점에 종료됩니다(exit 4). 지금부터 시작하는 세션에 적용됩니다.",
    },
    "settings.windowEnforcement.row.window_guard": {
      en: "A managed session's Bash call that starts a test runner outside claunch window run is refused with the wrapped form. Applies on the next call; sessions started before the hook existed do not have it.",
      ko: "관리 세션에서 claunch window run 밖에서 테스트 러너를 시작하는 Bash 호출은 감싼 형태의 명령과 함께 거부됩니다. 다음 호출부터 적용되며, 훅이 생기기 전에 시작한 세션에는 적용되지 않습니다.",
    },
    "settings.windowEnforcement.row.window_unwindowed_scan": {
      en: "How often the daemon looks for test processes that run without a grant. Found load is shown on the Window page and the session is told once. Applies from the next scan.",
      ko: "데몬이 할당 없이 실행되는 테스트 프로세스를 검사하는 주기입니다. 발견된 부하는 Window 페이지에 표시되고 해당 세션에 한 번 알립니다. 다음 검사부터 적용됩니다.",
    },
    "settings.windowEnforcementCard.checks-that-keep-test": {
      en: "Checks that keep test runs inside the machine test window (claunch window). 2026-11-17: a repository tool ran node and Playwright suites in five workspaces at once outside the window; the machine went into swap and the daemon stopped answering.",
      ko: "테스트 실행을 머신 테스트 창(claunch window) 안에 두는 검사입니다. 2026-11-17: 저장소 도구 하나가 창 밖에서 다섯 개 워크스페이스의 node·Playwright 스위트를 동시에 실행했고, 머신이 스왑 상태에 들어가 데몬이 응답하지 않게 되었습니다.",
    },
    "settings.wslRegStubCard.needed-only-when-the": {
      en: "Needed only when the daemon runs under WSL. Claude Code runs Windows reg.exe twice on every launch to look for a registry policy, and WSL 2.7.11's wslhost.exe sometimes leaves a thread using a full host CPU core after such a call, until wsl --shutdown. When on, each new session starts in a private namespace where reg.exe is a stub that exits 1, so no Windows process is started.",
      ko: "데몬이 WSL에서 실행될 때만 필요합니다. Claude Code는 실행할 때마다 레지스트리 정책을 찾기 위해 Windows reg.exe를 두 번 실행하며, WSL 2.7.11의 wslhost.exe는 그 호출 뒤에 호스트 CPU 코어 하나를 전부 점유하는 스레드를 wsl --shutdown 전까지 남기는 경우가 있습니다. 켜면 새 세션마다 private namespace에서 시작하며, 그 안의 reg.exe는 exit 1로 종료하는 스텁이므로 Windows 프로세스가 시작되지 않습니다.",
    },
    "settings.wslRegStubCard.sudo-does-not-work": {
      en: "sudo does not work inside those sessions (root-owned files appear owned by nobody there), and a Claude Code policy deployed through the Windows registry is not read. Other Windows programs still run.",
      ko: "그 세션 안에서는 sudo가 동작하지 않으며(root 소유 파일이 그 안에서는 nobody 소유로 보입니다), Windows 레지스트리로 배포된 Claude Code 정책은 읽히지 않습니다. 다른 Windows 프로그램은 그대로 실행됩니다.",
    },
    "settings.mcpTransportCard.what": {
      en: "How Claude Code sessions reach the claunch MCP server. http connects to this daemon's /mcp with no claunch mcp process per session; stdio spawns claunch mcp as before. Same setting as daemon.mcp_transport in ~/.claude-launcher/.claunch.yaml. It is read when a claude session starts: new sessions use the saved value, running sessions keep the transport they started with until they restart. Choosing stdio again is the rollback.",
      ko: "Claude Code 세션이 claunch MCP 서버에 연결하는 방식입니다. http는 세션마다 claunch mcp 프로세스를 띄우지 않고 이 데몬의 /mcp에 연결하고, stdio는 지금까지처럼 claunch mcp를 띄웁니다. ~/.claude-launcher/.claunch.yaml의 daemon.mcp_transport와 같은 설정입니다. claude 세션이 시작될 때 읽으므로 새 세션은 저장한 값을 쓰고, 실행 중인 세션은 재시작할 때까지 시작할 때의 방식을 유지합니다. stdio로 다시 바꾸면 되돌릴 수 있습니다.",
    },
    "settings.mcpTransportCard.saved": {
      en: "Saved. Applies to claude sessions started from now on; running sessions are unchanged.",
      ko: "저장했습니다. 지금부터 시작하는 claude 세션에 적용되고, 실행 중인 세션은 바뀌지 않습니다.",
    },
    "settings.mcpTransportCard.open": {
      en: "MCP sessions open on /mcp now: {n}",
      ko: "지금 /mcp에 열린 MCP 세션: {n}개",
    },
    "settings.wslRegStubCard.this-daemon-is-not": {
      en: "This daemon is not running under WSL; the setting has no effect here.",
      ko: "이 데몬은 WSL에서 실행되고 있지 않으므로 이 설정은 여기서 효과가 없습니다.",
    },
    /* The test worker pool's Window section and settings card (claunch-i5bqz.6). */
    "pool.title": {
      en: "Test workers",
      ko: "테스트 worker",
    },
    "pool.intro": {
      en: "Machines that run test jobs for this daemon. A worker asks to register, a person approves it here, and from then on it takes queued sweeps, shards and targeted runs by its own machine policy. A session cannot approve, reject, revoke or reconfigure a worker.",
      ko: "이 데몬의 테스트 작업을 실행하는 머신입니다. worker가 등록을 요청하면 사람이 여기서 승인하고, 승인된 worker는 자신의 머신 정책에 따라 대기 중인 스윕, shard, 표적 실행을 받습니다. 에이전트 세션은 worker를 승인, 거절, 회수하거나 설정을 변경할 수 없습니다.",
    },
    "pool.disabled": {
      en: "The pool is off (daemon.pool_enabled): workers get no jobs and registration requests are refused.",
      ko: "풀이 꺼져 있습니다(daemon.pool_enabled). worker는 작업을 받지 못하고 등록 요청은 거절됩니다.",
    },
    "pool.empty": {
      en: "No worker has registered yet. Run `claunch worker add-daemon <url>` on the worker machine.",
      ko: "등록된 worker가 없습니다. worker 머신에서 `claunch worker add-daemon <url>`을 실행합니다.",
    },
    "pool.action.approve": {
      en: "Approve",
      ko: "승인",
    },
    "pool.action.reject": {
      en: "Reject",
      ko: "거절",
    },
    "pool.action.revoke": {
      en: "Revoke",
      ko: "회수",
    },
    "pool.action.edit": {
      en: "Edit policy",
      ko: "정책 편집",
    },
    "pool.action.request": {
      en: "Request change",
      ko: "변경 요청",
    },
    "pool.action.cancel": {
      en: "Cancel",
      ko: "취소",
    },
    "pool.action.reset": {
      en: "Reset",
      ko: "초기화",
    },
    "pool.action.remove": {
      en: "Remove record",
      ko: "기록 삭제",
    },
    "pool.confirm.revoke": {
      en: "Revoke worker {name}? Its token stops working and its running leases return to the queue.",
      ko: "worker {name}을(를) 회수합니다. 토큰이 무효가 되고 실행 중인 lease는 큐로 돌아갑니다.",
    },
    "pool.confirm.remove": {
      en: "Remove the record of worker {name} ({platform}) from the list? Its record and token are deleted; a worker that comes back must register again.",
      ko: "worker {name}({platform}) 기록을 목록에서 삭제할까요? 레코드와 토큰이 지워지며, 다시 돌아오려면 새로 등록해야 합니다.",
    },
    "pool.state.pending": {
      en: "awaiting approval",
      ko: "승인 대기",
    },
    "pool.state.rejected": {
      en: "rejected",
      ko: "거절됨",
    },
    "pool.state.revoked": {
      en: "revoked",
      ko: "회수됨",
    },
    "pool.state.online": {
      en: "online",
      ko: "온라인",
    },
    "pool.state.offline": {
      en: "offline",
      ko: "오프라인",
    },
    "pool.state.never": {
      en: "no heartbeat yet",
      ko: "heartbeat 없음",
    },
    "pool.transport.unknown": {
      en: "route unknown",
      ko: "경로 알 수 없음",
    },
    "pool.pending.note": {
      en: "Asks to take work for: {workspaces}. Requested {ago} ago. It receives a token only after approval.",
      ko: "대상 워크스페이스: {workspaces}. {ago} 전에 요청했습니다. 승인 후에만 토큰을 받습니다.",
    },
    "pool.fact.heartbeat": {
      en: "Last heartbeat {ago} ago",
      ko: "마지막 heartbeat {ago} 전",
    },
    "pool.fact.budget": {
      en: "Budget {used}/{total} (sweep {sweep}/{sweepWidth}, targeted {targeted}/{targetedWidth})",
      ko: "budget {used}/{total} (스윕 {sweep}/{sweepWidth}, 표적 {targeted}/{targetedWidth})",
    },
    "pool.fact.disk": {
      en: "Disk {path} {free} GB free / min {min} GB",
      ko: "디스크 {path} 여유 {free} GB / 최소 {min} GB",
    },
    "pool.fact.disk-nomin": {
      en: "Disk {path} {free} GB free (no minimum)",
      ko: "디스크 {path} 여유 {free} GB(최소 기준 없음)",
    },
    "pool.fact.disk-refusing": {
      en: "(not taking leases: low disk)",
      ko: "(디스크 부족으로 lease 수신 중지)",
    },
    "pool.fact.disk-unknown": {
      en: "Disk: unknown (worker does not report it)",
      ko: "디스크: 알 수 없음(worker가 보고하지 않음)",
    },
    "pool.policy.accepting": {
      en: "Accepting work",
      ko: "작업 수신 가능",
    },
    "pool.policy.refusing": {
      en: "Not accepting: {why}",
      ko: "수신 불가: {why}",
    },
    "pool.policy.unknown": {
      en: "Policy state not reported",
      ko: "정책 상태 미보고",
    },
    "pool.policy.no-idle-signal": {
      en: "no input-idle signal",
      ko: "입력 유휴 신호 없음",
    },
    "pool.edit.off": {
      en: "This worker does not allow this daemon to change its settings. Change them on the worker machine.",
      ko: "이 worker는 이 데몬의 설정 변경을 허용하지 않습니다. worker 머신에서 변경합니다.",
    },
    "pool.form.note": {
      en: "The worker applies the request at its next heartbeat and reports the applied values or the reason it refused.",
      ko: "worker가 다음 heartbeat에서 요청을 적용하고, 적용된 값 또는 거절 사유를 보고합니다.",
    },
    "pool.config.not-reported": {
      en: "Policy settings not reported yet.",
      ko: "정책 설정이 아직 보고되지 않았습니다.",
    },
    "pool.config.derived": {
      en: "derived",
      ko: "자동 산정",
    },
    "pool.config.on": {
      en: "on",
      ko: "켜짐",
    },
    "pool.config.off": {
      en: "off",
      ko: "꺼짐",
    },
    "pool.field.mode": {
      en: "Mode",
      ko: "Mode",
    },
    "pool.mode.dedicated": {
      en: "Dedicated",
      ko: "Dedicated",
    },
    "pool.mode.workstation": {
      en: "Workstation",
      ko: "Workstation",
    },
    "pool.mode.disabled": {
      en: "Disabled",
      ko: "Disabled",
    },
    "pool.field.min-idle": {
      en: "Minimum idle time (s)",
      ko: "최소 유휴 시간(초)",
    },
    "pool.field.min-memory": {
      en: "Minimum free memory (MB)",
      ko: "최소 여유 메모리(MB)",
    },
    "pool.field.min-disk": {
      en: "Minimum free disk (MB)",
      ko: "최소 여유 디스크(MB)",
    },
    "pool.field.slot-idle-days": {
      en: "Remove unused checkout slots after (days)",
      ko: "미사용 체크아웃 슬롯 삭제 기준(일)",
    },
    "pool.field.min-cpu": {
      en: "Minimum free CPU (%)",
      ko: "최소 여유 CPU(%)",
    },
    "pool.field.cpu-count": {
      en: "CPU count",
      ko: "CPU 수",
    },
    "pool.field.cpu-multiplier": {
      en: "CPU multiplier",
      ko: "CPU 배수",
    },
    "pool.field.budget-total": {
      en: "Budget: total workers",
      ko: "budget: 전체 worker 수",
    },
    "pool.field.budget-sweep": {
      en: "Budget: sweep width",
      ko: "budget: 스윕 폭",
    },
    "pool.field.budget-targeted": {
      en: "Budget: targeted width",
      ko: "budget: 표적 실행 폭",
    },
    "pool.field.uv-certs": {
      en: "uv setup uses system certificates",
      ko: "uv setup에 시스템 인증서 사용",
    },
    "pool.field.allow-commands": {
      en: "Runs commands that are not pytest",
      ko: "pytest가 아닌 명령 실행",
    },
    "pool.change.pending": {
      en: "Change requested {ago} ago; waiting for the worker's next heartbeat.",
      ko: "{ago} 전에 변경을 요청했습니다. worker의 다음 heartbeat를 기다리는 중입니다.",
    },
    "pool.change.applied": {
      en: "Last request applied {ago} ago.",
      ko: "마지막 요청이 {ago} 전에 적용되었습니다.",
    },
    "pool.change.rejected": {
      en: "Last request refused {ago} ago: {reasons}",
      ko: "마지막 요청이 {ago} 전에 거절되었습니다: {reasons}",
    },
    "pool.change.last": {
      en: "Last change by {by}, {ago} ago.",
      ko: "마지막 변경 주체: {by}, {ago} 전.",
    },
    "pool.change.local": {
      en: "the worker machine",
      ko: "worker 머신",
    },
    "pool.error.unreachable": {
      en: "The daemon did not answer.",
      ko: "데몬이 응답하지 않았습니다.",
    },
    "pool.error.no-change": {
      en: "Nothing differs from the worker's reported values.",
      ko: "worker가 보고한 값과 다른 항목이 없습니다.",
    },
    "pool.error.not-a-number": {
      en: "{field} must be a number.",
      ko: "{field}은(는) 숫자여야 합니다.",
    },
    "pool.leases.ended.note": {
      en: "The latest {n} finished leases. Older logs, within the retention limit, are read with the CLI: claunch window pool log <lease>",
      ko: "최근 끝난 lease {n}건입니다. 그보다 오래된 로그는 보존 한도 안에서 CLI로 읽습니다: claunch window pool log <lease>",
    },
    "pool.leases.checkout-failed": {
      en: "Checkout failed with the same error; the request ran on this machine: {error}",
      ko: "같은 오류로 체크아웃에 실패하여 요청을 이 머신에서 실행했습니다: {error}",
    },
    "pool.leases.ended.at": {
      en: "ended {age} ago",
      ko: "{age} 전 종료",
    },
    "pool.lease.leased": {
      en: "leased",
      ko: "배정됨",
    },
    "pool.lease.age": {
      en: "issued {age} ago",
      ko: "배정 {age} 전",
    },
    "pool.lease.progress": {
      en: "last progress {age} ago",
      ko: "마지막 진행 보고 {age} 전",
    },
    "pool.lease.return": {
      en: "Return",
      ko: "반환",
    },
    "pool.lease.skip": {
      en: "Skip",
      ko: "건너뛰기",
    },
    "pool.lease.reject": {
      en: "Reject",
      ko: "거부",
    },
    "pool.lease.activity.age": {
      en: "{age} in this phase",
      ko: "이 단계 {age}째",
    },
    "pool.lease.activity.pid": {
      en: "pid {pid}",
      ko: "pid {pid}",
    },
    "pool.lease.activity.pytest": {
      en: "pytest {percent}%",
      ko: "pytest {percent}%",
    },
    "pool.lease.activity.pytest-total": {
      en: "pytest {percent}% of {total}",
      ko: "pytest {total}건 중 {percent}%",
    },
    "pool.lease.activity.collected": {
      en: "pytest collected {total}",
      ko: "pytest {total}건 수집",
    },
    "pool.lease.activity.idle": {
      en: "last output {age} ago",
      ko: "마지막 출력 {age} 전",
    },
    "pool.lease.activity.exited": {
      en: "process ended",
      ko: "프로세스 종료됨",
    },
    "pool.log.show": {
      en: "Log",
      ko: "로그",
    },
    "pool.log.hide": {
      en: "Hide log",
      ko: "로그 닫기",
    },
    "pool.log.loading": {
      en: "Reading the log…",
      ko: "로그를 읽는 중…",
    },
    "pool.log.empty": {
      en: "No output yet.",
      ko: "아직 출력이 없습니다.",
    },
    "pool.log.following": {
      en: "following: {size} bytes",
      ko: "이어 읽는 중: {size}바이트",
    },
    "pool.log.ended": {
      en: "{size} bytes",
      ko: "{size}바이트",
    },
    "pool.log.dropped": {
      en: "[{n} bytes not kept]",
      ko: "[{n}바이트 보관되지 않음]",
    },
    "pool.lease.confirm.return": {
      en: "Return this lease? The job goes back to the window queue and this worker is not offered it again. The worker stops at its next report.",
      ko: "이 lease를 반환할까요? 작업은 창 대기열로 돌아가고 이 worker에게는 다시 배정하지 않습니다. worker는 다음 보고 때 멈춥니다.",
    },
    "pool.lease.confirm.skip": {
      en: "Skip this lease? The job goes back to the window queue with one attempt counted, and the worker stops at its next report.",
      ko: "이 lease를 건너뛸까요? 작업은 시도 1회가 더해진 채 창 대기열로 돌아가고, worker는 다음 보고 때 멈춥니다.",
    },
    "pool.lease.confirm.reject": {
      en: "Reject this run? The request runs locally instead, and the worker stops at its next report.",
      ko: "이 실행을 거부할까요? 요청은 이 머신에서 실행되고, worker는 다음 보고 때 멈춥니다.",
    },
    "pool.lease.remove": {
      en: "Remove record",
      ko: "기록 삭제",
    },
    "pool.lease.confirm.remove": {
      en: "Remove the ended lease record {lease} from the list? Its log is kept until the retention limit.",
      ko: "끝난 lease {lease} 기록을 목록에서 삭제할까요? 로그는 보존 한도까지 남습니다.",
    },
    "pool.job.run-here": {
      en: "Run here",
      ko: "로컬로 실행",
    },
    "pool.job.confirm.run-here": {
      en: "Run this waiting job here instead of leaving it for a worker?",
      ko: "worker를 기다리는 이 작업을 대신 이 머신에서 실행할까요?",
    },
    "pool.notice.title": {
      en: "Test worker asks to register",
      ko: "테스트 worker 등록 요청",
    },
    "pool.notice.sub": {
      en: "{name} ({platform}, v{version}) waits for approval on the Window page.",
      ko: "{name}({platform}, v{version})이(가) Window 페이지에서 승인을 기다립니다.",
    },
    "pool.setting.title": {
      en: "Test worker pool",
      ko: "테스트 worker 풀",
    },
    "pool.setting.intro": {
      en: "Daemon settings of the pool (daemon.pool_enabled, pool_heartbeat, pool_lease_timeout, pool_lease_limit, pool_worker_timeout). A saved value applies on the next request or reaper pass, no restart needed.",
      ko: "풀의 데몬 설정입니다(daemon.pool_enabled, pool_heartbeat, pool_lease_timeout, pool_lease_limit, pool_worker_timeout). 저장한 값은 다음 요청 또는 회수 주기부터 적용되며 재기동이 필요 없습니다.",
    },
    "pool.setting.default": {
      en: "default {value}",
      ko: "기본값 {value}",
    },
    "pool.unit.seconds": {
      en: "seconds",
      ko: "초",
    },
    "pool.setting.enabled": {
      en: "Pool enabled",
      ko: "풀 사용",
    },
    "pool.setting.enabled-detail": {
      en: "Off makes every /pool request answer 503 pool_disabled: workers get no jobs and cannot register. Records and running leases are kept.",
      ko: "끄면 모든 /pool 요청이 503 pool_disabled로 응답합니다. worker는 작업을 받지 못하고 등록할 수 없으며, 등록부 기록과 실행 중 lease는 유지됩니다.",
    },
    "pool.setting.heartbeat": {
      en: "Heartbeat interval",
      ko: "heartbeat 주기",
    },
    "pool.setting.heartbeat-detail": {
      en: "Seconds between a worker's heartbeats, handed to the worker in each answer. Also the interval of the registry's reclaim pass. Range 1-3600.",
      ko: "worker가 heartbeat를 보내는 간격(초)이며 매 응답으로 worker에 전달됩니다. 등록부의 회수 주기이기도 합니다. 범위 1-3600.",
    },
    "pool.setting.lease-timeout": {
      en: "Lease timeout",
      ko: "lease 회수 시간",
    },
    "pool.setting.lease-timeout-detail": {
      en: "A lease with no heartbeat, progress or result for this long is reclaimed and its job returns to the queue. Not the lease run limit below, which caps how long a lease may run. Range 1-86400.",
      ko: "heartbeat, 진행 보고, 결과가 이 시간 동안 없는 lease는 회수되고 작업은 큐로 돌아갑니다. 실행 시간을 제한하는 아래의 lease 실행 상한과 다른 값입니다. 범위 1-86400.",
    },
    "pool.setting.lease-limit": {
      en: "Lease run limit",
      ko: "lease 실행 상한",
    },
    "pool.setting.lease-limit-detail": {
      en: "The longest a lease may run from its start, even while its worker keeps reporting. Past it the worker ends the lease's processes, reports a timeout and frees its budget. Not the lease timeout above, which reclaims a lease that has gone silent. A job's own timeout still applies; the smaller ends the run. Range 60-604800.",
      ko: "lease가 시작된 뒤 worker가 계속 보고하더라도 실행할 수 있는 최대 시간입니다. 넘으면 worker가 lease의 프로세스를 종료하고 timeout을 보고한 뒤 budget을 반납합니다. 응답이 끊긴 lease를 회수하는 위의 lease 회수 시간과 다른 값입니다. 작업 자체의 timeout도 그대로 적용되며 더 짧은 쪽이 실행을 끝냅니다. 범위 60-604800.",
    },
    "pool.setting.worker-timeout": {
      en: "Worker timeout",
      ko: "worker 무응답 시간",
    },
    "pool.setting.worker-timeout-detail": {
      en: "A worker with no heartbeat for this long is shown offline. Range 1-86400.",
      ko: "heartbeat가 이 시간 동안 없는 worker는 오프라인으로 표시됩니다. 범위 1-86400.",
    },
    "pool.setting.schedule": {
      en: "Lend queued test runs to workers",
      ko: "대기 중인 테스트 실행을 worker에 맡김",
    },
    "pool.setting.schedule-detail": {
      en: "Off lends nothing: every request runs on this machine (pool_schedule).",
      ko: "끄면 아무것도 맡기지 않고 모든 요청을 이 머신에서 실행합니다(pool_schedule).",
    },
    "pool.dispatch.title": {
      en: "Dispatch order",
      ko: "배정 순서",
    },
    "pool.dispatch.intro": {
      en: "A run (sweep, shard or targeted) goes to the first slot in this list that has room for it, without waiting; a full slot is skipped. A worker the list does not name follows it, and local is last when it is left out. A run the pool may not take (no measuring ref, run from a subdirectory) runs here whatever the list says.",
      ko: "실행(스윕·shard·표적)은 이 목록에서 빈 용량이 있는 첫 자리에 기다리지 않고 배정됩니다. 찬 자리는 건너뜁니다. 목록에 없는 worker는 목록 뒤에 붙고, local을 뺀 경우 local이 마지막입니다. pool이 맡을 수 없는 실행(측정 ref 없음, 하위 디렉터리 실행)은 목록과 무관하게 이 머신에서 실행됩니다.",
    },
    "pool.dispatch.local": {
      en: "local (this machine)",
      ko: "local (이 머신)",
    },
    "pool.dispatch.to-worker": {
      en: "to the worker row",
      ko: "워커 줄로 이동",
    },
    "pool.dispatch.unregistered": {
      en: "no worker with this id is registered; it is skipped",
      ko: "이 id의 worker가 등록되어 있지 않아 건너뜁니다",
    },
    "pool.dispatch.up": {
      en: "Move up",
      ko: "위로",
    },
    "pool.dispatch.down": {
      en: "Move down",
      ko: "아래로",
    },
    "pool.dispatch.remove": {
      en: "Remove",
      ko: "제거",
    },
    "pool.dispatch.decisions": {
      en: "Recent placements",
      ko: "최근 배정",
    },
    "pool.dispatch.none": {
      en: "No request has been placed since the daemon started.",
      ko: "데몬이 시작된 뒤 배정된 요청이 없습니다.",
    },
    "pool.dispatch.waits": {
      en: "waits (no slot had room)",
      ko: "대기 (빈 자리 없음)",
    },
    "pool.dispatch.decision": {
      en: "{at} {kind} {label} -> {slot}",
      ko: "{at} {kind} {label} -> {slot}",
    },
    "pool.setting.stall-timeout": {
      en: "Stall limit",
      ko: "정지 회수 시간",
    },
    "pool.setting.stall-timeout-detail": {
      en: "A lease whose worker still beats but reported no phase and no output for this long is reclaimed, in any phase but testing. Range 60-604800.",
      ko: "worker가 heartbeat는 보내지만 단계 보고와 출력이 이 시간 동안 없는 lease를 testing 외의 단계에서 회수합니다. 범위 60-604800.",
    },
    "pool.setting.stall-timeout-testing": {
      en: "Stall limit in testing",
      ko: "testing 단계 정지 회수 시간",
    },
    "pool.setting.stall-timeout-testing-detail": {
      en: "The same limit while the lease is in its testing phase; it has to cover a whole suite. Range 60-604800.",
      ko: "lease가 testing 단계일 때의 같은 기준입니다. 스위트 전체 실행 시간을 덮어야 합니다. 범위 60-604800.",
    },
    "pool.setting.stall-timeout-checkout": {
      en: "Stall limit in checkout",
      ko: "checkout 단계 정지 회수 시간",
    },
    "pool.setting.stall-timeout-checkout-detail": {
      en: "The same limit while the lease is in its checkout phase. Each lease records how long its checkout took (checkout_seconds). Range 60-604800.",
      ko: "lease가 checkout 단계일 때의 같은 기준입니다. lease마다 체크아웃 소요 시간(checkout_seconds)이 기록됩니다. 범위 60-604800.",
    },
    "pool.setting.checkout-repeat": {
      en: "Checkout failures with the same error",
      ko: "같은 오류의 체크아웃 실패 횟수",
    },
    "pool.setting.checkout-repeat-detail": {
      en: "When this many slots of one lease fail to check out with the same error, the worker stops trying slots and the lease ends checkout-failed; the request runs on this machine. Range 1-64.",
      ko: "한 lease에서 이 수만큼의 슬롯이 같은 오류로 체크아웃에 실패하면 worker가 슬롯 시도를 멈추고 lease는 checkout-failed로 끝납니다. 요청은 이 머신에서 실행됩니다. 범위 1-64.",
    },
    "pool.setting.checkout-fail-cooldown": {
      en: "Checkout failure cooldown",
      ko: "체크아웃 실패 후 제외 시간",
    },
    "pool.setting.checkout-fail-cooldown-detail": {
      en: "How long a worker whose lease ended checkout-failed takes no request of the same workspace and commit. Range 1-604800.",
      ko: "lease가 checkout-failed로 끝난 worker에게 같은 workspace·commit의 요청을 주지 않는 시간입니다. 범위 1-604800.",
    },
    "pool.setting.baseline-retry-interval": {
      en: "Baseline retry interval",
      ko: "baseline 재시도 간격",
    },
    "pool.setting.baseline-retry-interval-detail": {
      en: "A baseline attempt that ended without a result is offered again after this long, up to the attempt limit. Range 1-86400.",
      ko: "결과 없이 끝난 baseline 시도는 이 시간이 지난 뒤 다시 제시되며, 시도 횟수 상한까지 반복합니다. 범위 1-86400.",
    },
    "pool.setting.max-attempts": {
      en: "Attempts before running here",
      ko: "이 머신에서 실행하기 전 시도 횟수",
    },
    "pool.setting.max-attempts-detail": {
      en: "After this many give-backs the request runs on this machine. Whole number, 1-20.",
      ko: "worker가 이 횟수만큼 되돌려 주면 요청을 이 머신에서 실행합니다. 정수, 1-20.",
    },
    "pool.setting.claim-timeout": {
      en: "Claim timeout",
      ko: "수령 제한 시간",
    },
    "pool.setting.claim-timeout-detail": {
      en: "A job no worker takes within this time goes back to its place in the queue. Range 1-86400.",
      ko: "이 시간 안에 어떤 worker도 가져가지 않은 작업은 큐의 원래 자리로 돌아갑니다. 범위 1-86400.",
    },
    "pool.setting.remotes": {
      en: "Remotes to push to",
      ko: "push 대상 remote",
    },
    "pool.setting.remotes-detail": {
      en: "Per workspace, the remote a job's commit is pushed to before a worker fetches it: workspace=remote pairs separated by commas, * for every other workspace (e.g. claude-launcher=github.ncsoft.com, *=origin). A workspace with no entry and no * uses origin. The worker's clone must fetch from the same repository.",
      ko: "worker가 가져가기 전에 작업의 커밋을 push할 remote를 workspace마다 정합니다. 쉼표로 구분한 workspace=remote 쌍이고, *는 나머지 모든 workspace입니다(예: claude-launcher=github.ncsoft.com, *=origin). 항목도 *도 없는 workspace는 origin을 씁니다. worker clone은 같은 저장소에서 fetch해야 합니다.",
    },
    "pool.setting.remotes-empty": {
      en: "origin for every workspace",
      ko: "모든 workspace에 origin",
    },
    "pool.setting.push-protected": {
      en: "Baseline branches",
      ko: "기준 실행 브랜치 후보",
    },
    "pool.setting.push-protected-detail": {
      en: "Separated by commas, at most 50. Branches a baseline run may measure when the remote has no HEAD; test requests push only their own measuring ref.",
      ko: "쉼표로 구분하며 최대 50개입니다. 원격에 HEAD가 없을 때 기준 실행이 측정할 수 있는 브랜치이고, 테스트 요청은 자기 측정 ref만 push합니다.",
    },
    "pool.setting.push-timeout": {
      en: "Push timeout",
      ko: "push 제한 시간",
    },
    "pool.setting.push-timeout-detail": {
      en: "A push or delete that takes longer is given up. Range 1-3600.",
      ko: "이 시간을 넘는 push·삭제는 포기합니다. 범위 1-3600.",
    },
    "pool.setting.ref-grace": {
      en: "Orphan ref grace",
      ko: "어느 요청도 가리키지 않는 ref의 유예",
    },
    "pool.setting.ref-grace-detail": {
      en: "A ref no request or job accounts for is deleted after this long. Range 1-604800.",
      ko: "어느 요청·job도 가리키지 않는 ref는 이 시간이 지나면 삭제합니다. 범위 1-604800.",
    },
    "pool.setting.ref-sweep": {
      en: "Orphan ref check interval",
      ko: "남은 ref 점검 간격",
    },
    "pool.setting.ref-sweep-detail": {
      en: "How often leftover refs are looked for. Range 1-86400.",
      ko: "남은 ref를 찾는 주기입니다. 범위 1-86400.",
    },
    "pool.setting.snapshot-untracked": {
      en: "Send snapshots with untracked files",
      ko: "untracked 파일이 든 스냅샷 전달",
    },
    "pool.setting.snapshot-untracked-detail": {
      en: "When off, a request whose snapshot carries untracked files runs here and is not sent to a worker.",
      ko: "끄면 untracked 파일이 든 스냅샷의 요청은 worker에 넘기지 않고 이 머신에서 실행합니다.",
    },
    "pool.unit.bytes": {
      en: "bytes",
      ko: "바이트",
    },
    "pool.unit.days": {
      en: "days",
      ko: "일",
    },
    "pool.setting.log-lease-bytes": {
      en: "Test output log per lease",
      ko: "lease별 테스트 출력 로그",
    },
    "pool.setting.log-lease-bytes-detail": {
      en: "The most of a lease's testing-phase output kept on this daemon. Past it the oldest part is dropped and the log keeps its newest three quarters. Range 65536-67108864.",
      ko: "lease의 테스트 단계 출력을 이 데몬에 보관하는 최대 크기입니다. 넘으면 오래된 앞부분을 버리고 최근 3/4을 남깁니다. 범위 65536-67108864.",
    },
    "pool.setting.log-phase-bytes": {
      en: "Other phase logs per lease",
      ko: "lease별 다른 단계 로그",
    },
    "pool.setting.log-phase-bytes-detail": {
      en: "The same limit for each of the fetching, checkout, setup and reporting phases. Range 16384-16777216.",
      ko: "fetching·checkout·setup·reporting 단계 각각의 같은 한도입니다. 범위 16384-16777216.",
    },
    "pool.setting.log-worker-bytes": {
      en: "Worker process log",
      ko: "worker 프로세스 로그",
    },
    "pool.setting.log-worker-bytes-detail": {
      en: "The most of each worker's own log (registration, heartbeat failures, policy decisions, errors) kept here. Range 16384-67108864.",
      ko: "worker마다 자기 로그(등록, heartbeat 실패, 정책 판정, 예외)를 보관하는 최대 크기입니다. 범위 16384-67108864.",
    },
    "pool.setting.log-keep-days": {
      en: "Log retention",
      ko: "로그 보존 기간",
    },
    "pool.setting.log-keep-days-detail": {
      en: "Logs of finished leases and of workers older than this are deleted. A running lease's log is never deleted. Range 0.04-365.",
      ko: "끝난 lease와 worker의 로그 중 이보다 오래된 것은 삭제합니다. 실행 중인 lease의 로그는 삭제하지 않습니다. 범위 0.04-365.",
    },
    "pool.setting.log-total-bytes": {
      en: "Total log size",
      ko: "로그 전체 크기",
    },
    "pool.setting.log-total-bytes-detail": {
      en: "When all pool logs together are larger, the oldest are deleted until they fit, except running leases. Range 1048576-68719476736.",
      ko: "풀 로그 전체가 이보다 크면 실행 중인 lease를 제외하고 오래된 것부터 삭제합니다. 범위 1048576-68719476736.",
    },
    "pool.refs.title": {
      en: "Measuring refs",
      ko: "측정 ref",
    },
    "pool.refs.intro": {
      en: "Local refs/claunch/window/* and remote refs/claunch/pool/* of test requests. An orphan is a ref no request or job accounts for; it is deleted automatically after {grace} s.",
      ko: "테스트 요청의 로컬 refs/claunch/window/*와 원격 refs/claunch/pool/*입니다. orphan은 어느 요청·job도 가리키지 않는 ref이며 {grace}초 뒤 자동으로 삭제됩니다.",
    },
    "pool.refs.reload": {
      en: "Reload",
      ko: "새로 읽기",
    },
    "pool.refs.clean-all": {
      en: "Delete all orphans ({n})",
      ko: "orphan 모두 삭제 ({n})",
    },
    "pool.refs.none": {
      en: "No refs.",
      ko: "ref가 없습니다.",
    },
    "pool.refs.local": {
      en: "local",
      ko: "로컬",
    },
    "pool.refs.remote": {
      en: "remote {remote}",
      ko: "원격 {remote}",
    },
    "pool.refs.state-orphan": {
      en: "orphan",
      ko: "orphan",
    },
    "pool.refs.state-live": {
      en: "in use",
      ko: "사용 중",
    },
    "pool.refs.state-unreachable": {
      en: "remote unreachable",
      ko: "원격에 연결할 수 없음",
    },
    "pool.refs.delete": {
      en: "Delete",
      ko: "삭제",
    },
    "pool.setting.require-os": {
      en: "Required OS",
      ko: "필수 OS",
    },
    "pool.setting.require-wsl": {
      en: "Required WSL",
      ko: "필수 WSL 여부",
    },
    "pool.setting.require-python": {
      en: "Required Python",
      ko: "필수 Python",
    },
    "pool.setting.require-detail": {
      en: "Only workers matching all set conditions take a job (pool_require_platform). All three unset means any platform. Python is major.minor, like 3.12.",
      ko: "설정한 조건을 모두 만족하는 worker만 작업을 받습니다(pool_require_platform). 셋 다 비우면 모든 플랫폼입니다. Python은 3.12 같은 major.minor입니다.",
    },
    "pool.setting.any": {
      en: "any",
      ko: "제한 없음",
    },
    "pool.setting.yes": {
      en: "yes",
      ko: "예",
    },
    "pool.setting.no": {
      en: "no",
      ko: "아니오",
    },
    "pool.baselines.intro": {
      en: "Each platform's baseline is a run of the workspace's tests before a worker of that platform takes jobs of it. The failures listed were already failing there, so a later run does not count them as new.",
      ko: "플랫폼별 기준 실행은 그 플랫폼의 worker가 워크스페이스의 작업을 받기 전에 테스트를 돌린 결과입니다. 목록의 실패는 그 플랫폼에서 이미 실패하던 것이므로 이후 실행에서 새 실패로 세지 않습니다.",
    },
    "pool.baselines.state.requested": {
      en: "requested",
      ko: "요청됨",
    },
    "pool.baselines.state.running": {
      en: "running",
      ko: "실행 중",
    },
    "pool.baselines.state.ready": {
      en: "ready",
      ko: "준비됨",
    },
    "pool.baselines.state.failed": {
      en: "failed",
      ko: "실패",
    },
    "pool.baselines.failures": {
      en: "{n} known failures",
      ko: "기존 실패 {n}건",
    },
    "pool.baselines.passing": {
      en: "{n} now passing",
      ko: "이제 통과 {n}건",
    },
    "pool.baselines.behind": {
      en: "{n} commits behind the branch tip",
      ko: "브랜치 tip보다 {n}커밋 뒤",
    },
    "pool.baselines.rerun-open": {
      en: "A new run is {state}",
      ko: "새 실행이 {state} 상태",
    },
    "pool.baselines.rerun": {
      en: "Run again",
      ko: "다시 실행",
    },
    "pool.baselines.recover": {
      en: "Run again to recover",
      ko: "복구를 위해 다시 실행",
    },
    "pool.baselines.reason": {
      en: "Why it failed",
      ko: "실패 사유",
    },
    "pool.baselines.rerun-failed": {
      en: "The last rerun failed: {reason}",
      ko: "마지막 재실행이 실패했습니다: {reason}",
    },
    "pool.baselines.finished": {
      en: "finished {age} ago",
      ko: "{age} 전 완료",
    },
    "pool.baselines.no-commit": {
      en: "no commit yet",
      ko: "커밋 없음",
    },
    "pool.baselines.attempt": {
      en: "Attempt {n} ended without a result: {reason}. Next attempt: {next}.",
      ko: "{n}번째 시도가 결과 없이 끝났습니다: {reason}. 다음 시도: {next}.",
    },
    "pool.baselines.due": {
      en: "now",
      ko: "곧",
    },
    "pool.fact.started": {
      en: "Started {at} ({ago} ago)",
      ko: "기동 {at} ({ago} 전)",
    },
    "pool.fact.started-unknown": {
      en: "Start time unknown: this worker is older than the field and shows it after its machine's code is updated",
      ko: "기동 시각 알 수 없음: 이 필드가 없는 이전 버전 worker이며, worker 머신의 코드를 갱신하면 표시됩니다",
    },
    "pool.baselines.state.none": {
      en: "none",
      ko: "없음",
    },
    "pool.baselines.none-hint": {
      en: "No baseline of this workspace on {platform} exists yet, so no action is needed. The daemon asks for one when a test request for this workspace (sweep, shard or targeted run) from a client that can lend a measuring ref reaches the pool while this worker is online; there is no button for a pair with no record.",
      ko: "이 워크스페이스의 {platform} 기준 실행이 아직 없으므로 조치할 것은 없습니다. 측정 ref를 넘길 수 있는 클라이언트의 이 워크스페이스 테스트 요청(sweep·shard·표적 실행)이 풀에 오고 이 워커가 online이면 데몬이 요청합니다. 기록이 없는 쌍에는 버튼이 없습니다.",
    },
    "pool.baselines.restart-note": {
      en: "Restarting the worker does not clear a failed baseline; only a new run does.",
      ko: "worker를 재시작해도 실패한 기준 실행은 지워지지 않습니다. 다시 실행해야 바뀝니다.",
    },
    "pool.baselines.rerun-refused": {
      en: "Run again was refused: {reason}",
      ko: "다시 실행이 거절되었습니다: {reason}",
    },
    "pool.baselines.delete": {
      en: "Remove record",
      ko: "기록 삭제",
    },
    "pool.baselines.confirm.delete": {
      en: "Remove the baseline record of {workspace} on {platform}? Its known-failure list and history are deleted; a new baseline is asked for the next time a pytest request for that workspace reaches the pool.",
      ko: "{workspace}의 {platform} 기준 실행 기록을 삭제할까요? 기존 실패 목록과 이력이 지워지고, 다음에 이 워크스페이스의 pytest 요청이 풀에 오면 기준 실행을 다시 요청합니다.",
    },
    "pool.blocker.offline": {
      en: "Start the worker (claunch worker) on {name}'s machine; it reconnects by itself.",
      ko: "{name} 머신에서 worker(claunch worker)를 실행하세요. 연결은 자동으로 다시 맺어집니다.",
    },
    "pool.blocker.policy": {
      en: "Wait until {name}'s machine is idle, or change its mode and limits with Edit on this row.",
      ko: "{name} 머신이 유휴 상태가 될 때까지 기다리거나, 이 행의 편집에서 모드와 한도를 바꾸세요.",
    },
    "pool.blocker.platform": {
      en: "Change pool_require_platform in the pool settings card below, or use a worker of the required platform.",
      ko: "아래 풀 설정 카드에서 pool_require_platform을 바꾸거나 요구한 플랫폼의 worker를 사용하세요.",
    },
    "pool.blocker.workspace": {
      en: "Add workspace {workspace} to the allowed workspaces in {name}'s worker settings on its machine.",
      ko: "{name} 머신의 worker 설정에서 허용 워크스페이스에 {workspace}를 추가하세요.",
    },
    "pool.blocker.budget": {
      en: "Nothing to do: every slot is in use by a running lease below, and the worker takes work again when one ends.",
      ko: "할 일 없음: 모든 슬롯을 아래의 실행 중 lease가 쓰고 있으며, 하나가 끝나면 다시 배정됩니다.",
    },
    "pool.blocker.baseline-none": {
      en: "No baseline of {workspace} exists yet; no action is needed. One is asked for when a test request for {workspace} (sweep, shard or targeted run) reaches the pool.",
      ko: "{workspace}의 기준 실행이 아직 없으므로 조치할 것은 없습니다. {workspace}의 테스트 요청(sweep·shard·표적 실행)이 풀에 오면 요청됩니다.",
    },
    "pool.blocker.baseline-failed": {
      en: "Press the run-again button on the {workspace} line below.",
      ko: "아래 {workspace} 줄의 다시 실행 버튼을 누르세요.",
    },
    "pool.blocker.baseline-wait": {
      en: "Nothing to press: the {workspace} baseline is already asked for or running, and the worker takes work when it is ready.",
      ko: "누를 것 없음: {workspace} 기준 실행이 이미 요청되었거나 실행 중이며, 준비되면 배정됩니다.",
    },
    "pool.tree.fold": {
      en: "Fold",
      ko: "접기",
    },
    "pool.tree.unfold": {
      en: "Unfold",
      ko: "펼치기",
    },
    "pool.tree.summary": {
      en: "{workspaces} workspace(s) · {leases} lease(s) running",
      ko: "작업공간 {workspaces}개 · 실행 중 lease {leases}건",
    },
    "pool.tree.no-workspaces": {
      en: "This worker allows no workspace.",
      ko: "이 worker가 허용한 작업공간이 없습니다.",
    },
    "pool.actions.title": {
      en: "Needs action",
      ko: "조치 필요",
    },
    "pool.actions.none": {
      en: "Nothing waits for a person: no registration to decide, no online worker kept out of assignment, no failed baseline.",
      ko: "사람이 할 조치가 없습니다. 결정할 등록 요청, 배정에서 빠진 온라인 worker, 실패한 기준 실행이 없습니다.",
    },
    "pool.actions.pending": {
      en: "Registration to decide: {name}",
      ko: "승인 대기 worker: {name}",
    },
    "pool.actions.stuck": {
      en: "Online worker not taking work: {name} ({why})",
      ko: "배정에서 빠진 온라인 worker: {name} ({why})",
    },
    "pool.reason.offline": {
      en: "offline",
      ko: "연결이 끊김",
    },
    "pool.reason.not_approved": {
      en: "not approved",
      ko: "승인되지 않음",
    },
    "pool.reason.policy": {
      en: "its machine policy refuses work",
      ko: "머신 정책이 작업을 받지 않음",
    },
    "pool.reason.platform": {
      en: "platform does not match pool_require_platform",
      ko: "요구 플랫폼과 맞지 않음",
    },
    "pool.reason.workspace": {
      en: "workspace {workspace} is not allowed",
      ko: "작업공간 {workspace}이(가) 허용되지 않음",
    },
    "pool.reason.baseline": {
      en: "baseline of {workspace} is not ready",
      ko: "{workspace} 기준 실행이 준비되지 않음",
    },
    "pool.actions.stalled": {
      en: "Baseline {state} but nothing can carry it on: {workspace} on {platform} (no online worker allows it, no active lease)",
      ko: "기준 실행이 {state} 상태이나 진행할 worker 없음: {workspace} ({platform}) — 이를 허용한 온라인 worker와 활성 lease가 없습니다",
    },
    "pool.actions.failed": {
      en: "Failed baseline: {workspace} on {platform}",
      ko: "실패한 기준 실행: {workspace} ({platform})",
    },
    "pool.unbound.title": {
      en: "Not tied to a worker",
      ko: "worker에 매이지 않은 항목",
    },
    "pool.unbound.note": {
      en: "Baselines no approved worker serves (its worker is revoked or removed) and leases of workers no longer listed.",
      ko: "승인된 worker가 맡지 않는 기준 실행(worker가 회수되었거나 삭제됨)과 목록에 없는 worker의 lease입니다.",
    },
    "pool.jobs.title": {
      en: "Jobs waiting for a worker",
      ko: "worker를 기다리는 작업",
    },
    "pool.worker.not-taking": {
      en: "Not taking work now:",
      ko: "지금 배정되지 않는 사유:",
    },
    "pool.baselines.failed-hint": {
      en: "No worker of this platform takes jobs of this workspace until a baseline is ready.",
      ko: "기준 실행이 준비되기 전에는 이 플랫폼의 worker가 이 워크스페이스의 작업을 받지 않습니다.",
    },
    /* The Window page's limits editor (claunch-lwhat). Every value on its own
       is a number nobody can read, so each row carries the sentence that says
       what changing it does; the groups follow the order the arbiter spends
       the budget in. */
    "window.limits.intro": {
      en: "These limits apply to every daemon on this machine. Changes are kept in this machine's window state; a cleared field returns to the window_* value in this daemon's config.",
      ko: "이 값들은 이 머신의 모든 데몬에 적용됩니다. 변경은 이 머신의 창 상태에 저장되고, 비운 칸은 이 데몬 설정의 window_* 값으로 돌아갑니다.",
    },
    "window.limits.intro.published": {
      en: "Set on the main daemon ({owner}). This daemon uses the values it published; change them on the main daemon's Window page.",
      ko: "메인 데몬({owner})이 정한 값입니다. 이 데몬은 그 값을 그대로 쓰며, 바꾸려면 메인 데몬의 Window 페이지에서 바꿉니다.",
    },
    "window.limits.intro.local": {
      en: "No main daemon has published limits yet, so this daemon uses its own config. Change them on the main daemon's Window page.",
      ko: "아직 한도를 배포한 메인 데몬이 없어 이 데몬은 자기 설정을 씁니다. 바꾸려면 메인 데몬의 Window 페이지에서 바꿉니다.",
    },
    "window.limits.n-one-note": {
      en: "Why most runs say -n 1: RECOMMENDED WORKERS is the -n the next grant would get. A new grant's width is the smallest of its class width, the width it asked for and the free room in the lane its class uses, and never below 1. A targeted run uses lanes A and C together, so once those are full the next targeted run starts at 1 even when WORKER BUDGET still has workers left. It also becomes 1 when the workers in use (the first number of WORKER BUDGET) reach or pass the budget (the second). The budget only narrows new grants and never takes workers back from a grant already held, so that state lasts until the long-held grants end. To run wider, raise Worker budget or lane A (a change applies to the next grant), Skip a long-held grant in Holders to release it, or run fewer things at once. This paragraph is read-only and changes no value.",
      ko: "실행이 -n 1로 보이는 이유: RECOMMENDED WORKERS가 다음 부여가 받을 -n입니다. 새 부여의 폭은 「그 종류의 폭」, 「요청한 폭」, 「그 종류가 쓰는 레인의 빈 자리」 가운데 가장 작은 값이고, 최소 1입니다. 표적 실행은 레인 A와 C를 함께 쓰므로 그 자리가 다 차면 WORKER BUDGET이 남아 있어도 다음 표적 실행은 1로 시작합니다. 사용 중인 작업자 수(WORKER BUDGET의 앞 숫자)가 예산(뒤 숫자)에 닿거나 넘어도 1이 됩니다. 예산은 새 부여의 폭만 줄이고 이미 잡힌 부여를 회수하지 않으므로, 그 상태는 오래 잡힌 부여가 끝날 때까지 유지됩니다. 더 넓게 돌리려면 Worker budget이나 레인 A 값을 올리거나(바꾼 값은 다음 부여부터 적용됩니다), Holder에서 오래 잡힌 부여를 Skip으로 회수하거나, 동시에 도는 실행 수를 줄입니다. 이 문단은 읽기 전용 설명이며 어떤 값도 바꾸지 않습니다.",
    },
    "window.limits.group.cap": {
      en: "How many run at once",
      ko: "동시에 도는 수",
    },
    "window.limits.group.width": {
      en: "Workers per run",
      ko: "실행 하나가 쓰는 작업자 수",
    },
    "window.limits.group.lanes": {
      en: "Reserved workers per lane",
      ko: "레인별로 남겨 두는 작업자 수",
    },
    "window.limits.group.waiting": {
      en: "Per session and waiting",
      ko: "세션당 한도와 대기 순번",
    },
    "window.limit.override-suffix": {
      en: " (override)",
      ko: " (직접 설정)",
    },
    "window.limit.sweep_cap.name": {
      en: "Sweep grants at once",
      ko: "동시에 도는 스윕 수",
    },
    "window.limit.sweep_cap.note": {
      en: "How many whole-suite sweeps may run at the same time; further sweep requests wait in the queue.",
      ko: "전체 스위트 스윕을 동시에 몇 건까지 돌릴지 정합니다. 넘는 요청은 큐에서 기다립니다.",
    },
    "window.limit.targeted_cap.name": {
      en: "Targeted grants at once (0 = off)",
      ko: "동시에 도는 표적 실행 수 (0 = 제한 없음)",
    },
    "window.limit.targeted_cap.note": {
      en: "How many targeted (changed-files) runs may hold the window at the same time across every session; further targeted requests wait in the queue. 0 leaves them uncapped, so the worker budget and the per-session limit are what bound them.",
      ko: "표적(바뀐 파일) 실행을 모든 세션을 합쳐 동시에 몇 건까지 돌릴지 정합니다. 넘는 요청은 큐에서 기다립니다. 0이면 이 상한을 두지 않고, 전체 작업자 예산과 세션당 한도만 남습니다.",
    },
    "window.limit.heavy_cap.name": {
      en: "Heavy runs at once",
      ko: "동시에 도는 무거운 실행 수",
    },
    "window.limit.heavy_cap.note": {
      en: "How many heavy non-pytest runs (UBT, gen_dts, headless editor, PIE, GTest -- `claunch window run --class heavy`) may hold the heavy lane at the same time. They spend no worker budget and do not wait on sweeps or targeted runs.",
      ko: "pytest가 아닌 무거운 실행(UBT, gen_dts, headless 에디터, PIE, GTest — `claunch window run --class heavy`)을 동시에 몇 건까지 돌릴지 정합니다. 작업자 예산을 쓰지 않고, 스윕이나 표적 실행을 기다리지 않습니다.",
    },
    "window.limit.worker_budget.name": {
      en: "Worker budget (0 = off)",
      ko: "전체 작업자 예산 (0 = 제한 없음)",
    },
    "window.limit.worker_budget.note": {
      en: "The most workers every test run on this machine may share. Each run's width is cut to what is left of this budget.",
      ko: "이 머신에서 테스트가 함께 쓸 수 있는 작업자 수의 상한입니다. 실행마다의 폭은 이 예산의 남은 양 안에서 잘립니다.",
    },
    "window.limit.targeted_width.name": {
      en: "Targeted pytest -n",
      ko: "표적 pytest 작업자 수 (-n)",
    },
    "window.limit.targeted_width.note": {
      en: "Workers a targeted (changed-files) pytest run asks for.",
      ko: "바뀐 파일만 도는 표적 pytest가 요청하는 작업자 수입니다.",
    },
    "window.limit.sweep_width.name": {
      en: "Sweep pytest -n",
      ko: "스윕 pytest 작업자 수 (-n)",
    },
    "window.limit.sweep_width.note": {
      en: "Workers a whole-suite sweep asks for.",
      ko: "전체 스위트 스윕이 요청하는 작업자 수입니다.",
    },
    "window.limit.sweep_min_width.name": {
      en: "Narrowest sweep start (-n)",
      ko: "스윕을 시작하는 최소 작업자 수 (-n)",
    },
    "window.limit.sweep_min_width.note": {
      en: "A sweep starts only once the lanes it uses (the worker budget, with the lanes off) have this many workers free; below that it keeps waiting, and the value never exceeds the sweep width. Only when the lane is configured narrower than this does it start at the lane's width.",
      ko: "스윕이 시작하려면 스윕이 쓰는 레인(레인을 끄면 작업자 예산)에 이만큼이 비어 있어야 합니다. 그보다 좁으면 그만큼 빌 때까지 기다리며, 이 값은 스윕 폭(sweep_width)을 넘지 않습니다. 레인 폭이 이 값보다 작게 설정된 경우에만 레인 폭까지 낮춰 시작합니다.",
    },
    "window.limit.lane_targeted.name": {
      en: "Lane A: targeted-only workers (A+B 0 = exclusive sweep)",
      ko: "레인 A — 표적 실행 전용 작업자 (A+B가 0이면 스윕 독점)",
    },
    "window.limit.lane_targeted.note": {
      en: "Workers kept for targeted runs only. 0 together with lane B turns the lanes off, and a sweep then needs the window empty.",
      ko: "표적 실행만 쓰도록 남겨 두는 작업자 수입니다. 레인 B와 함께 0이면 레인을 끄고, 그때 스윕은 창이 완전히 비어야 시작합니다.",
    },
    "window.limit.lane_sweep.name": {
      en: "Lane B: sweep-only workers",
      ko: "레인 B — 스윕 전용 작업자",
    },
    "window.limit.lane_sweep.note": {
      en: "Workers kept for sweeps only, so a sweep can start while targeted runs use theirs.",
      ko: "스윕만 쓰도록 남겨 두는 작업자 수입니다. 표적 실행이 자기 작업자를 쓰는 동안에도 스윕이 시작될 수 있게 합니다.",
    },
    "window.limit.targeted_per_session.name": {
      en: "Targeted grants per session (0 = off)",
      ko: "세션당 표적 실행 수 (0 = 제한 없음)",
    },
    "window.limit.targeted_per_session.note": {
      en: "How many targeted runs one session may hold at the same time.",
      ko: "한 세션이 동시에 쥘 수 있는 표적 실행 수입니다.",
    },
    "window.limit.aging_seconds.name": {
      en: "Wait before a request ranks higher (s, 0 = off)",
      ko: "대기 요청의 순번이 오르는 시간 (초, 0 = 끔)",
    },
    "window.limit.aging_seconds.note": {
      en: "How long a waiting request waits before its queue priority goes up one step. 0 keeps plain arrival order.",
      ko: "대기 요청이 이만큼 기다릴 때마다 큐 우선순위가 한 단계 오릅니다. 0이면 도착 순서 그대로입니다.",
    },
  };

  // A choice made while storage refuses writes lasts for this page.
  let chosen = null;

  function stored() {
    try {
      return root.localStorage ? root.localStorage.getItem(STORAGE_KEY) : null;
    } catch {
      return null;
    }
  }

  function lang() {
    const value = chosen || stored();
    return LANGS.includes(value) ? value : DEFAULT_LANG;
  }

  function setLang(value) {
    if (!LANGS.includes(value)) return false;
    chosen = value;
    try {
      if (root.localStorage) root.localStorage.setItem(STORAGE_KEY, value);
    } catch {
      /* kept for this page only */
    }
    return true;
  }

  function fill(text, vars) {
    if (!vars) return text;
    return text.replace(/\{(\w+)\}/g, (whole, name) =>
      Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : whole);
  }

  function tx(key, vars, fallback) {
    const entry = Object.prototype.hasOwnProperty.call(CATALOG, key) ? CATALOG[key] : null;
    const text = (entry && (entry[lang()] || entry.en)) || fallback || key;
    return fill(String(text), vars);
  }

  root.L10N = { tx, lang, setLang, LANGS, LANG_NAMES, DEFAULT_LANG, STORAGE_KEY, CATALOG };
  root.tx = tx;
})(typeof globalThis !== "undefined" ? globalThis : this);
