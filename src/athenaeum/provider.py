# SPDX-License-Identifier: Apache-2.0
"""LLM provider seam + first-party backends (issue athenaeum#330).

Centralizes LLM client construction behind a single factory so the four
``messages.create`` call sites (:mod:`athenaeum.tiers`,
:mod:`athenaeum.contradictions`, :mod:`athenaeum.resolutions`, and — on the
recall hot path — :mod:`athenaeum.query_topics`) never learn which backend is
serving them. Two backends ship:

``api`` (default)
    Wraps today's :class:`anthropic.Anthropic` client verbatim. Params pass
    through UNCHANGED, so prompt caching (issue athenaeum#230), the Messages Batch API
    (issue athenaeum#236), retries, and every other SDK behavior are byte-for-byte
    identical to the pre-athenaeum#330 code. The returned object *is* a real
    ``anthropic.Anthropic``.

``claude-cli``
    Drives the operator's ambient Claude Code subscription login via
    ``claude -p --model <id> --system-prompt <sys> --output-format json``.
    No credential handling: exactly like the git-push path (athenaeum#284), athenaeum
    relies on the operator's own ``claude`` login. The adapter mirrors the
    slice of the SDK surface the call sites use — ``client.messages.create(
    **params)`` returning an object whose text answer is read via
    :func:`response_text` (the first ``type == "text"`` content block, skipping
    any leading thinking blocks — issue athenaeum#578) plus a ``.usage`` carrying the
    four token counters :func:`athenaeum.models.cache_usage_counts` reads — so
    the call sites need no change.

Known constraints (implemented here / at the call sites, documented in
``docs/reference/configuration.md``):

* **Batch mode is API-only.** ``ATHENAEUM_BATCH_MODE`` + ``claude-cli`` is a
  loud startup error (see :func:`athenaeum.librarian.run_librarian`); the Batch
  API is an Anthropic-endpoint feature with no CLI equivalent.
* **``cache_control`` is stripped** on the CLI path (caching breakpoints do not
  apply); it is preserved untouched on the ``api`` path.
* **Cost is subscription-covered.** Token COUNTS from the CLI JSON envelope are
  still recorded in :class:`~athenaeum.models.TokenUsage` (tagged by model), but
  ``estimated_cost_usd`` reports ``$0`` for a subscription run (the caller sets
  :attr:`TokenUsage.subscription_covered`).
* **Rate-limit / transient CLI failures (subprocess exit code + stderr, or the
  JSON envelope's ``is_error``/``subtype``, matching ``_looks_retryable``) map
  to :class:`athenaeum._retry.TransientError`, the same shared "please retry
  me" currency any backend can raise (issue athenaeum#782).** ``with_retry``
  now catches it and retries in-run, exactly like the ``api`` backend's SDK
  transient types; only on exhaustion does it surface downstream as
  :class:`athenaeum._retry.TransientAPIError` (the give-up type), same as
  before. A CLI subprocess **timeout** is the one exception: it still maps
  directly to :class:`~athenaeum._retry.TransientAPIError` (not retried
  in-run) — a `with_retry` timeout budget of `max_attempts` × up to
  `ATHENAEUM_CLAUDE_CLI_TIMEOUT` seconds each would multiply an already
  generous single-call timeout, so this stays a same-run give-up; the
  single-machine run-lock + resume make the next run pick it up safely.

**Contract:** one factory (:func:`build_llm_client`) hides which backend is
serving a call site behind the shared ``messages.create(**params) ->
LLMResponse`` surface (see the :class:`LLMBackend` Protocol family below), and
one capability table (:func:`capabilities_for` / :class:`ProviderCapabilities`)
DECLARES what each backend can honor (``max_tokens``, ``stop_reason``,
``cache_control``, sampling params, batching) instead of a backend silently
dropping a param it cannot serve. A call site branches on the declared
capability, never on the provider id string.

**Factoring rule:** this module owns the LLM TRANSPORT seam — client
construction, backend capability declarations, and param/response translation
between the four call sites' expectations and each concrete backend
(``api`` wraps the Anthropic SDK unchanged; ``claude-cli`` drives the
``claude`` subscription CLI). It does NOT own prompt content, response
parsing/coercion (each call site's own job), or spend accounting
(:mod:`athenaeum.spend` reads the token counts this module's responses carry,
but this module never writes the ledger itself).

**Layering:** L3 service. Module scope imports :mod:`athenaeum._retry` and
:mod:`athenaeum.outbound_pii` (sibling L3) — never L4. ``anthropic`` (the
``api`` backend's SDK) is imported lazily inside :func:`build_llm_client` so a
``claude-cli``-only deployment need not have it installed. The retry wrapper
``with_retry``, its give-up type ``TransientAPIError`` and
``DEFAULT_MAX_ATTEMPTS`` are offered from here (athenaeum#3356): code outside the
provider group takes them from this module, not from the private ``_retry``.

**Per-knob routing (issue athenaeum#786 scaffolding, athenaeum#841 wired the
librarian pipeline).** :func:`resolve_provider` and :func:`build_llm_client`
both grow an optional ``knob`` argument so a call site can route to a
DIFFERENT provider than the run's global ``llm.provider`` default
(``llm.providers.<knob>`` yaml / ``ATHENAEUM_<KNOB>_LLM_PROVIDER`` env — the
same env > yaml > default precedence as every other knob in this codebase,
e.g. :func:`resolve_max_tokens`). :class:`LLMClientCache` memoizes clients by
resolved provider so several knobs sharing one provider construct ONE
client, not one each. Wired at :mod:`athenaeum.query_topics` (``topic``), the
``ingest-answers`` / ``reresolve-questions`` CLI commands (``resolve``), and
(issue athenaeum#841) the librarian's entity/merge pipeline
(:func:`athenaeum.librarian.run`), which now constructs one
:class:`LLMClientCache`-backed client per knob (``classify``, ``write``,
``resolve``, ``reasoning_t1``, ``reasoning_t2`` — see
:func:`athenaeum.librarian._arm_run_deadline`) instead of one shared client
for all five. **Known limitation, recorded not solved (see
``docs/reference/configuration.md``):** the ``classify`` knob is shared by
``tiers.classify``, ``contradictions.detect_system``, and ``claim_kind`` —
routing those three to DIFFERENT providers is not reachable through
``llm.providers.classify`` alone; it needs the ``classify`` knob split into
separate knobs first, a deliberate, separate refactor out of athenaeum#841's scope.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil  # noqa: F401 -- tests patch ``athenaeum.provider.shutil.which``
import subprocess  # noqa: F401 -- tests patch ``athenaeum.provider.subprocess.run``
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from athenaeum import run_overrides
from athenaeum._retry import (
    DEFAULT_MAX_ATTEMPTS,
    TransientAPIError,
    TransientError,
    with_retry,
)
from athenaeum.cli_tool_bridge import ToolBridgeHost
from athenaeum.config import resolve_llm_provider
from athenaeum.killswitch import Aspect, require_enabled
from athenaeum.models import adaptive_thinking_supported
from athenaeum.outbound_pii import redact_outbound_text
from athenaeum.storage import local

if TYPE_CHECKING:
    # Type-only: mirrors ``build_llm_client``'s own lazy runtime ``import
    # anthropic`` (below) — a ``claude-cli``-only deployment need not have the
    # ``anthropic`` package installed, so this must never execute. It exists
    # solely so :class:`AnthropicBatchClientBackend` (issue athenaeum#778) can
    # name ``anthropic.Anthropic`` in an annotation for mypy to resolve.
    import anthropic

    # The SDK type names the rest of the package annotates with (athenaeum#3326).
    # Only this module imports the SDK; every other one takes these names from
    # here, under its own ``TYPE_CHECKING`` block. The ``X as X`` form marks each
    # one as offered on purpose.
    from anthropic import Anthropic as Anthropic
    from anthropic.types import Message as Message
    from anthropic.types import MessageParam as MessageParam
    from anthropic.types import TextBlockParam as TextBlockParam
    from anthropic.types import ThinkingConfigParam as ThinkingConfigParam
    from anthropic.types.messages.batch_create_params import Request as Request

log = logging.getLogger(__name__)

#: Recognized provider ids. ``api`` is the default and wraps the Anthropic SDK
#: unchanged; ``claude-cli`` drives the ambient Claude Code subscription login.
VALID_PROVIDERS = ("api", "claude-cli")

#: Default per-call timeout (seconds) for the ``claude`` subprocess. Generous
#: because a tier-3 merge over a large page can take a while; overridable via
#: ``ATHENAEUM_CLAUDE_CLI_TIMEOUT``.
DEFAULT_CLI_TIMEOUT = 300.0


class ProviderConfigError(ValueError):
    """Raised when the LLM provider is misconfigured (unknown id, etc.)."""


# ---------------------------------------------------------------------------
# SDK exception checks (athenaeum#3326). Each imports the SDK lazily and answers
# ``False`` when it is not installed: nothing can then have raised one.
# ---------------------------------------------------------------------------


def is_not_found(exc: BaseException) -> bool:
    """Whether *exc* is an authoritative "this does not exist".

    For a batch the distinction matters more than it looks: retiring a handle
    on a TRANSIENT failure strands a live, paid-for batch forever, while
    keeping one for a batch that is genuinely gone strands its raw files behind
    a lease that will never be released. So the test is deliberately narrow —
    the SDK's own ``NotFoundError``, or an explicit HTTP 404 — and everything
    else (timeouts, connection errors, 5xx, anything unrecognised) is treated
    as transient. ``with_retry`` has already exhausted its retries by the time
    this is consulted, so a persistent transient failure costs one more run's
    wait, not a lost batch.
    """
    if getattr(exc, "status_code", None) == 404:
        return True
    try:
        import anthropic
    except ImportError:
        return False
    return isinstance(exc, anthropic.NotFoundError)


def is_unreadable_response(exc: BaseException) -> bool:
    """Whether *exc* is the SDK's ``APIResponseValidationError``: an answer it could not parse."""
    try:
        import anthropic
    except ImportError:
        return False
    return isinstance(exc, anthropic.APIResponseValidationError)


def is_api_error(exc: BaseException) -> bool:
    """Whether *exc* is any SDK ``APIError`` (a failed request, a timeout, a bad status)."""
    try:
        import anthropic
    except ImportError:
        return False
    return isinstance(exc, anthropic.APIError)


def is_sdk_error(exc: BaseException) -> bool:
    """Whether *exc* is any error the SDK defines (``AnthropicError``)."""
    try:
        import anthropic
    except ImportError:
        return False
    return isinstance(exc, anthropic.AnthropicError)


def resolve_provider(
    config: dict[str, Any] | None,
    knob: str | None = None,
    *,
    default: str | None = None,
) -> str:
    """Resolve the active LLM provider for *knob* (issue athenaeum#786), or the
    run's global default when *knob* is omitted (issue athenaeum#330).

    Two independent precedence chains, mirroring
    :func:`athenaeum.spend_settings.resolve_model`'s per-knob convention:

    * **Per-knob** (*knob* given): ``ATHENAEUM_<KNOB>_LLM_PROVIDER`` env (knob
      upper-cased, e.g. ``reasoning_t1`` -> ``ATHENAEUM_REASONING_T1_LLM_PROVIDER``,
      Trap B) > yaml ``llm.providers.<knob>`` > *default* (if given) > the
      GLOBAL default below. A knob with neither key set inherits the global
      default unchanged — this is what makes a config with no
      ``llm.providers`` section behave byte-identically to pre-athenaeum#786
      (AC6): every knob falls straight through to the same global resolution
      every caller used before this function grew a *knob* parameter.
    * **Global** (*knob* omitted, or unset for the given knob and *default*
      not given): ``ATHENAEUM_LLM_PROVIDER`` env > yaml ``llm.provider`` >
      ``"api"`` default — byte-for-byte the pre-athenaeum#786 body, extracted to
      :func:`_resolve_global_provider` so both chains share one implementation
      rather than drifting.

    Args:
        config: resolved athenaeum.yaml dict (or ``None``).
        knob: optional model-knob string. ``None`` is the pre-athenaeum#786 call
            shape — *default* is ignored in that case.
        default: optional explicit fallback used in place of
            :func:`_resolve_global_provider` when *knob* has no per-knob
            override. For a caller that already holds an
            INDEPENDENTLY-resolved global provider (e.g.
            ``librarian.RunContext.provider``, set once by
            :func:`_run_preconditions`), passing it as *default* avoids a
            second, potentially-inconsistent re-resolution of ``config`` —
            the per-knob override still takes precedence over it exactly as
            it would over a fresh global resolution.

    Values are case-folded and whitespace-trimmed. An unrecognized value
    raises :class:`ProviderConfigError` naming the knob (issue athenaeum#786 AC3) —
    loud, exactly like the global chain's existing behavior — a typo in
    ``llm.providers.write`` must never silently fall back to a different
    backend, or to the global provider. No seed in ``_DEFAULTS`` (issue
    athenaeum#231) so the code default stays reachable.

    **Per-knob routing is now fully wired (issue athenaeum#841):** every
    caller that resolves its own knob gets a genuinely per-knob-routed
    client — :mod:`athenaeum.query_topics` (``topic``), the
    ``athenaeum ingest-answers`` / ``reresolve-questions`` CLI commands
    (``resolve``), and the librarian's entity/merge pipeline
    (:func:`athenaeum.librarian.run`, all five of ``classify``/``write``/
    ``resolve``/``reasoning_t1``/``reasoning_t2`` — see
    :func:`athenaeum.librarian._arm_run_deadline`). **Remaining known
    limitation (documented in ``docs/reference/configuration.md``, unrelated to
    routing):** the ``classify`` knob is shared by three call sites
    (``tiers.classify``, ``contradictions.detect_system``, ``claim_kind``) —
    a ``llm.providers.classify`` override applies to all three alike;
    splitting that granularity is a separate, deliberate refactor.
    """
    if knob:
        env_var = f"ATHENAEUM_{knob.upper()}_LLM_PROVIDER"
        raw = os.environ.get(env_var)
        source = f"env {env_var}"
        if raw is None or not raw.strip():
            raw = None
            if isinstance(config, dict):
                llm_cfg = config.get("llm")
                if isinstance(llm_cfg, dict):
                    providers_cfg = llm_cfg.get("providers")
                    if isinstance(providers_cfg, dict):
                        candidate = providers_cfg.get(knob)
                        if isinstance(candidate, str) and candidate.strip():
                            raw = candidate
                            source = f"yaml llm.providers.{knob}"
        if raw is not None and raw.strip():
            value = raw.strip().lower()
            if value not in VALID_PROVIDERS:
                raise ProviderConfigError(
                    f"unknown LLM provider {value!r} for knob {knob!r} "
                    f"(from {source}); valid values are: "
                    f"{', '.join(VALID_PROVIDERS)}"
                )
            return value
        if default is not None:
            return default
    return _resolve_global_provider(config)


def _resolve_global_provider(config: dict[str, Any] | None) -> str:
    """The pre-athenaeum#786 body of :func:`resolve_provider`, unchanged: env
    ``ATHENAEUM_LLM_PROVIDER`` > yaml ``llm.provider`` > ``"api"`` default.

    Extracted so :func:`resolve_provider`'s per-knob chain can fall through to
    EXACTLY this logic rather than a second, potentially-drifting copy of it.
    """
    held = run_overrides.active()
    if held is not None and held.provider is not None and held.provider.strip():
        # Issue athenaeum#3379: the run's caller (the drain) named the provider
        # explicitly; that beats the environment and yaml.
        raw = held.provider
        source = "run override"
    else:
        # env > yaml > "api" is the resolver's rule; only the label of where a
        # bad value came from is worked out here.
        raw = resolve_llm_provider(config)
        env_raw = os.environ.get("ATHENAEUM_LLM_PROVIDER")
        source = (
            "env ATHENAEUM_LLM_PROVIDER"
            if env_raw is not None and env_raw.strip()
            else "yaml llm.provider"
        )
    value = raw.strip().lower()
    if value not in VALID_PROVIDERS:
        raise ProviderConfigError(
            f"unknown LLM provider {value!r} (from {source}); "
            f"valid values are: {', '.join(VALID_PROVIDERS)}"
        )
    return value


def preflight_provider(provider: str) -> str | None:
    """Return a startup error message if PROVIDER cannot run, else ``None``.

    Issue athenaeum#330. The ``claude-cli`` backend authenticates via an ambient
    ``claude`` login and has no API-key check, so a missing / mistyped binary
    would otherwise fail per-file at call time — the run would exit rc 0 having
    silently deferred every file and printed no token summary. This probe makes
    that misconfiguration fail LOUDLY at startup (rc 1), matching the ``api``
    backend's missing-key behavior. Only the binary's PRESENCE is checked (a
    real auth check would spend a subscription call); a logged-OUT CLI still
    surfaces per-file at call time.
    """
    if provider == "claude-cli":
        binary = os.environ.get("ATHENAEUM_CLAUDE_CLI_BIN") or "claude"
        if local.which(binary) is None:
            return (
                f"claude-cli provider selected but the {binary!r} binary was not "
                "found on PATH. Install Claude Code and log in (or set "
                "ATHENAEUM_CLAUDE_CLI_BIN). The provider is explicit — there is "
                "no silent fallback to the api backend."
            )
    return None


# ---------------------------------------------------------------------------
# The LLM backend contract (issue athenaeum#572 / epic athenaeum#515)
#
# The seam is not greenfield: ``build_llm_client`` already hides the backend
# from the four ``messages.create`` call sites, and ``ClaudeCliClient`` already
# proves a non-SDK backend can serve the same surface. What was missing is a
# *declared* interface — so adding a backend is a rewrite rather than a
# registration. These ``Protocol`` classes name exactly the slice of the
# anthropic SDK surface the call sites consume:
#
# * ``messages.create(**params)`` — the one method every backend must serve;
# * the response the callers read — its text answer (via :func:`response_text`,
#   the first ``type == "text"`` block — issue athenaeum#578) and ``.stop_reason``;
# * the four normalized ``.usage`` counters
#   :func:`athenaeum.models.cache_usage_counts` reads (issue athenaeum#230).
#
# The concrete backends must ACTUALLY satisfy this contract — the ``# type:
# ignore[dict-item]`` leaky-registry pattern the audit flagged at
# ``search.py:1654-1657`` (concrete classes that do not satisfy their declared
# Protocol) must not be repeated here. The ``TYPE_CHECKING`` assertion below
# is what enforces that for :class:`ClaudeCliClient`: it type-checks the
# adapter against :class:`LLMBackend` with no ``# type: ignore`` escape.
# ---------------------------------------------------------------------------


@runtime_checkable
class LLMUsage(Protocol):
    """The four token counters :func:`~athenaeum.models.cache_usage_counts`
    reads off ``response.usage`` (issue athenaeum#230).

    ``cache_creation_input_tokens`` / ``cache_read_input_tokens`` are declared
    as read-only ``@property`` members typed ``int | None`` (issue athenaeum#835):
    the real ``anthropic.types.Usage``'s corresponding fields are
    ``Optional[int]`` (``None`` when the request had no cache breakpoints), so
    a plain non-Optional ``int`` mis-declares the ``api`` backend's actual
    shape. Properties are needed (not plain ``int | None`` attributes) because
    a Protocol's plain data attributes are matched INVARIANTLY — that would
    reject ``_CliUsage``'s plain ``cache_creation_input_tokens: int = 0``
    field, which satisfies ``int | None`` but not ``== int | None``. Read-only
    properties are covariant, so ``_CliUsage``'s narrower ``int`` still
    satisfies the contract. ``input_tokens`` / ``output_tokens`` stay plain
    ``int`` attributes — the SDK declares those non-Optional too, so no change
    was needed there.

    :func:`athenaeum.models.cache_usage_counts` already coerces a ``None`` (or
    any other non-``int``) cache field to ``0`` at the read site, so this is a
    declaration correction only — no downstream code changed.
    """

    input_tokens: int
    output_tokens: int

    @property
    def cache_creation_input_tokens(self) -> int | None: ...

    @property
    def cache_read_input_tokens(self) -> int | None: ...


@runtime_checkable
class LLMContentBlock(Protocol):
    """The narrowest surface every ``Message.content`` block exposes (issue
    athenaeum#835): just the ``type`` discriminator. The real
    ``anthropic.types.Message.content`` is a 12-member union (``TextBlock``,
    ``ThinkingBlock``, ``RedactedThinkingBlock``, ``ToolUseBlock``,
    ``ServerToolUseBlock``, and seven more tool-result/container block
    types) — most of which carry no ``.text`` attribute at all. A Protocol
    requiring ``text: str`` on every block (the pre-athenaeum#835 declaration)
    therefore did not describe what the ``api`` backend can actually return.
    :func:`response_text` already narrows at READ time via
    ``getattr(block, "type", None) == "text"`` before ever touching ``.text``
    (issue athenaeum#578); this Protocol matches that narrowing instead of
    overclaiming a ``.text`` every block does not have.

    Declared as a read-only ``@property`` (not a plain ``type: str``
    attribute) for the same covariance reason as :class:`LLMResponse` below:
    the SDK's block ``type`` fields are ``Literal["text"]`` /
    ``Literal["thinking"]`` / etc, and a Protocol's plain data attribute is
    matched INVARIANTLY — a plain ``type: str`` member would reject those
    ``Literal`` fields (``Literal["text"] != str``). A read-only property is
    covariant, so ``Literal["text"]`` (a subtype of ``str``) satisfies it.
    """

    @property
    def type(self) -> str: ...


@runtime_checkable
class LLMResponse(Protocol):
    """The response surface the four ``messages.create`` call sites consume.

    Declared as read-only ``@property`` members on purpose: a Protocol's plain
    data attributes are matched INVARIANTLY, which would reject a backend whose
    concrete field type merely *satisfies* the declared type (e.g.
    ``ClaudeCliClient``'s ``content: list[_CliTextBlock]`` against a
    ``Sequence[LLMContentBlock]`` field). Read-only properties are covariant, so a
    concrete backend satisfies the contract by exposing compatible attributes —
    which is exactly the "must ACTUALLY satisfy" guarantee issue athenaeum#572 requires.

    ``content`` is a sequence of :class:`LLMContentBlock` — the real
    ``anthropic`` union's shared ``.type`` discriminator, NOT a narrower
    text-only-block type (issue athenaeum#835 corrected this: most of the
    union's members, e.g. ``ThinkingBlock``/``ToolUseBlock``, have no
    ``.text``). Callers read the text answer via :func:`response_text`,
    which narrows to the first ``type == "text"`` block before touching
    ``.text``, skipping any leading thinking
    blocks (issue athenaeum#578); ``stop_reason`` is the terminal reason
    (``"max_tokens"``, ``"end_turn"``, ...) or ``None`` when a backend cannot
    report it; ``usage`` carries the four normalized token counters.
    """

    @property
    def content(self) -> Sequence[LLMContentBlock]: ...

    @property
    def stop_reason(self) -> str | None: ...

    @property
    def usage(self) -> LLMUsage: ...


@runtime_checkable
class LLMMessages(Protocol):
    """The ``client.messages`` facade — a single ``create(**params)`` method.

    Every athenaeum call site invokes ``client.messages.create(**params)`` and
    reads an :class:`LLMResponse` off the result; the parameter dict itself
    stays backend-neutral (a backend that cannot honor a param drops or
    normalizes it — see the ``ProviderCapabilities`` child, issue athenaeum#573).
    """

    def create(self, **params: Any) -> LLMResponse: ...


@runtime_checkable
class LLMBackend(Protocol):
    """The declared LLM backend contract (issue athenaeum#572 / epic athenaeum#515).

    A backend is anything exposing a ``messages`` facade whose ``create``
    returns an :class:`LLMResponse`. :class:`ClaudeCliClient` is the first
    EXPLICIT implementor — it mirrors the same surface over the ``claude``
    subscription CLI, and the ``TYPE_CHECKING`` assertion below proves it
    against this Protocol with no ``# type: ignore`` escape. The ``api``
    backend *is* a real :class:`anthropic.Anthropic`: as of issue athenaeum#835 the
    response shape this Protocol family declares (:class:`LLMResponse`,
    :class:`LLMContentBlock`, :class:`LLMUsage`) matches what that SDK
    actually returns, but ``build_llm_client`` still types the ``api`` return
    as ``Any`` rather than :class:`LLMBackend` (see its docstring), so
    structural conformance is not yet CHECKED for that backend the way it is
    for :class:`ClaudeCliClient` — that annotation work is issue athenaeum#778's, not
    this one's. Declaring the contract turns "add a backend" from a rewrite
    into a registration; a future backend registers by satisfying this
    Protocol, not by being wired into every call site.

    ``messages`` is a read-only ``@property`` for the same covariance reason as
    :class:`LLMResponse` — so a backend whose ``messages`` is a concrete facade
    (``_CliMessages``) still satisfies the contract.
    """

    @property
    def messages(self) -> LLMMessages: ...


# ---------------------------------------------------------------------------
# Provider capabilities (issue athenaeum#573 / epic athenaeum#515)
#
# The load-bearing piece of the epic: each backend DECLARES what it can honor
# instead of silently no-op'ing a param it drops. The audit found the exact
# bug this prevents (M15, issue athenaeum#574): the CLI backend drops ``max_tokens``
# with no CLI equivalent (``provider.py`` ``_create``), so the athenaeum#476 truncation
# retry — whose only change is raising ``max_tokens`` — re-sends a byte-
# identical request; and it cannot populate ``stop_reason``, so the
# truncation-detection branches never fire. Two defects, one root cause: a
# dropped capability with no declaration.
#
# This folds in the two ad-hoc precedents that already encoded a capability
# informally:
#   1. the batch-mode startup guard (``librarian.run_librarian``) — now
#      ``supports_batches`` (the guard reads this flag instead of testing the
#      provider id inline);
#   2. the documented-but-unenforced ``cache_control`` stripping on the CLI
#      path (``_text_from_system`` / ``_text_from_messages``) — now declared
#      as ``honors_cache_control=False``.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderCapabilities:
    """What a backend can honor. Frozen — a backend's capabilities are fixed.

    Callers branch or warn on a ``False`` flag instead of silently sending a
    request the backend will drop (issue athenaeum#573). The four flags here are
    TRANSPORT-level (a property of the backend), resolved by
    :func:`capabilities_for`.

    ``honors_sampling_params`` is the one MODEL-level flag: ``temperature`` /
    ``top_p`` / ``top_k`` return HTTP 400 on Opus 4.7+, Opus 5, Sonnet 5, and
    Fable 5, and are accepted on Haiku 4.5 / Sonnet 4.6 — a property of the
    *model*, not the transport. The model-level prefix set that records this
    lands with the pricing table in :mod:`athenaeum.models` (issue athenaeum#577 / epic
    athenaeum#516's B1), which is *"the single update site for model pricing"*; this
    module reads that set rather than re-declaring it (epic athenaeum#515: the sampling-
    capability set *"should land once, not twice"*). The value here is the
    transport-level default (the CLI drops sampling params like ``max_tokens``;
    the ``api`` transport passes them through and the model 400s or does not);
    per-model refinement is wired in :func:`capabilities_for` once athenaeum#577's set
    exists. The flag DESCRIBES reality — it is not a step toward sending the
    parameter (issues athenaeum#573/#577 both put that out of scope).
    """

    honors_max_tokens: bool
    reports_stop_reason: bool
    honors_cache_control: bool
    honors_sampling_params: bool
    supports_batches: bool


#: The ``api`` backend wraps the real Anthropic SDK: every param passes through
#: unchanged (issue athenaeum#330), so it honors ``max_tokens``, reports ``stop_reason``,
#: preserves ``cache_control`` breakpoints, and supports the Messages Batch API.
#: ``honors_sampling_params`` is the transport-level default (the SDK forwards
#: the params); whether a given MODEL 400s is athenaeum#577's model-level set.
_API_CAPABILITIES = ProviderCapabilities(
    honors_max_tokens=True,
    reports_stop_reason=True,
    honors_cache_control=True,
    honors_sampling_params=True,
    supports_batches=True,
)

#: The ``claude-cli`` subscription backend drives ``claude -p``: it has no
#: ``max_tokens`` equivalent (dropped in ``_create``), its ``--output-format
#: json`` envelope does not populate ``stop_reason``, it strips ``cache_control``
#: (``_text_from_*`` keep only prompt text), it drops sampling params the same
#: way, and it has no Batch API (the startup guard, now this flag).
_CLI_CAPABILITIES = ProviderCapabilities(
    honors_max_tokens=False,
    reports_stop_reason=False,
    honors_cache_control=False,
    honors_sampling_params=False,
    supports_batches=False,
)


def reported_stop_reason(
    response: Any, capabilities: ProviderCapabilities
) -> str | None:
    """Return *response*'s ``stop_reason``, or ``None`` if the backend cannot
    reliably report it (issue athenaeum#574).

    A backend with ``reports_stop_reason=False`` (``claude-cli``) does not
    reliably populate a message-level ``stop_reason``: the ``--output-format
    json`` envelope carries a top-level ``stop_reason`` field, but empirically
    (CLI 2.1.197) it can hold a spurious value (e.g. ``"stop_sequence"`` on an
    error envelope) and is not a faithful mirror of the model's terminal
    reason. Trusting it routes truncation detection down the wrong path.

    Returning ``None`` for such a backend makes every downstream branch that
    tests ``stop_reason == "max_tokens"`` fall through to its safe
    UNKNOWN-stop-reason path (a drop is classed as a generic degrade, not a
    truncation; the tier-3 truncation-refusal/fallback branches do not fire) —
    exactly the behavior the existing code already implements for a ``None``
    stop_reason. A backend that CAN report it (``api``) passes through
    unchanged.
    """
    if not capabilities.reports_stop_reason:
        return None
    value = getattr(response, "stop_reason", None)
    return value if isinstance(value, str) else None


def response_text(response: Any) -> str:
    """Return the model's TEXT answer from a Messages API response (issue athenaeum#578).

    The call sites parse the model's answer out of ``response.content`` — but
    ``response.content[0]`` is NOT always the text block. When a stage enables
    adaptive thinking (issue athenaeum#578 wired the resolver / tier-3 / merge stages to
    ``thinking: {"type": "adaptive"}``, which is supported on the CURRENT
    Opus 4.7 / Sonnet 4.6 defaults, not only on a future Opus 5 / Sonnet 5),
    the response begins with one or more ``type == "thinking"`` (or
    ``"redacted_thinking"``) blocks that PRECEDE the text block. With
    ``display`` omitted those thinking blocks carry empty/opaque text and, on
    the anthropic SDK, are ``ThinkingBlock`` objects with no ``.text``
    attribute at all — so a bare ``response.content[0].text`` either raises
    ``AttributeError`` or reads the wrong block.

    This helper walks ``response.content`` and returns the ``.text`` of the
    FIRST block whose ``type == "text"``, skipping thinking blocks. It works on
    both provider paths:

    * the live ``anthropic`` response, whose blocks expose ``.type`` (``"text"``
      / ``"thinking"`` / ``"redacted_thinking"``);
    * the ``claude-cli`` backend's constructed :class:`_CliResponse`, whose
      single :class:`_CliTextBlock` already carries ``type == "text"``.

    An answer legitimately split across more than one adjacent ``type ==
    "text"`` block (for example citations) is JOINED, not truncated to the
    first block.

    If no ``type == "text"`` block is found: a first block that still exposes
    a usable ``.text`` (a legacy fake predating this ``.type`` narrowing, or a
    test double such as ``MagicMock`` that auto-creates any attribute) falls
    back to reading ``.text`` directly off ``response.content[0]``,
    preserving today's exact behavior for those shapes. Otherwise — content
    made up entirely of thinking/redacted-thinking blocks, which genuinely
    carry no ``.text`` attribute at all, e.g. a response truncated by
    ``max_tokens`` before any text was emitted (issue athenaeum#1889) — this
    raises a ``ValueError`` naming the block types encountered, rather than
    letting ``response.content[0].text`` raise an opaque ``AttributeError``.
    """
    content = getattr(response, "content", None)
    if content:
        texts = [block.text for block in content if getattr(block, "type", None) == "text"]
        if texts:
            return "".join(texts)
        first = content[0]
        if hasattr(first, "text"):
            # No block carried `type == "text"` (no `.type` at all, or a
            # mock/legacy shape) but the first block still has a usable
            # `.text` — preserve the historical single-block fallback.
            return first.text
        block_types = [getattr(block, "type", type(block).__name__) for block in content]
        raise ValueError(
            f"response_text: no text block found among {len(content)} "
            f"content block(s); block types were {block_types!r}"
        )
    return response.content[0].text


def text_or_truncated(response: Any, stop_reason: str | None) -> str:
    """Return *response*'s text answer, or ``""`` when it was truncated at
    ``max_tokens`` before any text block was emitted (issue athenaeum#2112).

    :func:`response_text` raises ``ValueError`` on content made up entirely of
    thinking / redacted-thinking blocks (issue athenaeum#1889) — the shape an
    adaptive-thinking response takes when ``max_tokens`` is exhausted during
    the thinking phase. That is NOT an error condition for the stages that
    already handle truncation: every one of them routes a
    ``stop_reason == "max_tokens"`` response to a truncated-marker, retry or
    escalation path (``parse_tier2_entities``, ``parse_tier3_merge``,
    ``parse_tier3_merge_append``, ``parse_merge_ops_response``), and those
    paths are reached by passing the empty text through with the stop reason.
    Before issue athenaeum#2112 each call site read the text FIRST, so the
    ``ValueError`` escaped and turned a handled condition into a hard failure
    counted against the raw file.

    This is the ONE place that rule lives: *stop_reason* is read by the
    caller before this helper is invoked, and anything other than
    ``max_tokens`` with no text block is still a genuine error and re-raises.

    *stop_reason* must be the value the caller already resolved — on the tier
    call sites that is :func:`reported_stop_reason` (``None`` on a backend
    that cannot report it, issue athenaeum#574), which correctly declines to
    swallow the ``ValueError``; on the batch transport it is the batch
    result message's own ``stop_reason``.
    """
    try:
        return response_text(response)
    except ValueError:
        if stop_reason != "max_tokens":
            raise
        return ""


def capabilities_for(provider: str) -> ProviderCapabilities:
    """Return the :class:`ProviderCapabilities` for backend *provider* (athenaeum#573).

    Keyed by backend id (``"api"`` | ``"claude-cli"``). An unrecognized id maps
    to the ``api`` capabilities — the conservative choice, since ``api`` honors
    the most (a caller that reaches here with a bad id has already passed
    :func:`resolve_provider`'s validation, so this is only a fallback).

    The MODEL-level refinement of ``honors_sampling_params`` (Opus 4.7+/5 etc.
    return HTTP 400) is deferred to :mod:`athenaeum.models`' sampling-capability
    prefix set (issue athenaeum#577); when that set lands, this function grows a ``model``
    argument that reads it, rather than re-declaring the prefixes here.
    """
    if provider == "claude-cli":
        return _CLI_CAPABILITIES
    return _API_CAPABILITIES


def capabilities_for_knob(
    config: dict[str, Any] | None, knob: str, *, default: str | None = None
) -> ProviderCapabilities:
    """:func:`capabilities_for` resolved through *knob*'s own provider (athenaeum#786 AC4).

    ``capabilities_for_knob(config, "write")`` is exactly
    ``capabilities_for(resolve_provider(config, knob="write"))`` — a one-call
    convenience so a caller that needs "what can the knob I'm about to invoke
    actually honor" (e.g. the batch-mode startup guard, issue athenaeum#786 AC5)
    does not need to import and chain both functions itself. *default* is
    forwarded to :func:`resolve_provider` unchanged (see its docstring) for a
    caller that already holds an independently-resolved global provider.
    Raises :class:`ProviderConfigError` (naming the knob) the same way
    :func:`resolve_provider` does on a bad per-knob override — no silent
    fallback here either.
    """
    return capabilities_for(resolve_provider(config, knob=knob, default=default))


# ---------------------------------------------------------------------------
# Per-stage params contract (issue athenaeum#575 / epic athenaeum#515)
#
# Each LLM stage's ``max_tokens`` budget used to be a literal baked into its
# call-site params dict (the audit counted them "scattered across nine call-site
# dicts", none config-overridable). Resolving them through the seam makes a
# stage's budget a KNOB a backend can normalize — and, mirroring the model-knob
# convention (:func:`athenaeum.spend_settings.resolve_model`, env > yaml > default),
# makes each one config-overridable. Today's values are unchanged: this moves
# WHERE the value lives, not what it is. A backend that cannot honor
# ``max_tokens`` (``claude-cli``) still drops it downstream — see
# ``ProviderCapabilities.honors_max_tokens`` (athenaeum#573/#574).
# ---------------------------------------------------------------------------


def _coerce_positive_int(raw: str) -> int | None:
    """Parse *raw* as a positive int, or ``None`` if it is not one."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def resolve_max_tokens(
    knob: str,
    env_var: str,
    default: int,
    config: dict[str, Any] | None = None,
) -> int:
    """Resolve a stage's ``max_tokens`` from env > yaml ``max_tokens.<knob>`` >
    code default (issue athenaeum#575).

    Mirrors :func:`athenaeum.spend_settings.resolve_model`'s precedence, but for a
    stage's OUTPUT-TOKEN budget: the ``env_var`` wins over the yaml
    ``max_tokens.<knob>`` key (read only when the operator set it), and
    *default* — today's baked-in literal, unchanged — is the code default. No
    seed in config ``_DEFAULTS`` so the code default stays reachable (issue
    athenaeum#231). A non-integer or non-positive override is IGNORED with a warning:
    the code default is far safer than a budget of ``0``, which would truncate
    every response.
    """
    env = os.environ.get(env_var)
    if env is not None and env.strip():
        parsed = _coerce_positive_int(env.strip())
        if parsed is not None:
            return parsed
        log.warning(
            "%s=%r is not a positive integer; using default max_tokens=%d",
            env_var,
            env,
            default,
        )
    if isinstance(config, dict):
        section = config.get("max_tokens")
        if isinstance(section, dict):
            raw = section.get(knob)
            # Reject bool (a subtype of int) and non-positive values.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return default


# ---------------------------------------------------------------------------
# Per-stage ``thinking`` knob (issue athenaeum#578 / epic athenaeum#516's B2)
#
# No call site sets ``thinking`` today (harmless while every stage defaults to
# a model that runs without thinking when the param is omitted). But the
# moment a stage's default model moves to Opus 5 / Sonnet 5 (issue athenaeum#580,
# blocked_by this issue), OMITTING ``thinking`` on those tiers runs ADAPTIVE
# thinking silently — and ``max_tokens`` caps thinking + response TOGETHER, so
# a budget sized for a no-thinking response becomes a truncation risk. This
# resolver makes ``thinking`` an explicit, per-stage, config-overridable knob
# — mirroring :func:`resolve_max_tokens`'s env > yaml > default precedence —
# so no call site ever relies on a model-dependent default again.
# ---------------------------------------------------------------------------

#: The two postures a stage may declare. ``"adaptive"`` lets the model decide
#: when and how much to think (recommended for resolver/merge/reasoning
#: stages); ``"disabled"`` turns thinking off explicitly (recommended for
#: cheap/fast classification stages where thinking would only add latency).
_VALID_THINKING_TYPES = ("adaptive", "disabled")


def _coerce_thinking_type(raw: str) -> str | None:
    """Return *raw*, lowercased/stripped, iff it names a valid posture."""
    value = raw.strip().lower()
    return value if value in _VALID_THINKING_TYPES else None


def resolve_thinking(
    knob: str,
    env_var: str,
    default: str,
    config: dict[str, Any] | None = None,
    model: str | None = None,
) -> dict[str, str]:
    """Resolve a stage's ``thinking`` posture from env > yaml
    ``thinking.<knob>`` > code default (issue athenaeum#578), then apply the
    athenaeum#1336 model-capability downgrade rule.

    Mirrors :func:`resolve_max_tokens`'s precedence exactly: the *env_var*
    wins over the yaml ``thinking.<knob>`` key (read only when the operator
    set it), and *default* — the stage's chosen posture — is the code
    default. No seed in config ``_DEFAULTS`` so the code default stays
    reachable (issue athenaeum#231, same rationale as :func:`resolve_max_tokens`).

    Args:
        knob: the stage name, e.g. ``"resolve"``, ``"merge_patch"``,
            ``"classify"`` — same knob namespace convention as
            :func:`resolve_max_tokens` and :func:`athenaeum.spend_settings.resolve_model`.
        env_var: the env var name, e.g. ``"ATHENAEUM_RESOLVE_THINKING"``.
        default: ``"adaptive"`` or ``"disabled"`` — the stage's code default.
        config: optional resolved athenaeum.yaml dict.
        model: the model the resolved posture will actually be sent to
            (issue athenaeum#1336), e.g. the ``write`` knob's resolved model at
            ``tiers.py``'s three write call sites. ``None`` (the default)
            reproduces every pre-athenaeum#1336 caller's behaviour unchanged —
            only a caller that passes its resolved model opts into the
            downgrade rule below.

    Returns:
        The dict the SDK expects for the ``thinking`` request param —
        ``{"type": "adaptive"}`` or ``{"type": "disabled"}``. Deliberately
        never ``None``: per issue athenaeum#578's acceptance criteria, every call site
        should send an EXPLICIT disabled dict rather than omit the parameter,
        so no stage silently rides a model-dependent default (adaptive on
        Opus 5 / Sonnet 5 by omission, no-thinking on Opus 4.7/4.8 by
        omission) once the serving model changes under it.

    An invalid env or yaml value (anything other than ``"adaptive"`` /
    ``"disabled"``, case-insensitive) is IGNORED with a warning and falls
    through to *default* — a mistyped override should not silently disable
    thinking on a stage that needs it, or vice versa.

    **athenaeum#1336 downgrade rule.** Once the posture and its *source*
    (``"env"``, ``"yaml"``, or ``"default"``) are resolved above, and only when
    the resolved posture is ``"adaptive"``:

    * :func:`athenaeum.models.adaptive_thinking_supported` returning ``False``
      for *model* — the model is KNOWN not to honour ``adaptive`` — and
      ``source == "default"`` (the CODE default, not an expressed operator
      intent): downgrade to ``{"type": "disabled"}`` and log a WARNING naming
      *knob*, *model*, and the downgrade. This is the fix for the
      athenaeum#1262 failure: the ``write`` knob's three call sites requested
      ``adaptive`` unconditionally and 400'd on every call against such a
      model.
    * The same ``False`` result but ``source in ("env", "yaml")`` — an
      EXPLICIT operator instruction — is **never** downgraded: the resolved
      ``{"type": "adaptive"}`` is returned as-is, with a WARNING that the
      operator explicitly requested adaptive thinking on a model that does
      not support it (naming *env_var* / the yaml ``thinking.<knob>`` key so
      the operator can change it), and that the request will likely fail with
      HTTP 400. An explicit operator override always wins.
    * :func:`~athenaeum.models.adaptive_thinking_supported` returning ``None``
      (unrecorded model, or *model* is ``None``) leaves behaviour completely
      unchanged — this table must never gate a newly-released model. Same for
      a resolved posture of ``"disabled"``: there is nothing to downgrade.
    """
    posture = default
    source = "default"

    env = os.environ.get(env_var)
    if env is not None and env.strip():
        parsed = _coerce_thinking_type(env)
        if parsed is not None:
            posture, source = parsed, "env"
        else:
            log.warning(
                "%s=%r is not 'adaptive' or 'disabled'; using default thinking=%r",
                env_var,
                env,
                default,
            )

    if source == "default" and isinstance(config, dict):
        section = config.get("thinking")
        if isinstance(section, dict):
            raw = section.get(knob)
            if isinstance(raw, str):
                parsed = _coerce_thinking_type(raw)
                if parsed is not None:
                    posture, source = parsed, "yaml"

    # athenaeum#1336. NOTE the forward coupling to ``tests/test_thinking_seam.py``'s
    # standing invariant (``TestNoXhighOrMaxWithDisabledThinking``): an
    # ``output_config.effort`` of ``xhigh``/``max`` combined with
    # ``thinking: {"type": "disabled"}`` returns HTTP 400 on Opus 5. The
    # downgrade below can produce that ``disabled`` at RUNTIME rather than in
    # the call site's literal, so the invariant can no longer be read off the
    # call sites alone. It is inert today only because NO call site sets
    # ``output_config`` at all — a fact that same test file pins
    # (``test_no_call_site_sets_output_config_at_all_today``), which is
    # therefore the tripwire: whoever makes that test fail by adding an
    # ``effort`` to a stage whose posture can be downgraded here must revisit
    # this branch at the same time.
    if posture == "adaptive" and adaptive_thinking_supported(model) is False:
        if source == "default":
            log.warning(
                "thinking knob %r: code default 'adaptive' is not supported by "
                "model %r; downgrading to 'disabled' (issue athenaeum#1336)",
                knob,
                model,
            )
            return {"type": "disabled"}
        override_name = env_var if source == "env" else f"thinking.{knob} (yaml)"
        log.warning(
            "thinking knob %r: operator explicitly requested 'adaptive' via "
            "%s, but model %r does not support it — the request will likely "
            "fail with HTTP 400. Not downgrading an explicit override; change "
            "%s if this is unintended (issue athenaeum#1336).",
            knob,
            override_name,
            model,
            override_name,
        )
        return {"type": "adaptive"}

    return {"type": posture}


# ---------------------------------------------------------------------------
# claude-cli adapter — response shapes mirroring the anthropic SDK surface the
# call sites consume (the text answer via :func:`response_text` + ``.usage``
# counters). ``_CliTextBlock`` carries ``type == "text"`` so :func:`response_text`
# treats it as the answer block (issue athenaeum#578) — the CLI never emits a thinking
# block, so its single block is always the text.
# ---------------------------------------------------------------------------


@dataclass
class _CliUsage:
    """Token counters in the exact shape ``cache_usage_counts`` reads (athenaeum#230)."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


@dataclass
class _CliTextBlock:
    """One content block; its ``type == "text"`` default makes it the answer
    block :func:`response_text` returns (issue athenaeum#578)."""

    text: str
    type: str = "text"


@dataclass
class _CliResponse:
    """Drop-in for ``anthropic.types.Message`` over the consumed surface."""

    content: list[_CliTextBlock]
    usage: _CliUsage
    stop_reason: str | None = None
    model: str = ""


def _text_from_system(system: Any) -> str:
    """Flatten a ``system`` param (str OR list of text blocks) to plain text.

    Strips ``cache_control`` (and every other block key) by design — the CLI
    path has no caching breakpoints, so only the prompt TEXT survives. This is
    the behavior ``capabilities_for("claude-cli").honors_cache_control is
    False`` now DECLARES (issue athenaeum#573, folding the documented-but-unenforced
    stripping into the capability set).
    """
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts: list[str] = []
        for block in system:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(block, str):
                parts.append(block)
        return "\n\n".join(parts)
    return str(system)


def _text_from_messages(messages: Any) -> str:
    """Flatten ``messages`` (each ``content`` a str OR list of blocks) to text.

    ``cache_control`` and non-text blocks are dropped; only user text reaches
    the ``-p`` prompt. All four athenaeum call sites send a single user turn
    whose content is a plain string, so this is loss-free for them.
    """
    parts: list[str] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    text = block.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                elif isinstance(block, str):
                    parts.append(block)
    return "\n\n".join(parts)


def _coerce_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


# Substrings in CLI stderr / error status that mark a RETRYABLE failure
# (subscription rate limit or transient overload). Matched case-insensitively.
_RETRYABLE_MARKERS = (
    "rate limit",
    "rate_limit",
    "ratelimit",
    "429",
    "overloaded",
    "529",
    "too many requests",
    "quota",
    "usage limit",
    "temporarily unavailable",
    "service unavailable",
)


def _looks_retryable(*blobs: str) -> bool:
    haystack = " ".join(b for b in blobs if b).lower()
    return any(marker in haystack for marker in _RETRYABLE_MARKERS)


#: How much of a failing ``claude`` call's stdout a one-line error carries
#: (athenaeum#2763): enough for the CLI's own message, never a payload dump.
_CLI_STDOUT_ERROR_MAX_CHARS = 300

_CLI_NOT_LOGGED_IN_MARKER = "not logged in"

#: What the ``claude`` CLI prints when its login or key is refused (athenaeum#4375).
_CLI_LOGIN_REFUSED_MARKERS = (
    "please run /login",
    "invalid api key",
    "failed to authenticate",
    "authentication_error",
    "oauth token has expired",
    "oauth token revoked",
)


class ClaudeCliNotLoggedInError(RuntimeError):
    """``claude -p`` exited non-zero because no login is on file (athenaeum#2763).

    A configuration fault with a known fix, not a processing defect: callers
    log it as one line (traceback at debug only)."""


class ClaudeCliLoginRefusedError(ClaudeCliNotLoggedInError):
    """``claude -p`` failed because the login or key on file was refused (athenaeum#4375)."""


def looks_login_refused(*blobs: str) -> bool:
    """True when any blob carries a ``claude`` CLI message that its login was refused."""
    return any(m in (b or "").lower() for b in blobs for m in _CLI_LOGIN_REFUSED_MARKERS)


#: What the ``anthropic`` SDK raises (a ``TypeError``) when no key is configured.
_SDK_NO_KEY_MARKER = "could not resolve authentication method"

#: Class names and API error types that say no model could be asked at all.
_MODEL_ACCESS_ERROR_NAMES = frozenset(
    {
        ClaudeCliNotLoggedInError.__name__,
        ClaudeCliLoginRefusedError.__name__,
        "AuthenticationError",
        "PermissionDeniedError",
        "authentication_error",
        "permission_error",
    }
)


def names_model_access_error(error: str, detail: str = "") -> bool:
    """Whether a recorded error name and detail say that no model could be asked
    (athenaeum#4375): not logged in, no key, or the key was refused."""
    if error in _MODEL_ACCESS_ERROR_NAMES:
        return True
    if error == "TypeError":
        return _SDK_NO_KEY_MARKER in detail.lower()
    return (
        error == "RuntimeError"
        and detail.startswith("claude CLI ")
        and looks_login_refused(detail)
    )


def is_model_access_error(exc: BaseException) -> bool:
    """Whether *exc* says that no model could be asked at all (athenaeum#4375).

    True when nobody is logged in, there is no key, or the key was refused. That
    is the same for every file, so it says nothing about the one being compiled.
    An overload, a timeout, a lost connection or a billing error is not one. A 403
    counts only when the API itself says the key lacks permission: a proxy or a
    firewall may answer 403 because of what one file contains.
    """
    if isinstance(exc, ClaudeCliNotLoggedInError):
        return True
    if isinstance(exc, TypeError):
        return names_model_access_error("TypeError", str(exc))
    status = getattr(exc, "status_code", None)
    if status == 401:
        return True
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    return (
        status == 403 and isinstance(error, dict) and error.get("type") == "permission_error"
    )


def looks_not_logged_in(*blobs: str) -> bool:
    """True when any blob carries the ``claude`` CLI's not-logged-in message
    (``Not logged in · Please run /login``, printed on stdout, exit 1)."""
    return any(_CLI_NOT_LOGGED_IN_MARKER in (b or "").lower() for b in blobs)


def _login_refused_error() -> ClaudeCliLoginRefusedError:
    return ClaudeCliLoginRefusedError(
        "the claude CLI's login or key was refused. Run `claude`, then `/login`; or "
        "set ANTHROPIC_API_KEY and use llm.provider: api."
    )


def _claude_cli_exit_error(returncode: int, stdout: str, stderr: str) -> RuntimeError:
    """The one-line error for a failed ``claude -p`` exit (athenaeum#2763).

    The CLI prints some failures on stdout and leaves stderr empty, so stdout
    (bounded, redacted, whitespace-collapsed) stands in when stderr is empty.
    """
    stderr = (stderr or "").strip()
    out = " ".join((stdout or "").split())
    if looks_not_logged_in(stderr, out):
        detail = (stderr or out)[:_CLI_STDOUT_ERROR_MAX_CHARS + 1]
        if len(detail) > _CLI_STDOUT_ERROR_MAX_CHARS:
            # Cut at a whitespace boundary so no token is split, and say so.
            detail = detail[:_CLI_STDOUT_ERROR_MAX_CHARS].rsplit(" ", 1)[0] + " ..."
        # The raw CLI output (JSON with a session id) is debug detail, not
        # status text: keep the recorded reason to the cause and the fix.
        log.debug("claude CLI not-logged-in raw output: %r", detail)
        return ClaudeCliNotLoggedInError(
            "claude CLI is not logged in. Run `claude`, then `/login`; or set "
            "ANTHROPIC_API_KEY and use llm.provider: api."
        )
    if looks_login_refused(stderr, out):
        return _login_refused_error()
    if stderr:
        text = stderr
    elif out:
        text, _findings = redact_outbound_text(out[:_CLI_STDOUT_ERROR_MAX_CHARS])
        text = f"{text} (from stdout)"
    else:
        text = "(no stderr)"
    return RuntimeError(f"claude CLI exited {returncode}: {text}")


# ---------------------------------------------------------------------------
# Opt-in eval-only tool passthrough (issue athenaeum#1951)
# ---------------------------------------------------------------------------


class CliToolBridgeError(RuntimeError):
    """A config/protocol fault in the ``claude -p`` tool-passthrough path --
    the bridge never connected, the subprocess never reported
    ``apiKeySource: "none"``, an operator hook fired, or the stream carried
    no init event at all. Never retried: these are the exact athenaeum#1936
    class of mistake (a grid running hundreds of cells on a silently broken
    configuration) and must stop the run, not look like an ordinary model
    answer or a transient failure."""


@dataclass(frozen=True)
class CliToolLoopResult:
    """Everything :meth:`ClaudeCliClient.run_tool_loop` observed for one
    ``claude -p`` tool-passthrough spawn."""

    #: Every stream-json event in order, with ``tool_use.name`` mapped back
    #: from Claude Code's model-visible name to the spec name the caller
    #: passed in (see :func:`_resolve_tool_naming`).
    events: list[dict[str, Any]] = field(default_factory=list)
    turns_exhausted: bool = False
    #: The final ``result`` stream-json event (``subtype``/``usage``/etc).
    result: dict[str, Any] = field(default_factory=dict)


#: Matches the FastMCP-style namespacing :data:`tests.evals.rollout.RECALL_TOOL_NAME`
#: already uses (``mcp__<server>__<tool>``) -- one non-greedy server segment,
#: then the tool name (which may itself contain further ``__``).
_MCP_NAME_RE = re.compile(r"^mcp__([A-Za-z0-9_-]+?)__(.+)$")


def _resolve_tool_naming(
    tool_names: Sequence[str],
) -> tuple[str, dict[str, str], dict[str, str]]:
    """Resolve the bridge's MCP server name and the two name mappings
    :meth:`ClaudeCliClient.run_tool_loop` needs (section 3 of the athenaeum#1951 design).

    Returns ``(server_name, served_by_spec, model_visible_by_spec)``:

    * ``server_name``: the MCP server name the bridge child registers under.
    * ``served_by_spec``: spec name -> the BARE name the child's
      ``list_tools`` exposes it under.
    * ``model_visible_by_spec``: spec name -> the exact name Claude Code
      shows the model for it (what a ``tool_use`` stream event's ``name``
      carries) -- used to build ``--allowedTools`` in spec order, and
      (inverted by the caller) to map :class:`CliToolLoopResult` events back
      to spec names so the transport's own namespacing never leaks out.

    Raises ``ValueError`` when *tool_names* mixes ``mcp__<server>__*``-shaped
    names with bare ones, or names more than one distinct server segment --
    both are configuration mistakes this bridge cannot resolve silently.
    """
    prefixed: list[str] = []
    bare: list[str] = []
    servers: set[str] = set()
    for name in tool_names:
        match = _MCP_NAME_RE.match(name)
        if match:
            prefixed.append(name)
            servers.add(match.group(1))
        else:
            bare.append(name)

    if prefixed and bare:
        raise ValueError(
            f"mixed tool naming: {prefixed!r} look like MCP-namespaced "
            f"('mcp__<server>__...') names but {bare!r} do not -- every "
            "tool spec passed to run_tool_loop must either all carry that "
            "prefix (one common server) or none may"
        )
    if prefixed:
        if len(servers) != 1:
            raise ValueError(
                f"tool specs name more than one MCP server segment: "
                f"{sorted(servers)!r} -- run_tool_loop serves exactly one "
                "bridge server per call"
            )
        server_name = next(iter(servers))
        served_by_spec: dict[str, str] = {}
        model_visible_by_spec: dict[str, str] = {}
        for name in prefixed:
            match = _MCP_NAME_RE.match(name)
            assert match is not None  # already matched above
            served_by_spec[name] = match.group(2)
            model_visible_by_spec[name] = name
        return server_name, served_by_spec, model_visible_by_spec

    # No ``mcp__`` prefix anywhere: the native-arm shape (bare ``grep`` /
    # ``read``). Claude Code still namespaces whatever the bridge server
    # serves, so the model-visible name becomes ``mcp__harness__<name>`` --
    # a documented residual (see docs/modules/provider.md), not something
    # this bridge can make byte-identical to the bare name.
    server_name = "harness"
    served_by_spec = {name: name for name in bare}
    model_visible_by_spec = {name: f"mcp__harness__{name}" for name in bare}
    return server_name, served_by_spec, model_visible_by_spec


class _CliMessages:
    """The ``client.messages`` facade for the CLI backend."""

    def __init__(self, client: "ClaudeCliClient") -> None:
        self._client = client

    def create(self, **params: Any) -> _CliResponse:
        return self._client._create(**params)

    # NOTE: ``.batches`` is intentionally absent. Batch mode is API-only
    # (issue athenaeum#330); the loud startup guard in run_librarian rejects
    # ``claude-cli`` + batch before any batch call could reach here.


class ClaudeCliClient:
    """Adapter that serves ``messages.create`` via the ``claude`` CLI (athenaeum#330).

    Mirrors the ``anthropic.Anthropic`` surface the call sites use. Ambient
    subscription login only — no API key, no credential handling.
    """

    def __init__(
        self,
        *,
        binary: str | None = None,
        timeout: float | None = None,
        cwd: str | None = None,
        tool_passthrough: bool = False,
    ) -> None:
        self.binary = binary or os.environ.get("ATHENAEUM_CLAUDE_CLI_BIN") or "claude"
        if timeout is None:
            env_timeout = os.environ.get("ATHENAEUM_CLAUDE_CLI_TIMEOUT")
            if env_timeout:
                try:
                    timeout = float(env_timeout)
                except ValueError:
                    timeout = None
        self.timeout = timeout if (timeout and timeout > 0) else DEFAULT_CLI_TIMEOUT
        # Run from a neutral cwd so the subprocess does not inherit a project
        # CLAUDE.md / .mcp.json that would perturb the tier prompt. ``--system-
        # prompt`` already replaces the default agent persona.
        self.cwd = cwd or os.environ.get("TMPDIR") or "/tmp"
        self.messages = _CliMessages(self)
        # Issue athenaeum#1951: opt-in eval-only tool passthrough. Defaults to
        # ``False`` and NOTHING in this module ever sets it to ``True`` on a
        # caller's behalf -- no env var, no config key, no call from
        # ``_construct_client``/``build_llm_client``. The librarian (every
        # production ``messages.create`` call site) therefore can never
        # reach a tool-passthrough-enabled client; only a caller that passes
        # the keyword argument explicitly at construction time
        # (``tests.evals.harness.build_live_client``) can.
        self.tool_passthrough = tool_passthrough

    def _build_argv(self, model: str, system_text: str) -> list[str]:
        # Issue athenaeum#543 (L4): the USER prompt is passed on STDIN (see ``_create``),
        # NOT as a ``-p`` argv element — so the user's own notes never sit in the
        # process table (visible to any local user via ``ps`` for the up-to-300s
        # life of the call). ``claude -p`` with no positional prompt reads the
        # prompt from stdin. ``--system-prompt`` still carries the tier
        # instruction text (not user content), so it stays on argv.
        argv = [self.binary, "-p", "--output-format", "json"]
        if model:
            argv += ["--model", model]
        if system_text:
            # ``--system-prompt`` (not ``--append-system-prompt``): fully
            # REPLACE Claude Code's default agent persona so the tier prompt
            # is the entire instruction context (athenaeum#330).
            argv += ["--system-prompt", system_text]
        # ``--tools ""`` (athenaeum#906): pin the subprocess to TEXT-ONLY.
        # ``--strict-mcp-config`` below keeps MCP servers out, but says nothing
        # about Claude Code's OWN built-in tools (Bash, Edit, Read, WebFetch,
        # …) — without this flag their availability inside the subprocess is
        # whatever ``claude -p`` happens to default to, which this repository
        # does not control. Tier prompts embed fenced UNTRUSTED intake content,
        # so an inherited tool default is a live residual on the injection
        # surface. Per ``claude --help`` (verified against CLI 2.1.226,
        # 2026-08-19): ``--tools <tools...>  … Use "" to disable all tools``.
        # The empty string is a real argv element, and the variadic option is
        # terminated by the ``--strict-mcp-config`` flag appended right after
        # it — keep a flag immediately following, or the variadic would swallow
        # whatever came next.
        argv += ["--tools", ""]
        # ``--strict-mcp-config`` (athenaeum#775): without it, every ``claude
        # -p`` spawn boots all nine user-scoped MCP servers from
        # ``~/.claude.json`` regardless of ``cwd`` — including athenaeum's own
        # MCP server, so the compile process boots the server that reads the
        # corpus it is compiling. Measured on the operator's host 2026-08-06:
        # ~8.7s CPU and ~12k tokens per call. No athenaeum call path relies on
        # an MCP tool being present (``--system-prompt`` already replaces the
        # agent persona; tier prompts are pure text-in/JSON-out), and output
        # was verified byte-identical with the flag on vs. off.
        argv.append("--strict-mcp-config")
        return argv

    def _create(self, **params: Any) -> _CliResponse:
        # Issue athenaeum#1951: the text-only path (this method, reached via
        # ``messages.create``) must fail LOUD, not silently drop ``tools=``
        # the way it did before this issue -- that silent drop is exactly
        # what made athenaeum#1936's 384-cell grid record zero tool calls
        # with no error. Checked FIRST, before the binary-presence check and
        # before anything touches ``subprocess`` -- this applies regardless
        # of ``self.tool_passthrough``: the text-only argv this method
        # builds is never parameterized by it, and the opt-in surface this
        # issue adds is the separate :meth:`run_tool_loop` method, never
        # this one.
        if params.get("tools"):
            raise ValueError(
                "ClaudeCliClient.messages.create() does not support tools= -- "
                "the claude-cli text-only path silently dropped it before "
                "issue athenaeum#1951. Use ClaudeCliClient.run_tool_loop() "
                "instead (opt-in, eval-only tool passthrough)."
            )
        model = params.get("model", "") or ""
        system_text = _text_from_system(params.get("system"))
        user_text = _text_from_messages(params.get("messages"))
        # ``max_tokens`` has no CLI equivalent; the model/CLI applies its own
        # output cap. Intentionally dropped (documented).

        if local.which(self.binary) is None:
            raise RuntimeError(
                f"claude CLI not found on PATH as {self.binary!r}; the "
                "claude-cli provider requires an installed, logged-in Claude "
                "Code (set ATHENAEUM_CLAUDE_CLI_BIN to override the binary)"
            )

        argv = self._build_argv(model, system_text)
        try:
            proc = local.run(
                argv,
                # Issue athenaeum#543 (L4): user prompt on stdin, never in argv/`ps`.
                input=user_text,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                cwd=self.cwd,
                check=False,
                # Suppress the host Claude Code Stop-hook desktop notification
                # for these programmatic ``claude -p`` calls (athenaeum#377). Merged on
                # top of the inherited environment so PATH/HOME/ambient auth
                # still reach the subprocess.
                #
                # ``CLAUDE_CODE_SAFE_MODE`` (athenaeum#1908): every spawn here
                # is otherwise a normal, hook-eligible Claude Code session on
                # the operator's own user-level config — on the operator host
                # each call fired ``SessionStart``, ``UserPromptSubmit`` and
                # ``SessionEnd`` (the last of which can run ``athenaeum
                # session-end`` — an ingest — while a write lane holds the
                # corpus run lock), plus 10-30s of added wall time per call.
                # Safe mode disables ALL user/project Claude Code
                # customizations for the subprocess — hooks, ``CLAUDE.md``,
                # skills, plugins, custom commands/agents — while leaving
                # auth, model selection and built-in tools untouched (the
                # ``--tools ""``/``--strict-mcp-config`` flags above already
                # own the tools/MCP surface independently). Set as an env var
                # rather than the equivalent ``--safe-mode`` argv flag: an
                # unrecognized flag is a hard failure on a ``claude`` CLI
                # older than the one this was verified against (the other
                # flags here are pinned to 2.1.226+), whereas an unrecognized
                # env var is inert, so this can never newly break the
                # provider on a host running an older CLI. Also deliberately
                # NOT ``--bare``/``CLAUDE_CODE_SIMPLE``: that forces
                # ``ANTHROPIC_API_KEY``-only auth and never reads OAuth/
                # keychain, defeating the whole point of the subscription
                # route this provider exists for. Placed after the
                # ``**os.environ`` splat so it always overrides any ambient
                # value the operator's own shell/profile might set.
                env={
                    **os.environ,
                    "CLAUDE_SUPPRESS_NOTIFY": "1",
                    "CLAUDE_CODE_SAFE_MODE": "1",
                },
            )
        except local.TimeoutExpired as exc:
            # A timeout is transient — surface it as TransientAPIError so it is
            # caught downstream as a give-up and the affected file is deferred to
            # the next run (run-lock + resume make that safe); the
            # resolver/detector fall-back paths degrade gracefully meanwhile.
            raise TransientAPIError(1, exc) from exc
        except OSError as exc:  # spawn failure (permissions, ENOENT race)
            raise RuntimeError(f"failed to invoke claude CLI: {exc}") from exc

        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            if _looks_retryable(stderr, proc.stdout or ""):
                # Issue athenaeum#782: raise the shared "please retry me"
                # currency (not TransientAPIError, the give-up type) so
                # with_retry actually retries this in-run instead of
                # treating it as an immediate exhaustion.
                raise TransientError(
                    f"claude CLI rate-limited/transient: {stderr}"
                )
            raise _claude_cli_exit_error(proc.returncode, proc.stdout or "", stderr)

        return self._parse_envelope(proc.stdout or "", model)

    def _parse_envelope(self, stdout: str, model: str) -> _CliResponse:
        """Parse the ``--output-format json`` result envelope into a response.

        The envelope itself is well-formed JSON emitted by the CLI. The
        ASSISTANT TEXT it carries (``result``) may still be messy (fenced /
        prose-wrapped JSON) — that is handled downstream by the SAME lenient
        :func:`athenaeum.json_utils.extract_json_object` path the API responses
        use (athenaeum#219/#222); this adapter returns the text verbatim.
        """
        stdout = stdout.strip()
        try:
            envelope = json.loads(stdout)
        except json.JSONDecodeError as exc:
            # Issue athenaeum#543 (L5): redact the raw model output before it lands in an
            # error message — the sibling response-log site (tiers.py) already
            # does this; this was the one that didn't.
            redacted_prefix, _findings = redact_outbound_text(stdout[:200])
            raise RuntimeError(
                f"claude CLI returned unparseable envelope: {exc}; "
                f"first 200 chars: {redacted_prefix!r}"
            ) from exc

        if not isinstance(envelope, dict):
            raise RuntimeError(
                f"claude CLI envelope was not a JSON object: {type(envelope).__name__}"
            )

        subtype = str(envelope.get("subtype") or "")
        api_error_status = str(envelope.get("api_error_status") or "")
        if envelope.get("is_error") or (subtype and subtype != "success"):
            detail = envelope.get("result") or subtype or "unknown error"
            if _looks_retryable(str(detail), subtype, api_error_status):
                # Issue athenaeum#782: same rationale as the exit-code branch
                # above — TransientError requests a retry; with_retry wraps
                # it in TransientAPIError only once retries are exhausted.
                raise TransientError(
                    f"claude CLI reported transient error: {detail}"
                )
            if looks_not_logged_in(str(detail)) or looks_login_refused(str(detail)):
                raise _claude_cli_exit_error(0, str(detail), "")
            raise RuntimeError(f"claude CLI reported error ({subtype}): {detail}")

        result_text = envelope.get("result")
        if not isinstance(result_text, str):
            result_text = "" if result_text is None else str(result_text)

        usage_raw = envelope.get("usage")
        usage = _CliUsage()
        if isinstance(usage_raw, dict):
            usage = _CliUsage(
                input_tokens=_coerce_int(usage_raw.get("input_tokens")),
                output_tokens=_coerce_int(usage_raw.get("output_tokens")),
                cache_creation_input_tokens=_coerce_int(
                    usage_raw.get("cache_creation_input_tokens")
                ),
                cache_read_input_tokens=_coerce_int(
                    usage_raw.get("cache_read_input_tokens")
                ),
            )

        stop_reason = envelope.get("stop_reason")
        if stop_reason is not None and not isinstance(stop_reason, str):
            stop_reason = str(stop_reason)

        return _CliResponse(
            content=[_CliTextBlock(text=result_text)],
            usage=usage,
            stop_reason=stop_reason,
            model=model or str(envelope.get("model") or ""),
        )

    def _build_tool_argv(
        self,
        model: str,
        system_text: str,
        mcp_config_path: str,
        allowed_tools: Sequence[str],
        max_turns: int,
    ) -> list[str]:
        """Golden argv for the opt-in tool-passthrough path (issue
        athenaeum#1951, design section 3; flag order matches the evidence
        table's row 7). Unlike :meth:`_build_argv`, this is never reached
        from :meth:`_create` -- only from :meth:`run_tool_loop`, and only
        when ``self.tool_passthrough`` is set.
        """
        argv = [
            self.binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-hook-events",
        ]
        if model:
            argv += ["--model", model]
        if system_text:
            argv += ["--system-prompt", system_text]
        # ``--setting-sources ""`` REPLACES ``CLAUDE_CODE_SAFE_MODE`` on this
        # path only (section 3/5 of the design): safe mode disables
        # ``--mcp-config`` servers entirely (evidence row 1), which would
        # defeat the whole point of this bridge. ``--setting-sources ""`` +
        # ``--strict-mcp-config`` + the fresh ``cwd`` this call runs from
        # keep the SAME no-operator-hooks/no-user-config guarantee
        # athenaeum#1908 relies on, verified at runtime by the
        # ``hook_started`` guard below.
        argv += ["--setting-sources", ""]
        argv.append("--no-session-persistence")
        argv += ["--max-turns", str(max_turns)]
        # ``--tools ""`` disables Claude Code's BUILT-IN tools only -- MCP
        # tools survive it (evidence row 2) -- so the bridge server below is
        # the model's only tool surface.
        argv += ["--tools", ""]
        argv += ["--mcp-config", mcp_config_path]
        argv.append("--strict-mcp-config")
        # Variadic and LAST: nothing follows it to be swallowed.
        argv += ["--allowedTools", *allowed_tools]
        return argv

    def run_tool_loop(
        self,
        *,
        model: str,
        system: str,
        user_prompt: str,
        tools: list[dict[str, Any]],
        tool_executor: Callable[[str, dict[str, Any]], str],
        max_turns: int,
    ) -> CliToolLoopResult:
        """Opt-in, eval-only tool passthrough (issue athenaeum#1951).

        Drives *tool_executor* (never raising out of this method -- an
        executor exception becomes the same api-mode error string
        :func:`tests.evals.rollout.run_api_tool_loop` produces, via
        :class:`athenaeum.cli_tool_bridge.ToolBridgeHost`) through a per-call
        MCP bridge server over a private Unix socket, and normalizes the
        resulting ``--output-format stream-json`` events into a
        :class:`CliToolLoopResult`.

        Raises ``RuntimeError`` immediately, without spawning anything, when
        this client's opt-in flag is not set -- see ``__init__``'s own
        docstring for why nothing in this module can set that flag for a
        caller.
        """
        if not self.tool_passthrough:
            raise RuntimeError(
                "ClaudeCliClient.run_tool_loop() requires the opt-in "
                "tool-passthrough flag to be set at client construction "
                "time (issue athenaeum#1951) -- this client was not built "
                "that way"
            )

        tool_names = [str(t["name"]) for t in tools]
        server_name, served_by_spec, model_visible_by_spec = _resolve_tool_naming(tool_names)
        spec_by_model_visible = {v: k for k, v in model_visible_by_spec.items()}

        if local.which(self.binary) is None:
            raise RuntimeError(
                f"claude CLI not found on PATH as {self.binary!r}; the "
                "claude-cli provider requires an installed, logged-in Claude "
                "Code (set ATHENAEUM_CLAUDE_CLI_BIN to override the binary)"
            )

        # macOS `sun_path` is 104 bytes including the NUL terminator; the area falls
        # back to ``/tmp`` (shorter on every observed macOS host) once the socket
        # path would leave no real margin (design section 3).
        tmp = local.temp(prefix="ath-tb-", max_path_bytes=100)
        try:
            socket_path = str(tmp.path / "bridge.sock")

            tools_payload = [
                {
                    "served_name": served_by_spec[str(t["name"])],
                    "spec_name": str(t["name"]),
                    "description": t.get("description", ""),
                    "input_schema": t.get("input_schema") or {},
                }
                for t in tools
            ]
            tools_path = tmp.put_json("tools.json", tools_payload)

            mcp_config = {
                "mcpServers": {
                    server_name: {
                        "type": "stdio",
                        "command": sys.executable,
                        "args": [
                            "-m",
                            "athenaeum.cli_tool_bridge",
                            "--socket",
                            socket_path,
                            "--tools",
                            str(tools_path),
                            "--server-name",
                            server_name,
                        ],
                        "env": {},
                    }
                }
            }
            mcp_config_path = str(tmp.put_json("mcp.json", mcp_config))

            allowed_tools = [model_visible_by_spec[name] for name in tool_names]
            argv = self._build_tool_argv(
                model, system, mcp_config_path, allowed_tools, max_turns
            )

            # Dropped by KEY, never read/logged (design section 3): an
            # ambient safe-mode flag would silently disable the bridge
            # (evidence row 1) and an ambient API key would silently switch
            # this subprocess to metered auth -- both guarded again at
            # runtime below, independent of this env strip.
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("CLAUDE_CODE_SAFE_MODE", "ANTHROPIC_API_KEY")
            }
            env["CLAUDE_SUPPRESS_NOTIFY"] = "1"
            env["MAX_THINKING_TOKENS"] = "0"

            with ToolBridgeHost(tmp.listen_unix("bridge.sock"), tool_executor):
                try:
                    proc = local.run(
                        argv,
                        input=user_prompt,
                        capture_output=True,
                        text=True,
                        timeout=self.timeout,
                        cwd=tmp.path,
                        env=env,
                        check=False,
                    )
                except local.TimeoutExpired as exc:
                    raise TransientAPIError(1, exc) from exc
                except OSError as exc:
                    raise RuntimeError(f"failed to invoke claude CLI: {exc}") from exc

            events: list[dict[str, Any]] = []
            for raw_line in (proc.stdout or "").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    redacted_prefix, _findings = redact_outbound_text(line[:200])
                    raise RuntimeError(
                        "claude CLI tool-passthrough stream carried an "
                        f"unparseable line: {exc}; first 200 chars: "
                        f"{redacted_prefix!r}"
                    ) from exc
                if not isinstance(event, dict):
                    continue
                message = event.get("message")
                if isinstance(message, dict):
                    content = message.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                visible = str(block.get("name", ""))
                                block["name"] = spec_by_model_visible.get(visible, visible)
                events.append(event)

            init_event = next(
                (
                    e
                    for e in events
                    if e.get("type") == "system" and e.get("subtype") == "init"
                ),
                None,
            )
            if init_event is None:
                raise CliToolBridgeError(
                    "claude CLI tool-passthrough stream carried no "
                    "system/init event -- cannot verify the bridge connected"
                )
            mcp_servers = init_event.get("mcp_servers") or []
            connected = any(
                isinstance(entry, dict)
                and entry.get("name") == server_name
                and entry.get("status") == "connected"
                for entry in mcp_servers
            )
            if not connected:
                raise CliToolBridgeError(
                    f"claude CLI tool-passthrough bridge server "
                    f"{server_name!r} never reported status 'connected' in "
                    f"the init event (mcp_servers={mcp_servers!r})"
                )
            api_key_source = init_event.get("apiKeySource")
            if api_key_source != "none":
                raise CliToolBridgeError(
                    "claude CLI tool-passthrough reported apiKeySource="
                    f"{api_key_source!r}, expected 'none' (subscription "
                    "login) -- refusing to run on what may be metered auth"
                )
            if any(e.get("subtype") == "hook_started" for e in events):
                raise CliToolBridgeError(
                    "claude CLI tool-passthrough fired a hook_started event "
                    "-- operator hooks must never run on this path "
                    '(--setting-sources "" should have disabled them)'
                )

            result_event = next(
                (e for e in reversed(events) if e.get("type") == "result"), None
            )
            if result_event is not None and result_event.get("subtype") == "error_max_turns":
                return CliToolLoopResult(
                    events=events, turns_exhausted=True, result=result_event
                )
            if (
                result_event is not None
                and result_event.get("subtype") == "success"
                and not result_event.get("is_error")
            ):
                return CliToolLoopResult(
                    events=events, turns_exhausted=False, result=result_event
                )

            stderr = (proc.stderr or "").strip()
            detail = (
                (result_event or {}).get("result")
                or (result_event or {}).get("subtype")
                or stderr
                or "unknown error"
            )
            if _looks_retryable(str(detail), stderr, proc.stdout or ""):
                raise TransientError(
                    f"claude CLI tool-passthrough reported transient error: {detail}"
                )
            raise RuntimeError(
                f"claude CLI tool-passthrough exited {proc.returncode} "
                f"({(result_event or {}).get('subtype')}): {detail}"
            )
        finally:
            tmp.close()


if TYPE_CHECKING:
    # Issue athenaeum#572: ``ClaudeCliClient`` must ACTUALLY satisfy the declared
    # backend contract — no ``# type: ignore`` escape (the leaky-registry
    # anti-pattern the audit flagged at ``search.py:1654-1657``). If the
    # adapter ever drifts from :class:`LLMBackend` (a renamed ``messages``
    # facade, a ``create`` that stops returning an :class:`LLMResponse`), the
    # type checker flags it right here. Never executed — this is a
    # type-checker assertion only.
    _cli_backend_contract: LLMBackend = ClaudeCliClient()

    # Issue athenaeum#835: the corrected ``LLMResponse``/``LLMUsage`` declarations
    # must ACTUALLY describe what the real ``anthropic`` SDK returns — not
    # only what :class:`ClaudeCliClient` returns above. ``isinstance(client,
    # LLMBackend)`` (used at the call sites and in the test suite) is NOT
    # evidence of this: ``@runtime_checkable`` only checks attribute
    # PRESENCE, not field types, so it would pass identically whether or not
    # this fix landed. Binding a realistically-shaped
    # ``anthropic.types.Message`` — a ``ThinkingBlock`` PRECEDING a
    # ``TextBlock``, and ``Usage`` with both cache_* fields ``None`` (no
    # cache breakpoints in the request) — to an ``LLMResponse``-annotated
    # name is what makes mypy do the real work: pre-athenaeum#835, the
    # then-declared ``content`` type (a text-only-block sequence) rejected
    # ``ThinkingBlock`` (no ``.text`` attribute), and the two cache fields
    # being plain ``int`` rejected
    # ``Usage``'s ``Optional[int]`` fields — either mismatch alone fails this
    # assignment (verified against this exact object shape with the
    # pre-fix declarations restored). Never executed — a type-checker
    # assertion only.
    import anthropic.types as _anthropic_types

    _sdk_message_shape: _anthropic_types.Message = _anthropic_types.Message(
        id="msg_01",
        content=[
            _anthropic_types.ThinkingBlock(
                type="thinking", thinking="reasoning...", signature="sig"
            ),
            _anthropic_types.TextBlock(type="text", text="hello", citations=None),
        ],
        model="claude-sonnet-4-6",
        role="assistant",
        stop_reason="end_turn",
        stop_sequence=None,
        type="message",
        usage=_anthropic_types.Usage(
            input_tokens=10,
            output_tokens=5,
            cache_creation_input_tokens=None,
            cache_read_input_tokens=None,
        ),
    )
    _sdk_response_conforms: LLMResponse = _sdk_message_shape


# ---------------------------------------------------------------------------
# Batch hand-off boundary adapter (issue athenaeum#778)
#
# The batch path's 2 direct client params (``batch_transport.execute_batch``,
# ``batch.process_batch_run``) stay concrete ``anthropic.Anthropic`` — batch mode
# is API-only by declared capability (``capabilities_for("claude-cli").supports_batches is False``),
# enforced by the loud startup guard in ``librarian.run_librarian``. But
# ``process_batch_run`` ALSO hands that same concrete client to 3 shared tier
# functions (``tier2_reclassify_larger_budget``, ``tier3_merge_full``,
# ``tier3_merge``) that are typed against :class:`LLMBackend` — and a real
# ``anthropic.Anthropic`` does NOT structurally satisfy :class:`LLMBackend`
# under mypy: the SDK's ``client.messages`` is its ``Messages`` resource class
# (specific typed overloads), not the ``create(self, **params: Any) ->
# LLMResponse`` shape :class:`LLMMessages` declares. Issue athenaeum#835 fixed the
# RESPONSE shape (``LLMResponse``/``LLMUsage`` now match what the SDK actually
# returns) but deliberately left this ``**params: Any`` vs typed-overloads
# signature gap out of scope, in both athenaeum#835 and here — this adapter exists to
# bridge exactly that remaining gap at the 3 hand-off call sites, WITHOUT
# widening the Protocol itself (which would weaken the contract for every
# future backend, not just this one). Do not delete this as redundant.
#
# Two thin layers, mirroring ``ClaudeCliClient``/``_CliMessages`` above: the
# outer adapter's ``messages`` property returns the inner adapter, whose
# ``create`` delegates to the real ``client.messages.create(**params)``
# unchanged (same params in, same response out — no transform, no behavior
# change). The outer adapter exposes ``.messages`` ONLY, never ``.batches`` —
# mirroring ``_CliMessages``'s deliberate omission — so batch-only capability
# cannot leak into the generic :class:`LLMBackend` contract through this seam.
# ---------------------------------------------------------------------------


class _AnthropicMessagesBoundary:
    """Narrows a real ``anthropic.Anthropic`` client's ``.messages`` facade to
    :class:`LLMMessages` (issue athenaeum#778).

    The SDK's ``Messages.create`` is a set of specific typed overloads, not
    :class:`LLMMessages`'s ``create(self, **params: Any) -> LLMResponse`` — so
    an ``LLMBackend``-typed call site invoking ``client.messages.create(**params)``
    against the raw SDK object fails to type-check without this wrapper.
    ``create`` here does nothing but forward the call: same params in, same
    response out.
    """

    def __init__(self, anthropic_sdk: anthropic.Anthropic) -> None:
        self._anthropic_sdk = anthropic_sdk

    def create(self, **params: Any) -> Any:
        return self._anthropic_sdk.messages.create(**params)


class AnthropicBatchClientBackend:
    """Boundary adapter for ``batch.py``'s 3 hand-off sites (issue athenaeum#778).

    ``process_batch_run`` holds a concrete ``anthropic.Anthropic`` (batch mode
    is API-only, by design) but passes it into
    :func:`athenaeum.tiers.tier2_reclassify_larger_budget`,
    :func:`athenaeum.tiers.tier3_merge_full`, and
    :func:`athenaeum.tiers.tier3_merge` — all three typed against
    :class:`LLMBackend`, not the concrete SDK type. Construct one of these at
    each hand-off instead of passing the raw client.

    Wraps that client's ``.messages`` facade only, via
    :class:`_AnthropicMessagesBoundary`. ``.batches`` is deliberately absent —
    mirroring ``_CliMessages``'s same omission — so this generic-contract seam
    cannot be used to reach batch-only functionality.
    """

    def __init__(self, anthropic_sdk: anthropic.Anthropic) -> None:
        self._messages = _AnthropicMessagesBoundary(anthropic_sdk)

    @property
    def messages(self) -> _AnthropicMessagesBoundary:
        return self._messages


if TYPE_CHECKING:
    # Issue athenaeum#778: the batch hand-off boundary adapter must ACTUALLY
    # satisfy LLMBackend — no ``# type: ignore`` escape, same discipline as
    # the ClaudeCliClient assertion above. Never executed — a type-checker
    # assertion only.
    _batch_boundary_contract: LLMBackend = AnthropicBatchClientBackend(anthropic.Anthropic())


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def _construct_client(
    provider: str,
    *,
    api_key: str | None,
    max_retries: int | None,
    timeout: float | None,
) -> Any | None:
    """Construct a fresh client for *provider* (already-resolved, valid id).

    Extracted from :func:`build_llm_client` (issue athenaeum#786) so the factory and
    :class:`LLMClientCache` share one construction body — the cache wraps this
    with memoization, it never reimplements it.
    """
    if provider == "claude-cli":
        return ClaudeCliClient(timeout=timeout)

    # provider == "api": wrap the real SDK client verbatim (byte-for-byte).
    key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    import anthropic

    kwargs: dict[str, Any] = {"api_key": key}
    if max_retries is not None:
        kwargs["max_retries"] = max_retries
    # Forward a client-level timeout when the caller set one (issue athenaeum#380). Only
    # the per-turn query_topics call site passes ``timeout`` today, so this is
    # additive for every other caller (they leave it None -> SDK default) while
    # preserving query_topics' 3s hook budget byte-for-byte on the api backend.
    if timeout is not None:
        kwargs["timeout"] = timeout
    return anthropic.Anthropic(**kwargs)


class LLMClientCache:
    """Memoizes :func:`build_llm_client` results by resolved provider + construction
    args, so several knobs that resolve to the SAME provider share one client
    instead of each constructing its own (issue athenaeum#786: *"Construct clients
    per distinct provider, not per call"*).

    Construct one instance per logical run (e.g. one per librarian run, one
    per CLI invocation) and pass it to every :func:`build_llm_client` call in
    that run via ``cache=``. Never shared ACROSS runs/processes — it is a
    plain in-memory dict with no eviction, sized for "the handful of knobs one
    run touches", not a long-lived process-wide cache.

    **Trap C:** keyed by ``(provider, api_key, max_retries, timeout)``, not
    just ``provider`` — two call sites that both resolve to ``"api"`` but pass
    DIFFERENT ``timeout``/``max_retries``/``api_key`` (e.g. the per-turn
    ``query_topics`` call site's ``timeout=3.0, max_retries=0`` vs. the
    librarian's ``max_retries=3``) must NOT collide on one memoized client —
    that would silently change one call site's retry/timeout behavior to
    another's. A cache instance is opt-in (``cache=None`` is the default on
    every existing call site — AC6 byte-identical: unchanged callers still
    build a fresh client every call, exactly as before athenaeum#786).
    """

    def __init__(self) -> None:
        self._clients: dict[tuple[Any, ...], Any] = {}

    def get_or_build(
        self,
        config: dict[str, Any] | None,
        *,
        aspect: Aspect,
        knob: str | None = None,
        api_key: str | None = None,
        max_retries: int | None = None,
        timeout: float | None = None,
        allowed_providers: Sequence[str] | None = None,
    ) -> Any | None:
        """Resolve *knob*'s provider and return a memoized client for it.

        Equivalent to ``build_llm_client(config, knob=knob, cache=self, ...)``
        — provided as a method too so a caller holding just the cache object
        does not need to also import :func:`build_llm_client` separately.
        """
        return build_llm_client(
            config,
            aspect=aspect,
            knob=knob,
            api_key=api_key,
            max_retries=max_retries,
            timeout=timeout,
            cache=self,
            allowed_providers=allowed_providers,
        )


def build_llm_client(
    config: dict[str, Any] | None,
    *,
    aspect: Aspect,
    knob: str | None = None,
    api_key: str | None = None,
    max_retries: int | None = None,
    timeout: float | None = None,
    cache: LLMClientCache | None = None,
    allowed_providers: Sequence[str] | None = None,
) -> Any | None:
    """Construct the LLM client for the resolved provider (issue athenaeum#330).

    The returned client satisfies the :class:`LLMBackend` contract (issue athenaeum#572):
    ``claude-cli`` returns a :class:`ClaudeCliClient` (the first explicit
    implementor, type-checked against the Protocol above), and ``api`` returns a
    real :class:`anthropic.Anthropic`, which serves the same
    ``messages.create`` / ``.content`` / ``.usage`` surface. The annotation
    stays ``Any`` rather than ``LLMBackend`` so the external SDK client is not
    forced through a fragile structural-subtype proof of the ``**params``
    surface; the contract is declared and enforced for our own backend.

    Returns ``None`` when nothing is configured for the ``api`` backend (no
    ``ANTHROPIC_API_KEY``) so every deterministic offline fallback keeps
    working unchanged — the ``client is None`` short-circuits in the tiers /
    contradictions / resolutions / reresolve paths are preserved.

    Args:
        config: resolved athenaeum.yaml dict (or ``None``).
        aspect: the kill-switch aspect the caller is acting under, ``"compile"``
            or ``"recall"``. Required, so a new caller cannot omit it. A
            disabled aspect raises :class:`athenaeum.killswitch.DisabledError`
            before any client is built.
        knob: optional model-knob string (issue athenaeum#786) — e.g. ``"classify"``,
            ``"write"``, ``"topic"`` — routed to :func:`resolve_provider` so
            this call site's client is built for THAT knob's resolved
            provider (``llm.providers.<knob>`` / ``ATHENAEUM_<KNOB>_LLM_PROVIDER``
            override the global default). ``None`` (every pre-athenaeum#786 caller)
            resolves the global provider exactly as before — AC6 byte-identical.
        api_key: explicit key for the ``api`` backend; falls back to
            ``ANTHROPIC_API_KEY``. Ignored by ``claude-cli`` (subscription).
        max_retries: passed through to ``anthropic.Anthropic`` for the ``api``
            backend when set (byte-for-byte preserves each call site's value);
            omitted otherwise so the SDK default applies.
        timeout: per-call timeout override for the ``claude-cli`` subprocess.
        cache: optional :class:`LLMClientCache` (issue athenaeum#786). When given,
            memoizes the returned client by ``(provider, api_key, max_retries,
            timeout)`` so a caller resolving several knobs in one run
            constructs one client per DISTINCT provider, not one per knob.
            ``None`` (the default, every pre-athenaeum#786 caller) never memoizes —
            byte-identical to the pre-athenaeum#786 factory.
        allowed_providers: the providers the content this client will see may
            be sent to (issue athenaeum#3297), as the caller asked the access
            module; this module imports no access code. ``None`` (the default)
            is no restriction. When the resolved provider is not in the list,
            no client is built and ``None`` is returned, exactly as for an
            unconfigured ``api`` backend, so the caller skips its LLM step; no
            other provider is ever substituted.

    Returns the backend client, or ``None`` (api backend, no key, or a provider
    the caller is not allowed to use).
    """
    require_enabled(aspect)
    provider = resolve_provider(config, knob=knob)
    if allowed_providers is not None and provider not in allowed_providers:
        log.info(
            "LLM provider %r is not allowed for this content; skipping its LLM step", provider
        )
        return None

    if cache is not None:
        cache_key = (provider, api_key, max_retries, timeout)
        if cache_key in cache._clients:
            return cache._clients[cache_key]
        client = _construct_client(
            provider, api_key=api_key, max_retries=max_retries, timeout=timeout
        )
        cache._clients[cache_key] = client
        return client

    return _construct_client(
        provider, api_key=api_key, max_retries=max_retries, timeout=timeout
    )


def global_provider_is_metered(config: dict[str, Any] | None) -> bool:
    """True when the GLOBAL provider is metered per call (issue athenaeum#3372).

    DISPLAY ONLY: ``doctor`` and ``status`` use it to add a qualifier to the
    dollar limits they print. It never decides whether a limit is enforced: a
    per-step provider override to the metered API, and ``athenaeum drain``
    (which forces the metered API on every window), are held to the limits
    even when this is False. A provider value that cannot be resolved reads as
    metered; reporting that problem is another check's job.
    """
    try:
        return resolve_provider(config) != "claude-cli"
    except ProviderConfigError:
        return True


#: The names code outside the provider group uses.
__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "VALID_PROVIDERS",
    "AnthropicBatchClientBackend",
    "ClaudeCliClient",
    "ClaudeCliNotLoggedInError",
    "LLMBackend",
    "LLMClientCache",
    "ProviderCapabilities",
    "ProviderConfigError",
    "TransientAPIError",
    "build_llm_client",
    "capabilities_for",
    "capabilities_for_knob",
    "global_provider_is_metered",
    "is_api_error",
    "is_model_access_error",
    "is_not_found",
    "is_sdk_error",
    "is_unreadable_response",
    "names_model_access_error",
    "preflight_provider",
    "reported_stop_reason",
    "resolve_max_tokens",
    "resolve_provider",
    "resolve_thinking",
    "response_text",
    "text_or_truncated",
    "with_retry",
]

if TYPE_CHECKING:
    # The SDK types exist only for a type checker, so only it is offered them.
    __all__ += [
        "Anthropic",
        "Message",
        "MessageParam",
        "TextBlockParam",
        "ThinkingConfigParam",
    ]
