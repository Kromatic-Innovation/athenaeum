# SPDX-License-Identifier: Apache-2.0
"""Generic wiki-page retirement by explicit uid list (issue athenaeum#1625).

``athenaeum decay-sweep`` (:mod:`athenaeum.decay_sweep`) has exactly the
right archive mechanics — dry-run default, a two-commit provenance
snapshot then ``git rm``, a recall-index rebuild — but the wrong selector:
it only ever picks expired ``bucket: daily`` pages
(:func:`athenaeum.decay_sweep.discover_daily_bucket_pages`). This module is
the generic counterpart: an operator names pages explicitly, by uid, and
this module retires exactly those.

**Reuse, not copy.** The two-commit git-archive mechanics are the SAME
function :func:`athenaeum.decay_sweep.apply_sweep` calls —
:func:`athenaeum.decay_sweep.archive_via_two_commit_git_rm`, factored out
of that function's body by this issue specifically so both callers share
one implementation. This module adds two things decay-sweep's kill-list
archive does not need: withdrawing pending-merge proposals that reference
a retired page (:func:`athenaeum.pending_merges.withdraw_pending_merges_for_retired_pages`)
and rebuilding ``wiki/_index.md`` (:func:`athenaeum.librarian.rebuild_index`)
— both folded into the SAME commit as the ``git rm`` (via
``archive_via_two_commit_git_rm``'s ``after_remove`` hook) so the whole
retirement still lands in exactly two commits total: Commit A (provenance
snapshot) and Commit B (git rm + index rebuild + pending-merge withdrawal).

**Recovery is the undo area, then the medium.** Exactly like decay-sweep: every
retired page is copied into the shared undo area before it is removed (within the undo
window :func:`athenaeum.storage.restore_undo` brings it back); on a git store a retired
page's content also lives in Commit A's tree — ``git show
<sha>:<path>`` recovers it — and this module writes no second store, no
tombstone, no ledger of its own. The recovery command is documented in the
CLI ``--help`` text (:mod:`athenaeum._cmd_retire`), per this issue's Plan
step 7.

**Unknown/ambiguous uids abort before any commit.** :func:`resolve_uids`
is pure read-only frontmatter scanning — it runs to completion (collecting
every bad uid, not just the first) before :func:`apply_retirement` ever
touches git, so a caller can refuse the whole batch up front.

Layering: L4 domain/pipeline, same layer as :mod:`athenaeum.decay_sweep`,
:mod:`athenaeum.pending_merges`, and :mod:`athenaeum.librarian` — all three
are imported here directly (same-layer imports are allowed; see
``tests/test_layer_boundary.py``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.contact_record_fold import (
    REASON_PAGE_REMOVED,
    settle_removed_uid_records_after_removal,
)
from athenaeum.decay_sweep import _READ_ERRORS, _read_text, archive_via_two_commit_git_rm
from athenaeum.librarian import rebuild_index
from athenaeum.models import parse_frontmatter
from athenaeum.pending_merges import (
    WithdrawnMergeProposal,
    withdraw_pending_merges_for_retired_pages,
)
from athenaeum.storage import dir_view, local, refuse_read_only_write

log = logging.getLogger(__name__)


@dataclass
class RetireCandidate:
    """One uid resolved to exactly one wiki page.

    ``successor_uid`` (issue athenaeum#2217): the uid a merge target this
    retirement recorded, when it recorded one. No current constructor of
    this class actually populates it — ``resolve_uids`` below builds
    candidates from a bare uid list with no merge-target knowledge — so the
    no-successor branch of the contact-record settle is what runs today.
    The field exists so a caller that DOES know a merge target (a future
    retirement flow backed by a recorded merge) can thread one through
    without a second code path.
    """

    uid: str
    path: Path
    successor_uid: str | None = None
    #: Issue athenaeum#3151: ``False`` when the page's contact records sit on a
    #: surface the caller cannot read. The cascade is then skipped, so a
    #: retirement never writes to (or reveals) a store the caller cannot see.
    settle_contacts: bool = True


@dataclass
class UidResolutionError:
    """One uid that failed to resolve — either unknown or ambiguous."""

    uid: str
    reason: str  # "unknown" | "ambiguous"
    matches: list[Path] = field(default_factory=list)

    def __str__(self) -> str:
        if self.reason == "ambiguous":
            names = ", ".join(p.name for p in self.matches)
            return f"{self.uid}: ambiguous — matches {names}"
        return f"{self.uid}: unknown — no wiki page carries this uid"


@dataclass
class RetireReport:
    """Outcome of a retirement pass (dry-run or apply)."""

    kill: list[RetireCandidate] = field(default_factory=list)
    withdrawn_merges: list[WithdrawnMergeProposal] = field(default_factory=list)
    index_lines_removed: list[str] = field(default_factory=list)
    applied: bool = False
    committed: bool = False
    errors: list[str] = field(default_factory=list)


def resolve_uids(
    store: storage.StoreArg | None,
    uids: list[str],
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> tuple[list[RetireCandidate], list[UidResolutionError]]:
    """Resolve every uid in *uids* to exactly one wiki page.

    A shallow ``wiki/*.md`` scan (mirrors
    :func:`athenaeum.decay_sweep.discover_daily_bucket_pages`'s convention;
    the underscore-prefixed operational subtree is never a candidate),
    reading each page's frontmatter ``uid:`` directly rather than going
    through :class:`athenaeum.models.EntityIndex` — that index silently
    skips a page with no ``name:`` field (see its ``_load`` docstring),
    which would make an otherwise-real uid look "unknown" for no reason a
    retirement operator could see. Every uid is checked, even after an
    earlier one fails, so a caller can report every bad uid in one pass
    (issue athenaeum#1625 Plan step 2: "refuse unknown or ambiguous uids
    before touching anything").

    Returns ``(candidates, errors)``. *candidates* has exactly one entry
    per uid that resolved uniquely, in *uids* order (duplicates in *uids*
    collapse to one candidate). *errors* is empty iff every uid resolved.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    by_uid: dict[str, list[Path]] = {}
    view = dir_view(wiki_path)
    if view.present():
        for found in view.files.list("", recursive=False, pattern="*.md"):
            path = wiki_path / found.key.name
            if path.name.startswith("_"):
                continue
            try:
                text = _read_text(path)
            except _READ_ERRORS:
                continue
            meta, _body = parse_frontmatter(text)
            uid = meta.get("uid")
            if isinstance(uid, str) and uid:
                by_uid.setdefault(uid, []).append(path)

    candidates: list[RetireCandidate] = []
    errors: list[UidResolutionError] = []
    seen: set[str] = set()
    for uid in uids:
        if uid in seen:
            continue
        seen.add(uid)
        matches = by_uid.get(uid, [])
        if not matches:
            errors.append(UidResolutionError(uid, "unknown"))
        elif len(matches) > 1:
            errors.append(UidResolutionError(uid, "ambiguous", matches=matches))
        else:
            candidates.append(RetireCandidate(uid=uid, path=matches[0]))
    return candidates, errors


def find_policy_protected(
    store: storage.StoreArg | None,
    candidates: list[RetireCandidate],
    config: dict[str, Any] | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[tuple[RetireCandidate, Any]]:
    """Candidates an ``always`` relevance rule protects, with the rule (athenaeum#3152).

    Asks :func:`athenaeum.relevance_policy.protecting_rule` for each candidate's
    frontmatter. Empty when no policy file exists. Raises
    :class:`athenaeum.relevance_policy.RelevancePolicyError` on an invalid
    policy (fail closed: the caller refuses the run). *config* is accepted for
    signature symmetry with :func:`apply_retirement`; the policy is read from
    ``<knowledge_root>/wiki``.
    """
    from athenaeum.relevance_policy import load_relevance_policy, protecting_rule

    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    policy = load_relevance_policy(storage.legacy_path(res, "knowledge_root") / "wiki")
    if not policy.present:
        return []
    out: list[tuple[RetireCandidate, Any]] = []
    for cand in candidates:
        try:
            meta, _body = parse_frontmatter(_read_text(cand.path))
        except _READ_ERRORS:
            continue
        rule = protecting_rule(policy, meta)
        if rule is not None:
            out.append((cand, rule))
    return out


def describe_protection(cand: RetireCandidate, rule: Any) -> str:
    """``<uid>: protected by rule N (line L): <describe>``."""
    return f"{cand.uid}: protected by rule {rule.number} (line {rule.line}): {rule.describe()}"


def build_retire_report(
    store: storage.StoreArg | None,
    candidates: list[RetireCandidate],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> RetireReport:
    """Dry-run preview: the kill-list and the pending-merge proposals that
    reference each page — computed WITHOUT touching git or writing
    anything (issue athenaeum#1625 Plan step 3: "Dry run prints the
    kill-list, the pending merge proposals that reference each page, and
    the index lines that would be removed").

    Reuses :func:`athenaeum.pending_merges.withdraw_pending_merges_for_retired_pages`
    in its own dry-run mode (``apply=False``) rather than re-deriving the
    match logic, so the preview can never drift from what ``--apply``
    actually withdraws.
    """
    report = RetireReport(kill=list(candidates))
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    wiki_root = storage.legacy_path(res, "knowledge_root") / "wiki"
    retired_paths = [local.probe(c.path).resolved for c in candidates]
    merges_path = wiki_root / "_pending_merges.md"
    withdrawal = withdraw_pending_merges_for_retired_pages(
        merges_path, retired_paths, reason="(dry run preview)", apply=False
    )
    report.withdrawn_merges = withdrawal.withdrawn
    report.index_lines_removed = [c.path.name for c in candidates]
    return report


def apply_retirement(
    store: storage.StoreArg | None,
    candidates: list[RetireCandidate],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
    reason: str,
    config: dict[str, Any] | None = None,
    trailer: str | None = None,
    forced_protected: list[tuple[RetireCandidate, Any]] | None = None,
    cache_dir: Path | str | None = None,
) -> RetireReport:
    """Retire *candidates* via the shared two-commit git-archive mechanics.

    Commit A snapshots the current on-disk content of every retired page
    (:func:`athenaeum.decay_sweep.archive_via_two_commit_git_rm`'s
    ``snapshot_message``). Commit B removes them (``git rm``) AND, in the
    same commit, withdraws every pending-merge proposal referencing a
    retired page and rebuilds ``wiki/_index.md`` — both performed by the
    ``after_remove`` hook, which runs after the pages are gone from disk
    (so :func:`athenaeum.librarian.rebuild_index`'s directory scan
    naturally excludes them) and stages its own changes before Commit B
    runs, so the whole retirement still lands in exactly two commits.

    *trailer*, when given, is one extra line appended after a blank line to Commit
    B's message (the removal commit), for a caller that records which message
    caused the removal (``Athenaeum-Raise: <id> seq=<n> retract``, athenaeum#3003).
    *cache_dir* is the cache directory the undo area lives under (the default when
    ``None``). *forced_protected* (athenaeum#3152): the ``(candidate, rule)`` pairs of
    :func:`find_policy_protected` the operator overrode with ``--force-retire``. Each
    is named in Commit B's message and in the relevance-policy audit ledger.
    A knowledge root with no ``wiki/`` directory (a store's own root) has no
    ``wiki/_index.md`` to rebuild, so none is created.

    A no-op (``report.committed is False``, no errors) when *candidates*
    is empty. A store with no repository has no commits: the pages are removed once
    their undo copies exist — see :func:`athenaeum.decay_sweep.archive_via_two_commit_git_rm`.
    """
    report = RetireReport(kill=list(candidates))
    if not candidates:
        return report

    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    kroot = storage.legacy_path(res, "knowledge_root")
    wiki_root = kroot / "wiki"
    kr = local.probe(kroot).resolved
    pairs: list[tuple[RetireCandidate, str]] = []
    for cand in candidates:
        try:
            rel = str(local.probe(cand.path).resolved.relative_to(kr))
        except ValueError:
            report.errors.append(f"{cand.path.name}: outside knowledge_root - not retired")
            continue
        # Issue athenaeum#2621: a page on a read-only surface is never retired.
        refusal = refuse_read_only_write(cand.path, kroot, config, op="retire")
        if refusal is not None:
            report.errors.append(f"{cand.path.name}: {refusal}")
            continue
        pairs.append((cand, rel))
    if not pairs:
        return report
    rel_paths = [rel for _, rel in pairs]
    retired_paths = [local.probe(cand.path).resolved for cand, _ in pairs]
    merges_path = wiki_root / "_pending_merges.md"

    def _after_remove() -> tuple[list[str], str | None]:
        extra: list[str] = []

        try:
            withdrawal = withdraw_pending_merges_for_retired_pages(
                merges_path,
                retired_paths,
                reason=reason,
                apply=True,
            )
        except OSError as exc:
            return [], f"pending-merge withdrawal failed ({type(exc).__name__}): {exc}"
        report.withdrawn_merges = withdrawal.withdrawn
        if withdrawal.applied:
            extra.append(str(local.probe(merges_path).resolved.relative_to(kr)))
            archive_path = merges_path.parent / "_pending_merges_archive.md"
            archive_probe = local.probe(archive_path)
            if archive_probe.exists:
                extra.append(str(archive_probe.resolved.relative_to(kr)))

        if not local.probe(wiki_root).is_dir:
            report.index_lines_removed = [p.name for p in retired_paths]
            return extra, None

        # Rebuild the wiki index now the retired pages are gone from disk
        # (`git rm` above already removed them) — mirrors the rebuild
        # `_cmd_decay._rebuild_recall_index` triggers, but for the entity
        # index rather than the recall search index (that one is rebuilt
        # separately, outside git — see `_cmd_retire.py`).
        try:
            rebuild_index(wiki_root)
        except OSError as exc:
            # Abort before Commit B rather than propagating: an unhandled
            # raise here escapes `archive_via_two_commit_git_rm` with the
            # pages already removed and no archive commit written. The
            # error return is that helper's own documented abort path, the
            # same one the withdrawal failure above takes.
            return [], f"wiki index rebuild failed ({type(exc).__name__}): {exc}"
        report.index_lines_removed = [p.name for p in retired_paths]
        extra.append(str(local.probe(wiki_root / "_index.md").resolved.relative_to(kr)))
        return extra, None

    forced_note = ""
    if forced_protected:
        forced_note = "\n\nForced past relevance-policy protection (--force-retire):\n"
        forced_note += "".join(
            f"- {describe_protection(c, r)}\n" for c, r in forced_protected
        )
        for c, r in forced_protected:
            log.warning(
                "retire-pages: --force-retire overrides policy protection: %s",
                describe_protection(c, r),
            )

    archive_result = archive_via_two_commit_git_rm(
        kroot,
        rel_paths,
        snapshot_message=(
            f"chore(retire-pages): provenance snapshot before retiring "
            f"{len(rel_paths)} page(s) (athenaeum#1625)"
        ),
        archive_message=(
            f"chore(retire-pages): retire {len(rel_paths)} page(s): {reason} "
            f"(athenaeum#1625)"
            + forced_note
            + (f"\n\n{trailer}\n" if trailer else "")
        ),
        after_remove=_after_remove,
        config=config,
        cache_dir=cache_dir,
    )
    report.errors.extend(archive_result.errors)
    if archive_result.committed:
        report.applied = True
        report.committed = True
        log.info(
            "retire-pages: retired %d page(s); committed",
            len(rel_paths),
        )
        if forced_protected:
            from athenaeum.relevance_policy_edit import record_removal_override

            try:
                record_removal_override(
                    wiki_root, [(c.uid, r) for c, r in forced_protected], command="retire"
                )
            except OSError as exc:
                log.warning("retire-pages: override audit record not written: %s", exc)
        # Issue athenaeum#2217: a retired page's contact record used to stay
        # live on the excluded surface with nobody pointing at it. Settle
        # every retired candidate's uid now that its page is actually gone —
        # only `pairs` (the candidates included in the commit above), never
        # the full `candidates` list, which may hold ones filtered out
        # earlier (outside knowledge_root). The successor is whatever this
        # retirement recorded (see `RetireCandidate.successor_uid`'s
        # docstring for today's honest limit), `None` otherwise.
        for cand, _rel in pairs:
            if not cand.settle_contacts:
                continue
            settle_removed_uid_records_after_removal(
                kroot,
                cand.uid,
                successor_uid=cand.successor_uid,
                reason=REASON_PAGE_REMOVED,
                config=config,
            )
    return report
