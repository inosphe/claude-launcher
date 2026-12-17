"""The harness-neutral description of a backend: one set of values per provider.

A provider entry in ``~/.claude-launcher/.claunch.yaml`` describes *the backend* -- where it
is, which models it serves, what it costs in context -- in one vocabulary
that no harness owns.  At launch a per-harness translator
(:mod:`translators`) turns that description into the harness's own words:
Claude's ``ANTHROPIC_*`` environment, Codex's ``-c key=value`` overrides,
Pi's in-process provider registration.

::

    providers:
      deepseek:
        api_key: "sk-..."                  # below the profile's set-token secret
        endpoints:                         # per *protocol*, a fact of the backend
          anthropic: https://api.deepseek.com/anthropic
          openai:    https://api.deepseek.com
        models:                            # role -> the id the backend accepts
          default: deepseek-flash
          small:   deepseek-flash
          large:   deepseek-v4-pro
          # xlarge: the tier above large (defaults to large); subagent defaults to small
        context_window: 1000000
        auto_compact_at: 900000
        reasoning_effort: high
        openai_reasoning_format: deepseek
        harness_options:                   # the one harness-keyed place
          claude:
            model_tag: "[1m]"              # only needed while context_window is unknown
            env: {CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS: "1"}
          codex:
            config: {model_reasoning_effort: xhigh}
          pi:
            settings: {hideThinkingBlock: true}
            tools: {full_read: false}      # switch a claunch builtin tool off

    profiles:
      work:
        provider: deepseek
        models: {default: deepseek-v4-pro}   # same field names, one layer up
        auto_compact_at: 600000
        harness_options: {...}

A profile overlays ``api_key``, ``models``, ``context_window``, ``auto_compact_at``,
``reasoning_effort`` and ``harness_options`` on its provider (root ancestor
first, the profile itself last).  ``endpoints`` and
``openai_reasoning_format`` identify the backend and stay on the provider.

The pre-schema form -- a provider ``env:`` of Claude-vocabulary variables --
is still read: :func:`from_legacy_env` reverse-translates it into a spec so
every other harness can use such a provider, while the Claude harness keeps
receiving the recorded variables verbatim (``legacy_env``) until
``claunch migrate-config`` rewrites the file.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Dict, Iterable, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class OpenAIUrls:
    """One endpoint expressed as an SDK base URL and a direct request URL."""

    base_url: str
    chat_completions_url: str


@lru_cache(maxsize=128)
def openai_urls(endpoint: str) -> OpenAIUrls:
    """Interpret ``endpoints.openai`` identically for every consumer.

    The value is the backend's API base, including any required version path.
    A full Chat Completions URL is accepted for compatibility. Arbitrary bases
    retain their path; only Fireworks' historical ``/inference`` base gains
    ``/v1``. Queries and fragments are rejected because SDKs and the shim
    append resource paths to the base string. Memoization bounds repeated
    compatibility warnings during polls.
    """
    endpoint = endpoint.strip()
    if not endpoint:
        return OpenAIUrls("", "")
    parts = urlsplit(endpoint)
    if parts.query or parts.fragment:
        raise SpecError(
            "endpoints.openai must be an API base URL without query parameters "
            "or a fragment"
        )
    path = parts.path.rstrip("/")
    suffix = "/chat/completions"
    if path.endswith(suffix):
        path = path[:-len(suffix)]
    if (
        parts.scheme == "https"
        and parts.netloc.lower() == "api.fireworks.ai"
        and path == "/inference"
    ):
        path += "/v1"
        # Never include the supplied URL: query parameters may hold secrets.
        logging.getLogger(__name__).warning(
            "Fireworks OpenAI endpoint /inference was normalized to /inference/v1; "
            "set endpoints.openai to https://api.fireworks.ai/inference/v1"
        )
    return OpenAIUrls(
        urlunsplit(parts._replace(path=path)),
        urlunsplit(parts._replace(path=path + suffix)),
    )


#: Model roles, in the order harnesses that take a flat list receive them.
#: ``xlarge`` is the tier above ``large`` (Claude's Fable slot over its Opus
#: slot); left out, it follows ``large``, as ``subagent`` follows ``small``.
#: ``medium`` is the tier between ``small`` and ``large`` (Claude's Sonnet
#: slot). It and ``default`` stand in for each other: a profile that declares
#: only one of them gets that id for both (claunch-h6qjq) -- ``default`` keeps
#: meaning "the id the profile launches with" and ``medium`` names the tier,
#: so a spawn can ask for the tier without leaning on the profile's default.
MODEL_ROLES: Tuple[str, ...] = ("default", "small", "medium", "large", "xlarge", "subagent")
#: role -> the role it falls back to when not set. ``default`` and ``medium``
#: point at each other; every reader follows the chain with a ``seen`` guard
#: (:func:`role_chain`), so the pair resolves to whichever one is declared and
#: to nothing when neither is.
ROLE_FALLBACKS: Dict[str, str] = {
    "xlarge": "large",
    "subagent": "small",
    "medium": "default",
    "default": "medium",
}


def role_chain(role: str) -> Tuple[str, ...]:
    """``role`` followed by the roles it falls back to, each once.

    The fallback table has a cycle (``default`` <-> ``medium``), so walking it
    without this guard would not end."""
    out = []
    while role and role not in out:
        out.append(role)
        role = ROLE_FALLBACKS.get(role, "")
    return tuple(out)

#: Protocol names an ``endpoints`` map may carry.
PROTOCOLS: Tuple[str, ...] = ("anthropic", "openai")

#: Cross-harness effort values accepted by the neutral spec.  These are the
#: common values carried by Claude Code, Codex and Pi without lossy mapping.
REASONING_EFFORTS: Tuple[str, ...] = ("low", "medium", "high")
#: OpenAI Chat Completions reasoning encodings the Pi adapter implements.
#: This is explicit backend metadata; it is never inferred from a URL or model
#: name.  Additional formats can be added when their request contract is
#: implemented and covered by a wire-level test.
#:
#: ``deepseek`` sends ``thinking: {type: enabled}`` plus ``reasoning_effort``;
#: ``openai`` sends ``reasoning_effort`` alone, Openai's own request shape.
OPENAI_REASONING_FORMATS: Tuple[str, ...] = ("deepseek", "openai")

#: Which ``harness_options.<harness>`` keys each packaged translator accepts.
HARNESS_OPTION_CHANNELS: Dict[str, Tuple[str, ...]] = {
    "claude": ("env", "model_tag"),
    "codex": ("env", "config"),
    "pi": ("env", "settings", "tools"),
    "dsh-acp": ("env",),
    "dsh-tui": ("env",),
}

#: Provider/profile fields that make up the spec (besides ``harness_options``).
SPEC_FIELDS: Tuple[str, ...] = (
    "api_key",
    "endpoints",
    "models",
    "context_window",
    "auto_compact_at",
    "reasoning_effort",
    "openai_reasoning_format",
)
#: The subset a profile entry may overlay.
PROFILE_SPEC_FIELDS: Tuple[str, ...] = (
    "api_key",
    "models",
    "context_window",
    "auto_compact_at",
    "reasoning_effort",
)
HARNESS_OPTIONS_FIELD = "harness_options"
#: Keys a ``providers.<name>`` entry may carry besides :data:`SPEC_FIELDS`.
#: Each one is read by another module, not by this one, so their spellings and
#: their rules live there: ``service`` (:mod:`providers`), ``harness`` and
#: ``allowed_harnesses`` (:mod:`harness_policy`), and the three routing facts
#: (:mod:`routing`). Listed here only so the install form can tell a typo from
#: a field it does not know about (see :func:`unknown_fields`).
PROVIDER_EXTRA_FIELDS: Tuple[str, ...] = (
    "service",
    "harness",
    "allowed_harnesses",
    # The :mod:`routing` facts, spelled here rather than imported: this
    # module is loaded by every reader and must not drag the routing shim's
    # imports in behind it. ``tests/test_provider_install.py`` holds this list
    # to the constants routing actually reads, so the two spellings cannot
    # drift apart -- which is how ``routing`` and ``dynamic`` were missing
    # from a first cut of this tuple while `claunch routing set` was writing
    # them.
    "anthropic_auth_header",
    "anthropic_translation",
    "session_header",
    "session_affinity",
    "overloaded_retry_after",
    "routing",
    "dynamic",
)
#: Pre-schema spellings an *existing* entry may still carry. A provider written
#: by the install form never has them -- ``claunch migrate-config`` retires
#: ``env`` -- but rejecting them would break every unmigrated config the form
#: is asked to list.
LEGACY_PROVIDER_FIELDS: Tuple[str, ...] = ("env", "api-key")
#: cflow v2 capability overrides (docs/cflow-v2.md 6.2). Accepted on a
#: provider, a profile, and as a channel of every ``harness_options.<h>``
#: block; the spec only checks their shape -- ``cflow2.caps`` resolves them
#: and reports unknown ids. Not a :data:`SPEC_FIELDS` member: it describes
#: what the harness+backend can do, not the backend itself.
CAPABILITIES_FIELD = "capabilities"
#: ``harness_options`` channels every harness accepts, whatever its translator.
UNIVERSAL_HARNESS_OPTION_CHANNELS: Tuple[str, ...] = (CAPABILITIES_FIELD,)

#: Claude Code's context-window decoration on a model id (``name[1m]``).
MODEL_TAG_RE = re.compile(r"(\[[^\]]*\])\s*$")

# --- Claude's vocabulary, used by the reverse translation of legacy ``env``.
CLAUDE_BASE_URL = "ANTHROPIC_BASE_URL"
CLAUDE_AUTH_TOKEN = "ANTHROPIC_AUTH_TOKEN"
CLAUDE_COMPACT_WINDOW = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
CLAUDE_REASONING_EFFORT = "CLAUDE_CODE_EFFORT_LEVEL"
#: role -> the Claude variables that carry it, primary first.
CLAUDE_MODEL_VARS: Dict[str, Tuple[str, ...]] = {
    "default": ("ANTHROPIC_MODEL",),
    "small": ("ANTHROPIC_DEFAULT_HAIKU_MODEL",),
    # Sonnet's variable is the medium tier's. A profile that declares only
    # ``default`` still fills it through the default <-> medium fallback, so
    # the environment such a profile produces is the one it produced when
    # this variable belonged to ``default``.
    "medium": ("ANTHROPIC_DEFAULT_SONNET_MODEL",),
    "large": ("ANTHROPIC_DEFAULT_OPUS_MODEL",),
    "xlarge": ("ANTHROPIC_DEFAULT_FABLE_MODEL",),
    "subagent": ("CLAUDE_CODE_SUBAGENT_MODEL",),
}
CLAUDE_MODEL_KEYS: Tuple[str, ...] = tuple(
    key for keys in CLAUDE_MODEL_VARS.values() for key in keys
) + ("ANTHROPIC_SMALL_FAST_MODEL",)

_ALIAS_VAR_PREFIX = "ANTHROPIC_DEFAULT_"
_ALIAS_VAR_SUFFIX = "_MODEL"


def _claude_alias_vars() -> Dict[str, str]:
    """Model alias -> the variable that decides the backend model it reaches.

    Claude Code reads ``--model=sonnet`` through
    ``ANTHROPIC_DEFAULT_SONNET_MODEL``, and that variable is already in
    :data:`CLAUDE_MODEL_VARS` as the ``medium`` role's. The names are
    therefore read off that table rather than typed beside it: the alias is
    the variable's own middle word, so a role added there adds its alias here
    and the two directions cannot disagree.
    """
    out: Dict[str, str] = {}
    for keys in CLAUDE_MODEL_VARS.values():
        for key in keys:
            if key.startswith(_ALIAS_VAR_PREFIX) and key.endswith(_ALIAS_VAR_SUFFIX):
                alias = key[len(_ALIAS_VAR_PREFIX):-len(_ALIAS_VAR_SUFFIX)].lower()
                out[alias] = key
    return out


#: What a harness's model *choice* resolves to, for the harnesses that decide
#: it here rather than at the harness's own end -- see
#: :func:`claude_launcher.runner.model_ids`.
CLAUDE_ALIAS_VARS: Dict[str, str] = _claude_alias_vars()

#: Every key a ``models:`` map may carry: the role names plus the claude alias
#: words. The routing shim resolves both vocabularies against this table when
#: a provider runs in dynamic mode (see :mod:`claude_launcher.routing`).
MODEL_KEYS: Tuple[str, ...] = MODEL_ROLES + tuple(CLAUDE_ALIAS_VARS)

#: Empty pins the runner enforces itself; a legacy ``env`` carried them by
#: convention and the migration drops them.
CLAUDE_REDUNDANT_PINS: Dict[str, str] = {
    "ANTHROPIC_API_KEY": "",
    "CLAUDE_CODE_OAUTH_TOKEN": "",
}


class SpecError(Exception):
    """A provider or profile entry that does not fit the schema."""


@dataclass(frozen=True)
class ProviderSpec:
    """One backend, described without reference to any harness."""

    api_key: Optional[str] = None
    endpoints: Dict[str, str] = field(default_factory=dict)
    models: Dict[str, str] = field(default_factory=dict)
    context_window: Optional[int] = None
    auto_compact_at: Optional[int] = None
    reasoning_effort: Optional[str] = None
    openai_reasoning_format: Optional[str] = None
    #: ``{harness: {channel: value}}`` -- validated against
    #: :data:`HARNESS_OPTION_CHANNELS` for packaged harnesses.
    harness_options: Dict[str, Dict[str, object]] = field(default_factory=dict)
    #: The recorded Claude-vocabulary ``env`` of a not-yet-migrated provider.
    #: When set, the Claude translator returns it verbatim.
    legacy_env: Optional[Dict[str, str]] = None
    #: ``{capability id: true | false | {enabled, args}}`` (cflow v2).
    capabilities: Dict[str, object] = field(default_factory=dict)

    # -- convenience -------------------------------------------------------
    def endpoint(self, protocol: str) -> Optional[str]:
        value = str(self.endpoints.get(protocol) or "").strip()
        return value or None

    def model(self, role: str) -> Optional[str]:
        """The id for ``role`` with the role fallbacks applied."""
        for name in role_chain(role):
            value = str(self.models.get(name) or "").strip()
            if value:
                return value
        return None

    def model_list(self) -> Tuple[str, ...]:
        """Distinct model ids, default first, in role order."""
        out = []
        for role in MODEL_ROLES:
            value = self.model(role)
            if value and value not in out:
                out.append(value)
        return tuple(out)

    def options(self, harness: str) -> Dict[str, object]:
        block = self.harness_options.get(harness)
        return dict(block) if isinstance(block, dict) else {}

    def option_env(self, harness: str) -> Dict[str, str]:
        env = self.options(harness).get("env")
        return (
            {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}
        )

    def is_empty(self) -> bool:
        return not (
            self.api_key
            or self.endpoints
            or self.models
            or self.context_window
            or self.auto_compact_at
            or self.reasoning_effort
            or self.openai_reasoning_format
            or self.harness_options
            or self.legacy_env
        )

    def describes_backend(self) -> bool:
        """Whether this spec points somewhere other than plain Anthropic."""
        return bool(self.api_key or self.endpoints or self.legacy_env)


# --- parsing ----------------------------------------------------------------


def _int_or_none(value, what: str) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise SpecError(f"{what} must be a whole number of tokens, not {value!r}")
    if number <= 0:
        raise SpecError(f"{what} must be positive, not {number}")
    return number


def _enum_or_none(value, what: str, allowed: Iterable[str]) -> Optional[str]:
    if value is None or value == "":
        return None
    text = str(value).strip().lower()
    choices = tuple(allowed)
    if text not in choices:
        raise SpecError(
            f"{what} must be one of {', '.join(choices)}, not {value!r}"
        )
    return text


def _str_map(value, what: str, allowed: Optional[Iterable[str]] = None) -> Dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SpecError(f"{what} must be a mapping")
    out: Dict[str, str] = {}
    allowed_set = set(allowed) if allowed is not None else None
    for key, item in value.items():
        name = str(key)
        if allowed_set is not None and name not in allowed_set:
            raise SpecError(
                f"{what}.{name} is not a known key (expected one of "
                f"{', '.join(sorted(allowed_set))})"
            )
        text = str(item or "").strip()
        if text:
            out[name] = text
    return out


def known_fields(*, profile: bool = False) -> Tuple[str, ...]:
    """Every key :func:`from_entry` (and the modules beside it) read from an entry."""
    if profile:
        fields = PROFILE_SPEC_FIELDS
    else:
        fields = SPEC_FIELDS + PROVIDER_EXTRA_FIELDS + LEGACY_PROVIDER_FIELDS
    return tuple(fields) + (HARNESS_OPTIONS_FIELD, CAPABILITIES_FIELD)


def unknown_fields(entry, *, profile: bool = False) -> Tuple[str, ...]:
    """Keys in ``entry`` that no module reads, sorted.

    :func:`from_entry` ignores keys it does not own: the config file is shared
    by several readers, and a key this one does not read is theirs. A *write*
    has no such excuse -- ``endpionts`` or ``context_windows`` is a typo whose
    only effect is a provider that silently falls back to plain Anthropic, with
    no error anywhere. So the writer asks this first and refuses the entry
    (:func:`claude_launcher.providers.validate_entry`).
    """
    if not isinstance(entry, dict):
        return ()
    known = set(known_fields(profile=profile))
    return tuple(sorted(str(key) for key in entry if str(key) not in known))


def parse_capabilities(value, what: str) -> Dict[str, object]:
    """Shape-check a ``capabilities`` block: id -> bool or {enabled, args}."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SpecError(f"{what} must be a mapping of capability id -> true/false")
    out: Dict[str, object] = {}
    for key, item in value.items():
        name = str(key).strip()
        if isinstance(item, bool):
            out[name] = item
            continue
        if not isinstance(item, dict) or set(map(str, item)) - {"enabled", "args"}:
            raise SpecError(
                f"{what}.{name} must be true, false or a mapping of enabled/args"
            )
        if "enabled" in item and not isinstance(item["enabled"], bool):
            raise SpecError(f"{what}.{name}.enabled must be true or false")
        args = item.get("args")
        if args is not None and not (
            isinstance(args, list) and all(isinstance(a, (str, int, float)) for a in args)
        ):
            raise SpecError(f"{what}.{name}.args must be a list of strings")
        out[name] = dict(item)
    return out


def parse_harness_options(value, what: str) -> Dict[str, Dict[str, object]]:
    """Validate a ``harness_options`` block; unknown channels are errors."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SpecError(f"{what} must be a mapping of harness name -> options")
    out: Dict[str, Dict[str, object]] = {}
    for harness, block in value.items():
        name = str(harness)
        if block is None:
            continue
        if not isinstance(block, dict):
            raise SpecError(f"{what}.{name} must be a mapping")
        channels = HARNESS_OPTION_CHANNELS.get(name)
        cleaned: Dict[str, object] = {}
        for channel, item in block.items():
            cname = str(channel)
            if cname == CAPABILITIES_FIELD:
                cleaned[cname] = parse_capabilities(item, f"{what}.{name}.{cname}")
                continue
            if channels is not None and cname not in channels:
                raise SpecError(
                    f"{what}.{name}.{cname} is not accepted by the {name} "
                    f"translator (it takes: {', '.join(channels)})"
                )
            if cname in ("env", "config", "settings"):
                if not isinstance(item, dict):
                    raise SpecError(f"{what}.{name}.{cname} must be a mapping")
                cleaned[cname] = dict(item)
            elif cname == "tools":
                # {tool name: on/off} -- the builtin tools of that harness.
                if not isinstance(item, dict) or not all(
                    isinstance(v, bool) for v in item.values()
                ):
                    raise SpecError(
                        f"{what}.{name}.{cname} must map tool names to true/false"
                    )
                cleaned[cname] = dict(item)
            elif cname == "model_tag":
                cleaned[cname] = "" if item is None else str(item)
            else:
                cleaned[cname] = item
        out[name] = cleaned
    return out


def from_entry(entry: dict, what: str, *, profile: bool = False) -> ProviderSpec:
    """Parse the schema fields of one provider (or profile) entry.

    ``profile=True`` restricts the accepted fields to
    :data:`PROFILE_SPEC_FIELDS` and never reads ``env`` (a profile's legacy
    ``env`` is applied by the runner as Claude-vocabulary overrides, exactly
    as before the schema).
    """
    entry = entry if isinstance(entry, dict) else {}
    if "api-key" in entry and "api_key" not in entry:
        entry = {**entry, "api_key": entry["api-key"]}
    allowed = PROFILE_SPEC_FIELDS if profile else SPEC_FIELDS
    for name in SPEC_FIELDS:
        if name in entry and name not in allowed:
            raise SpecError(f"{what}.{name} belongs on the provider, not a profile")
    spec = ProviderSpec(
        api_key=(str(entry.get("api_key") or "").strip() or None)
        if "api_key" in allowed
        else None,
        endpoints=_str_map(entry.get("endpoints"), f"{what}.endpoints", PROTOCOLS)
        if "endpoints" in allowed
        else {},
        models=_str_map(entry.get("models"), f"{what}.models", MODEL_KEYS),
        context_window=_int_or_none(
            entry.get("context_window"), f"{what}.context_window"
        ),
        auto_compact_at=_int_or_none(
            entry.get("auto_compact_at"), f"{what}.auto_compact_at"
        ),
        reasoning_effort=_enum_or_none(
            entry.get("reasoning_effort"),
            f"{what}.reasoning_effort",
            REASONING_EFFORTS,
        ),
        openai_reasoning_format=_enum_or_none(
            entry.get("openai_reasoning_format"),
            f"{what}.openai_reasoning_format",
            OPENAI_REASONING_FORMATS,
        )
        if "openai_reasoning_format" in allowed
        else None,
        harness_options=parse_harness_options(
            entry.get(HARNESS_OPTIONS_FIELD), f"{what}.{HARNESS_OPTIONS_FIELD}"
        ),
        capabilities=parse_capabilities(
            entry.get(CAPABILITIES_FIELD), f"{what}.{CAPABILITIES_FIELD}"
        ),
    )
    if (
        spec.context_window
        and spec.auto_compact_at
        and spec.auto_compact_at > spec.context_window
    ):
        raise SpecError(
            f"{what}.auto_compact_at ({spec.auto_compact_at}) exceeds "
            f"context_window ({spec.context_window})"
        )
    if not profile:
        legacy = entry.get("env")
        if isinstance(legacy, dict) and legacy:
            legacy_env = {str(k): str(v) for k, v in legacy.items()}
            reverse = from_legacy_env(legacy_env)
            # Schema fields written next to a legacy env win over what the
            # env implies; the env itself still reaches Claude verbatim.
            spec = overlay(reverse, spec)
            spec = replace(spec, legacy_env=legacy_env)
    return spec


def overlay(base: ProviderSpec, top: ProviderSpec) -> ProviderSpec:
    """``top``'s set fields over ``base``; mappings merge key by key."""
    options: Dict[str, Dict[str, object]] = {
        k: dict(v) for k, v in base.harness_options.items()
    }
    for harness, block in top.harness_options.items():
        merged = options.setdefault(harness, {})
        for channel, value in block.items():
            if isinstance(value, dict) and isinstance(merged.get(channel), dict):
                merged[channel] = {**merged[channel], **value}
            else:
                merged[channel] = value
    return ProviderSpec(
        api_key=top.api_key or base.api_key,
        endpoints={**base.endpoints, **top.endpoints},
        models={**base.models, **top.models},
        context_window=top.context_window or base.context_window,
        auto_compact_at=top.auto_compact_at or base.auto_compact_at,
        reasoning_effort=top.reasoning_effort or base.reasoning_effort,
        openai_reasoning_format=(
            top.openai_reasoning_format or base.openai_reasoning_format
        ),
        harness_options=options,
        legacy_env=top.legacy_env if top.legacy_env is not None else base.legacy_env,
        capabilities={**base.capabilities, **top.capabilities},
    )


# --- reverse translation of a legacy Claude env ------------------------------


def split_model_tag(model: str) -> Tuple[str, str]:
    """``deepseek-flash[1m]`` -> ``("deepseek-flash", "[1m]")``."""
    text = str(model or "").strip()
    match = MODEL_TAG_RE.search(text)
    if not match:
        return text, ""
    return text[: match.start()].rstrip(), match.group(1)


def url_has_path(url: str) -> bool:
    try:
        path = urlsplit(url).path
    except ValueError:
        return True
    return bool(path.strip("/"))


def from_legacy_env(env: Dict[str, str]) -> ProviderSpec:
    """Read a Claude-vocabulary ``env`` back into the neutral vocabulary.

    Only what the env states is recorded.  ``endpoints.openai`` is filled
    from the Anthropic URL solely when that URL has no path -- one host
    serving both protocols under the same root is then the only reading;
    a path (DeepSeek's ``/anthropic``) may or may not be shared, so the
    field is left for a person to declare.  A bracket tag shared by every
    model id is lifted into ``harness_options.claude.model_tag``.
    """
    env = {str(k): str(v) for k, v in (env or {}).items()}
    endpoints: Dict[str, str] = {}
    base_url = env.get(CLAUDE_BASE_URL, "").strip()
    if base_url:
        endpoints["anthropic"] = base_url
        if not url_has_path(base_url):
            endpoints["openai"] = base_url
    models: Dict[str, str] = {}
    tags = []
    for role, keys in CLAUDE_MODEL_VARS.items():
        for key in keys:
            value = env.get(key, "").strip()
            if value:
                name, tag = split_model_tag(value)
                models[role] = name
                tags.append(tag)
                break
    options: Dict[str, Dict[str, object]] = {}
    # The role ids are always the bare names: no backend accepts the tag.
    # One tag shared by every id is the Claude decoration and is recorded
    # as such; a mixed set is recorded as "no tag" and the migration pins
    # the tagged variables verbatim for Claude (its outcome check does).
    tag = tags[0] if tags and all(t == tags[0] for t in tags) else ""
    # A fallback role that merely repeats its source is the fallback at work.
    # ``medium`` and ``default`` fall back to each other: the first of the
    # pair in table order (``medium``) is dropped, and ``default`` then no
    # longer repeats anything, so one of the two always stays.
    for role, source in ROLE_FALLBACKS.items():
        if models.get(role) and models[role] == models.get(source):
            del models[role]
    if tag:
        options.setdefault("claude", {})["model_tag"] = tag
    api_key = env.get(CLAUDE_AUTH_TOKEN, "").strip() or None
    compact = None
    try:
        compact = _int_or_none(env.get(CLAUDE_COMPACT_WINDOW), CLAUDE_COMPACT_WINDOW)
    except SpecError:
        compact = None
    effort = env.get(CLAUDE_REASONING_EFFORT, "").strip().lower()
    reasoning_effort = effort if effort in REASONING_EFFORTS else None
    return ProviderSpec(
        api_key=api_key,
        endpoints=endpoints,
        models=models,
        auto_compact_at=compact,
        reasoning_effort=reasoning_effort,
        harness_options=options,
    )
