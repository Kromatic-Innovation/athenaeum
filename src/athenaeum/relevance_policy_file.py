# SPDX-License-Identifier: Apache-2.0
"""The stored relevance policy file, and the stored files its rules cover.

:mod:`athenaeum.relevance_policy` holds the rules themselves: the grammar, the
matcher and the gate, all pure. This module reads ``wiki/_schema/relevance-policy.md``
out of a store and lists the pages and auto-memory files a policy matches
(athenaeum#3353).

Layering: tier 4, records.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from athenaeum import storage
from athenaeum.intake_decision import CAPTURE_DROP, Description, RuleLike, decide
from athenaeum.models import parse_frontmatter
from athenaeum.relevance_policy import (
    FALLBACK_TAGS,
    POLICY_FILENAME,
    RelevanceGateResult,
    RelevancePolicy,
    RelevancePolicyError,
    declared_facts,
    gate_raw_content,
    parse_relevance_policy,
    protecting_rule,
)
from athenaeum.schemas import KNOWN_TYPES
from athenaeum.storage import StorageFacade, local


def policy_vocabulary(
    store: StorageFacade, *, location: str | None = None
) -> tuple[set[str], set[str]]:
    """The ``(valid_types, valid_tags)`` a rule is validated against.

    Read from ``<wiki>/_schema/types.md`` / ``tags.md`` with the same
    fallbacks as :func:`load_relevance_policy`; exposed so a writer
    (:mod:`athenaeum.relevance_policy_edit`) validates against exactly the
    vocabulary the loader will.
    """
    from athenaeum.storage import load_schema_list

    schema_dir = store.directory("wiki", location=location) / "_schema"
    reader = store.content_reader()
    try:
        valid_types = set(load_schema_list(reader, schema_dir, "types.md") or KNOWN_TYPES)
        valid_tags = set(load_schema_list(reader, schema_dir, "tags.md") or FALLBACK_TAGS)
    except UnicodeDecodeError as exc:
        raise RelevancePolicyError(
            f"cannot validate {POLICY_FILENAME}: _schema/types.md or _schema/tags.md "
            "is not UTF-8 text; save it as UTF-8"
        ) from exc
    return valid_types, valid_tags


def load_relevance_policy(
    store: StorageFacade,
    valid_stores: "set[str] | frozenset[str] | None" = None,
    *,
    location: str | None = None,
    occupied_is_error: bool = False,
) -> RelevancePolicy:
    """Load ``<wiki>/_schema/relevance-policy.md``.

    *valid_stores* is passed through to :func:`parse_relevance_policy`.

    A missing file returns the empty policy (``present=False``) — a complete
    no-op. A present-but-invalid file raises :class:`RelevancePolicyError`.
    With *occupied_is_error*, so does something at the path that reads as absent
    (a folder): a search index build cannot know what it would have said.
    """
    wiki_path = store.directory("wiki", location=location)
    data = storage.dir_view(wiki_path).schema.read(POLICY_FILENAME)
    if data is None:
        if occupied_is_error:
            found = local.probe(wiki_path / "_schema" / POLICY_FILENAME)
            if found.exists or found.is_symlink:
                raise RelevancePolicyError(f"invalid {POLICY_FILENAME}: not a file")
        return RelevancePolicy()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RelevancePolicyError(
            f"invalid {POLICY_FILENAME}: not UTF-8 text (byte offset {exc.start}); "
            "save the file as UTF-8"
        ) from exc
    valid_types, valid_tags = policy_vocabulary(store, location=location)
    return parse_relevance_policy(text, valid_types, valid_tags, valid_stores)


def policy_hash_token(store: StorageFacade, *, location: str | None = None) -> str | None:
    """Run-summary token: 8-hex rules hash, ``invalid``, or ``None`` when no file.

    Never raises, except for a storage refusal. ``None`` keeps a deployment with no policy file
    byte-identical in its run summary.
    """
    try:
        store.directory("wiki", location=location)
    except (AttributeError, TypeError, ValueError):
        # An unusable store argument; this token never raises (athenaeum#3956).
        return None
    try:
        policy = load_relevance_policy(store, location=location)
    except RelevancePolicyError:
        return "invalid"
    except _REFUSALS:
        raise
    except OSError:
        return None
    return policy.canonical_hash()[:8] if policy.present else None


def filter_relevance_never(
    files: Iterable[Any],
    policy: RelevancePolicy | None,
) -> tuple[list[Any], list[tuple[Any, RelevanceGateResult]]]:
    """Partition auto-memory files into ``(kept, refused)`` (athenaeum#2644).

    A file is refused only when EVERY item it declares is covered by a
    ``never`` rule. Auto-memory files belong to the host tool, never to this
    pipeline, so a mixed file cannot be rewritten: it is kept whole. Nothing
    is ever deleted here. An unreadable file is kept (it could not be
    compiled either). A no-op returning every file when *policy* is empty.
    """
    if policy is None or not policy.rules:
        return list(files), []
    kept: list[Any] = []
    refused: list[tuple[Any, RelevanceGateResult]] = []
    for am in files:
        try:
            data = storage.read_file(am.path)
            text = None if data is None else data.decode("utf-8")
        except _REFUSALS:
            raise
        except (OSError, UnicodeDecodeError):
            text = None
        if text is None:
            kept.append(am)
            continue
        gate = gate_raw_content(policy, text)
        if gate.fully_dropped:
            refused.append((am, gate))
        else:
            kept.append(am)
    return kept, refused


@dataclass(frozen=True)
class NeverMatch:
    """One existing wiki page a ``never`` rule covers (athenaeum#2650)."""

    path: str
    rule: RuleLike
    type: str | None
    tags: tuple[str, ...]
    uid: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "rule": self.rule.number,
            "line": self.rule.line,
            "describe": self.rule.describe(),
            "type": self.type,
            "tags": list(self.tags),
            "uid": self.uid,
        }


_REFUSALS = (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError)


def _top_level_pages(
    store: StorageFacade, *, location: str | None = None
) -> list[tuple[str, str]]:
    """``(file name, text)`` of each top-level ``wiki/*.md`` page, sorted by name.

    The ``_``-prefixed queue, index and archive files are not pages, and a page that
    cannot be read or decoded is left out. A storage refusal propagates.
    """
    pages = storage.dir_view(store.directory("wiki", location=location)).pages
    found: list[tuple[str, str]] = []
    for meta in pages.list(hidden=True):
        name = meta.key.name
        if "/" in name:
            continue
        try:
            data = pages.read(name)
            text = None if data is None else data.decode("utf-8")
        except _REFUSALS:
            raise
        except (OSError, UnicodeDecodeError):
            continue
        if text is not None:
            found.append((name, text))
    return found


def report_never_matches(
    policy: RelevancePolicy,
    store: StorageFacade,
    *,
    location: str | None = None,
) -> list[NeverMatch]:
    """Existing wiki pages whose LAST matching rule is a ``never`` rule.

    Read-only: reads each top-level ``wiki/*.md`` page's frontmatter (the
    ``_``-prefixed queue, index and archive files are not pages) and matches
    its declared ``type`` / ``tags`` / ``uid`` exactly as the deterministic
    gate matches a raw's, via :func:`declared_facts` and
    :meth:`RelevancePolicy.match`. A page an ``always`` exception rescues is
    not listed. A ``never`` rule applies forward only, so this is the operator's
    list of what it would have covered; nothing is changed.
    """
    if not policy.rules:
        return []
    out: list[NeverMatch] = []
    for name, text in _top_level_pages(store, location=location):
        try:
            meta, _ = parse_frontmatter(text)
        except (OSError, UnicodeDecodeError):
            continue
        if not isinstance(meta, dict):
            continue  # a list/scalar frontmatter declares nothing to match
        type_, tags, uid = declared_facts(meta)
        decision = decide(Description(type_, tuple(tags), uid), policy)
        if decision.capture == CAPTURE_DROP and decision.rule is not None:
            out.append(NeverMatch(name, decision.rule, type_, tuple(tags), uid))
    return out


class AlwaysMatch(NeverMatch):
    """One existing wiki page an ``always`` rule protects from removal."""


def report_always_matches(
    policy: RelevancePolicy,
    store: StorageFacade,
    *,
    location: str | None = None,
) -> list[AlwaysMatch]:
    """Existing wiki pages :func:`protecting_rule` protects, one entry per page.

    The ``always`` counterpart of :func:`report_never_matches`: read-only, same
    page scan, so an operator sees how many live pages each ``always`` rule
    protects from retirement.
    """
    if not policy.rules:
        return []
    out: list[AlwaysMatch] = []
    for name, text in _top_level_pages(store, location=location):
        try:
            meta, _ = parse_frontmatter(text)
        except (OSError, UnicodeDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        rule = protecting_rule(policy, meta)
        if rule is not None:
            type_, tags, uid = declared_facts(meta)
            out.append(AlwaysMatch(name, rule, type_, tuple(tags), uid))
    return out
