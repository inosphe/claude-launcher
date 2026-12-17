"""Invoke the CLI harness selected by a profile.

Claude keeps its established provider/token environment. Other harnesses get
their namespaced storage and authentication boundary here. Callers always pass
a resolved :class:`~claude_launcher.profile.Profile`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Iterable, Mapping, Optional, Sequence

import json

from . import (
    borrowing,
    config,
    credentials,
    dsh_provider,
    harness_policy,
    harnesses,
    lineage,
    onboarding,
    pi_provider,
    profile_keys,
    provider_spec,
    providers,
    routing,
    store,
    translators,
    wsl_reg_stub,
)
from .profile import Profile

#: Environment variable Claude Code reads for a setup-token login.
OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"

#: Bearer token Claude Code sends to a custom (provider-overridden) backend.
AUTH_TOKEN_ENV = "ANTHROPIC_AUTH_TOKEN"

#: Backend keys a provider or profile owns outright — endpoint, auth, and the
#: model pins. A stale value for any of these in the ambient environment must
#: never reach the child: the daemon is usually started from inside a claude
#: session (which itself may run on a borrowed backend), so its inherited env
#: carries that backend's keys, and every later spawn would keep talking to it
#: whenever the new profile/provider leaves the key unset. ``child_env`` drops
#: these from the base env, together with every key any provider in the
#: registry defines; the config file is the only legitimate source for them.
BACKEND_ENV_KEYS = frozenset(
    {
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_FABLE_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        AUTH_TOKEN_ENV,
        "CLAUDE_CODE_SUBAGENT_MODEL",
    }
)


def _managed_env_keys() -> frozenset:
    """Keys stripped from the base env: backend keys plus any provider's."""
    keys = set(BACKEND_ENV_KEYS) | set(pi_provider.PROJECTION_ENV)
    for env in providers.registry().values():
        keys.update(env)
    return frozenset(keys)


# --------------------------------------------------------------------------- #
# env axes: settings / auth / runtime
# --------------------------------------------------------------------------- #
#: The three disjoint classes of a session's environment. ``settings`` is the
#: user's configuration and is frozen into ``SessionDef.settings_snapshot`` on
#: the first launch; ``auth`` is resolved fresh on every launch and restore;
#: ``runtime`` is generated per launch (identity, scratch paths, shim
#: addresses, harness homes). This table is the single place the split is
#: decided: :func:`env_axis` is what every reader and writer calls.
SETTINGS = "settings"
AUTH = "auth"
RUNTIME = "runtime"

#: The version written into a ``SessionDef.settings_snapshot``.
SNAPSHOT_VERSION = 1

#: Keys that are always runtime: daemon session identity, storage roots and
#: harness homes. A template or profile that names one is not a setting.
RUNTIME_ENV_KEYS = frozenset(
    {
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "PI_CODING_AGENT_DIR",
        "KIMI_CODE_HOME",
        "CURSOR_CONFIG_DIR",
        "CLAUNCH_SESSION",
        "CLAUNCH_MCP_URL",
        "CLAUNCH_SCRATCH",
        "CLAUNCH_TEST_DIR",
        "CLAUNCH_PROJECT",
        "CLAUNCH_PI_BASE_URL",
        "CLAUNCH_PI_STREAM_USAGE",
        "TERM",
    }
)

#: Credential variables: never written to a settings snapshot or a session
#: definition's snapshot. Harness token/clear/empty env names are added by
#: :func:`env_axis` from the harness declaration.
AUTH_ENV_KEYS = frozenset(
    {
        OAUTH_TOKEN_ENV,
        AUTH_TOKEN_ENV,
        "ANTHROPIC_API_KEY",
        "CLAUNCH_MCP_TOKEN",
        "CLAUNCH_SYNC_TOKEN",
    }
)

#: Name patterns of credential variables declared by providers or profiles.
AUTH_ENV_SUFFIXES = (
    "_API_KEY",
    "_AUTH_TOKEN",
    "_OAUTH_TOKEN",
    "_ACCESS_TOKEN",
    "_TOKEN",
    "_ACCESS_KEY",
    "_SECRET_KEY",
    "_PRIVATE_KEY",
    "_SECRET",
    "_PASSWORD",
)

#: Vendor credential namespaces that are auth even when the suffix is generic
#: (AWS_ACCESS_KEY_ID, AWS_SESSION_TOKEN, AWS_SECRET_ACCESS_KEY).
AUTH_ENV_PREFIXES = ("AWS_",)


def env_axis(
    key: str,
    *,
    extra_auth: Iterable[str] = (),
    extra_runtime: Iterable[str] = (),
) -> str:
    """Which of :data:`SETTINGS`, :data:`AUTH`, :data:`RUNTIME` ``key`` is.

    The single classification used by the snapshot writer, the display views
    and the launch path. Runtime names win over auth, which wins over the
    default (settings).
    """
    name = str(key)
    if name in RUNTIME_ENV_KEYS or name in extra_runtime:
        return RUNTIME
    if name in AUTH_ENV_KEYS or name in extra_auth:
        return AUTH
    upper = name.upper()
    if upper.startswith(AUTH_ENV_PREFIXES):
        return AUTH
    for suffix in AUTH_ENV_SUFFIXES:
        if upper.endswith(suffix):
            return AUTH
    return SETTINGS


def harness_auth_keys(harness) -> frozenset:
    """The auth keys one harness declaration owns."""
    names = set()
    if harness is not None:
        for value in (
            getattr(harness, "token_env", ""),
            *(getattr(harness, "clear_env", ()) or ()),
            *(getattr(harness, "empty_env", ()) or ()),
        ):
            if value:
                names.add(str(value))
    return frozenset(names)


def settings_env_only(
    env: Optional[Mapping[str, str]], *, extra_auth: Iterable[str] = ()
) -> dict:
    """``env`` with every key that is not a setting removed."""
    return {
        str(k): str(v)
        for k, v in (env or {}).items()
        if env_axis(str(k), extra_auth=extra_auth) == SETTINGS
    }


def make_settings_snapshot(
    env: Optional[Mapping[str, str]],
    sources: Optional[Mapping[str, str]] = None,
    *,
    captured_at: Optional[str] = None,
    extra_auth: Iterable[str] = (),
) -> dict:
    """The canonical ``settings_snapshot`` record for ``env``.

    Only settings-class keys are kept; ``sources`` is restricted to the keys
    that survived. ``captured_at`` is an ISO-8601 UTC timestamp when omitted.
    """
    clean_env = {}
    for key, value in (env or {}).items():
        name = str(key)
        if env_axis(name, extra_auth=extra_auth) != SETTINGS:
            continue
        clean_env[name] = str(value)
    clean_sources = {}
    for key in clean_env:
        source = (sources or {}).get(key)
        if source:
            clean_sources[key] = str(source)
    return {
        "version": SNAPSHOT_VERSION,
        "captured_at": captured_at
        or datetime.now(timezone.utc).isoformat(),
        "env": clean_env,
        "sources": clean_sources,
    }


def clean_settings_snapshot(snapshot, *, extra_auth: Iterable[str] = ()) -> Optional[dict]:
    """Validate a stored ``settings_snapshot`` and return its canonical form.

    A value that is not a mapping, or that has no ``env`` mapping, reads as
    absent. Auth and runtime keys a hand-edited record carries are dropped so
    they can never reach a launch or the UI from the snapshot.
    """
    if not isinstance(snapshot, Mapping):
        return None
    raw_env = snapshot.get("env")
    if not isinstance(raw_env, Mapping):
        return None
    try:
        version = int(snapshot.get("version") or SNAPSHOT_VERSION)
    except (TypeError, ValueError):
        version = SNAPSHOT_VERSION
    env = {
        str(k): str(v)
        for k, v in raw_env.items()
        if v is not None and env_axis(str(k), extra_auth=extra_auth) == SETTINGS
    }
    raw_sources = snapshot.get("sources")
    sources = {}
    if isinstance(raw_sources, Mapping):
        for key in env:
            if key in raw_sources and raw_sources[key] is not None:
                sources[key] = str(raw_sources[key])
    return {
        "version": version,
        "captured_at": str(snapshot.get("captured_at") or ""),
        "env": env,
        "sources": sources,
    }


class RunnerError(Exception):
    """Raised when the selected harness cannot be launched."""


@dataclass(frozen=True)
class Heartbeat:
    """Result of a non-interactive harness health check."""

    ok: bool
    code: Optional[int]
    reason: str
    output: str


def _finalize_declared_auth(harness: harnesses.Harness, env: dict) -> None:
    """Apply the selected harness's declared authentication boundary."""
    for name in harness.clear_env:
        env.pop(name, None)
    for name in harness.empty_env:
        env[name] = ""


def _profile_backend_pins_apply(
    profile: Profile, provider: str, doc: Optional[dict] = None
) -> bool:
    """Do ``profile``'s own backend pins still describe the backend in play?

    ``provider`` is the backend this run actually talks to, after a borrow and
    any ``--provider`` override. A profile's ``ANTHROPIC_MODEL`` and friends
    are written against the provider the profile itself resolves to; when the
    run is on that same provider they are the user's deliberate refinement and
    keep their final say. When it is on another one they are leftovers naming
    models and endpoints of a backend nobody is calling, and letting them win
    is how a session ends up asking Anthropic for a Fireworks model id.
    """
    try:
        return providers.resolve_name(profile, doc) == provider
    except Exception:  # pragma: no cover - a broken config file
        # Unresolvable provider selection: leave the historical layering alone
        # rather than dropping keys on a guess.
        return True


def _claude_profile_env(profile: Profile, doc: Optional[dict] = None) -> dict:
    """The profile chain's Claude-vocabulary overrides.

    The legacy ``env`` (still the Claude harness's raw override channel) plus
    the schema's ``harness_options.claude.env``, root ancestor first, the
    profile itself last. The template is not part of it: its env sits under
    the provider's (see :func:`child_env`).

    ``doc`` is an already-read config document. The dashboard's profile
    listing resolves this for every profile and every harness row, and
    without it each call re-reads and re-copies the config file (claunch-66o5n
    measured 175 ``store.load()`` calls in one ``GET /api/profiles``).
    """
    env = dict(lineage.chain_env(profile, doc))
    try:
        env.update(providers.profile_overlay(profile, doc).option_env("claude"))
    except providers.ProviderError as exc:
        raise RunnerError(str(exc)) from exc
    return env


def _claude_launcher_layers(
    profile: Profile,
    *,
    with_token: bool,
    borrow: Optional[Profile] = None,
    provider_override: Optional[str] = None,
    doc: Optional[dict] = None,
) -> dict:
    """The launcher env layers for a claude child, in precedence order.

    ``template`` is ``template.env``; ``provider`` is the provider's Claude
    translation; ``lender`` is a borrow's chain env; ``profile`` is the
    profile chain env plus ``harness_options.claude.env`` with its backend
    and borrowed-model rules applied. The session's own env sits above all of
    them and is applied by the caller.

    This is the one place :func:`child_env` and the daemon's MCP setting
    views (:func:`claude_mcp_layers`) read the launcher layers from, so a
    value shown for a profile is the value a launch applies.
    """
    # The template's common env is the lowest layer the launcher adds: under
    # the provider's translation (which already carries the template's spec
    # fields beneath the provider's own) and under the profile chain.
    template_env = dict(lineage.env_layers(profile, doc)[0])
    provider_env: dict = {}
    lender_env: dict = {}
    borrowed_models: dict = {}
    provider_name: Optional[str] = None
    auth_source = borrow if borrow is not None else profile
    pins_apply = True
    dynamic_routing = False
    if with_token:
        # A `--borrow` swaps auth, and the backend it talks to, to the lender:
        # the running profile's config dir and skills stay put, but the lender's
        # provider *and* its own env arrive as backend defaults — the lender's
        # env fills keys the runner never set, while the runner's env below
        # keeps final say over every key. An explicit --provider beats both.
        provider_name = provider_override or providers.resolve_name(auth_source, doc)
        pins_apply = _profile_backend_pins_apply(profile, provider_name, doc)
        # The provider's Claude translation is a low-priority backend
        # default: it sits above the shell but *below* the profile's own env,
        # applied next, which can override any provider key. The profile's
        # schema fields (models, context_window, auto_compact_at and
        # reasoning_effort) are folded into that translation; its model pins
        # only when the backend in play is the profile's own (see
        # _profile_backend_pins_apply).
        try:
            provider_env = providers.claude_env(
                profile,
                provider_name,
                doc,
                overlay_models=pins_apply,
            )
        except providers.ProviderError as exc:
            raise RunnerError(str(exc)) from exc
        dynamic_routing = routing.dynamic(provider_name, doc)
        if borrow is not None:
            # The lender's profile env is one more fill layer: above the
            # provider's defaults (borrowing a profile should behave like that
            # profile's backend natively) but below the runner's own env
            # (borrowing never surrenders a key the runner sets itself).
            lender_env = dict(lineage.chain_env(borrow, doc))
    # Per-profile env vars (inherited from any parent, then the profile's own)
    # take precedence over the shell, the provider and a borrow's env — that is
    # the point of an isolated profile. The exception is the backend keys when
    # this run is not on the profile's own backend: those name a backend that
    # is not the one being talked to (see the docstring).
    profile_env = _claude_profile_env(profile, doc)
    if with_token and not pins_apply:
        profile_env = {
            k: v for k, v in profile_env.items() if k not in BACKEND_ENV_KEYS
        }
    lender_models = with_token and borrow is not None and not dynamic_routing
    if lender_models:
        # A borrow moves the backend to the lender, so the model ids come from
        # the lender too — the running profile's pins describe the other
        # profile's tiers, and passing them on asks the lender's endpoint for
        # ids it may not serve. They go entirely, including the ones the lender
        # leaves unset, and the lender's own resolution takes their place:
        # ``small``/``haiku`` from its ``small``, ``large``/``opus`` from its
        # ``large``. This holds inside one provider as well, because the point
        # of a borrow is to run as the lender does. A dynamic provider keeps
        # its model vars off the wire entirely (see above), and the shim
        # resolves the aliases per request instead.
        borrowed_models = _borrowed_model_env(borrow, provider_name, doc)
        profile_env = {
            k: v
            for k, v in profile_env.items()
            if k not in provider_spec.CLAUDE_MODEL_KEYS
        }
    return {
        "template": template_env,
        "provider": provider_env,
        "lender": lender_env,
        "profile": profile_env,
        "borrowed_models": borrowed_models,
        "provider_name": provider_name,
        "auth_source": auth_source,
        "pins_apply": pins_apply,
        "dynamic_routing": dynamic_routing,
        "lender_models": lender_models,
    }


def claude_mcp_layers(
    profile: Profile, doc: Optional[dict] = None, *, borrow: Optional[Profile] = None
) -> dict:
    """The launcher env layers that decide the two Claude MCP settings.

    Returns ``{"template": template_env, "profile": merged_profile_env}``:
    ``template`` is ``template.env`` and ``profile`` is the provider's Claude
    translation under the lender env (when ``borrow`` is given), the profile
    chain env and ``harness_options.claude.env``, in the same order and with
    the same values :func:`child_env` applies. The session's own env sits
    above both and is applied last by the caller.

    Values the provider's translation or a borrow's lender env supplies are
    reported under the ``profile`` source: the four sources are session,
    profile, template and default.
    """
    try:
        layers = _claude_launcher_layers(
            profile, with_token=True, borrow=borrow, doc=doc
        )
    except routing.RoutingError as exc:
        raise RunnerError(str(exc)) from exc
    return {
        "template": layers["template"],
        "profile": {
            **layers["provider"],
            **layers["lender"],
            **layers["profile"],
        },
    }


def _claude_gate(profile, *, borrow, provider_override):
    """The harness declaration and policy gate both entry points share."""
    harness = harnesses.get(harnesses.CLAUDE_HARNESS)
    if harness is None:
        raise RunnerError("the claude harness is not declared")
    try:
        if borrow is not None:
            borrow, _report = borrowing.require_allowed(
                profile,
                borrow.selector,
                entry=harness,
                provider_override=provider_override,
            )
        else:
            harness_policy.require(
                profile,
                harness.name,
                provider_override=provider_override,
            )
    except (borrowing.BorrowError, harness_policy.HarnessPolicyError) as exc:
        raise RunnerError(str(exc)) from exc
    return harness, borrow


def _claude_env_axes(
    profile: Profile,
    *,
    harness,
    with_token: bool,
    borrow: Optional[Profile] = None,
    provider_override: Optional[str] = None,
    null_token: bool = False,
    doc: Optional[dict] = None,
) -> dict:
    """Split the Claude launch env into settings, auth and runtime buckets.

    ``settings`` and ``sources`` are exactly what a first launch freezes into
    ``SessionDef.settings_snapshot``; ``auth`` is resolved fresh every launch
    (provider key, OAuth token, borrow lender, key pool); ``runtime`` holds
    layer values of daemon-owned runtime keys (which build_command overwrites
    with the per-launch identity anyway). ``drop_oauth`` says the OAuth
    variable must be removed from the base environment too.
    """
    layers = _claude_launcher_layers(
        profile,
        with_token=with_token,
        borrow=borrow,
        provider_override=provider_override,
        doc=doc,
    )
    extra_auth = harness_auth_keys(harness)
    settings: dict = {}
    sources: dict = {}
    auth: dict = {}
    runtime: dict = {}

    def apply(layer, source: str) -> None:
        for key, value in (layer or {}).items():
            name = str(key)
            text = str(value)
            kind = env_axis(name, extra_auth=extra_auth)
            if kind == SETTINGS:
                settings[name] = text
                # The four-source vocabulary the UI has always used: values
                # from a provider/lender/profile layer are reported as the
                # profile source; only the template's env is "template".
                sources[name] = "template" if source == "template" else "profile"
            elif kind == AUTH:
                auth[name] = text
            else:
                runtime[name] = text

    apply(layers["template"], "template")
    if with_token:
        apply(layers["provider"], "profile")
        if layers["dynamic_routing"]:
            for key in provider_spec.CLAUDE_MODEL_KEYS:
                settings.pop(key, None)
                sources.pop(key, None)
                auth.pop(key, None)
        apply(layers["lender"], "profile")
    apply(layers["profile"], "profile")
    if with_token and layers["lender_models"]:
        for key in provider_spec.CLAUDE_MODEL_KEYS:
            settings.pop(key, None)
            sources.pop(key, None)
            auth.pop(key, None)
        apply(layers["borrowed_models"], "profile")

    drop_oauth = False
    token_env = getattr(harness, "token_env", "") or ""
    if with_token:
        provider = layers["provider_name"]
        auth_source = layers["auth_source"]
        template_env = layers["template"]
        provider_env = layers["provider"]
        lender_env = layers["lender"]
        profile_env = layers["profile"]
        if not providers.uses_anthropic_oauth(provider):
            # A provider is overriding the backend: auth comes from the
            # profile's single set-token value (own, inherited, or borrowed),
            # which OVERRIDES any plaintext token pinned in the config env.
            stored = lineage.stored_auth_token(auth_source)
            if stored:
                if not token_env:
                    raise RunnerError(
                        "the claude harness has no declared token_env"
                    )
                auth[token_env] = stored
            # A custom backend never uses the Anthropic OAuth var; drop any
            # shell leftover unless the config env set it explicitly.
            if OAUTH_TOKEN_ENV not in {
                **template_env, **provider_env, **lender_env, **profile_env
            }:
                auth.pop(OAUTH_TOKEN_ENV, None)
                drop_oauth = True
        else:
            # Plain Anthropic: inject the (own/inherited/borrowed) OAuth token.
            # `--null` suppresses the lookup so the pop below clears the var.
            token = (
                None
                if null_token
                else lineage.lookup_token(borrow)
                if borrow is not None
                else lineage.injectable_token(profile)
            )
            if token:
                auth[OAUTH_TOKEN_ENV] = token
            else:
                auth.pop(OAUTH_TOKEN_ENV, None)
                drop_oauth = True
    else:
        auth.pop(OAUTH_TOKEN_ENV, None)
        drop_oauth = True
    if null_token:
        # `--null` means *no* OAuth token, full stop — even one pinned by the
        # profile's own env or a provider pattern loses to the explicit flag.
        auth.pop(OAUTH_TOKEN_ENV, None)
        drop_oauth = True
    return {
        "settings": settings,
        "sources": sources,
        "auth": auth,
        "runtime": runtime,
        "drop_oauth": drop_oauth,
        "provider": layers["provider_name"],
        "auth_source": layers["auth_source"],
        "dynamic_routing": layers["dynamic_routing"],
    }


def _claude_env_from_axes(
    profile: Profile,
    harness,
    axes: dict,
    settings_env: Optional[Mapping[str, str]],
    *,
    with_token: bool,
    borrow: Optional[Profile],
    base_env: Optional[dict],
    null_token: bool,
) -> dict:
    managed = _managed_env_keys()
    env = {
        k: v
        for k, v in (os.environ if base_env is None else base_env).items()
        if k not in managed
    }
    env.update(axes["runtime"])
    # The effective settings layer is the snapshot on a resume/restore and
    # the live resolution on a first launch. Auth and runtime keys never
    # enter it, even if a template/profile put one in its env.
    env.update(
        settings_env_only(
            settings_env, extra_auth=harness_auth_keys(harness)
        )
    )
    env.update(axes["auth"])
    if axes["drop_oauth"]:
        env.pop(OAUTH_TOKEN_ENV, None)
    if with_token:
        # A backend that takes its routing in the request body cannot be
        # reached by environment alone; routing.apply swings ANTHROPIC_BASE_URL
        # to the local shim (a runtime address, never part of the snapshot).
        routing.apply(
            env,
            axes["provider"],
            profile=profile.name,
            borrow=borrow,
        )
        routing.apply_session(env, env.get("CLAUNCH_SESSION"))
    # Claude gateways authenticate with the declared bearer-token route. When
    # it is active the packaged rule forces ANTHROPIC_API_KEY="", preventing
    # Claude Code from also emitting a competing X-Api-Key header.
    _finalize_declared_auth(harness, env)
    # Profile identity is not a user override. Set it last so neither a stale
    # shell value nor a synced ``env`` entry can escape this profile.
    env[config.CLAUDE_CONFIG_DIR_ENV] = str(profile.config_dir)
    return env


def claude_settings_env(
    profile: Profile,
    *,
    borrow: Optional[Profile] = None,
    provider_override: Optional[str] = None,
    doc: Optional[dict] = None,
) -> tuple:
    """``(env, sources)`` of the settings layer for a fresh Claude launch.

    Called at snapshot capture time (the first launch, an explicit refresh or
    a session-definition edit). It runs the same layer resolution as
    :func:`child_env` and keeps only the keys :func:`env_axis` classifies as
    settings; credential and runtime keys are left to the live auth/runtime
    path.
    """
    _harness, borrow = _claude_gate(
        profile, borrow=borrow, provider_override=provider_override
    )
    axes = _claude_env_axes(
        profile,
        harness=_harness,
        with_token=True,
        borrow=borrow,
        provider_override=provider_override,
    )
    return dict(axes["settings"]), dict(axes["sources"])


def claude_env_with_settings(
    profile: Profile,
    settings_env: Optional[Mapping[str, str]],
    *,
    with_token: bool,
    borrow: Optional[Profile] = None,
    base_env: Optional[dict] = None,
    provider_override: Optional[str] = None,
    null_token: bool = False,
    doc: Optional[dict] = None,
) -> dict:
    """The Claude child env built from a fixed settings layer.

    ``settings_env`` is the session's ``settings_snapshot.env`` on a resume or
    restore; live template/profile settings are not read. Auth is always
    resolved from the current provider, key pool, borrow and token store.
    """
    harness, borrow = _claude_gate(
        profile, borrow=borrow, provider_override=provider_override
    )
    axes = _claude_env_axes(
        profile,
        harness=harness,
        with_token=with_token,
        borrow=borrow,
        provider_override=provider_override,
        null_token=null_token,
        doc=doc,
    )
    return _claude_env_from_axes(
        profile,
        harness,
        axes,
        settings_env,
        with_token=with_token,
        borrow=borrow,
        base_env=base_env,
        null_token=null_token,
    )


def child_env(
    profile: Profile,
    *,
    with_token: bool,
    borrow: Optional[Profile] = None,
    base_env: Optional[dict] = None,
    provider_override: Optional[str] = None,
    null_token: bool = False,
) -> dict:
    """The full environment for a ``claude`` child of ``profile``.

    Public so the session daemon can assemble an identical environment when it
    spawns claude under a managed PTY. ``base_env`` defaults to this process's
    environment (for the daemon that means sessions inherit the *daemon's* env,
    like tmux server semantics). ``provider_override`` (``run --provider``)
    replaces the config-file provider resolution for this call only.
    ``null_token`` (``run --null``) launches with no OAuth token at all: the
    profile's stored token is not injected, and any value inherited from the
    shell or pinned by profile/provider env is dropped, so claude starts
    unauthenticated (log in with /login). ``borrow`` (``run --borrow``)
    swaps auth — and the backend it talks to — to another profile: the
    lender's provider token *and* its env come along, its env as a fill layer
    below the runner's own env, which keeps final responsibility for every key.
    Backend keys (see :data:`BACKEND_ENV_KEYS`, plus anything any provider
    defines) are dropped from the base env first, so a value leaked into the
    daemon's or shell's environment by a *previous* backend cannot shadow a
    profile that simply leaves the key unset.

    The same reasoning bounds the profile's own final say. A profile that pins
    model ids or a base URL is describing *its* backend, so those pins stop
    being true the moment this run talks to another one -- a borrow, or an
    explicit ``--provider``. Keeping them then produces the one combination
    that cannot work: the lender's endpoint asked for the borrower's model ids.
    So the profile layer keeps final say over every key, except that
    :data:`BACKEND_ENV_KEYS` are dropped from it when the backend in play is
    not the profile's own (see :func:`_profile_backend_pins_apply`).

    Model ids go one step further on a borrow: they are the lender's, role for
    role (:func:`_borrowed_model_env`), because the ids name the backend and a
    borrow moves the backend to the lender. That is what sends ``haiku`` to
    the lender's ``small`` and ``opus`` to its ``large``. A dynamic provider
    is the exception — there the shim resolves models per request, so no
    launch-time id is written at all.
    """
    harness, borrow = _claude_gate(
        profile, borrow=borrow, provider_override=provider_override
    )
    axes = _claude_env_axes(
        profile,
        harness=harness,
        with_token=with_token,
        borrow=borrow,
        provider_override=provider_override,
        null_token=null_token,
    )
    return _claude_env_from_axes(
        profile,
        harness,
        axes,
        axes["settings"],
        with_token=with_token,
        borrow=borrow,
        base_env=base_env,
        null_token=null_token,
    )


def _borrowed_model_env(
    lender: Profile, provider: str, doc: Optional[dict] = None
) -> dict:
    """The model variables a borrow of ``lender`` puts in play, and nothing else.

    A borrow runs on the lender's backend, so the ids must come from the
    lender: the answer is the model half of what a launch *of the lender* would
    assemble — the provider's translation over the template, each profile layer
    in the lender's chain (its ``models:``, its ``context_window`` tag), and
    finally the lender's own env, which keeps its usual final say. Cutting that
    down to :data:`provider_spec.CLAUDE_MODEL_KEYS` is what keeps everything
    else the lender holds — settings, flags, its other backend keys — on its
    own side of the borrow.

    ``provider`` is the backend in play; it is the lender's own unless an
    explicit ``--provider`` moved the launch elsewhere, in which case the
    lender's pins stop describing it and its backend's table answers.
    """
    try:
        env = providers.claude_env(
            lender,
            provider,
            doc,
            overlay_models=(provider == providers.resolve_name(lender, doc)),
        )
    except providers.ProviderError as exc:
        raise RunnerError(str(exc)) from exc
    env.update(lineage.chain_env(lender, doc))
    return {
        key: value
        for key, value in env.items()
        if key in provider_spec.CLAUDE_MODEL_KEYS
    }


def claude_model_env(
    profile: Profile,
    *,
    provider_override: Optional[str] = None,
    borrow: Optional[Profile] = None,
    doc: Optional[dict] = None,
) -> dict:
    """The model keys a claude launch on ``profile`` ends up with.

    The layers :func:`child_env` applies, in the same order and with the same
    three rules — a lender's env when borrowing, the profile's own backend
    pins dropped when the backend in play is not its own, and the lender's
    own model resolution last on a borrow — but only the model keys
    (:data:`provider_spec.CLAUDE_MODEL_KEYS`), and none of the token work a
    launch needs.

    A session-start form asks this to say which backend model a *choice*
    (``sonnet``) actually reaches. That is a fact nothing else on the surface
    can state: the alias is what the launch passes, and the id behind it is
    written by config the form never sees. It is also not the launcher's to
    decide, so the answer is read off the same layers rather than kept in a
    second table.

    ``test_runner_env.test_claude_model_env_agrees_with_child_env`` runs both
    for one profile and holds them to one answer, so they cannot drift.
    """
    auth_source = borrow if borrow is not None else profile
    provider = provider_override or providers.resolve_name(auth_source, doc)
    pins_apply = _profile_backend_pins_apply(profile, provider, doc)
    env: dict = dict(lineage.env_layers(profile, doc)[0])
    env.update(
        providers.claude_env(
            profile, provider, doc, overlay_models=pins_apply
        )
    )
    if borrow is not None:
        env.update(lineage.chain_env(borrow, doc))
    profile_env = _claude_profile_env(profile, doc)
    if not pins_apply:
        profile_env = {
            key: value
            for key, value in profile_env.items()
            if key not in BACKEND_ENV_KEYS
        }
    borrowed_models: dict = {}
    lender_models = borrow is not None and not routing.dynamic(provider)
    if lender_models:
        borrowed_models = _borrowed_model_env(borrow, provider, doc)
        profile_env = {
            key: value
            for key, value in profile_env.items()
            if key not in provider_spec.CLAUDE_MODEL_KEYS
        }
    env.update(profile_env)
    if lender_models:
        # Same rule as :func:`child_env`: nothing the running profile put on
        # the wire survives a borrow's model resolution, so a role the lender
        # leaves unset stays unset.
        for key in provider_spec.CLAUDE_MODEL_KEYS:
            env.pop(key, None)
    env.update(borrowed_models)
    return {
        key: value
        for key, value in env.items()
        if key in provider_spec.CLAUDE_MODEL_KEYS
    }


def model_ids(
    profile: Profile,
    entries: Sequence[harnesses.Harness],
    doc: Optional[dict] = None,
) -> dict:
    """Harness name -> the backend model id each of its choices reaches.

    A session-start form offers a harness's declared ``models`` (``sonnet``,
    ``luna``) and sends the choice as the launch's ``--model``. What the
    backend then answers on is a different string, and how it is reached
    depends on the harness:

    * a builtin (Claude) harness applies any configured alias mapping, then
      Claude Code resolves its built-in names out of the profile's environment
      (:func:`claude_model_env`), which is the only place that resolution is
      written down;
    * a declared harness resolves it itself: ``model_aliases`` is the table
      its launch substitutes into ``model_args``
      (see :mod:`claude_launcher.daemon.harness`).

    Only choices that resolve to something *other than the alias* are listed.
    An alias that is missing from the map is one nothing here decides -- a
    plain Anthropic profile resolves ``sonnet`` inside Claude Code -- and the
    form says nothing about it rather than inventing an id.
    """
    doc = store.load() if doc is None else doc
    out: dict = {}
    claude_env: Optional[dict] = None
    for entry in entries:
        choices = list(getattr(entry, "models", None) or ())
        if not choices:
            continue
        ids: dict = {}
        if getattr(entry, "builtin", False):
            if claude_env is None:
                try:
                    claude_env = claude_model_env(profile, doc=doc)
                except (RunnerError, providers.ProviderError):
                    claude_env = {}
            for alias in choices:
                selected = entry.model_aliases.get(alias, alias)
                var = provider_spec.CLAUDE_ALIAS_VARS.get(selected)
                value = str(claude_env.get(var, "")).strip() if var else ""
                value = value or (selected if selected != alias else "")
                if value and value != alias:
                    ids[alias] = value
        else:
            aliases = getattr(entry, "model_aliases", None) or {}
            for alias in choices:
                value = str(aliases.get(alias) or "").strip()
                if value and value != alias:
                    ids[alias] = value
        if ids:
            out[entry.name] = ids
    return out


def harness_child_env(
    profile: Profile,
    harness: harnesses.Harness,
    *,
    base_env: Optional[dict] = None,
    borrow: Optional[Profile] = None,
    tools: Optional[Sequence[str]] = None,
    effort: Optional[str] = None,
    model: Optional[str] = None,
    args: Optional[Sequence[str]] = None,
) -> dict:
    """Environment for a non-Claude profile harness.

    Non-Claude-safe runtime-profile env remains available, while Claude Code's
    namespace is filtered below. OAuth CLIs read their own namespaced home;
    API-key harnesses receive the runtime profile's shared token, or the base
    lender's when ``borrow`` is given, through their declared route.
    """
    if harness.builtin:
        return child_env(
            profile, with_token=True, base_env=base_env, borrow=borrow
        )
    if borrow is not None:
        try:
            borrow, _report = borrowing.require_allowed(
                profile, borrow.selector, entry=harness
            )
        except borrowing.BorrowError as exc:
            raise RunnerError(str(exc)) from exc
    else:
        try:
            harness_policy.require(profile, harness.name)
        except harness_policy.HarnessPolicyError as exc:
            raise RunnerError(str(exc)) from exc
    env = dict(os.environ if base_env is None else base_env)
    env.update(harness.env)
    env.update(lineage.effective_env(profile))

    finalize_harness_env(
        profile,
        harness,
        env,
        borrow=borrow,
        tools=tools,
        effort=effort,
        model=model,
        args=args,
    )
    return env


def harness_settings_env(
    profile: Profile,
    harness,
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
    tools: Optional[Sequence[str]] = None,
    doc: Optional[dict] = None,
) -> tuple:
    """``(env, sources)`` of the settings layer for a non-Claude harness.

    Mirrors the layer order of :func:`harness_child_env` and
    :func:`finalize_harness_env` (declared harness env, template, profile
    chain, provider translation env, Pi provider/tools projection), then
    keeps the settings-classified keys. The token and harness home are
    auth/runtime and are left to the live launch path; Pi's projected base
    URL and stream-usage flag are runtime and stay live as well.
    """
    if harness.builtin:
        return claude_settings_env(profile, borrow=borrow, doc=doc)
    template, chain = lineage.env_layers(profile, doc)
    extra_auth = harness_auth_keys(harness)
    raw: dict = {}
    raw_sources: dict = {}

    def apply(layer, source: str) -> None:
        for key, value in (layer or {}).items():
            name = str(key)
            if env_axis(name, extra_auth=extra_auth) != SETTINGS:
                continue
            raw[name] = str(value)
            raw_sources[name] = "template" if source == "template" else "profile"

    apply(harness.env, "profile")
    apply(template, "template")
    apply(chain, "profile")
    auth_source = borrow if borrow is not None else profile
    managed_token = (
        _api_key_for(auth_source) if harness.auth == "api-key" else None
    )
    settings: dict = {}
    sources: dict = {}
    for name, value in raw.items():
        if name.startswith(("CLAUDE_CODE_", "ANTHROPIC_")) and not (
            harness.auth == "api-key"
            and managed_token
            and name == harness.token_env
        ):
            continue
        if (
            harness.auth == "api-key"
            and name.upper().endswith("API_KEY")
            and (not managed_token or name != harness.token_env)
        ):
            continue
        settings[name] = value
        sources[name] = raw_sources.get(name, "profile")
    translation = harness_translation(
        profile, harness, borrow=borrow, effort=effort
    )
    for key, value in (translation.env or {}).items():
        name = str(key)
        if env_axis(name, extra_auth=extra_auth) != SETTINGS:
            continue
        settings[name] = str(value)
        sources[name] = "profile"
    if harness.provider_adapter == pi_provider.ADAPTER:
        try:
            projected = pi_provider.settings_env(
                profile, harness, borrow=borrow, effort=effort, tools=tools
            )
        except pi_provider.PiProviderError as exc:
            raise RunnerError(str(exc)) from exc
        # apply_env replaces the whole projection: a settings projection key
        # from a lower raw layer does not survive unless the live projection
        # sets it too.
        for name in pi_provider.PROJECTION_ENV:
            if env_axis(name, extra_auth=extra_auth) == SETTINGS:
                settings.pop(name, None)
                sources.pop(name, None)
        for key, value in projected.items():
            name = str(key)
            if env_axis(name, extra_auth=extra_auth) != SETTINGS:
                continue
            settings[name] = str(value)
            sources[name] = "profile"
    return settings, sources


def harness_env_with_snapshot(
    profile: Optional[Profile],
    harness,
    env: dict,
    snapshot_env: Optional[Mapping[str, str]],
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
    tools: Optional[Sequence[str]] = None,
) -> dict:
    """Overlay a session's settings snapshot on a non-Claude live env.

    The live resolution is still used for auth and runtime (fresh tokens,
    harness homes, shim URLs). Every settings key the live layers would add
    is removed first, so a key the snapshot omits is a default rather than a
    live template value, and the snapshot's keys are then applied.
    """
    extra_auth = harness_auth_keys(harness)
    if profile is None:
        live_settings = settings_env_only(
            harness.env, extra_auth=extra_auth
        )
    else:
        live_settings, _sources = harness_settings_env(
            profile, harness, borrow=borrow, effort=effort, tools=tools
        )
    for key in live_settings:
        env.pop(key, None)
    for key, value in (snapshot_env or {}).items():
        name = str(key)
        if env_axis(name, extra_auth=extra_auth) != SETTINGS:
            continue
        env[name] = str(value)
    return env


def harness_translation(
    profile: Profile,
    harness: harnesses.Harness,
    *,
    borrow: Optional[Profile] = None,
    effort: Optional[str] = None,
    compact_at: Optional[int] = None,
) -> translators.Translation:
    """The harness's translation of the backend this launch talks to.

    ``effort`` is the session's own reasoning choice. For Pi it decides
    which effort the translation carries (``--thinking`` and
    ``settings.json``): the caller's choice wins over the profile's, and a
    profile effort the provider cannot encode is dropped here exactly as in
    the env projection, so both surfaces stay in step.

    ``borrow`` takes the model table from the lender (``providers.launch_spec``)
    while every other spec field stays the running profile's, so a declared
    harness lists the lender's models the same way a Claude launch asks for
    them.

    ``compact_at`` is used where the profile declares no ``auto_compact_at``:
    a compaction range on a harness without one compacts at the range's min
    when nothing else says where (claunch-2cqjp, ``ctxsize.fallback_compact_at``).
    """
    auth_source = borrow if borrow is not None else profile
    try:
        provider = providers.resolve_name(auth_source)
        spec = providers.launch_spec(profile, provider, borrow=borrow)
    except providers.ProviderError as exc:
        raise RunnerError(str(exc)) from exc
    if harness.provider_adapter == pi_provider.ADAPTER:
        try:
            projected, _warning = pi_provider.projected_effort(
                spec, effort, provider=provider
            )
        except pi_provider.PiProviderError as exc:
            raise RunnerError(str(exc)) from exc
        spec = replace(spec, reasoning_effort=projected)
    if compact_at and not spec.auto_compact_at:
        spec = replace(spec, auto_compact_at=int(compact_at))
    if harness.provider_adapter == dsh_provider.ADAPTER:
        # The dsh provider, model list and effort ride in the overlay file
        # written by dsh_provider; only the declared option env stays here.
        translation = translators.Translation(env=spec.option_env(harness.name))
    else:
        translation = translators.for_harness(harness.name, spec)
    if translation.missing:
        raise RunnerError(
            f"harness {harness.name!r} cannot translate configured provider "
            f"field(s): {', '.join(translation.missing)}"
        )
    return translation


def harness_launch_args(
    profile: Profile,
    harness: harnesses.Harness,
    args: Sequence[str],
    *,
    tools: Optional[Sequence[str]] = None,
    effort: Optional[str] = None,
    model: Optional[str] = None,
    borrow: Optional[Profile] = None,
    compact_at: Optional[int] = None,
) -> list[str]:
    """Prepend the harness's translated launch arguments, then its adapter.

    Translated arguments (Codex's ``-c`` overrides) go first so anything the
    session passes explicitly is seen later by the harness and wins.
    ``tools`` is a session's explicit builtin-tool choice; ``None`` takes the
    profile's default. ``borrow`` is the profile whose token the launch
    spends, and it decides which model table the translated arguments and the
    adapter's default model come from — the same answer
    :func:`harness_translation` and :func:`harness_child_env` reach.
    """
    if harness.builtin:
        return list(args)
    translated = harness_translation(
        profile, harness, borrow=borrow, effort=effort, compact_at=compact_at
    ).args
    try:
        args_out = pi_provider.launch_args(
            profile,
            harness,
            [*translated, *args],
            tools=tools,
            effort=effort,
            borrow=borrow,
        )
        return dsh_provider.launch_args(
            profile,
            harness,
            args_out,
            tools=tools,
            effort=effort,
            model=model,
            borrow=borrow,
        )
    except (pi_provider.PiProviderError, dsh_provider.DshProviderError) as exc:
        raise RunnerError(str(exc)) from exc


def finalize_harness_env(
    profile: Profile,
    harness: harnesses.Harness,
    env: dict,
    *,
    borrow: Optional[Profile] = None,
    tools: Optional[Sequence[str]] = None,
    effort: Optional[str] = None,
    model: Optional[str] = None,
    args: Optional[Sequence[str]] = None,
    frozen_settings: Optional[Mapping[str, str]] = None,
    compact_at: Optional[int] = None,
) -> None:
    """Enforce profile auth/storage boundaries after all environment layers.

    Existing profiles often carry many ``ANTHROPIC_*`` and
    ``CLAUDE_CODE_*`` values. Except for the packaged Claude auth boundary,
    they remain available to Claude Code (including Kimi-compatible backends),
    but are not sprayed into unrelated CLI agents. Pi receives the profile's
    one launcher-managed token again below.

    The daemon calls this a second time after applying per-session ``--env``;
    otherwise that dead customization path could escape the same boundary.
    When the session has a settings snapshot, ``frozen_settings`` carries the
    snapshot settings plus any explicit session settings overrides: live
    settings from the provider translation are not reapplied over them, while
    auth, runtime and storage boundaries still come from this finalize pass.
    """
    if harness.builtin:
        _finalize_declared_auth(harness, env)
        return
    token_env = harness.token_env
    auth_source = borrow if borrow is not None else profile
    managed_token = (
        _api_key_for(auth_source) if harness.auth == "api-key" else None
    )
    for key in list(env):
        if key.startswith(("CLAUDE_CODE_", "ANTHROPIC_")) and not (
            harness.auth == "api-key" and managed_token and key == token_env
        ):
            env.pop(key, None)
        elif (
            harness.auth == "api-key"
            and key.upper().endswith("API_KEY")
            and (not managed_token or key != token_env)
        ):
            # A Pi profile has one explicit token route. Do not let whatever
            # API keys happened to start claunch choose Pi's backend.
            env.pop(key, None)
    translation = harness_translation(
        profile, harness, borrow=borrow, effort=effort, compact_at=compact_at
    )
    # harness_options.<harness>.env is the declared raw channel for this
    # harness: applied after the Claude-namespace filter above (so it is the
    # one way to hand such a key to another harness on purpose) and before
    # the token route, which stays authoritative. With a frozen settings
    # snapshot only its non-settings keys may land; settings are restored from
    # the snapshot after the harness projection below.
    if frozen_settings is None:
        env.update(translation.env)
    else:
        extra_auth = harness_auth_keys(harness)
        for key, value in translation.env.items():
            if env_axis(str(key), extra_auth=extra_auth) != SETTINGS:
                env[key] = value
    if managed_token:
        if not token_env:
            raise RunnerError(
                f"harness {harness.name!r} uses API-key auth but declares "
                "no token_env"
            )
        env[token_env] = managed_token
    _finalize_declared_auth(harness, env)
    try:
        if (
            frozen_settings is not None
            and harness.provider_adapter == pi_provider.ADAPTER
        ):
            # Freeze the snapshot's projection settings while still resolving
            # Pi's live runtime keys (base URL, shim/stream usage). Applying
            # the projection on a copy keeps live settings out of ``env``,
            # including keys the snapshot omits because it predates them.
            projected = dict(env)
            pi_provider.apply_env(
                profile, harness, projected, borrow=borrow, effort=effort
            )
            routing.apply_session(projected, projected.get("CLAUNCH_SESSION"))
            pi_provider.apply_tools_env(
                profile, harness, projected, tools=tools
            )
            extra_auth = harness_auth_keys(harness)
            for key in pi_provider.PROJECTION_ENV:
                env.pop(key, None)
            for key, value in projected.items():
                if key in pi_provider.PROJECTION_ENV and (
                    env_axis(str(key), extra_auth=extra_auth) != SETTINGS
                ):
                    env[str(key)] = str(value)
        else:
            pi_provider.apply_env(
                profile, harness, env, borrow=borrow, effort=effort
            )
            routing.apply_session(env, env.get("CLAUNCH_SESSION"))
            pi_provider.apply_tools_env(profile, harness, env, tools=tools)
        if harness.provider_adapter == dsh_provider.ADAPTER:
            dsh_provider.apply_env(
                profile,
                harness,
                env,
                borrow=borrow,
                effort=effort,
                model=model,
                args=args,
            )
    except (
        pi_provider.PiProviderError,
        dsh_provider.DshProviderError,
    ) as exc:
        raise RunnerError(str(exc)) from exc
    if frozen_settings is not None:
        extra_auth = harness_auth_keys(harness)
        for key, value in frozen_settings.items():
            if env_axis(str(key), extra_auth=extra_auth) == SETTINGS:
                env[str(key)] = str(value)
    if harness.home_env:
        home = harness.profile_home(profile.config_dir)
        home.mkdir(parents=True, exist_ok=True)
        # Like CLAUDE_CONFIG_DIR, the storage boundary is launcher-owned.
        env[harness.home_env] = str(home)
        _write_translated_files(home, translation)


def _write_translated_files(home, translation: translators.Translation) -> None:
    """Merge translated keys into files under the harness's profile home.

    Only the named keys change; everything else in the file is kept, so a
    setting the person wrote by hand survives every launch.
    """
    for relative, values in translation.files.items():
        path = home / relative
        doc: dict = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
                doc = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                doc = {}
        before = json.dumps(doc, sort_keys=True)
        for key, value in values.items():
            if value is translators.REMOVE:
                translators.drop_dotted(doc, key)
            else:
                translators.set_dotted(doc, key, value)
        if json.dumps(doc, sort_keys=True) == before:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def _api_key_for(auth_source: Profile) -> Optional[str]:
    """The one secret an API-key harness receives for ``auth_source``.

    The profile's ``set-token`` secret (own or inherited) wins; without one,
    the profile's effective YAML key is used (profile over provider). A provider
    configured once for the Claude harness authenticates other API-key harnesses. The
    same precedence the Claude harness applies to ``ANTHROPIC_AUTH_TOKEN``.
    """
    stored = lineage.stored_auth_token(auth_source)
    if stored:
        return stored
    try:
        return providers.spec_for(auth_source).api_key
    except providers.ProviderError as exc:
        raise RunnerError(str(exc)) from exc


def require_compact_fits(profile: Profile, provider: str) -> None:
    """Refuse a launch whose ``auto_compact_at`` exceeds its ``context_window``.

    ``provider`` is the backend this launch talks to (its own, a lender's, or
    an explicit ``--provider``) -- the one whose ``context_window`` applies.
    """
    try:
        problem = providers.compact_problem(profile, provider)
    except providers.ProviderError as exc:
        raise RunnerError(str(exc)) from exc
    if problem:
        raise RunnerError(problem)


def profile_harness(profile: Profile) -> harnesses.Harness:
    name = lineage.effective_harness(profile)
    entry = harnesses.get(name)
    if entry is None:  # effective_harness already validates; belt and braces
        raise RunnerError(f"unknown harness {name!r}")
    return entry


def _plain_spawn(
    profile: Profile,
    harness: harnesses.Harness,
    args: Sequence[str],
    *,
    cwd: Optional[str] = None,
    borrow: Optional[Profile] = None,
    tools: Optional[Sequence[str]] = None,
) -> int:
    full_args = [*harness.args, *args]
    cmd = [
        *harness.launch_command(),
        *harness_launch_args(
            profile, harness, full_args, tools=tools, borrow=borrow
        ),
    ]
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=harness_child_env(
                profile, harness, borrow=borrow, tools=tools, args=full_args
            ),
        ).returncode
    except FileNotFoundError as exc:
        raise RunnerError(
            f"could not find harness {harness.name!r} command "
            f"{harness.program()!r}; install it or update the harness declaration"
        ) from exc
    except OSError as exc:
        raise RunnerError(f"could not launch harness {harness.name!r}: {exc}") from exc


def _spawn(
    profile: Profile,
    args: Sequence[str],
    *,
    with_token: bool,
    borrow: Optional[Profile] = None,
    provider_override: Optional[str] = None,
    null_token: bool = False,
    cwd: Optional[str] = None,
    hide_reg_exe: bool = False,
) -> int:
    cmd = [config.claude_bin(), *args]
    # Through the same reg.exe shim as daemon sessions (wsl_reg_stub.py):
    # every claude launch probes reg.exe, and a WSL relay that never finishes
    # pins a host core until `wsl --shutdown`. Only when claude resolves, so a
    # missing executable still fails below with its own message rather than
    # as the shim's exit 127.
    if hide_reg_exe and shutil.which(cmd[0]):
        cmd = wsl_reg_stub.spawn_argv(cmd)
    try:
        completed = subprocess.run(
            cmd,
            cwd=cwd,
            env=child_env(
                profile,
                with_token=with_token,
                borrow=borrow,
                provider_override=provider_override,
                null_token=null_token,
            ),
        )
    except FileNotFoundError as exc:
        raise RunnerError(
            f"could not find {config.claude_bin()!r} executable; "
            f"is Claude Code installed? (override with {config.LAUNCHER_BIN_ENV})"
        ) from exc
    except OSError as exc:
        raise RunnerError(
            f"could not launch {config.claude_bin()!r}: {exc} "
            f"(override the executable with {config.LAUNCHER_BIN_ENV})"
        ) from exc
    return completed.returncode


def login(profile: Profile) -> int:
    """Run the selected harness's interactive login for ``profile``.

    ``setup-token`` renders a full-screen TUI and drives an interactive OAuth
    flow, so its stdio is left attached to the terminal (no piping/capture).
    Claude Code persists the resulting login inside the profile's
    ``CLAUDE_CONFIG_DIR``; if it instead only prints a token, the user can store
    it with ``claunch set-token``.
    """
    harness = profile_harness(profile)
    if not harness.builtin:
        if not harness.login_args:
            if harness.auth == "api-key":
                raise RunnerError(
                    f"harness {harness.name!r} uses the profile token as an "
                    f"API key; store it with 'claunch set-token {profile.name}'"
                )
            raise RunnerError(
                f"harness {harness.name!r} has no login command declared"
            )
        return _plain_spawn(profile, harness, harness.login_args)

    code = _spawn(profile, ["setup-token"], with_token=False)
    if code != 0:
        return code
    if credentials.has_token(profile):
        print(
            f"\nprofile {profile.name!r} is logged in.",
            file=sys.stderr,
        )
    else:
        print(
            f"\nlogin finished but no token was saved for profile {profile.name!r}. "
            f"If setup-token printed a token, store it with:\n"
            f"    claunch set-token {profile.name} <token>",
            file=sys.stderr,
        )
    return code


def _advance_pool(
    profile: Profile, *, borrow: Optional[Profile], null_token: bool
) -> None:
    """Spend this launch's rotation step on ``profile``'s key pool.

    Called immediately before a spawn, and only there: every refusal above it
    (a harness that does not take the flag, a provider that cannot be
    resolved, a profile whose context will not fit) ends the run without
    having touched the pool, so a launch that never happened does not move
    the cursor or bump ``use_count`` (claunch-wllke.3).

    A borrow authenticates with the lender's token and a null-token run
    injects none, so neither of those spends a step of the profile's own
    rotation.
    """
    if borrow is not None or null_token:
        return
    try:
        profile_keys.select_for_launch(profile)
    except profile_keys.KeysError as exc:
        raise RunnerError(str(exc)) from exc


def run(
    profile: Profile,
    args: Sequence[str] = (),
    *,
    borrow: Optional[Profile] = None,
    provider: Optional[str] = None,
    null_token: bool = False,
    cwd: Optional[str] = None,
    tools: Optional[Sequence[str]] = None,
    keep_reg_exe: bool = False,
) -> int:
    """Launch the harness selected by the profile.

    ``provider`` (from ``run --provider``) overrides the config-file provider
    resolution for this run only. ``null_token`` (from ``run --null``) launches
    with no OAuth token at all (see :func:`child_env`). ``cwd`` (from ``run
    --worktree``) starts claude in another directory; ``None`` inherits this
    process's, which is what every run that did not ask for a worktree wants.
    Under WSL claude starts with ``reg.exe`` hidden, as daemon sessions do
    (``daemon.wsl_hide_reg_exe``); ``keep_reg_exe`` (from ``run
    --keep-reg-exe``) skips that for this run, e.g. to use ``sudo`` inside it.
    """
    harness = profile_harness(profile)
    require_compact_fits(
        profile, provider or providers.resolve_name(borrow if borrow is not None else profile)
    )
    if not harness.builtin:
        if borrow is not None and not harness.borrowable:
            raise RunnerError(borrowing.capability(harness)["message"])
        incompatible = []
        if provider:
            incompatible.append("--provider")
        if null_token:
            incompatible.append("--null")
        if keep_reg_exe:
            incompatible.append("--keep-reg-exe")
        if incompatible:
            raise RunnerError(
                f"{', '.join(incompatible)} only applies to the claude harness; "
                f"profile {profile.selector!r} selects {harness.name!r}"
            )
        # The pool advances here, not at the top: everything above can refuse
        # the run, and a launch that never happens must not spend a rotation
        # step (claunch-wllke.3).
        _advance_pool(profile, borrow=borrow, null_token=null_token)
        return _plain_spawn(
            profile, harness, list(args), cwd=cwd, borrow=borrow, tools=tools
        )

    auth_source = borrow if borrow is not None else profile
    if provider:
        name, source = provider, "--provider"
    else:
        name, source = providers.resolve_with_source(auth_source)
    if not providers.uses_anthropic_oauth(name):
        # Tell the user why auth behaves differently on this run: with a
        # provider overriding the backend, the stored profile token (if any) is
        # exported as ANTHROPIC_AUTH_TOKEN instead of the OAuth injection.
        stored = lineage.stored_auth_token(auth_source)
        via = (
            "auth: stored profile token exported as ANTHROPIC_AUTH_TOKEN"
            if stored
            else "auth: no stored profile token; using the provider's env as configured"
        )
        print(
            f"provider {name!r} active ({source}); {via}",
            file=sys.stderr,
        )
    elif null_token:
        print(
            f"launching with no OAuth token ({OAUTH_TOKEN_ENV} cleared); "
            "log in with /login",
            file=sys.stderr,
        )
    elif borrow is not None:
        if lineage.lookup_token(borrow) is None:
            # An empty token is allowed: launch anyway so the user can /login
            # interactively inside Claude Code instead of hard-failing here.
            print(
                f"warning: profile {borrow.name!r} has no token to borrow; "
                f"log in with /login, or run 'claunch login {borrow.name}' first",
                file=sys.stderr,
            )
    if (
        not null_token
        and onboarding.state(profile) != onboarding.DONE
        and onboarding.has_credential(auth_source)
    ):
        # Only a hint: run never writes the profile's .claude.json; the
        # user decides with 'claunch onboard' (claunch-1lpzm.1).
        print(f"hint: {onboarding.hint(profile)}", file=sys.stderr)
    _advance_pool(profile, borrow=borrow, null_token=null_token)
    return _spawn(
        profile,
        list(args),
        with_token=True,
        borrow=borrow,
        provider_override=provider,
        null_token=null_token,
        cwd=cwd,
        hide_reg_exe=not keep_reg_exe,
    )


def heartbeat(
    profile: Profile, prompt: str = "heartbeat", timeout: float = 120.0
) -> Heartbeat:
    """Run the profile harness non-interactively and report whether it worked.

    Captures output instead of attaching the terminal, so a broken/expired login
    fails fast rather than dropping into an interactive prompt.
    """
    harness = profile_harness(profile)
    if harness.builtin:
        cmd = [config.claude_bin(), "-p", prompt]
        env = child_env(profile, with_token=True)
    else:
        if not harness.heartbeat_args:
            raise RunnerError(
                f"harness {harness.name!r} has no non-interactive health-check "
                "command; declare harnesses.<name>.heartbeat_args to enable validate"
            )
        runtime_args = harness_launch_args(
            profile, harness, [*harness.args, *harness.heartbeat_args, prompt]
        )
        cmd = [*harness.launch_command(), *runtime_args]
        env = harness_child_env(profile, harness)
    try:
        completed = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise RunnerError(
            f"could not find harness {harness.name!r} command "
            f"{harness.program()!r}"
        ) from exc
    except subprocess.TimeoutExpired:
        return Heartbeat(ok=False, code=None, reason=f"timed out after {int(timeout)}s", output="")

    output = (completed.stdout or "").strip()
    if completed.returncode == 0:
        return Heartbeat(ok=True, code=0, reason="ok", output=output)
    reason = (completed.stderr or "").strip() or output or f"exit {completed.returncode}"
    return Heartbeat(ok=False, code=completed.returncode, reason=reason, output=output)
