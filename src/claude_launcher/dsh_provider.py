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
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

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


def resolve(
    profile: Profile,
    harness,
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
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
    return Projection(
        provider_name=name,
        base_url=urls.base_url,
        api="openai-completions",
        models=tuple(models),
        default_model=spec.model("default") or models[0],
        token_env=harness.token_env,
        context_window=spec.context_window,
        reasoning_effort=reasoning_effort,
        thinking_format=thinking_format,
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
    return entries


def write_provider_patch(
    profile: Profile,
    harness,
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
    env: Optional[dict] = None,
) -> Optional[Path]:
    """Write the provider overlay into the profile home; ``None`` if skipped."""
    projection = resolve(
        profile, harness, borrow=borrow, effort=effort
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
    return path


def apply_env(
    profile: Profile,
    harness,
    env: dict,
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
) -> None:
    """Write this launch's overlay; the token rides the declared token_env."""
    write_provider_patch(
        profile, harness, borrow=borrow, effort=effort, env=env
    )


def launch_args(
    profile: Profile,
    harness,
    args: Sequence[str],
    *,
    tools: Optional[Sequence[str]] = None,
    effort: Optional[str] = None,
    borrow: Optional[Profile] = None,
) -> list[str]:
    """Prepend ``--patch`` overlays for the projected provider and install."""
    forwarded = list(args)
    if harness.provider_adapter != ADAPTER:
        return forwarded
    projection = resolve(profile, harness, borrow=borrow, effort=effort)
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
