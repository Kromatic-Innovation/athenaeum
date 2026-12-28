# SPDX-License-Identifier: Apache-2.0
"""Relevance policy, classify-time enforcement (athenaeum#2647, slice 4 of athenaeum#2598).

:mod:`athenaeum.relevance_policy` enforces ``never`` rules on what a raw
DECLARES (slice 2). Most facts declare no category, so a ``never`` rule is only
enforceable once Tier-2 classify has said what a fact is about. This module is
that second, post-classify gate. Like slice 2's gate it is ONE decision both
pipeline transports call (``compile_file.process_one`` and
``batch.process_batch_run``), so they cannot drift.

Two gates, both free of I/O except the escalation call:

* :func:`gate_classified_entities` -- after classify. Each extracted entity is
  matched against the policy on its classified type, tags and the
  ``category`` / ``confidence`` pair the classify prompt returns when the
  policy names a tag (see ``prompts/relevance_category.md``). A confident
  ``never`` match is dropped. A ``never`` rule the classifier is *unsure*
  about escalates to the reasoning tier (:func:`escalate_category`, which
  resolves its model through the existing ``reasoning_t2`` knob -- no new model
  knob). If the reasoning tier is also unsure, the fact is **dropped, not
  held** (operator ruling of 2026-11-14), recorded with reason
  ``relevance-unsure``.
* :func:`gate_update_actions` -- before Tier-3. An ``update`` action lands a
  fact on an EXISTING page; the page's own declared type / tags / uid are
  matched, so a fact for a ``never`` category is caught even when it never
  passed through classify (a Tier-1 name match). Deterministic, no LLM.

The explicit-remember marker (``explicit_remember: true`` on the raw,
athenaeum#2646) exempts every fact of the raw from both gates; the exemption
is logged. A failing escalation call (a transient API error) is NOT
"unsure": it propagates, the raw stays on disk and is retried, so an outage
can never turn into a deletion.

Layering: L4. Imports :mod:`athenaeum.relevance_policy` (L2), models and the
provider seam and the ``reasoning_t2`` model default in :mod:`athenaeum.config`
(not :mod:`athenaeum.reasoning_tiers`, whose import graph reaches ``batch``).
Never affects ranking.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from athenaeum import storage
from athenaeum._retry import with_retry
from athenaeum.config import DEFAULT_REASONING_T2_MODEL, resolve_model
from athenaeum.intake_decision import (
    CAPTURE_DROP,
    CAPTURE_KEEP,
    CAPTURE_UNSURE,
    Description,
    RuleLike,
    decide,
)
from athenaeum.models import ClassifiedEntity, EntityAction, parse_frontmatter
from athenaeum.prompt_safety import fence_untrusted
from athenaeum.provider import resolve_max_tokens, resolve_thinking, response_text
from athenaeum.relevance_policy import (
    CLASS_PREFIX,
    CONFIDENCE_HIGH,
    DROP_REASON_DISCARD,
    DROP_REASON_PREFIX,
    DROP_REASON_UNSURE,
    RelevancePolicy,
    declared_facts,
    normalize_category,
    policy_categories,
    policy_category_descriptions,
    raw_is_explicit_remember,
)
from athenaeum.storage import local

log = logging.getLogger(__name__)

_EXCERPT_CHARS = 500
_ESCALATE_MAX_TOKENS = 4096


def _load_escalate_system() -> str:
    return local.resource("athenaeum.prompts", "relevance_escalate_system.md").decode("utf-8")


#: System prompt of the reasoning-tier category call. Registered in
#: ``athenaeum.prompt_registry`` as ``relevance_classify.relevance_escalate_system``.
RELEVANCE_ESCALATE_SYSTEM = _load_escalate_system()


@dataclass(frozen=True)
class CategoryDrop:
    """One fact this module dropped. Duck-compatible with ``RelevanceDrop``.

    The entity loop and the batch transport read only ``reason`` and
    ``excerpt``, so a drop here becomes a drop-ledger row exactly like a slice-2
    drop. ``existing_uid`` lets the caller settle a person-hint decision.
    """

    reason: str
    excerpt: str
    name: str = ""
    existing_uid: str | None = None


@dataclass
class CategoryGateOutcome:
    """Result of :func:`gate_classified_entities`."""

    kept: list[ClassifiedEntity] = field(default_factory=list)
    drops: list[CategoryDrop] = field(default_factory=list)
    #: Entities sent to the reasoning tier (whatever it answered).
    escalated: int = 0
    #: Entities a ``never`` rule covered but the explicit-remember marker kept.
    overrides: int = 0


def _label(rule: RuleLike) -> str:
    return f"{rule.describe()} (rule {rule.number}, line {rule.line})"


def _excerpt(name: str, text: str) -> str:
    return f"{name}: {text}".strip()[:_EXCERPT_CHARS]


def build_escalation_request(
    entity: ClassifiedEntity,
    categories: list[str],
    config: dict[str, Any] | None = None,
    descriptions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Messages API kwargs for the reasoning-tier category call.

    The model resolves through the existing ``reasoning_t2`` knob (env
    ``ATHENAEUM_REASONING_T2_MODEL`` / yaml ``models.reasoning_t2``); no new
    knob exists. :func:`athenaeum.reasoning_tiers.get_t2_model` is not used
    because it warns that the knob is inert while T2 merge screening is off,
    which is not true of this caller.
    """
    described = descriptions or {}
    listing = "\n".join(
        f"- {c} - {described[c]}" if c in described else f"- {c}" for c in categories
    )
    user_msg = (
        "## Fact\n"
        + fence_untrusted(
            f"{entity.name}\n{entity.observations}", tag="user_document", max_chars=4000
        )
        + f"\n\n## Categories\n{listing}\n\n## Instructions\nReturn ONLY the JSON object."
    )
    return {
        "model": resolve_model(
            "reasoning_t2",
            "ATHENAEUM_REASONING_T2_MODEL",
            DEFAULT_REASONING_T2_MODEL,
            config,
        ),
        "max_tokens": resolve_max_tokens(
            "reasoning_t2",
            "ATHENAEUM_REASONING_T2_MAX_TOKENS",
            _ESCALATE_MAX_TOKENS,
            config,
        ),
        "thinking": resolve_thinking(
            "reasoning_t2", "ATHENAEUM_REASONING_T2_THINKING", "adaptive", config
        ),
        "system": RELEVANCE_ESCALATE_SYSTEM,
        "messages": [{"role": "user", "content": user_msg}],
    }


def parse_escalation_response(text: str, categories: list[str]) -> tuple[str | None, bool]:
    """``(category, sure)`` from the reasoning tier's answer.

    Anything unparseable, a category outside *categories*, or a confidence
    other than ``high`` is *unsure* (``sure`` False) -- the caller then fails
    closed. ``(None, True)`` is a confident "none of the categories applies".
    """
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None, False
    try:
        obj = json.loads(match.group())
    except ValueError:
        return None, False
    if not isinstance(obj, dict):
        return None, False
    conf = obj.get("confidence")
    sure = isinstance(conf, str) and conf.strip().lower() == CONFIDENCE_HIGH
    cat = obj.get("category")
    if cat is None:
        return None, sure
    if isinstance(cat, str) and normalize_category(cat) in categories:
        return normalize_category(cat), sure
    return None, False


def escalate_category(
    entity: ClassifiedEntity,
    categories: list[str],
    *,
    client: Any,
    usage: Any | None = None,
    config: dict[str, Any] | None = None,
    raw_ref: str = "",
    descriptions: Mapping[str, str] | None = None,
) -> tuple[str | None, bool]:
    """Ask the reasoning tier which category *entity* belongs to.

    Returns ``(category, sure)``; see :func:`parse_escalation_response`. A
    call that raises propagates (the raw is retried), it is never "unsure".
    """
    params = build_escalation_request(entity, categories, config, descriptions)
    response = with_retry(
        lambda: client.messages.create(**params),
        description=f"relevance_escalate {raw_ref}",
    )
    if usage is not None and hasattr(response, "usage"):
        from athenaeum.models import cache_usage_counts

        i, o, cc, cr = cache_usage_counts(response)
        usage.add(i, o, cc, cr, model=params["model"], knob="reasoning_t2")
    try:
        text = response_text(response)
    except ValueError:  # e.g. truncated before any text block
        return None, False
    return parse_escalation_response(text, categories)


def gate_classified_entities(
    classified: list[ClassifiedEntity],
    policy: RelevancePolicy | None,
    *,
    raw_ref: str,
    raw_content: str,
    jsonl: bool = False,
    client: Any,
    usage: Any | None = None,
    config: dict[str, Any] | None = None,
    discarded: Mapping[str, str] | None = None,
) -> CategoryGateOutcome:
    """Enforce ``never`` rules on classified entities (see the module docstring).

    ``None`` / empty policy returns every entity untouched (a deployment with
    no policy is byte-identical to before this gate existed). *discarded* maps
    a page type to the ``storage.routes`` rule (``to: []``) that discards it
    (athenaeum#3168): an entity of that type is dropped, reason naming the rule.
    """
    if (policy is None or not policy.rules) and not discarded:
        return CategoryGateOutcome(kept=list(classified))
    if policy is None:
        policy = RelevancePolicy()
    explicit = raw_is_explicit_remember(raw_content, jsonl=jsonl)
    categories = policy_categories(policy)
    descriptions = policy_category_descriptions(policy)
    out = CategoryGateOutcome()
    for c in classified:
        if c.category is not None and c.category.startswith(CLASS_PREFIX) and (
            c.category not in categories
        ):
            # A class no rule names is an unknown category, as an unknown tag
            # always was (parse reset it to None): never a silent keep.
            c = replace(c, category=None)
        # A person-hint item (athenaeum#2654) carries category + confidence like
        # any other, so it can be unsure and escalate; its subject is the
        # hinted page's uid (the owner's uid for an owner fact).
        decision = decide(
            Description(
                type=c.entity_type or None,
                tags=tuple(c.tags),
                subject=c.existing_uid,
                category=c.category,
                confidence=c.category_confidence,
                explicit=explicit,
                classified=True,
            ),
            policy,
            discarded=discarded,
        )
        if decision.discard_rule is not None:
            out.drops.append(
                CategoryDrop(
                    reason=f"{DROP_REASON_DISCARD}: {decision.discard_rule}",
                    excerpt="",
                    name="",
                    existing_uid=c.existing_uid,
                )
            )
            continue
        if decision.overridden is not None:
            log.info(
                "relevance-explicit-override ref=%s name=%r rule=%s",
                raw_ref,
                c.name,
                _label(decision.overridden),
            )
            out.overrides += 1
            out.kept.append(c)
            continue
        rule = decision.rule
        if decision.capture == CAPTURE_KEEP or rule is None:
            out.kept.append(c)
            continue
        prefix = DROP_REASON_PREFIX
        if decision.capture == CAPTURE_UNSURE:
            out.escalated += 1
            category, sure = escalate_category(
                c,
                categories,
                client=client,
                usage=usage,
                config=config,
                raw_ref=raw_ref,
                descriptions=descriptions,
            )
            if not sure:
                # Fail closed: the reasoning tier is unsure too. Dropped, not held.
                prefix = DROP_REASON_UNSURE
            else:
                resolved = replace(c, category=category, category_confidence=CONFIDENCE_HIGH)
                second = decide(
                    Description(
                        type=resolved.entity_type or None,
                        tags=tuple(resolved.tags),
                        subject=resolved.existing_uid,
                        category=category,
                        confidence=CONFIDENCE_HIGH,
                        classified=True,
                    ),
                    policy,
                )
                if second.capture != CAPTURE_DROP or second.rule is None:
                    out.kept.append(c)
                    continue
                rule = second.rule
        out.drops.append(
            CategoryDrop(
                reason=f"{prefix}: {_label(rule)}",
                excerpt=_excerpt(c.name, c.observations),
                name=c.name,
                existing_uid=c.existing_uid,
            )
        )
    return out


def gate_update_actions(
    actions: list[EntityAction],
    policy: RelevancePolicy | None,
    *,
    index: Any,
    raw_content: str,
    jsonl: bool = False,
    raw_ref: str = "",
    discarded: Mapping[str, str] | None = None,
) -> tuple[list[EntityAction], list[CategoryDrop]]:
    """Drop ``update`` actions whose TARGET page a ``never`` rule covers.

    Deterministic: the page's own frontmatter (type, tags, uid) is matched, so
    a covered fact is caught even when it reached the page by a Tier-1 name
    match and never carried a category. ``create`` actions pass through (the
    classify gate already judged them). Called by both transports ahead of
    Tier-3. *discarded* (athenaeum#3168) drops an update onto a page whose type a
    ``storage.routes`` rule discards, reason naming the rule.
    """
    if (policy is None or not policy.rules) and not discarded:
        return actions, []
    if policy is None:
        policy = RelevancePolicy()
    explicit = raw_is_explicit_remember(raw_content, jsonl=jsonl)
    kept: list[EntityAction] = []
    drops: list[CategoryDrop] = []
    for action in actions:
        decision = None
        if action.kind == "update" and action.existing_uid:
            path = index.get_by_uid(action.existing_uid)
            page = None if path is None else storage.read_file(path)
            if page is not None:
                meta, _ = parse_frontmatter(page.decode("utf-8"))
                type_, tags, uid = declared_facts({**meta, "uid": action.existing_uid})
                decision = decide(
                    Description(type_, tuple(tags), uid, explicit=explicit),
                    policy,
                    discarded=discarded,
                )
        if decision is not None and decision.discard_rule is not None:
            drops.append(
                CategoryDrop(
                    reason=f"{DROP_REASON_DISCARD}: {decision.discard_rule}",
                    excerpt="",
                    name=action.name,
                    existing_uid=action.existing_uid,
                )
            )
            continue
        if decision is None or decision.capture != CAPTURE_DROP:
            if decision is not None and decision.overridden is not None:
                log.info(
                    "relevance-explicit-override ref=%s update=%s rule=%s",
                    raw_ref,
                    action.existing_uid,
                    _label(decision.overridden),
                )
            kept.append(action)
            continue
        rule = decision.rule
        assert rule is not None
        drops.append(
            CategoryDrop(
                reason=f"{DROP_REASON_PREFIX}: {_label(rule)}",
                excerpt=_excerpt(action.name, action.observations),
                name=action.name,
                existing_uid=action.existing_uid,
            )
        )
    return kept, drops


# ---------------------------------------------------------------------------
# Auto-memory intake (athenaeum#3560)
# ---------------------------------------------------------------------------

#: Cache of per-note class decisions (state kind ``relevance_class_cache``, in the
#: cache directory). A note is asked about once per (content, class list): the
#: answer is reused until the note or the declared classes change.
CLASS_CACHE_NAME = "relevance_class_cache.json"
_CLASS_CACHE_MAX = 20000


def policy_class_categories(policy: RelevancePolicy | None) -> list[str]:
    """The ``class:<name>`` categories a ``never`` rule names, in file order."""
    if policy is None:
        return []
    named = {r.tag for r in policy.rules if r.verdict == "never" and r.tag}
    return [c for c in policy_categories(policy) if c.startswith(CLASS_PREFIX) and c in named]


def _class_cache_key(text: str, categories: list[str], descriptions: Mapping[str, str]) -> str:
    import hashlib

    h = hashlib.sha256()
    h.update(text.encode("utf-8", "replace"))
    for c in categories:
        h.update(b"\0" + c.encode() + b"\0" + descriptions.get(c, "").encode())
    return h.hexdigest()


def _class_cache_state(cache_dir: Any) -> Any:
    return local.state("relevance_class_cache", cache_dir=local.probe(cache_dir).resolved)


def _load_class_cache(cache_dir: Any) -> dict[str, Any]:
    try:
        found = _class_cache_state(cache_dir).get()
    except (OSError, ValueError, KeyError, local.LocalRefusal):
        return {}
    value = None if found is None else found.value
    return value if isinstance(value, dict) else {}


def gate_auto_memory_classes(
    files: list[Any],
    policy: RelevancePolicy | None,
    *,
    client: Any,
    usage: Any | None = None,
    config: dict[str, Any] | None = None,
    cache_dir: Any = None,
) -> tuple[list[Any], list[tuple[Any, Any]]]:
    """Partition auto-memory *files* into ``(kept, refused)`` on their content class.

    Closes the gap the content-class capture rule (athenaeum#3556) left on this
    intake path: an auto-memory note declares no class, and the post-classify
    gate never runs on it, so a ``never`` rule on a class could not see it.
    For each note that declares no ``class:`` of its own, the reasoning tier is
    asked which declared class (if any) the note belongs to, through the same
    :func:`escalate_category` call and prompt the entity path uses, and the
    note is then judged by the same :func:`decide`. A note a ``never`` rule
    covers is refused (never deleted: it belongs to the host tool). The refused
    entries are shaped like :func:`athenaeum.relevance_policy_file.filter_relevance_never`'s,
    so the caller ledgers them the same way.

    A no-op returning every file (and making no call) unless a ``never`` rule
    names a class, so a deployment without one behaves exactly as before. Also a
    no-op without a *client*. A note carrying the explicit-remember marker, or
    its own ``class:``, is skipped. An unsure answer keeps the note (this path
    judges whole files that were already accepted; the entity path's
    drop-on-unsure ruling is not extended to it). Answers are cached per
    (content, class list) under *cache_dir*, unsure ones too, so a note costs one
    call. A failing call propagates and the run is retried, never a drop.
    """
    categories = policy_class_categories(policy)
    if policy is None or not categories or client is None or not files:
        return list(files), []
    from athenaeum.relevance_policy import RelevanceDrop, RelevanceGateResult

    descriptions = policy_category_descriptions(policy)
    cache = _load_class_cache(cache_dir) if cache_dir else {}
    cache_dirty = False
    kept: list[Any] = []
    refused: list[tuple[Any, Any]] = []
    for am in files:
        try:
            data = storage.read_file(am.path)
            text = None if data is None else data.decode("utf-8")
        except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
            raise
        except (OSError, UnicodeDecodeError):
            text = None
        if text is None:
            kept.append(am)
            continue
        meta = parse_frontmatter(text)[0]
        if raw_is_explicit_remember(text) or (
            isinstance(meta.get("class"), str) and str(meta["class"]).strip()
        ):
            kept.append(am)
            continue
        key = _class_cache_key(text, categories, descriptions)
        entry = cache.get(key)
        if not isinstance(entry, dict):
            body = parse_frontmatter(text)[1]
            entity = ClassifiedEntity(
                name=str(meta.get("name") or getattr(am, "name", "") or am.path.stem),
                entity_type=str(meta.get("type") or ""),
                tags=[],
                access="",
                is_new=True,
                observations=body.strip(),
            )
            category, sure = escalate_category(
                entity,
                categories,
                client=client,
                usage=usage,
                config=config,
                raw_ref=str(am.path.name),
                descriptions=descriptions,
            )
            entry = {"category": category if sure else None, "sure": bool(sure)}
            if len(cache) < _CLASS_CACHE_MAX:
                cache[key] = entry
                cache_dirty = True
        category = entry.get("category") if entry.get("sure") else None
        if not isinstance(category, str):
            kept.append(am)
            continue
        # What the note declares itself (type, tags, uid), so a later `always`
        # rule on a tag or uid still overrides the class rule.
        declared_type, declared_tags, declared_subject = declared_facts(meta)
        decision = decide(
            Description(
                type=declared_type,
                tags=tuple(declared_tags),
                subject=declared_subject,
                category=category,
                confidence=CONFIDENCE_HIGH,
                explicit=False,
                classified=True,
            ),
            policy,
        )
        if decision.capture == CAPTURE_DROP and decision.rule is not None:
            drop = RelevanceDrop(decision.rule, 0, text.strip()[:_EXCERPT_CHARS])
            refused.append((am, RelevanceGateResult((drop,), "", 1, ())))
        else:
            kept.append(am)
    if cache_dirty and cache_dir:
        try:
            _class_cache_state(cache_dir).put(cache, expect=storage.ANY)
        except (OSError, local.LocalRefusal) as exc:
            log.warning("relevance class cache not written: %s", exc)
    return kept, refused
