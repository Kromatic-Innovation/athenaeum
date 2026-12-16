# SPDX-License-Identifier: Apache-2.0
"""LLM-based topic extraction for query rewriting.

The UserPromptSubmit hook's recall quality degrades on instruction-heavy
prompts where the actual topic is buried in meta-instructions (e.g.
"quote the block about Return Path verbatim"). A keyword-by-alphabetical-
sort extractor drops proper nouns; embedding the whole prompt drifts the
semantic center away from the buried topic.

This module runs a cheap LLM over the prompt with a system message that
asks it to extract substantive topics while ignoring meta-commentary.
The extracted topics are then used to drive FTS5 or vector search in
the hook.

If the API is unavailable, the function returns an empty list and the
caller is expected to fall back to its existing extractor. No exception
escapes — every failure mode collapses to the empty-list fallback.

**Contract:** :func:`extract_topics` takes a raw user prompt and returns a
short list of substantive search-topic strings, or ``[]`` on ANY failure
(missing key, missing SDK, network/timeout, malformed response) — never
raises. ``[]`` is a fallback SIGNAL, not an error the caller must handle
specially.

**Factoring rule:** this module owns the one LLM call that rewrites a hook
prompt into search topics — it does not itself search anything
(:mod:`athenaeum.search` does, driven by the returned topics) and does not
retry or cache (the caller's built-in regex extractor is the retry/fallback
path, not this module).

**Layering:** L3 service on the RECALL HOT PATH (the per-turn
``UserPromptSubmit`` hook, budgeted at ``timeout`` seconds — default 3s).
Module scope imports only :mod:`athenaeum.config` — including the shared
classify-model default (:data:`DEFAULT_CLASSIFY_MODEL`), a single model-id
constant relocated to the ``config`` leaf in issue athenaeum#640 (formerly reached up
into the L4 :mod:`athenaeum.tiers` hub). :mod:`athenaeum.provider`,
:mod:`athenaeum.spend`, and
:mod:`athenaeum.llm_schemas` are all deferred INSIDE :func:`extract_topics` so
their heavier dependencies (``anthropic``, ``pydantic``) never load before a
prompt actually needs the LLM path — this module's own invariant, stated at
each call site, is "stay import-light."
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from athenaeum.config import DEFAULT_CLASSIFY_MODEL, resolve_model

if TYPE_CHECKING:
    from athenaeum import storage

log = logging.getLogger(__name__)

# Single-sourced from ``config.DEFAULT_CLASSIFY_MODEL`` (issue athenaeum#571, M19;
# relocated from ``tiers`` to the ``config`` leaf in athenaeum#640) rather than a fourth
# copy of the literal — a haiku-class bump now touches one file. The topic env
# knob (``ATHENAEUM_TOPIC_MODEL``, in ``_get_topic_model``) is unchanged; only
# the DEFAULT collapses. ``config`` is a low leaf already resident on the
# recall-hook path, so this adds no load cost.
DEFAULT_TOPIC_MODEL = DEFAULT_CLASSIFY_MODEL

# Topic-extraction output budget (issue athenaeum#575): a short JSON array of topic
# strings on the recall hot path. Formerly a bare ``256`` literal; named and
# resolved through the seam. Value unchanged.
_TOPIC_MAX_TOKENS = 256

_SYSTEM_PROMPT = (
    "You extract substantive search topics from a user's message for a "
    "librarian to use against a wiki. Return ONLY a JSON array of short "
    "topic strings — proper nouns, entity names, company names, project "
    "names, concrete concepts. Ignore meta-instructions (\"don't call "
    'tools", "quote verbatim", "say so"), generic verbs, and filler. '
    "Prefer the exact casing the user used. Return at most 8 topics. "
    "If the message has no substantive topic, return []."
)

_USER_TEMPLATE = (
    "User message:\n---\n{prompt}\n---\n\n"
    'Respond with JSON only, no prose. Example: ["Return Path", "lean startup"]'
)

# Issue athenaeum#3105: the user template when the previous turn is carried
# in (the athenaeum#3104 A2 arm). The previous user message and the end of
# the assistant's last reply come first, as context, then the new message.
# The system prompt is shared with the prompt-only template, so a turn with
# no readable previous turn sends exactly what it sent before.
_CONTEXT_USER_TEMPLATE = (
    "Earlier in the conversation (context for what the new message refers "
    "to):\n---\nPrevious user message:\n{previous_user}\n\n"
    "End of the assistant's last reply:\n{assistant_reply}\n---\n\n"
    "New user message:\n---\n{prompt}\n---\n\n"
    "Extract the topics of the new message, using the earlier conversation "
    "to resolve what it refers to. "
    'Respond with JSON only, no prose. Example: ["Return Path", "lean startup"]'
)

#: Stand-in for a piece of the previous turn that was not available.
_ABSENT_CONTEXT = "(not available)"


def _user_content(prompt: str, previous_user: str, assistant_reply: str) -> str:
    """The extractor's user message: prompt-only, or with the previous turn
    when either piece of it is non-empty (issue athenaeum#3105)."""
    if not (previous_user or assistant_reply):
        return _USER_TEMPLATE.format(prompt=prompt)
    return _CONTEXT_USER_TEMPLATE.format(
        previous_user=previous_user or _ABSENT_CONTEXT,
        assistant_reply=assistant_reply or _ABSENT_CONTEXT,
        prompt=prompt,
    )


def _get_topic_model(config: dict[str, object] | None = None) -> str:
    # env ATHENAEUM_TOPIC_MODEL > yaml models.topic > code default (athenaeum#232).
    return resolve_model("topic", "ATHENAEUM_TOPIC_MODEL", DEFAULT_TOPIC_MODEL, config)


#: Process-lifetime latch for :func:`_warn_regex_fallback_once` (issue
#: athenaeum#2906).
_regex_fallback_warned = False


def _warn_regex_fallback_once() -> None:
    """Log, once per process, that topic extraction is on the regex fallback.

    ``build_llm_client`` returns ``None`` (no key, no usable login) without
    raising, so this path was silent. Names the fallback and how to enable LLM
    extraction. A latch rather than per-call logging: the recall hook fires on
    every prompt.
    """
    global _regex_fallback_warned
    if _regex_fallback_warned:
        return
    _regex_fallback_warned = True
    log.warning(
        "query_topics: no LLM credential available; topic extraction is using "
        "the regex fallback (proper-noun topics are lost). To enable LLM "
        "extraction set ANTHROPIC_API_KEY, or log in with `claude` and set "
        "llm.provider: claude-cli; run `athenaeum doctor` to check."
    )


def extract_topics(
    prompt: str,
    timeout: float = 3.0,
    config: dict[str, object] | None = None,
    *,
    store: storage.StoreArg | None = None,
    previous_user: str = "",
    assistant_reply: str = "",
    wiki_root: storage.LegacyWikiRoot = None,
) -> list[str]:
    """Extract substantive search topics from a user prompt.

    Returns an empty list (never raises) on any failure: missing API key,
    missing anthropic SDK, network/timeout, malformed response. The hook
    treats an empty result as "fall back to the built-in extractor".

    Args:
        prompt: The raw user message.
        timeout: Seconds to wait for the API call before giving up.
        config: Optional resolved athenaeum.yaml dict (issue athenaeum#232) — routes
            ``models.topic`` to the call. ``None`` keeps env > code-default
            resolution.
        store: When supplied (or the legacy ``wiki_root=``), the spend ledger below
            resolves behind the seam (issue athenaeum#980 AC4); omitted, resolution is unchanged
            from before that issue.
        previous_user: The previous user message, already cut to length
            (issue athenaeum#3105). Empty (the default) for prompt-only
            extraction.
        assistant_reply: The end of the assistant's last reply, already cut
            to length (issue athenaeum#3105). Empty (the default) for
            prompt-only extraction.

    With neither piece of the previous turn, a prompt under 4 characters
    returns ``[]`` without a call. With either piece, any non-blank prompt is
    sent, because a short follow-up such as "yes" takes its topic from the
    earlier turn.
    """
    has_context = bool(previous_user or assistant_reply)
    if not prompt or not prompt.strip():
        return []
    if not has_context and len(prompt.strip()) < 4:
        return []

    # Route through the provider seam (issue athenaeum#380) instead of constructing an
    # anthropic.Anthropic client directly. With ``llm.provider: claude-cli`` this
    # runs the per-turn topic extraction on the subscription and makes ZERO
    # metered API calls; with ``provider: api`` and no key the factory returns
    # None and we fall back to the regex extractor exactly as before. The CLI
    # client mirrors ``client.messages.create(**params)`` so the call below is
    # unchanged. ``timeout`` / ``max_retries=0`` are preserved on both backends.
    # ``provider`` is resolved here too so the spend ledger (below, athenaeum#378) records
    # the backend actually used — never a hardcoded ``api`` that would misreport
    # a subscription call as metered dollars.
    # Issue athenaeum#786: resolved for the ``topic`` knob specifically (``knob="topic"``)
    # rather than the run's global provider — ``llm.providers.topic`` /
    # ``ATHENAEUM_TOPIC_LLM_PROVIDER`` let an operator pin the recall sidecar to
    # the Claude subscription while the rest of the system (librarian, resolver)
    # stays on a different provider, without editing the global ``llm.provider``.
    # A config with no ``llm.providers.topic`` key resolves identically to the
    # pre-athenaeum#786 global-only call (AC6).
    try:
        from athenaeum.provider import (
            build_llm_client,
            resolve_max_tokens,
            resolve_provider,
            resolve_thinking,
            response_text,
        )
        from athenaeum.provider_gate import store_allowed_providers

        provider = resolve_provider(config, knob="topic")
        client = build_llm_client(
            config,
            aspect="recall",
            knob="topic",
            timeout=timeout,
            max_retries=0,
            allowed_providers=store_allowed_providers(config),
        )
    except Exception as exc:  # noqa: BLE001 — never raise out of the recall hook
        # Missing SDK, a bad ``llm.provider`` value, etc. — collapse to the
        # regex-extractor fallback, same guarantee the whole module makes.
        log.warning(
            "query_topics: client construction failed (%s); falling back to "
            "regex extractor: %s",
            exc.__class__.__name__,
            exc,
        )
        return []
    if client is None:
        _warn_regex_fallback_once()
        return []

    try:
        response = client.messages.create(
            model=_get_topic_model(config),
            max_tokens=resolve_max_tokens(
                "topic", "ATHENAEUM_TOPIC_MAX_TOKENS", _TOPIC_MAX_TOKENS, config
            ),
            # Issue athenaeum#578: this call runs on the recall HOT PATH under a
            # ``timeout`` budget (default 3s) — adaptive thinking's added
            # latency is exactly what this path cannot afford, and a short
            # topic-extraction array does not need it. Disabled explicitly.
            thinking=resolve_thinking(
                "topic", "ATHENAEUM_TOPIC_THINKING", "disabled", config
            ),
            system=_SYSTEM_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": _user_content(prompt, previous_user, assistant_reply),
                }
            ],
        )
    except Exception as exc:  # noqa: BLE001 — ledger must never break recall
        # WARNING (not debug): silent fall-through to the regex extractor
        # hides a degraded state — topics lose proper-noun rescue even
        # though the feature looks "working". The class name in the log
        # tells you at a glance whether it's auth (401), network, or an
        # SDK-level bug without needing to reproduce.
        log.warning(
            "query_topics: API call failed (%s); falling back to regex extractor: %s",
            exc.__class__.__name__,
            exc,
        )
        return []

    # Usage logging (issue athenaeum#230). Inline getattr (not the shared
    # models.cache_usage_counts helper) — this module stays import-light
    # because it runs on the recall-hook path with a 3s budget.
    _usage = getattr(response, "usage", None)
    log.debug(
        "query_topics: usage input=%s output=%s cache_creation=%s cache_read=%s",
        getattr(_usage, "input_tokens", 0),
        getattr(_usage, "output_tokens", 0),
        getattr(_usage, "cache_creation_input_tokens", 0),
        getattr(_usage, "cache_read_input_tokens", 0),
    )
    # Issue athenaeum#378: this is the highest-frequency LLM call in the system — the
    # per-turn recall extractor, fired on EVERY prompt. Post-athenaeum#380 it routes
    # through the provider seam, so it runs on the metered Anthropic SDK only
    # under ``provider: api``; under ``claude-cli`` it is subscription-covered.
    # Record the backend ACTUALLY used (``provider`` resolved above) so the
    # ledger reports api usage as real dollars and claude-cli usage as $0 —
    # never a hardcoded ``api`` that would misreport a subscription call.
    # Best-effort and import-light: a ledger failure never touches the 3s
    # recall budget. Only recorded when the response carried usage counters
    # (a real SDK response always does) — never a phantom zero-token row.
    if _usage is not None:
        try:
            from athenaeum import push_metrics, spend, storage
            from athenaeum.models import TokenUsage

            wiki_arg: "storage.StoreArg | None" = None
            if store is not None or wiki_root is not None:
                res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
                # The store for the default wiki; a surface's root stays a path
                # (athenaeum#3919).
                wiki_arg = (
                    res.store
                    if res.location in (None, storage.DEFAULT_ADAPTER_NAME)
                    else storage.legacy_path(res, "wiki_root")
                )

            _u = TokenUsage()
            _u.add(
                int(getattr(_usage, "input_tokens", 0) or 0),
                int(getattr(_usage, "output_tokens", 0) or 0),
                int(getattr(_usage, "cache_creation_input_tokens", 0) or 0),
                int(getattr(_usage, "cache_read_input_tokens", 0) or 0),
                model=_get_topic_model(config),
                knob="topic",
            )
            spend.record_spend(
                _u,
                run_type=spend.RUN_TYPE_QUERY_TOPICS,
                provider=provider,
                # Resolve via the single helper (issue athenaeum#734); `or None`
                # preserves this ledger's None-when-unset semantics (the helper
                # returns "" for absent).
                session_id=push_metrics.resolve_session_id() or None,
                config=config,
                wiki_root=wiki_arg,
            )
        except Exception:
            # Issue athenaeum#540 (L19): the swallow is correct (a ledger hiccup must not
            # break the 3s recall path), but it must not be FULLY silent — a
            # debug line makes a recurring spend-recording failure diagnosable
            # on the highest-frequency path instead of vanishing without trace.
            log.debug("query-topics: ledger spend recording failed", exc_info=True)

    try:
        # Issue athenaeum#578: response_text skips any leading thinking block (this
        # recall-hot-path stage runs disabled today; the helper is
        # text-block-equivalent for a text-only response and keeps the site
        # robust if the posture changes).
        text = response_text(response).strip()
    except (AttributeError, IndexError, TypeError, ValueError):
        return []

    # M16 (athenaeum#607): route the topic array through the shared balanced scanner
    # instead of a greedy ``re.search(r"\[.*\]", DOTALL)`` + bare
    # ``json.loads``. The old regex spanned from the first ``[`` to the LAST
    # ``]`` anywhere in the response, so any trailing prose, second array, or
    # fenced example folded into one blob that failed to decode — silently,
    # indistinguishably from an empty answer. ``extract_json_array`` stops at
    # the payload's own closing bracket and (via loads_lenient) tolerates
    # control chars inside strings. Imported here (not at module top) to keep
    # this recall-hot-path module import-light, matching the deferred imports
    # already used inside this function.
    from athenaeum.json_utils import extract_json_array

    items = extract_json_array(text)
    if items is None:
        # A genuine parse miss (unterminated array, ambiguous multi-array,
        # non-array content, …). Surface it at WARNING so a systematically
        # malformed topic-model regime is visible instead of degrading
        # silently. A legitimately-empty ``[]`` answer returns ``[]`` from
        # extract_json_array and never reaches this branch, so a normal
        # no-topics response stays quiet at WARNING level.
        log.warning(
            "query_topics: no parseable topic array in model response; "
            "degrading to no topics (response head: %r)",
            text[:120],
        )
        return []

    # Observe-only schema validation (athenaeum#570, M17 phase 1): log the delta between
    # what the model returned and the accepted ``list[str]`` shape, WITHOUT
    # changing behavior. Imported lazily so pydantic never loads on this recall
    # hot-path's import graph. The existing normalization below is untouched.
    from athenaeum.llm_schemas import observe_query_topics

    observe_query_topics(items, call_site="query_topics.extract_topics")

    if not isinstance(items, list):
        return []

    return [
        str(item).strip() for item in items if isinstance(item, str) and item.strip()
    ][:8]
