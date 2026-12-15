# SPDX-License-Identifier: Apache-2.0
"""Cheap intake-time claim-kind classifier (issue athenaeum#327).

Classifies a raw memory's EPISTEMIC shape — one of
:data:`athenaeum.models.CLAIM_KINDS` — in a single cheap LLM call, the same
pattern as :func:`athenaeum.tiers.tier2_classify` (Haiku by default, routed
through the shared ``models.classify`` knob). The result is stamped ONCE into
the raw file's frontmatter (:func:`stamp_claim_kind`) so it round-trips through
tier0 passthrough byte-for-byte and is read back by
:func:`athenaeum.models.parse_claim_kind`.

Why it matters: an ``opinion`` claim is EVALUATIVE — two people may
legitimately hold different, both-valid opinions — so the resolver must NOT
resolve an opinion pair by source precedence. ``claim_kind`` is the signal the
resolver's ``attribute_both`` short-circuit keys on (see
``resolutions._stance_attribution_verdict``).

Fail-open throughout: no client, an API error, malformed JSON, or an
out-of-vocabulary label all yield ``""`` (unclassified) — an unclassified
claim behaves exactly as it did before athenaeum#327. Tests stub the client; no live
network in CI.

Layering note: despite living alongside the L0 primitives, this module is NOT
a leaf — it calls the live LLM client and imports L2 config
(:mod:`athenaeum.config`) plus service-level helpers (:mod:`athenaeum.provider`,
:mod:`athenaeum.tiers`, :mod:`athenaeum.prompt_safety`) for model resolution and
prompt hygiene, on top of the L0/L1 primitives (:mod:`athenaeum._retry`,
:mod:`athenaeum.storage.filestore`, :mod:`athenaeum.json_utils`, :mod:`athenaeum.models`).
Factoring rule: this module owns ONLY the claim-kind classify+stamp
round-trip; it must not grow resolver/merge policy that consumes
``claim_kind`` (that lives in :mod:`athenaeum.resolutions`).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from athenaeum import storage
from athenaeum._retry import with_retry
from athenaeum.config import get_classify_model as _get_classify_model
from athenaeum.json_utils import extract_json_object
from athenaeum.models import (
    CLAIM_KINDS,
    TokenUsage,
    cache_usage_counts,
    parse_claim_kind,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.prompt_safety import data_only_clause, defang_tag, fence_untrusted
from athenaeum.provider import (
    LLMBackend,
    resolve_max_tokens,
    resolve_thinking,
    response_text,
)
from athenaeum.storage import BackendKeyError, ConflictError, dir_view, local

if TYPE_CHECKING:
    from anthropic.types import MessageParam, ThinkingConfigParam

log = logging.getLogger(__name__)

# Char budget for the snippet shown to the classifier. A claim's epistemic
# shape is legible from the opening; we do not need the whole body.
_CLASSIFY_BODY_CHARS = 800

# Bounded re-plan attempts when the raw file changes between the read and the stamp.
_STAMP_ATTEMPTS = 3


# Claim-kind classify output budget (issue athenaeum#575): a single one-word label plus
# a short reason — a tiny response. Formerly a bare ``64`` literal; named and
# resolved through the seam. Value unchanged.
_CLAIM_KIND_MAX_TOKENS = 64

# The data-only clause comes from the shared prompt_safety helper (athenaeum#687) rather
# than a hand-rolled sentence, so a future hardening of the canonical clause
# reaches this system prompt too instead of silently missing it.
CLAIM_KIND_SYSTEM = (
    """You classify a single memory snippet by its EPISTEMIC KIND.

Return exactly ONE label describing what KIND of claim the snippet is — NOT its
topic, NOT whether it is true. The kinds:

- fact — a verifiable state of the world, true or false independently of who
  says it. "The develop tip is SHA abc123." "Acme is Series A."
- observation — a first-hand report of something seen, measured, or logged.
  "The staging deploy failed with a 502 at 14:03." "The test hung for 40s."
- opinion — an EVALUATIVE stance, preference, judgment, or taste. Reasonable
  people can disagree and both be right. "Tabs are better than spaces."
  "The onboarding flow feels clunky." "I prefer merge commits."
- decision — a timestamped choice with audit value. "We pivoted from Heroku to
  Fly.io." "Deprecated the IPC bridge in favor of stdio."
- policy — a durable prescriptive rule or standing instruction. "Always merge
  green PRs." "Never commit directly to main."
- definition — fixes a name or terminology. "Voltaire is the inbox EA." "A
  'lane' is a single repo's work queue."

Choose the SINGLE best-fitting kind. Prefer `opinion` for any evaluative /
preference / judgment claim (this is the load-bearing distinction — an opinion
must never be overridden by another opinion on authority alone).

"""
    + data_only_clause("memory")
    + """

Return STRICT JSON, no prose, no markdown fence:
{"claim_kind": "fact" | "observation" | "opinion" | "decision" | "policy" | "definition"}"""
)


def _snippet(text: str) -> str:
    """Return the body (frontmatter stripped), trimmed and memory-tag-defanged."""
    _, body = parse_frontmatter(text)
    body = (body or text).strip()
    # Defang any literal memory tags so an untrusted body cannot forge the
    # <memory> boundary in the prompt. athenaeum#564: shared prompt_safety.defang_tag
    # helper (byte-identical to the former hand-rolled re.sub, which this and
    # contradictions._member_snippet each open-coded) — one defang for both.
    body = defang_tag(body, "memory")
    return body[:_CLASSIFY_BODY_CHARS].strip()


def _wiki_path(store: storage.StoreArg | None, wiki_root: storage.LegacyWikiRoot) -> Path | None:
    """The wiki directory the optional store or legacy ``wiki_root`` names, or ``None``."""
    if store is None and wiki_root is None:
        return None
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    return storage.legacy_path(res, "wiki_root")


def classify_claim_kind(
    text: str,
    client: "LLMBackend | None",
    config: dict[str, Any] | None = None,
    usage: TokenUsage | None = None,
    *,
    store: storage.StoreArg | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> str:
    """Classify a memory snippet into one of :data:`CLAIM_KINDS`, or ``""``.

    Args:
        text: The raw memory content (with or without frontmatter — the body
            is extracted for classification).
        client: A live Anthropic client, or ``None``. ``None`` short-circuits
            to ``""`` (unclassified) with no network call.
        config: Optional resolved athenaeum.yaml dict — routes
            ``models.classify`` to the call.
        usage: Optional run-level :class:`TokenUsage`; token + cache counts
            accumulate via :meth:`TokenUsage.add`.

    Returns:
        A member of :data:`CLAIM_KINDS`, or ``""`` on any failure (no client,
        API error, malformed JSON, out-of-vocabulary label). Never raises.
    """
    if client is None:
        return ""
    snippet = _snippet(text)
    if not snippet:
        return ""

    # Validates the store arguments only: the observation sink takes no directory
    # any more (athenaeum#3954), but a refused argument still raises or logs as before.
    _wiki_path(store, wiki_root)
    model = _get_classify_model(config)
    # Fence the untrusted snippet via the shared prompt_safety helper (athenaeum#687)
    # instead of a hand-rolled f-string, so this site tracks the canonical
    # fence. `_snippet` already truncated + defanged (its byte-identical
    # protection is preserved, not replaced — the two defences are complementary
    # and fence_untrusted's defang is idempotent here).
    user_msg = "Classify this memory snippet.\n\n" + fence_untrusted(
        snippet, tag="memory", max_chars=_CLASSIFY_BODY_CHARS
    )
    try:
        # Issue athenaeum#569 (H6): retry transient 429/529/connection blips with backoff
        # rather than failing straight to unclassified on the first one.
        response = with_retry(
            lambda: client.messages.create(
                model=model,
                max_tokens=resolve_max_tokens(
                    "claim_kind",
                    "ATHENAEUM_CLAIM_KIND_MAX_TOKENS",
                    _CLAIM_KIND_MAX_TOKENS,
                    config,
                ),
                # Issue athenaeum#578: same ``classify``-model / Haiku posture as
                # tier2_classify — a single-label classification does not
                # benefit from thinking. Disabled explicitly.
                thinking=cast(
                    "ThinkingConfigParam",
                    resolve_thinking(
                        "claim_kind", "ATHENAEUM_CLAIM_KIND_THINKING", "disabled", config
                    ),
                ),
                system=CLAIM_KIND_SYSTEM,
                messages=cast(
                    "list[MessageParam]", [{"role": "user", "content": user_msg}]
                ),
            ),
            description="claim_kind_classify",
        )
    except Exception as exc:  # noqa: BLE001 -- transient give-up or hard failure: fail open
        log.warning("claim_kind: classify call failed (%s); unclassified", exc)
        return ""

    if usage is not None and hasattr(response, "usage"):
        input_toks, output_toks, cache_creation, cache_read = cache_usage_counts(
            response
        )
        usage.add(
            input_toks,
            output_toks,
            cache_creation,
            cache_read,
            model=model,
            knob="classify",
        )

    try:
        # Issue athenaeum#578: response_text skips any leading thinking block (this
        # stage runs disabled today; the helper is text-block-equivalent for a
        # text-only response and keeps the site robust if the posture changes).
        raw_text = response_text(response)
    except (AttributeError, IndexError, ValueError):
        log.warning("claim_kind: malformed classify response; unclassified")
        # Count the parse failure (athenaeum#724): this early return is ABOVE
        # observe_claim_kind, so a malformed response was previously uncounted.
        from athenaeum.llm_schemas import observe_parse_failure

        observe_parse_failure(
            contract="claim_kind",
            call_site="claim_kind.classify_claim_kind",
            detail="malformed-classify-response",
        )
        return ""

    payload = extract_json_object(raw_text)
    if not isinstance(payload, dict):
        log.warning("claim_kind: no JSON object in classify response; unclassified")
        # Count the parse failure (athenaeum#724): no JSON object at all — the
        # most extreme missing-required case — never reached observe before.
        from athenaeum.llm_schemas import observe_parse_failure

        observe_parse_failure(
            contract="claim_kind",
            call_site="claim_kind.classify_claim_kind",
            detail="no-json-object",
        )
        return ""
    # Observe-only schema validation (athenaeum#570, M17 phase 1): log any delta from the
    # accepted ``{"claim_kind": <CLAIM_KINDS>}`` shape without changing the
    # unclassified-fallback behavior below. Lazy import keeps pydantic off the
    # import graph until first use.
    from athenaeum.llm_schemas import observe_claim_kind

    observe_claim_kind(payload, call_site="claim_kind.classify_claim_kind")
    value = payload.get("claim_kind")
    if isinstance(value, str) and value in CLAIM_KINDS:
        return value
    log.warning("claim_kind: classifier returned %r (not a valid kind)", value)
    return ""


def stamp_claim_kind(
    path: Path,
    client: "LLMBackend | None",
    config: dict[str, Any] | None = None,
    usage: TokenUsage | None = None,
    *,
    store: storage.StoreArg | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> str:
    """Classify + stamp ``claim_kind:`` into a raw file's frontmatter, once.

    Idempotent and fail-open (issue athenaeum#327):

    - If the file already carries a valid ``claim_kind`` → returns it, no call.
    - No client / classification failure / unreadable file → returns ``""``
      and writes nothing (the member stays unclassified; pre-athenaeum#327 behavior).
    - On a successful classification the label is written into the existing
      frontmatter (or a fresh block) and the value is returned.

    Never raises — an intake-time classification error must not crash the
    write path.
    """
    # The directory holding the file is the view's root; a file (or directory) the
    # intake tree links to elsewhere (the auto-memory bridge) is allowed through, as
    # the plain read and write it replaces followed it.
    files = dir_view(path.parent, external_roots=[local.probe(path).resolved.parent]).files
    for _attempt in range(_STAMP_ATTEMPTS):
        # The version is taken BEFORE the bytes, so an edit between the two reads is
        # a conflict at the write below, never a lost update.
        try:
            found = files.meta(path.name)
            data = files.read(path.name)
            if found is None or data is None:
                raise FileNotFoundError(f"no such file: {path}")
            # Text-mode read, as ``Path.read_text`` did: universal newlines.
            content = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError) as exc:
            log.warning("claim_kind: cannot read %s (%s); unclassified", path, exc)
            return ""
        meta, body = parse_frontmatter(content)
        existing = parse_claim_kind(meta if meta else None)
        if existing:
            return existing

        kind = classify_claim_kind(
            content, client, config=config, usage=usage, store=store, wiki_root=wiki_root
        )
        if not kind:
            return ""

        meta = dict(meta) if meta else {}
        meta["claim_kind"] = kind
        rendered = render_frontmatter(meta) + body
        try:
            files.put(path.name, rendered.encode("utf-8"), expect=found.version)
        except ConflictError:
            # The file changed since it was read: plan again against what is there now
            # (it may already carry a kind) instead of writing a stale edit over it.
            log.info("claim_kind: %s changed while classifying; re-reading", path.name)
            continue
        except OSError as exc:
            log.warning("claim_kind: cannot write %s (%s); leaving unclassified", path, exc)
            return ""
        log.info("claim_kind: stamped %s on %s", kind, path.name)
        return kind
    log.warning("claim_kind: %s kept changing; leaving unclassified", path)
    return ""
