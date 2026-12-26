# SPDX-License-Identifier: Apache-2.0
"""The precedence token a claim is ranked by (access epic athenaeum#3282, athenaeum#3294).

:mod:`athenaeum.precedence` ranks a source by its type token (``user`` and
``witnessed`` at tier 1, ``claude`` at tier 6) and is a pure primitive: it never
reads policy. On a store with several principals a claim of ``user`` is only a
claim, so the caller asks this module which token to rank it by, and passes that
to the primitive.

Rules, by store kind and item:

* **Single-principal store** (no ``access:`` block, or a single-owner policy): the
  item's own token, unchanged, for labelled and legacy items alike.
* **Multi-principal store**:

  * an item whose engine-written label (:mod:`athenaeum.access.source`) names its
    asserter as ``self`` at authorship ``declared`` ranks as ``claude``;
  * a ``user`` or ``witnessed`` token on an item whose label carries authorship
    ``declared`` ranks as ``claude`` whatever the asserter kind (``self`` or
    ``agent-inference``): a remote caller's claim of ``user`` is only a claim.
    The same token at ``local-account`` (the command line, a hook, a hand edit or a
    scheduled routine, as the stamper labels them) is unchanged;
  * an unlabelled legacy item whose token is ``user`` or ``witnessed`` ranks as
    ``claude``, unless the policy's ``drops:`` gives unmapped files to the owner;
  * every other labelled item (a token other than ``user`` or ``witnessed`` whose
    asserter is not ``self`` at ``declared``, or any token at ``local-account``) is
    unchanged.

Callers apply this to the **incoming** claim only, and store the incoming claim's
write under the effective token (``claude:ada``, not ``user:ada``), so a remote claim
of ``user`` never becomes a tier-1 incumbent. A stored page value carries no label
(``field_sources`` holds the source only), so re-typing an incumbent would demote every
stored ``user`` value, an operator's own included, and let a remote claim newly
overwrite it. An incumbent keeps the rank its own source token gives it (athenaeum#3294,
operator ruling: incoming claims only). The cost: a value a remote caller wrote as
``user`` before this change keeps tier 1 until it is corrected locally. A rule here
can only demote: a token already ranked below ``claude`` keeps its rank.

The declared claim stays in the record (the batch envelope and the correction result
keep the source as declared): nothing here rewrites an already stored source.

Layering: L3 (access). Imports the policy and vocabularies of this package and the
L1 source parser.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from athenaeum.access.policy import Policy, PolicyError, load_policy
from athenaeum.access.vocab import AsserterKind, Authorship
from athenaeum.precedence import source_rank
from athenaeum.provenance import parse_source

__all__ = ["effective_source", "effective_source_token"]

#: The label key of a record, as written by :mod:`athenaeum.access.source`.
_LABEL_KEY = "athenaeum_source"
#: The token a demoted claim ranks as.
_DEMOTED = "claude"
#: The tier-1 tokens a legacy (unlabelled) item loses on a multi-principal store.
_TIER_ONE = frozenset({"user", "witnessed"})


def _is_single(store: Policy | Mapping[str, Any] | None) -> bool:
    """Whether *store* (a policy, a loaded config, or ``None``) has one principal.

    A policy that does not compile is not single-principal: the safe reading is the
    stricter one.
    """
    if isinstance(store, Policy):
        return store.is_single_owner
    try:
        return load_policy(store).is_single_owner
    except PolicyError:
        return False


def _owner_drops(store: Policy | Mapping[str, Any] | None) -> bool:
    """Whether *store*'s policy gives unmapped dropped files to the owner."""
    try:
        policy = store if isinstance(store, Policy) else load_policy(store)
    except PolicyError:
        return False
    return policy.drops_are_the_owners


def _token(source: Any) -> str | None:
    try:
        ref = parse_source(source)
    except ValueError:
        return None
    return ref.type if ref is not None else None


def _declared(label: Mapping[str, Any]) -> bool:
    asserter = label.get("asserter")
    return isinstance(asserter, Mapping) and asserter.get("authorship") == Authorship.DECLARED.value


def _self_declared(label: Mapping[str, Any]) -> bool:
    asserter = label.get("asserter")
    if not isinstance(asserter, Mapping):
        return False
    return (
        asserter.get("kind") == AsserterKind.SELF.value
        and asserter.get("authorship") == Authorship.DECLARED.value
    )


def effective_source_token(
    record: Mapping[str, Any], store: Policy | Mapping[str, Any] | None
) -> str | None:
    """The type token *record* ranks by in *store*, or ``None`` when it has no source.

    *record* carries the item's ``source`` (a ``<type>:<ref>`` scalar or a mapping)
    and, when the engine labelled it, its ``athenaeum_source`` label. *store* is the
    store's compiled :class:`~athenaeum.access.policy.Policy`, or the loaded config
    (``None`` for a single-user install).
    """
    token = _token(record.get("source"))
    if token is None or _is_single(store):
        return token
    label = record.get(_LABEL_KEY)
    if label is None and _owner_drops(store):
        # The policy says an unattributed local file is the owner's, so an item from
        # before there were labels keeps the rank it had.
        return token
    if isinstance(label, Mapping):
        if _self_declared(label) or (token in _TIER_ONE and _declared(label)):
            # Only ever a demotion: a token already below `claude` keeps its rank.
            return _DEMOTED if source_rank(f"{token}:x") < source_rank(f"{_DEMOTED}:x") else token
        return token
    return _DEMOTED if token in _TIER_ONE else token


def effective_source(record: Mapping[str, Any], store: Policy | Mapping[str, Any] | None) -> Any:
    """``record['source']`` re-typed to its effective token, ready for ``source_rank``.

    The source is returned as it is when its token is unchanged (or it has none),
    so a call site that passes this to the precedence primitive behaves exactly as
    before for every unaffected claim. A demoted source keeps its ref.
    """
    source = record.get("source")
    token = effective_source_token(record, store)
    original = _token(source)
    if token is None or token == original:
        return source
    ref = parse_source(source)
    assert ref is not None
    if isinstance(source, str):
        return f"{token}:{ref.ref}"
    return (
        {**source, "type": token}
        if isinstance(source, Mapping)
        else ref.model_copy(update={"type": token})
    )
