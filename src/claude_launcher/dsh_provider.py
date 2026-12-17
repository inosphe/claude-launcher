"""Project a claunch provider into a DeepSeek Harness (dsh) profile.

dsh reads its model provider from a Cordis patch overlay passed with
``--patch``.  claunch owns the profile token and provider bundle, so the
adapter writes a small overlay under the harness's profile home that registers
one custom ``llm-pi-ai`` route (OpenAI-compatible Chat Completions) and sets
the default model, then passes that overlay on every launch.  The token itself
never enters the file: the route names the harness's declared ``token_env``
and the runner puts the managed token into the environment as before.

The same module owns the install-time MCP client patch row so the launcher and
``claunch install`` agree on the file names and row shape.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence

import yaml

from . import provider_spec, providers, routing
from . import profile as profile_mod
from .profile import Profile

ADAPTER = "dsh"

#: Route key registered with dsh-llm-pi-ai; kept distinct from installed
#: pi-ai catalog providers so a custom ``api``/``baseURL``/``models`` row is
#: always the one in effect.
ROUTE_PROVIDER = "claunch-profile"
ROUTE_ROW_ID = "llm-pi-ai-claunch-profile"
ROUTE_ROW_NAME = "@deepseek-ai/dsh-llm-pi-ai/provider"
ROUTE_DISPLAY_NAME = "claunch profile"

#: Files written under the harness profile home (``DSH_HOME``).
PROVIDER_PATCH_FILE = "claunch-provider.patch.yml"
INSTALL_PATCH_FILE = "claunch-install.patch.yml"

#: claunch-internal argv token that carries "full auto" for the dsh harnesses.
#: dsh has no command-line permission flag, so the session's args hold this
#: sentinel and :func:`launch_args` strips it before the process starts while
#: the overlay gets the danger-full-access / never preset.
FULL_ACCESS_ARG = "--claunch-full-auto"

#: Harness whose TUI reads model/effort/permission prefs from ``~/.dsh-tui``
#: outside ``DSH_HOME``; its launches redirect the home to a per-session tree.
TUI_HARNESS = "dsh-tui"

#: The dsh-acp profile's own ``acp`` row pins a default provider/model
#: (``deepseek-official``/``deepseek-v4-flash``) ahead of
#: ``agent-default-model``; the overlay must override that row too or every
#: ACP session bypasses the claunch route.
ACP_HARNESS = "dsh-acp"
ACP_CONFIG_ROW_ID = "acp"

#: dsh permission preset names accepted from ``DSH_PERMISSION_MODE``.
_PERMISSION_MODES = ("read-only", "workspace-write", "danger-full-access")

#: MCP client row written by ``claunch install``.
MCP_ROW_ID = "mcp-claunch"
MCP_ROW_NAME = "@deepseek-ai/dsh-mcp-client"
MCP_SERVER_NAME = "claunch"

#: Vendor thinking formats dsh-llm-pi-ai accepts under ``compat.thinkingFormat``.
_THINKING_FORMATS = frozenset({"deepseek", "openai"})
#: Effort levels claunch's neutral spec carries and this adapter offers.
_OFFERED_EFFORTS = ("low", "medium", "high")

log = logging.getLogger(__name__)


class DshProviderError(Exception):
    """Raised when a selected provider cannot be represented for dsh."""


@dataclass(frozen=True)
class Projection:
    """The non-secret provider values written into the dsh overlay."""

    provider_name: str
    base_url: str
    api: str
    models: tuple[str, ...]
    default_model: str
    token_env: str
    context_window: Optional[int] = None
    reasoning_effort: Optional[str] = None
    thinking_format: Optional[str] = None
    #: The dsh permission preset: sandbox mode and approval policy.
    sandbox_mode: str = "workspace-write"
    approval_policy: str = "ask"
    #: Extra profile row whose config names the provider/model (``acp``).
    config_row_id: Optional[str] = None
    #: Set when a profile effort could not be carried; bound at launch.
    warning: Optional[str] = None


def _projected_effort(
    spec, effort, *, provider: str
) -> tuple[Optional[str], Optional[str]]:
    """The reasoning effort this launch carries, and a warning when dropped.

    A session's explicit choice wins; when the provider declares no
    ``openai_reasoning_format`` an explicit choice is refused rather than
    silently sending an encoding the endpoint may not understand.  A profile
    effort that cannot be encoded is dropped with a warning so the launch
    still runs without reasoning.
    """
    caller = str(effort or "").strip().lower() or None
    if caller:
        if caller not in _OFFERED_EFFORTS:
            raise DshProviderError(
                f"reasoning effort {caller!r} is not supported by the dsh "
                f"projection (offers: {', '.join(_OFFERED_EFFORTS)})"
            )
        if not spec.openai_reasoning_format:
            raise DshProviderError(
                f"provider {provider!r} cannot launch dsh with reasoning effort "
                f"{caller!r}: openai_reasoning_format is not declared"
            )
        return caller, None
    if spec.reasoning_effort and not spec.openai_reasoning_format:
        return None, (
            f"provider {provider!r} has no openai_reasoning_format, so the "
            f"reasoning effort {spec.reasoning_effort!r} is not sent; launching "
            "without it."
        )
    return spec.reasoning_effort, None


def full_access(args: Optional[Sequence[str]]) -> bool:
    """Whether a session's args carry claunch's dsh full-auto sentinel."""
    return any(str(arg) == FULL_ACCESS_ARG for arg in (args or ()))


def strip_full_access(args: Sequence[str]) -> list[str]:
    """Drop claunch's dsh-only argv sentinels before they reach the process."""
    return [str(arg) for arg in args if str(arg) != FULL_ACCESS_ARG]


def permission_preset(
    *,
    full_auto: bool = False,
    harness_name: str = "",
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> tuple[str, str]:
    """``(sandbox_mode, approval_policy)`` for a dsh launch.

    Full auto always projects ``danger-full-access`` + ``never``.  Without it
    the platform/profile default applies: dsh-tui on Windows has no sandbox
    backend and its shipped profile uses ``danger-full-access``; every other
    case follows the non-empty ``DSH_PERMISSION_MODE`` or falls back to
    ``workspace-write``.  ``never`` approval goes with full access, ``ask``
    with the sandboxed modes.
    """
    plat = sys.platform if platform is None else platform
    if full_auto:
        mode = "danger-full-access"
    elif harness_name == TUI_HARNESS and plat == "win32":
        mode = "danger-full-access"
    else:
        source = os.environ if env is None else env
        wanted = str(source.get("DSH_PERMISSION_MODE") or "").strip()
        mode = wanted if wanted in _PERMISSION_MODES else "workspace-write"
    approval = "never" if mode == "danger-full-access" else "ask"
    return mode, approval


def resolve(
    profile: Profile,
    harness,
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
    model: Optional[str] = None,
    args: Optional[Sequence[str]] = None,
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
) -> Optional[Projection]:
    """Translate the selected provider's spec into a dsh llm-pi-ai route."""
    if harness.provider_adapter != ADAPTER:
        return None
    auth_source = borrow if borrow is not None else profile
    name = providers.resolve_name(auth_source)
    if providers.uses_anthropic_oauth(name):
        return None
    if not harness.token_env:
        raise DshProviderError(
            f"harness {harness.name!r} has no token_env for the dsh adapter"
        )
    try:
        spec = providers.launch_spec(profile, name, borrow=borrow)
    except providers.ProviderError as exc:
        raise DshProviderError(str(exc)) from exc

    openai_root = spec.endpoint("openai")
    if not openai_root:
        raise DshProviderError(
            f"provider {name!r} cannot launch dsh: endpoints.openai is not "
            "declared (dsh's llm-pi-ai adapter talks OpenAI-compatible Chat "
            "Completions; set "
            f"providers.{name}.endpoints.openai to the backend's OpenAI-"
            "compatible root)"
        )
    try:
        urls = provider_spec.openai_urls(openai_root)
    except provider_spec.SpecError as exc:
        raise DshProviderError(str(exc)) from exc
    models = list(spec.model_list())
    if not models:
        raise DshProviderError(
            f"provider {name!r} cannot launch dsh: no models are declared "
            f"(set providers.{name}.models.default)"
        )
    reasoning_effort, warning = _projected_effort(spec, effort, provider=name)
    thinking_format = spec.openai_reasoning_format or None
    if thinking_format not in _THINKING_FORMATS:
        thinking_format = None
    selected_id: Optional[str] = None
    role = str(model or "").strip()
    if role:
        if role in provider_spec.MODEL_ROLES:
            selected_id = spec.model(role)
            if not selected_id and role == "default":
                selected_id = models[0]
        elif role in models:
            selected_id = role
        if not selected_id:
            raise DshProviderError(
                f"model {role!r} cannot launch dsh: provider {name!r} has no "
                f"model for it (declare providers.{name}.models.{role} or "
                "name a declared model id)"
            )
    default_model = selected_id or spec.model("default") or models[0]
    harness_name = str(getattr(harness, "name", "") or "")
    sandbox_mode, approval_policy = permission_preset(
        full_auto=full_access(args),
        harness_name=harness_name,
        platform=platform,
        env=env,
    )
    config_row_id = ACP_CONFIG_ROW_ID if harness_name == ACP_HARNESS else None
    return Projection(
        provider_name=name,
        base_url=urls.base_url,
        api="openai-completions",
        models=tuple(models),
        default_model=default_model,
        token_env=harness.token_env,
        context_window=spec.context_window,
        reasoning_effort=reasoning_effort,
        thinking_format=thinking_format,
        sandbox_mode=sandbox_mode,
        approval_policy=approval_policy,
        config_row_id=config_row_id,
        warning=warning,
    )


def role_for_model(spec, model_id: Optional[str]) -> Optional[str]:
    """Read a provider model id back into a role word from its ``models`` table.

    dsh session models are chosen with the provider table's role vocabulary
    (``default``, ``small``, ``medium``, ``large``...). The table maps a role
    to the backend id, and one id can be named by several roles; the first
    role in :data:`provider_spec.MODEL_ROLES` order wins. An id the table does
    not name returns ``None`` rather than a guess.
    """
    wanted = str(model_id or "").strip()
    if not wanted:
        return None
    models = getattr(spec, "models", None) or {}
    for role in provider_spec.MODEL_ROLES:
        if str(models.get(role) or "").strip() == wanted:
            return role
    return None


def _session_spec(sdef):
    """The provider spec this session's launch resolves to, or ``None``."""
    selector = str(getattr(sdef, "profile", "") or "").strip()
    if not selector:
        return None
    try:
        prof = profile_mod.require_selector(selector)
        borrow = None
        borrow_name = str(getattr(sdef, "borrow", "") or "").strip()
        if borrow_name and not getattr(sdef, "null_token", False):
            borrow = profile_mod.require(borrow_name)
        auth = borrow if borrow is not None else prof
        name = providers.resolve_name(auth)
        return providers.launch_spec(prof, name, borrow=borrow)
    except Exception:  # noqa: BLE001 - a missing profile/table is no mapping
        return None


def role_for_session(sdef, model_id: Optional[str]) -> Optional[str]:
    """The role word a session's observed model id maps to, if any."""
    spec = _session_spec(sdef)
    if spec is None:
        return None
    return role_for_model(spec, model_id)


def roles_for_session(sdef) -> tuple[str, ...]:
    """Role words this session's provider table can launch, in role order."""
    spec = _session_spec(sdef)
    if spec is None:
        return ()
    return tuple(
        role for role in provider_spec.MODEL_ROLES if spec.model(role)
    )


def model_for_role(sdef, role: str) -> Optional[str]:
    """The backend id ``role`` resolves to for this session's provider table."""
    spec = _session_spec(sdef)
    if spec is None:
        return None
    return spec.model(str(role or "").strip())


def effort_for_session(sdef) -> Optional[str]:
    """The reasoning effort this session launches with, if one is projected.

    A session's own ``effort`` wins; without one the provider's
    ``reasoning_effort`` applies only when it also declares an
    ``openai_reasoning_format`` (the same rule :func:`_projected_effort` uses
    for the overlay).  ACP has no effort field in its config row, so the
    driver selects this value through the ``reasoning_effort`` config option.
    """
    explicit = str(getattr(sdef, "effort", "") or "").strip()
    if explicit:
        return explicit
    spec = _session_spec(sdef)
    if spec is None:
        return None
    if spec.reasoning_effort and spec.openai_reasoning_format:
        return str(spec.reasoning_effort)
    return None


def fronted_base_url(
    base_url: str,
    provider_name: str,
    *,
    profile: Optional[str] = None,
    borrow: Optional[Profile] = None,
) -> str:
    """Swing the API base through the claunch shim when routing requires it.

    Mirrors ``pi_provider.fronted_base_url``: the shim's URL has no trailing
    slash because the OpenAI client appends ``/chat/completions`` itself.
    """
    fronted = routing.front(
        base_url, provider_name, profile=profile, borrow=borrow
    )
    return fronted.rstrip("/") if fronted != base_url else base_url


def patch_path(profile: Profile, harness) -> Path:
    """Where this profile's generated provider overlay lives."""
    return harness.profile_home(profile.config_dir) / PROVIDER_PATCH_FILE


def install_patch_path(profile: Profile, harness) -> Path:
    """Where ``claunch install`` keeps the MCP client overlay for this home."""
    return harness.profile_home(profile.config_dir) / INSTALL_PATCH_FILE


def overlay_document(
    projection: Projection,
    *,
    base_url: Optional[str] = None,
    token_env: Optional[str] = None,
) -> list:
    """The patch list for one projection (``--patch`` overlay root)."""
    url = base_url if base_url is not None else projection.base_url
    api_key_env = token_env or projection.token_env
    entries = []
    model_entries = []
    for model_id in projection.models:
        entry = {"id": model_id}
        if projection.context_window:
            entry["contextWindow"] = int(projection.context_window)
        if projection.reasoning_effort:
            entry["reasoningEfforts"] = {
                level: level for level in _OFFERED_EFFORTS
            }
        model_entries.append(entry)
    config = {
        "provider": ROUTE_PROVIDER,
        "displayName": ROUTE_DISPLAY_NAME,
        "apiKeyEnv": api_key_env,
        "api": projection.api,
        "baseURL": url,
        "models": model_entries,
    }
    if projection.thinking_format:
        config["compat"] = {"thinkingFormat": projection.thinking_format}
    entries.append(
        {
            "insert": [
                {
                    "id": ROUTE_ROW_ID,
                    "name": ROUTE_ROW_NAME,
                    "config": config,
                }
            ]
        }
    )
    default_config = {
        "provider": ROUTE_PROVIDER,
        "model": projection.default_model,
    }
    if projection.reasoning_effort:
        default_config["reasoningEffort"] = projection.reasoning_effort
    entries.append({"id": "agent-default-model", "config": default_config})
    if projection.config_row_id:
        entries.append(
            {
                "id": projection.config_row_id,
                "config": {
                    "provider": ROUTE_PROVIDER,
                    "model": projection.default_model,
                },
            }
        )
    entries.append(
        {
            "id": "sandbox-policy",
            "config": {"mode": projection.sandbox_mode},
        }
    )
    entries.append(
        {
            "id": "approval",
            "config": {"policy": projection.approval_policy},
        }
    )
    return entries


def _safe_session_segment(name: str) -> str:
    text = str(name or "").strip() or "default"
    return re.sub(r"[^A-Za-z0-9._-]", "_", text)


def tui_home(profile: Profile, harness, session: Optional[str] = None) -> Path:
    """The redirected home dsh-tui sees, one directory per session.

    dsh-tui keeps its preferences (``model.json``, ``effort.json``,
    ``permission.json``, ...) under ``node:os.homedir()/.dsh-tui``, which on
    a normal launch is the machine-wide ``~/.dsh-tui`` shared by every claunch
    session and direct run.  Its launches get HOME/USERPROFILE pointed here,
    and :func:`write_tui_prefs` writes this session's model and effort into
    this home so a global file can never outrank the profile default.
    """
    base = harness.profile_home(profile.config_dir) / "homes"
    if session:
        return base / _safe_session_segment(session)
    return base


def write_tui_prefs(
    profile: Profile,
    harness,
    env: Mapping[str, str],
    projection: Projection,
) -> Path:
    """Write this session's dsh-tui model/effort prefs into its own home."""
    session = str((env or {}).get("CLAUNCH_SESSION") or "").strip() or None
    home = tui_home(profile, harness, session)
    prefs = home / ".dsh-tui"
    prefs.mkdir(parents=True, exist_ok=True)
    (prefs / "model.json").write_text(
        json.dumps(
            {"provider": ROUTE_PROVIDER, "model": projection.default_model},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    effort_file = prefs / "effort.json"
    if projection.reasoning_effort:
        effort_file.write_text(
            json.dumps(
                {"effort": projection.reasoning_effort},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    elif effort_file.exists():
        try:
            effort_file.unlink()
        except OSError:
            pass
    return home


def write_provider_patch(
    profile: Profile,
    harness,
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
    model: Optional[str] = None,
    args: Optional[Sequence[str]] = None,
    env: Optional[dict] = None,
    platform: Optional[str] = None,
) -> Optional[Path]:
    """Write the provider overlay into the profile home; ``None`` if skipped."""
    projection = resolve(
        profile,
        harness,
        borrow=borrow,
        effort=effort,
        model=model,
        args=args,
        env=env,
        platform=platform,
    )
    if projection is None:
        return None
    if projection.warning:
        log.warning("%s", projection.warning)
    auth_source = borrow if borrow is not None else profile
    base_url = fronted_base_url(
        projection.base_url,
        providers.resolve_name(auth_source),
        profile=profile.name,
        borrow=borrow,
    )
    if env and base_url != projection.base_url and routing.is_shim_url(base_url):
        session = str(env.get("CLAUNCH_SESSION") or "").strip()
        if session:
            base_url = routing.session_url(base_url, session)
    doc = overlay_document(projection, base_url=base_url)
    path = patch_path(profile, harness)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    if harness.name == TUI_HARNESS and env is not None:
        # The overlay and the TUI's prefs both describe this launch; keep the
        # redirected home's model/effort in step with the session definition.
        write_tui_prefs(profile, harness, env, projection)
    return path


def apply_env(
    profile: Profile,
    harness,
    env: dict,
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
    model: Optional[str] = None,
    args: Optional[Sequence[str]] = None,
    platform: Optional[str] = None,
) -> None:
    """Write this launch's overlay; the token rides the declared token_env."""
    path = write_provider_patch(
        profile,
        harness,
        borrow=borrow,
        effort=effort,
        model=model,
        args=args,
        env=env,
        platform=platform,
    )
    if path is None:
        return
    projection = resolve(
        profile,
        harness,
        borrow=borrow,
        effort=effort,
        model=model,
        args=args,
        env=env,
        platform=platform,
    )
    if projection is None:
        return
    env["DSH_PERMISSION_MODE"] = projection.sandbox_mode
    if harness.name == TUI_HARNESS:
        session = str((env or {}).get("CLAUNCH_SESSION") or "").strip() or None
        home = tui_home(profile, harness, session)
        home.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)


def launch_args(
    profile: Profile,
    harness,
    args: Sequence[str],
    *,
    tools: Optional[Sequence[str]] = None,
    effort: Optional[str] = None,
    model: Optional[str] = None,
    borrow: Optional[Profile] = None,
) -> list[str]:
    """Prepend ``--patch`` overlays for the projected provider and install."""
    forwarded = strip_full_access(args)
    if harness.provider_adapter != ADAPTER:
        return forwarded
    projection = resolve(
        profile,
        harness,
        borrow=borrow,
        effort=effort,
        model=model,
        args=args,
    )
    if projection is None:
        return forwarded
    patches = [patch_path(profile, harness)]
    install = install_patch_path(profile, harness)
    if install.is_file():
        patches.append(install)
    out: list[str] = []
    for path in patches:
        out += ["--patch", str(path)]
    return [*out, *forwarded]


def mcp_patch_text(
    command: str,
    args: Sequence[str],
    env_names: Sequence[str],
) -> str:
    """The install-time overlay registering claunch's MCP server for dsh.

    Emits ``!!js process.env.<NAME>`` entries for the session variables
    ``claunch mcp`` needs: dsh's stdio MCP client merges extra env over a
    scrubbed ambient environment, so the allow-list is explicit here as it is
    for Codex.
    """

    def q(value: str) -> str:
        return json.dumps(str(value), ensure_ascii=False)

    lines = [
        "- insert:",
        f"    - id: {MCP_ROW_ID}",
        f"      name: {q(MCP_ROW_NAME)}",
        "      config:",
        f"        serverName: {MCP_SERVER_NAME}",
        "        transport: stdio",
        f"        command: {q(command)}",
    ]
    if args:
        lines.append("        args:")
        lines += [f"          - {q(arg)}" for arg in args]
    lines.append("        env:")
    for name in env_names:
        lines.append(
            f"          {name}: !!js process.env.{name} || ''"
        )
    return "\n".join(lines) + "\n"
