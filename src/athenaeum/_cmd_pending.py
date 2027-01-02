# SPDX-License-Identifier: Apache-2.0
"""``athenaeum {ingest-answers,ingest-merges,reresolve-questions}`` —
pending-sidecar maintenance.

Three subcommands grouped here because each is an idempotent, scheduler-safe
maintenance pass over one of the pending-decision sidecars
(``wiki/_pending_questions.md`` / ``wiki/_pending_merges.md``): archiving
resolved blocks into raw intake or an archive file, and self-healing
proposal-less open questions. All three share the same CLI shape (load
config, optionally build an LLM client via the provider seam, acquire the
run lock, delegate to an L3/L4 function, print a one-line summary).

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` (or a small same-domain group module like this
one) and registers via ``add_<name>_subparser`` — this is where a NEW
subcommand goes, not inline in ``cli.py``'s ``main()``. This module may
import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry points, kept lazy/local to keep top-level import
cost down.
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TextIO

from athenaeum import storage
from athenaeum._cli_shared import _acquire_or_exit, _add_lock_args, _refuse_unusable_config
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.tombstone_sources import sources_are_settled, tombstoned_sources

if TYPE_CHECKING:
    from athenaeum.answer_ingest import IngestAnswersReport
    from athenaeum.answer_targets import Places
    from athenaeum.answers import PendingQuestion
    from athenaeum.decision_answers import ApplyReport
    from athenaeum.storage import RunLock

log = logging.getLogger(__name__)

def add_pending_subparsers(subparsers: argparse._SubParsersAction) -> None:
    """Register ``ingest-answers``, ``ingest-merges``, ``reresolve-questions``."""

    # ingest-answers command — convert resolved `[x]` blocks in
    # _pending_questions.md into raw intake files and archive the answered
    # blocks. Idempotent — safe to run from a scheduler.
    ingest_answers_parser = subparsers.add_parser(
        "ingest-answers",
        help="Ingest answered pending questions from _pending_questions.md. The summary ends "
        "with a Timing: line (total elapsed seconds); without --quiet, a progress line goes to "
        "stderr at least once a minute. Holds the run lock for the whole pass, so a run started "
        "meanwhile waits or exits 75. A pass with nothing to write takes time in proportion to "
        "the pending-questions file, plus one listing of the wiki (and one read of it when an "
        "answered correction names a page): seconds, or a few minutes on a very large wiki",
    )
    ingest_answers_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    # Issue athenaeum#1446: suppress per-malformed-block noise (both the
    # `[warn] ... malformed header` print and the paired `log.warning`
    # calls, plus the rewrite pass's "Preserving malformed block verbatim"
    # line) so a corpus with thousands of malformed blocks doesn't bury the
    # final summary line. Additive only — without the flag, output is
    # byte-for-byte unchanged (see `cmd_ingest_answers`).
    ingest_answers_parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        default=False,
        help="Suppress per-block malformed-block warnings; print only the final summary line(s).",
    )
    # Issue athenaeum#2076 (AC2): the per-code skipped-count breakdown names
    # only the error code, never the proposal — ``--verbose`` prints, for
    # every `fold_narrows_coordinate` / `fold_widen_impossible` skip, the
    # proposal id, dimension name, and the two values that could not be
    # widened. Additive only: without the flag, output is byte-for-byte
    # unchanged.
    ingest_answers_parser.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Print per-skip detail (proposal id, dimension, values) for fold_narrows_coordinate / "
        "fold_widen_impossible skips.",
    )
    _add_lock_args(ingest_answers_parser)
    ingest_answers_parser.set_defaults(func=cmd_ingest_answers)

    # ingest-merges command (issue athenaeum#299) — move resolved (`[x]`) blocks out
    # of `wiki/_pending_merges.md` into `_pending_merges_archive.md`, mirroring
    # ingest-answers for the questions sidecar. Idempotent — safe to run from
    # a scheduler.
    ingest_merges_parser = subparsers.add_parser(
        "ingest-merges",
        help="Archive resolved pending merges from wiki/_pending_merges.md",
    )
    ingest_merges_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    _add_lock_args(ingest_merges_parser)
    ingest_merges_parser.set_defaults(func=cmd_ingest_merges)

    # reresolve-questions command (issue athenaeum#188) — re-run the resolver on OPEN,
    # PROPOSAL-LESS pending questions so a prior cap-hit / offline escalation
    # self-heals. Budget-aware + idempotent; offline (no key) is a no-op.
    reresolve_parser = subparsers.add_parser(
        "reresolve-questions",
        help="Re-resolve open proposal-less pending questions (self-heal transient cap/offline "
        "escalations)",
    )
    reresolve_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge)",
    )
    _add_lock_args(reresolve_parser)
    reresolve_parser.set_defaults(func=cmd_reresolve_questions)


def _probe_target(path: Path) -> tuple[Path, bool]:
    """``(resolved path, exists)`` of a knowledge directory the operator named."""
    probed = storage.local.probe(Path(path).expanduser())
    return probed.resolved, probed.exists


def _read_page_text(path: Path) -> str:
    """The text of the page at *path*; ``FileNotFoundError`` when there is none."""
    raw = storage.dir_view(path.parent).pages.read(path.name)
    if raw is None:
        raise FileNotFoundError(str(path))
    return raw.decode("utf-8")


def _page_names_by_id(view: Any) -> dict[str, list[str]]:
    """``{page id: file names}`` of the wiki, the names in path order."""
    from athenaeum.verdicts import page_id_for_path

    names = sorted(
        (m.key.name for m in view.pages.list(hidden=True)),
        key=lambda n: Path(n).parts,
    )
    found: dict[str, list[str]] = {}
    for name in names:
        found.setdefault(page_id_for_path(Path(name)), []).append(name)
    return found


class _FoldPageLookup:
    """The page listing the fold and comparator questions of one pass share
    (athenaeum#4184, athenaeum#4164).

    One listing, taken at the first question, serves every page it holds. An id
    it holds under a file that is gone is looked for in a new listing. An id it
    does not hold is too, unless *trust_misses*: ``ingest-answers`` creates no
    wiki page once its questions start, and a page another process creates
    meanwhile is found by the next run, which tries a held answer again. One
    lookup serves one wiki.
    """

    def __init__(self, *, trust_misses: bool = False) -> None:
        self._names: dict[str, list[str]] | None = None
        self._trust_misses = trust_misses
        self._owners: dict[str, set[str]] | None = None

    def link_owners(
        self, build: Callable[[], dict[str, set[str]]]
    ) -> dict[str, set[str]]:
        """Which pages answer to each link, built once until :meth:`forget_owners`."""
        if self._owners is None:
            self._owners = build()
        return self._owners

    def forget_owners(self) -> None:
        self._owners = None

    def names_of(self, view: Any, page_id: str) -> list[str]:
        if self._names is not None:
            names = self._names.get(page_id)
            if names is None:
                if self._trust_misses:
                    return []
            elif all(view.pages.meta(name) is not None for name in names):
                return names
        self._names = _page_names_by_id(view)
        return self._names.get(page_id, [])

    def name_of(self, view: Any, page_id: str) -> str | None:
        names = self.names_of(view, page_id)
        return names[0] if names else None


class _FoldResult(tuple):
    """``(outcome, detail)``, plus whether a wiki page changed (athenaeum#4197)."""

    wrote: bool

    def __new__(cls, outcome: str, detail: str, *, wrote: bool) -> "_FoldResult":
        result = super().__new__(cls, (outcome, detail))
        result.wrote = wrote
        return result


def _resolve_fold_question(
    pq: "PendingQuestion",
    store: storage.StorageFacade | None = None,
    *,
    config: dict | None,
    location: str | None = None,
    pages: _FoldPageLookup | None = None,
    places: "Places | None" = None,
) -> tuple[str, str]:
    """Approve or reject one answered fold question (issue athenaeum#2518).

    Wired into :func:`athenaeum.answer_ingest.ingest_answers` as its
    ``fold_applier`` callback — a `duplicate`-verdict fold question (raised
    by :func:`athenaeum.verdict_effects._apply_duplicate` with
    ``raw_ref=f"comparator:{pair_key}"``, a ref that never resolves to a
    file) is handed to the normal merge machinery
    (:func:`athenaeum.pending_merges.write_pending_merge` +
    :func:`athenaeum.merge_resolution.resolve_merge`) instead of
    :func:`athenaeum.answer_ingest._writeback_source`, which could never apply it
    — issue athenaeum#1804's exact failure mode for this one block shape.

    Lives here, in this L5 CLI module, rather than in ``athenaeum.answers``
    itself: :mod:`athenaeum.pending_merges` already imports several names
    FROM ``athenaeum.answers`` at module load, so an ``answers ->
    pending_merges`` edge in the other direction would be a 2-node import
    cycle (``tests/test_import_graph_acyclic.py``'s ``ALLOWED_SCCS`` is
    empty — no new cycle is tolerated). ``_cmd_pending`` sits above both
    (L5) and already imports each independently in
    :func:`cmd_ingest_answers`, so it is the one place that can call both
    without inverting either module's documented layering.

    Returns ``(outcome, detail)``:

    - ``"folded"`` — the "approve" answer queued AND resolved the proposal
      in this one call, so the pages are folded in this same
      ``ingest-answers`` pass (never a second merge-queue question for the
      pair — the proposal is written and immediately approved here, both
      ``write_pending_merge`` and ``resolve_merge`` have already run by the
      time this returns).
    - ``"refused"`` — "approve", but one of the normal merge path's own
      safety checks refused (e.g. ``no_git_repo``, ``fold_target_missing``,
      ``fold_widen_impossible``, ``fold_narrows_coordinate``); nothing was
      folded. ``detail`` names the check's ``error_code``.
    - ``"rejected"`` — a well-formed "reject" answer. Routed through the
      SAME ``write_pending_merge``/``resolve_merge`` pair (decision
      ``"reject"``) so the pair gets the usual
      ``merge_rejected_with:`` declaration on the canonical page — the
      existing mechanism that stops the comparator from re-raising the
      identical pair on its next run. No page content changes.
    - ``"held"`` — this function cannot even attempt the fold: an
      unrecognized answer, a malformed pair key, a page that no longer
      exists in the store's wiki, the canonical page's `name:` frontmatter is
      missing/unusable, its filename does not identity-resolve to its own
      `name:`/`uid:` (issue athenaeum#748/#2082 drift guard), or
      ANOTHER live page also identity-resolves to the same target slug
      (:func:`athenaeum.pending_merges.find_fold_target_collisions` --
      the ambiguity guard `merges propose-fold` applies at proposal time,
      issue athenaeum#1635/#2118, reused here so this path cannot silently
      target the wrong page). A well-formed "approve"/"reject" against
      pages that are themselves well-formed and unambiguous never holds
      (issue athenaeum#2518 AC4) -- these are the pre-write_pending_merge
      preconditions, not that per-answer guarantee.

    Never raises — every failure path is converted to one of the four
    outcomes above.
    """
    from athenaeum.answer_ingest import parse_correction_answer
    from athenaeum.answers import answer_body
    from athenaeum.audit_on_touch import audit_on_touch
    from athenaeum.comparator_answers import moot_reason
    from athenaeum.merge_privacy import merge_texts
    from athenaeum.merge_resolution import resolve_merge
    from athenaeum.models import parse_frontmatter, slugify
    from athenaeum.pending_merges import (
        filename_slug_by_uid,
        find_fold_target_collisions,
        fold_key_for_canonical,
        identity_slug,
        merge_proposal_id,
        parse_pending_merges,
        write_pending_merge,
    )
    from athenaeum.prior_rulings import rejection_still_binds
    from athenaeum.triage_settled import HELD_MESSAGE, held_by
    from athenaeum.undone_folds import (
        UNDONE_BEFORE_MESSAGE,
        page_ref,
        undone_between,
        undone_between_pages,
    )
    from athenaeum.verdict_effects import fold_canonical_id

    def _retire_refused_fold_proposal(
        merges_path: Path,
        merge_id: str,
        *,
        store: storage.StorageFacade,
        location: str | None,
        reason: str,
    ) -> None:
        """Move *merge_id*'s still-OPEN block straight to the merges
        archive after a safety-check refusal (issue athenaeum#2518 review
        finding).

        Reuses :func:`athenaeum.pending_merges.archive_stale_merge_block`
        verbatim -- the SAME archive-and-stamp mechanics ``resolve_merge``
        itself already applies for its one permanent refusal
        (``fold_source_already_tombstoned``) -- rather than inventing a
        second way to retire a block. No-ops (never raises) when the block
        is already resolved or already gone: that covers
        ``fold_source_already_tombstoned`` itself, which
        ``resolve_merge`` has ALREADY archived by the time it returns
        ``ok=False``, so calling this unconditionally on every refusal
        is safe.
        """
        from athenaeum.pending_merges import (
            archive_stale_merge_block,
            parse_merge_block,
            split_merge_blocks,
        )

        raw_merges = storage.dir_view(merges_path.parent).files.read(merges_path.name)
        if raw_merges is None:
            return
        text = raw_merges.decode("utf-8")
        blocks = split_merge_blocks(text)
        target_block: str | None = None
        remaining: list[str] = []
        for block_text in blocks:
            pm = parse_merge_block(block_text)
            if pm is not None and pm.id == merge_id and not pm.resolved:
                target_block = block_text
                continue
            remaining.append(block_text)
        if target_block is None:
            return
        archive_stale_merge_block(
            merges_path,
            target_block,
            store=store,
            location=location,
            remaining_blocks=remaining,
            reason=f"fold question refused: {reason}",
        )

    # This function never raises (athenaeum#3919): no store, or a *location* the store
    # does not have, is a "held".
    try:
        if store is None:
            raise TypeError("no store was given")
        wiki_dir = store.directory("wiki", location=location)
        res = storage.Resolved(store, location)
    except Exception as exc:  # converted to the "held" outcome
        log.exception("fold question %s: unusable store argument", pq.id)
        return "held", f"unexpected error resolving fold question: {exc}"

    # athenaeum#4197: the versions of the pair's pages before the merge path
    # ran, which is the only step here that writes a page.
    pair_names: list[str] = []
    before: list[str | None] = []

    def _versions() -> list[str | None]:
        pages_view = storage.dir_view(wiki_dir).pages
        found = [pages_view.meta(name) for name in pair_names]
        return [None if meta is None else meta.version for meta in found]

    def _attempt() -> tuple[str, str]:
        # "approve"/"accept"/"yes"/... -> "ratify"; "reject"/"decline"/... ->
        # "reject"; anything else (including empty) -> None. Same closed
        # ratify/reject grammar _apply_field_correction already uses — reused
        # verbatim rather than re-deriving a second vocabulary.
        pair_key = pq.source.removeprefix("comparator:").strip()
        ids = pair_key.split("+", 1)
        if len(ids) != 2 or not all(ids):
            return "held", f"malformed fold pair key: {pq.source!r}"
        id_a, id_b = ids

        lookup = pages or _FoldPageLookup()
        listing = storage.dir_view(wiki_dir)
        names = [lookup.name_of(listing, i) for i in (id_a, id_b)]
        path_a, path_b = (None if n is None else wiki_dir / n for n in names)
        # athenaeum#4242: with a page gone there is nothing to fold, whatever
        # the answer says.
        settled = _nothing_to_fold(
            lookup, listing, (id_a, id_b), (path_a, path_b), block=pq.raw_block, places=places
        )
        if settled:
            return settled
        if why := moot_reason(answer_body(pq)):
            return "closed", f"answered moot: {why}"
        answer_token = parse_correction_answer(pq)
        if answer_token is None:
            return "reword", (
                'answer is not a recognized approve/reject token; answer "approve" or "reject"'
            )
        if path_a is None or path_b is None:
            missing = id_a if path_a is None else id_b
            return "held", f"fold page {missing!r} not found under {wiki_dir}"

        refs = [
            page_ref(path.stem, parse_frontmatter(_read_page_text(path))[0])
            for path in (path_a, path_b)
        ]
        if any(merge not in pq.description for merge in undone_between(wiki_dir, refs)):
            # athenaeum#4462: the undo opened the pair again, under a question of its own.
            return "closed", "asked before a merge of these pages was undone; not applied"

        pair_paths = [str(path_a), str(path_b)]
        if sources_are_settled(pair_paths):
            # athenaeum#4154: neither answer writes anything for such a pair.
            return "refused", "this pair is already folded or retired; nothing to fold"
        if answer_token == "ratify" and tombstoned_sources(pair_paths):
            return "held", (
                "approve refused while a page of this pair is retired; restore it "
                "with `athenaeum retire --restore`, or answer reject"
            )

        canonical_id = fold_canonical_id(pq.description) or id_a
        canonical_path, other_path = (
            (path_a, path_b) if canonical_id == id_a else (path_b, path_a)
        )

        canonical_meta, _ = parse_frontmatter(_read_page_text(canonical_path))
        name = canonical_meta.get("name") if isinstance(canonical_meta, dict) else None
        if not name or not str(name).strip():
            return "held", f"canonical page {canonical_path} has no usable name: frontmatter"
        merge_target_name = str(name)
        # Issue athenaeum#748/#2082 drift guard, same identity check `merges
        # propose-fold` applies at proposal time: the canonical's own filename
        # must identity-resolve to its `name:`/`uid:` or `write_pending_merge`
        # would derive the wrong write_kind.
        if identity_slug(canonical_path, canonical_meta) != slugify(merge_target_name):
            drift_slug = filename_slug_by_uid(canonical_path, canonical_meta)
            if drift_slug is None:
                return "held", (
                    f"canonical page {canonical_path.name} identity does not "
                    "resolve to its own name/uid frontmatter; refusing to guess "
                    "the fold target"
                )
            merge_target_name = drift_slug

        # Issue athenaeum#2518 review finding (HIGH): the ambiguity guard
        # `merges propose-fold` applies at proposal time (`_cmd_merges.py` --
        # refuse if ANOTHER live page also identity-resolves to this target
        # slug, rather than let `resolve_target_page`/`resolve_merge` silently
        # take an arbitrary first candidate) lives in that CLI caller, not
        # inside `write_pending_merge`/`resolve_merge` themselves -- so this
        # path skipped it entirely until this guard was added. Reusing
        # `find_fold_target_collisions` (factored out of `_cmd_propose_fold`
        # for exactly this reuse) gets the IDENTICAL detection rather than a
        # second hand-rolled copy.
        collisions = find_fold_target_collisions(
            merge_target_name,
            res.store,
            canonical_path=canonical_path,
            other_paths=[other_path],
            location=res.location,
        )
        if collisions:
            return "held", (
                f"fold target {merge_target_name!r} is ambiguous: "
                f"{canonical_path.name} and {', '.join(collisions)} both resolve "
                "to it; refusing to guess which page is canonical"
            )
        # Issue athenaeum#4043: the other page is left out of the collision
        # set above, but if it shares the slug and sorts first, approve would
        # keep it and tombstone the canonical page. Key the fold on the
        # canonical page's filename stem, as `merges propose-fold` does.
        display_name: str | None = None
        key, shared = fold_key_for_canonical(
            merge_target_name,
            res.store,
            canonical_path=canonical_path,
            source_paths=[other_path],
            location=res.location,
        )
        if key is None:
            return "held", (
                f"fold target {merge_target_name!r} is ambiguous: "
                f"{canonical_path.name} and {', '.join(shared)} both resolve to it "
                f"and the filename stem {canonical_path.stem!r} does not identify "
                f"{canonical_path.name}; refusing to guess which page is canonical"
            )
        if key != merge_target_name:
            display_name = str(name)
            merge_target_name = key

        by_person = not (pq.answered_by_agent or pq.answerer_unknown)
        if answer_token == "ratify" and not by_person:
            # athenaeum#4361: before anything is queued, so that the question stays open.
            if held := held_by([canonical_path, other_path]):
                return "held", f"{HELD_MESSAGE} ({held})"
            if undone := undone_between_pages(wiki_dir, [canonical_path, other_path]):
                return "held", f"{UNDONE_BEFORE_MESSAGE} ({', '.join(undone)})"

        sources = [str(canonical_path), str(other_path)]
        merge_id, _undone = merge_proposal_id(wiki_dir, sources, merge_target_name)
        merges_path = wiki_dir / "_pending_merges.md"

        answerer = (
            f"agent:{pq.answered_by_agent}"
            if pq.answered_by_agent
            else "an unidentified answerer" if pq.answerer_unknown else "operator"
        )
        asked = f"Fold question {pq.id} (athenaeum#2518): "
        try:
            write_pending_merge(
                merges_path,
                audit=audit_on_touch,
                withhold=merge_texts,
                merge_target_name=merge_target_name,
                display_name=display_name,
                sources=sources,
                rationale=f'{asked}{answerer} answered "{answer_token}" via ingest-answers.',
                # The canonical page's current text, verbatim — a fold's value
                # is alias bookkeeping + source tombstoning, never a body
                # rewrite (same default `merges propose-fold` uses with no
                # --draft-file).
                draft_merged_body=_read_page_text(canonical_path),
                confidence=1.0,
                store=res.store,
                location=res.location,
                for_rejection=answer_token != "ratify",
            )
        except ValueError as exc:
            return "held", f"could not queue fold proposal: {exc}"

        decision: Literal["approve", "reject"] = (
            "approve" if answer_token == "ratify" else "reject"
        )
        pair_names[:] = [n for n in names if n is not None]
        before[:] = _versions()
        result = resolve_merge(
            merges_path,
            merge_id,
            decision,
            note=(
                f"{decision} via fold question {pq.id} (athenaeum#2518)"
                + (f", by agent:{pq.answered_by_agent}" if pq.answered_by_agent else "")
            ),
            store=res.store,
            location=res.location,
            by_person=by_person,
            auto_applied=decision == "approve" and not by_person,
            # Issue athenaeum#2546 review finding: consistent with every
            # other resolve_merge("approve") call site that has a config
            # in scope. Always exactly two pages here (canonical_path,
            # other_path), so the single-pair form applies.
            rejection_cooldown_lapsed=not rejection_still_binds(
                res.store,
                canonical_path.name,
                other_path.name,
                config=config,
                location=res.location,
            ),
        )
        if not result.get("ok"):
            error_code = result.get("error_code")
            if error_code == "already_resolved":
                # athenaeum#4462: this answer decided nothing. Both pages are live, so
                # nothing was folded either. The same rejection, given before, stands.
                blocks = [pm for pm in parse_pending_merges(merges_path) if pm.id == merge_id]
                earlier = {pm.decision for pm in blocks}
                if decision == "reject" and earlier == {"reject"}:
                    return "rejected", f"merge {merge_id} already resolved"
                if earlier == {"reject"} and all(pm.rationale.startswith(asked) for pm in blocks):
                    # This answer was held, and its own proposal was rejected since.
                    return "closed", f"merge {merge_id}, queued by this answer, was rejected"
                return "held", (
                    f"merge {merge_id} was decided before "
                    f"({', '.join(sorted(d or 'no decision' for d in earlier))}) and is not "
                    "archived yet, so this answer did nothing; it is tried again on the next run"
                )
            detail = f"{error_code}: {result.get('message')}"
            if error_code == "hold_not_recorded":
                return "held", detail  # athenaeum#4361: carried out once that is put right
            if error_code == "fold_drops_values" or (
                error_code == "fold_narrows_coordinate" and not by_person
            ):
                # athenaeum#4152: the proposal stays open so a person can
                # accept the loss or correct the draft, or approve a fold that
                # only a person may widen (athenaeum#4362).
                return "held", detail
            # Issue athenaeum#2518 review finding (MEDIUM): `resolve_merge`
            # refuses most safety checks (`no_git_repo`, `fold_target_missing`,
            # `fold_widen_impossible`, `fold_narrows_coordinate`, ...) by
            # returning BEFORE it ever rewrites `merges_path` -- the proposal
            # `write_pending_merge` just queued above is left sitting open
            # (unresolved) in `_pending_merges.md`. Left alone, that splits
            # state: the fold QUESTION this run archives as "refused" would
            # say the work is done while the queue still shows it pending, the
            # exact stray-queue-noise athenaeum#2518 exists to remove. Retire it
            # here with the refusal as its reason, mirroring the ONE existing
            # refusal `resolve_merge` already archives itself
            # (`fold_source_already_tombstoned`) -- `_retire_refused_fold_proposal`
            # no-ops if the block is already gone (that one case), so this is
            # safe to call unconditionally.
            _retire_refused_fold_proposal(
                merges_path, merge_id, store=res.store, location=res.location, reason=detail
            )
            return "refused", detail
        if decision == "reject":
            return "rejected", f"merge {merge_id} recorded; no pages changed"
        return "folded", f"folded into {canonical_path.name} (merge {merge_id})"

    def _wrote() -> bool:
        try:
            wrote = bool(pair_names) and _versions() != before
        except Exception:  # noqa: BLE001 - unknown is taken as written
            wrote = True
        # A fold changes which pages answer to a name.
        if wrote and pages is not None:
            pages.forget_owners()
        return wrote

    try:
        outcome, detail = _attempt()
        return _FoldResult(outcome, detail, wrote=_wrote())
    except Exception as exc:  # mirrors _writeback_source's own "never
        # raises" contract (issue athenaeum#2518 review finding,
        # MEDIUM): an unreadable/corrupt/vanished-mid-run page file (OSError,
        # UnicodeDecodeError) or any other surprise must not abort the REST
        # of this ingest-answers batch -- it is converted to the same
        # "held" outcome a recognized structural problem already gets.
        log.exception(
            "fold question %s: unexpected error resolving fold answer", pq.id
        )
        return _FoldResult(
            "held", f"unexpected error resolving fold question: {exc}", wrote=_wrote()
        )


#: Longest gap between two progress lines is this plus one poll.
_PROGRESS_INTERVAL_SECONDS = 45.0
_PROGRESS_POLL_SECONDS = 5.0


class _PassProgress:
    """Phase timing and a heartbeat line for ``ingest-answers`` (athenaeum#4184).

    The line comes from a thread, so a single slow step (an index build, a
    model call) does not silence it. It goes to stderr; stdout is unchanged.
    """

    def __init__(
        self,
        stream: TextIO,
        *,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        self._stream = stream
        self._clock = clock
        self._stopped = threading.Event()
        self._wait = wait or self._stopped.wait
        self._thread: threading.Thread | None = None
        self._started_at = self._last_line = clock()
        self._phases: list[tuple[str, float]] = []
        #: ``(done, total)`` blocks of the current phase, when it counts them.
        self.blocks: Callable[[], tuple[int, int]] | None = None

    def phase(self, name: str) -> None:
        self._phases.append((name, self._clock()))

    def tick(self) -> None:
        """Print one line when the last is older than the interval."""
        now = self._clock()
        if now - self._last_line < _PROGRESS_INTERVAL_SECONDS or not self._phases:
            return
        self._last_line = now
        line = f"ingest-answers: still working on {self._phases[-1][0]}"
        done, total = self.blocks() if self.blocks else (0, 0)
        if total:
            line += f", {done} of {total} block(s) done"
        line += f", {now - self._started_at:.0f}s elapsed"
        print(line, file=self._stream, flush=True)

    def _run(self) -> None:
        while not self._wait(_PROGRESS_POLL_SECONDS):
            self.tick()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(timeout=_PROGRESS_POLL_SECONDS)

    def timing_line(self) -> str:
        """How long each phase took, each ending where the next began."""
        now = self._clock()
        ends = [start for _, start in self._phases[1:]] + [now]
        parts = [f"{name} {end - start:.1f}s" for (name, start), end in zip(self._phases, ends)]
        parts.append(f"total {now - self._started_at:.1f}s")
        return "Timing: " + ", ".join(parts) + "."


def _build_answer_clients(cfg: Any, store: storage.StorageFacade) -> tuple[Any, Any]:
    """The ``resolve`` and ``classify`` clients an answer pass may call.

    ``None`` where a client cannot be built (the offline fallback). Raises
    :class:`~athenaeum.provider.ProviderConfigError` on a misconfiguration.
    """
    from athenaeum.provider import ProviderConfigError, build_llm_client
    from athenaeum.provider_gate import store_allowed_providers

    clients: list[Any] = []
    for knob in ("resolve", "classify"):
        client = None
        try:
            client = build_llm_client(
                cfg, aspect="compile", knob=knob, allowed_providers=store_allowed_providers(cfg)
            )
        except ProviderConfigError:
            raise  # never a silent switch to another backend (athenaeum#540)
        except Exception:  # noqa: BLE001 — no key: the offline fallback
            pass
        clients.append(client)
    return clients[0], clients[1]


def _nothing_to_fold(
    lookup: "_FoldPageLookup",
    listing: Any,
    ids: tuple[str, str],
    paths: tuple[Path | None, Path | None],
    *,
    block: str,
    places: "Places | None",
) -> tuple[str, str] | None:
    """What a pair with nothing left to fold does to its answer, else ``None``.

    A page folded into the other is proof enough. A page that is only not found
    closes the question after it has been seen missing twice (athenaeum#4242).
    """
    from athenaeum.answers import now_iso
    from athenaeum.models import parse_frontmatter, slugify, tombstone_target

    for index, path in enumerate(paths):
        if path is None:
            continue
        meta, _ = parse_frontmatter(_read_page_text(path))
        target = tombstone_target(meta) if isinstance(meta, dict) else None
        other = ids[1 - index]
        if target and slugify(target) == other:
            return "closed", f"nothing to fold: {ids[index]!r} was folded into {other!r}"
    for page_id, path in zip(ids, paths):
        if path is not None or lookup.names_of(listing, page_id) or places is None:
            continue
        what = f"the page {page_id!r}"
        gone, why = places.judge(
            block, what, partial(places.page_state, page_id), now_iso(), pages=True
        )
        if gone:
            return "closed", f"nothing to fold: {why}"
        return "held", why
    return None


def run_answer_pass(
    store: storage.StorageFacade,
    target: Path,
    cfg: Any,
    *,
    lock: "RunLock",
    clients: tuple[Any, Any],
    quiet: bool,
    progress: "_PassProgress | None" = None,
    should_stop: "Callable[[], bool] | None" = None,
    skip_blocks: frozenset[str] = frozenset(),
    should_stop_files: "Callable[[], bool] | None" = None,
    skip_files: frozenset[str] = frozenset(),
    cache_dir: Path | None = None,
    settled: "Mapping[str, str] | None" = None,
    hold_paid: bool = False,
) -> "tuple[ApplyReport, int, IngestAnswersReport]":
    """Apply decision-answer files, then answered questions, under *lock*.

    The one pass behind ``ingest-answers`` and ``ingest`` (athenaeum#4242).
    *should_stop* is asked before each answer file and block; those not reached
    stay as they are. *skip_blocks* are left for a later pass to retry. With
    *hold_paid* an answer that needs a model call is left as well, and *clients*
    must be ones that cannot make one.
    """
    from athenaeum.answer_ingest import IngestAnswersReport, ingest_answers
    from athenaeum.answer_targets import Places
    from athenaeum.answers import parsing_each_block_once
    from athenaeum.clock import now_iso
    from athenaeum.comparator_answers import apply_comparator_answer, direction_pages_as_asked
    from athenaeum.decision_answers import (
        answer_file_names,
        apply_decision_answers,
        holding_paid_calls,
    )
    from athenaeum.pass_memo import one_pass
    from athenaeum.pii_attribution import deciding_enforced_classes_once
    from athenaeum.triage_measure import save_before_settled

    anthropic_client, classify_client = clients
    pending_path = target / "wiki" / "_pending_questions.md"
    progress = progress or _PassProgress(sys.stderr)
    # athenaeum#4242: what is there is settled before this pass writes anything.
    places = Places(
        store, cfg, raw=target / "raw", wiki=target / "wiki", cache_dir=cache_dir
    )
    places.note_counts(now_iso())
    # athenaeum#4164, athenaeum#4242: the classes are read once, and each block parsed once.
    with deciding_enforced_classes_once(), parsing_each_block_once(), one_pass():
        progress.phase("decision answers")
        # athenaeum#908: decision-answer files first. A `question` answer only
        # flips the checkbox here; ingest_answers below completes it. The classify
        # client serves only a `coordinate` answer's scope judgement (athenaeum#2515),
        # and the lock lets a merge decision record a verdict entry (athenaeum#712).
        with holding_paid_calls() if hold_paid else nullcontext():
            decision_report = apply_decision_answers(
                store,
                config=cfg,
                lock=lock,
                client=classify_client,
                should_stop=should_stop_files or should_stop,
                skip=skip_files,
                settled=settled,
                before_settled=lambda: save_before_settled(store, config=cfg),
            )
        # athenaeum#1446: `--quiet` raises the level, and puts it back.
        # Reading a block and carrying it out log from one module each.
        answers_loggers = [
            logging.getLogger(name) for name in ("athenaeum.answers", "athenaeum.answer_ingest")
        ]
        prior_levels = [logger.level for logger in answers_loggers]
        if quiet:
            for logger in answers_loggers:
                logger.setLevel(logging.ERROR)
        report = IngestAnswersReport()  # athenaeum#1804
        progress.blocks = lambda: (report.blocks_done, report.blocks_total)
        progress.phase("answered questions")
        fold_pages = _FoldPageLookup(trust_misses=True)
        try:
            count = ingest_answers(
                pending_path,
                store,
                client=anthropic_client,
                config=cfg,
                quiet=quiet,
                report=report,
                should_stop=should_stop,
                places=places,
                skip_blocks=skip_blocks,
                hold_model_calls=hold_paid,
                # athenaeum#2518: the fold apply lives here, not in `answers`.
                fold_applier=lambda pq: _resolve_fold_question(
                    pq, store, config=cfg, pages=fold_pages, places=places
                ),
                # athenaeum#4158: the ledger append needs the lock held here.
                comparator_applier=lambda pq: apply_comparator_answer(
                    pq, store, pending_path=pending_path, lock=lock, pages=fold_pages
                ),
                on_names_changed=fold_pages.forget_owners,
                answer_files=lambda decision_id: answer_file_names(store, decision_id),
                comparator_stamper=lambda pq: direction_pages_as_asked(
                    pq, pending_path=pending_path, pages=fold_pages
                ),
            )
        finally:
            if quiet:
                for logger, prior_level in zip(answers_loggers, prior_levels, strict=True):
                    logger.setLevel(prior_level)
    return decision_report, count, report


def cmd_ingest_answers(args: argparse.Namespace) -> int:
    """Ingest answered blocks from `_pending_questions.md` as raw intake.

    See :func:`athenaeum.answer_ingest.ingest_answers` for the semantics.

    Issue athenaeum#908: BEFORE the legacy question-answer pass, this now also
    applies every pending decision-answer file under ``raw/answers/`` — the
    uniform intake path ``resolve_question`` / ``resolve_merge`` /
    ``review_audit_item`` defer to (see
    :func:`athenaeum.decision_answers.apply_decision_answers`). That step is
    purely mechanical for every decision type except ``coordinate`` (issue
    athenaeum#2515 adds one narrow scope-sameness model judgement there — see
    that function's docstring; ``classify_client`` below is what makes it
    possible rather than deterministically unavailable); for
    ``decision_type: question`` it only flips the block's checkbox, so the
    LEGACY ``ingest_answers`` pass immediately below it — unchanged — is
    what actually completes the write-back/archival for a question answered
    this way, in the SAME run-locked tick.

    Builds the LLM client via the provider seam (``build_llm_client``, athenaeum#330)
    and passes it to ``ingest_answers`` so free-text answers can use the
    LLM-backed proposer (issue athenaeum#210): a ``claude-cli`` subscription client, or
    an Anthropic SDK client when ``provider: api`` and ``ANTHROPIC_API_KEY`` is
    set. When the key is absent (api backend) or construction fails, the
    annotation fallback is used instead.

    Issue athenaeum#1446: ``--quiet``/``-q`` suppresses the per-malformed-block
    noise (``parse_block``'s ``[warn] ... malformed header`` print, plus the
    ``log.warning`` calls in ``parse_block`` and in ``ingest_answers``'s
    rewrite pass) so a corpus with thousands of malformed blocks doesn't bury
    the summary line. Deliberately NOT routed through ``configure_logging`` —
    that helper only distinguishes INFO/DEBUG (``verbose``), has no quiet
    level, and calling it here would also change the unflagged path's output
    format. Instead: the bare ``print`` calls are gated at the call site
    (threaded through as ``quiet=quiet``), and the ``log.warning`` records are
    suppressed by temporarily raising the ``athenaeum.answers`` and
    ``athenaeum.answer_ingest`` loggers to ``ERROR`` for the duration of the
    ``ingest_answers`` call, restored in a ``finally`` so this process-level
    side effect never leaks past this function.
    """
    from athenaeum.logconf import configure_logging
    from athenaeum.provider import ProviderConfigError
    from athenaeum.storage import facade_for, load_config

    target, target_exists = _probe_target(args.path)
    if not target_exists:
        print(f"Knowledge directory not found: {target}", file=sys.stderr)
        print(
            f"Run 'athenaeum init --path {args.path}' first, then retry.",
            file=sys.stderr,
        )
        return 1

    quiet = getattr(args, "quiet", False)  # issue athenaeum#1446
    verbose = getattr(args, "verbose", False)  # issue athenaeum#2076

    cfg = load_config(target)
    unusable = _refuse_unusable_config(cfg)
    if unusable is not None:
        return unusable

    # athenaeum#3305: a removed access setting still set refuses the command.
    from athenaeum.config_core import (
        format_removed_access_refusal,
        removed_access_settings,
    )

    removed_access = removed_access_settings(cfg)
    if removed_access:
        print(format_removed_access_refusal(removed_access), file=sys.stderr)
        return 1

    # athenaeum#3170: refuse undeclared vault data before writing anything.
    from athenaeum.vault_declaration import refuse_if_undeclared

    refused = refuse_if_undeclared(cfg, storage.facade_for(target))
    if refused is not None:
        return refused

    store = facade_for(target, cfg)  # athenaeum#3854: the answer writes run under the store

    # Issue athenaeum#210/#330: build the LLM client via the provider seam so free-text
    # answers trigger the LLM-backed source-edit proposer. Returns None for the
    # ``api`` backend with no ANTHROPIC_API_KEY (offline annotation fallback);
    # returns the subscription CLI client for ``claude-cli``. Fail gracefully
    # (None) on any construction error.
    # Issue athenaeum#786: routed via the ``resolve`` knob — this command's only LLM
    # call is ``resolutions.propose_freetext_source_edits`` (knob="resolve"), so
    # ``llm.providers.resolve`` / ``ATHENAEUM_RESOLVE_LLM_PROVIDER`` now let an
    # operator pin free-text answer ingestion to a different provider than the
    # global default. No ``llm.providers.resolve`` key resolves identically to
    # the pre-athenaeum#786 global-only call (AC6).
    try:
        anthropic_client, classify_client = _build_answer_clients(cfg, store)
    except ProviderConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    lock = _acquire_or_exit(store, args, cfg)  # issue athenaeum#309
    if isinstance(lock, int):
        return lock
    # athenaeum#4164: the log lines of a long pass say when they happened.
    configure_logging(level=logging.WARNING)
    progress = _PassProgress(sys.stderr)  # athenaeum#4184
    if not quiet:
        progress.start()
    try:
        decision_report, count, report = run_answer_pass(
            store,
            target,
            cfg,
            lock=lock,
            clients=(anthropic_client, classify_client),
            quiet=quiet,
            progress=progress,
        )
    except Exception as exc:  # noqa: BLE001 — surface a clean CLI error
        print(
            f"Fatal error ingesting answers ({type(exc).__name__}): {exc}",
            file=sys.stderr,
        )
        return 2
    finally:
        progress.stop()
        lock.release()
    timing = progress.timing_line()

    if decision_report.applied or decision_report.skipped:
        # Issue athenaeum#2069: the per-item ``error_code`` (``fold_narrows_coordinate``,
        # ``fold_widen_impossible``, ``already_resolved``, ...) is already on
        # every skipped outcome (`DecisionAnswerOutcome.error_code`) but was
        # only ever logged at INFO — invisible to anyone reading just this
        # summary line, so a guard refusal and every other skip reason looked
        # identical ("N skipped (see log)"). Break the count down by code
        # instead of asking the operator to go find the log.
        skipped_by_code: dict[str, int] = {}
        for outcome in decision_report.outcomes:
            if outcome.applied:
                continue
            code = outcome.error_code or "unknown"
            skipped_by_code[code] = skipped_by_code.get(code, 0) + 1
        breakdown = ", ".join(f"{code}: {n}" for code, n in sorted(skipped_by_code.items()))
        print(
            f"Applied {decision_report.applied} decision answer(s), "
            f"{decision_report.skipped} skipped"
            + (f" ({breakdown})" if breakdown else " (see log)")
            + "."
        )
        # Issue athenaeum#2076 (AC2): `--verbose` names the proposal, the
        # dimension, and the two values for each `fold_narrows_coordinate` /
        # `fold_widen_impossible` skip — the summary line above only ever
        # carries a per-code count. Additive only: without the flag this
        # block prints nothing, matching the pre-athenaeum#2076 output.
        if verbose:
            for outcome in decision_report.outcomes:
                if outcome.applied:
                    continue
                if outcome.error_code not in (
                    "fold_narrows_coordinate",
                    "fold_widen_impossible",
                ):
                    continue
                print(
                    f"  - {outcome.error_code}: proposal={outcome.decision_id} "
                    f"dimension={outcome.dimension_name!r} "
                    f"value_a={outcome.value_a!r} value_b={outcome.value_b!r}"
                )
    print(f"Ingested {count} answered question(s).")

    # Issue athenaeum#1804: a second summary line separating source files
    # written, held blocks (a write-back authorized but not yet possible),
    # and blocks archived with no write-back attempted, by class.
    # Issue athenaeum#1850: same line also reports ratified field-correction
    # applies/rejects — the "were not applied ... re-submit" sentence this
    # line used to append is gone; a field-correction answer now IS applied.
    no_writeback_total = sum(report.archived_no_writeback.values())
    no_writeback_parts = ", ".join(
        f"{cls}: {n}" for cls, n in sorted(report.archived_no_writeback.items())
    )
    summary = (
        f"Write-back: {report.files_written} source file(s) written, "
        f"{report.held} held, {no_writeback_total} archived without write-back"
    )
    if no_writeback_parts:
        summary += f" ({no_writeback_parts})"
    summary += (
        f", {report.corrections_applied} correction(s) applied, "
        f"{report.corrections_rejected} rejected"
    )
    # Issue athenaeum#2518: fold questions never pass through
    # `_writeback_source`/`archived_no_writeback` — their own counters.
    summary += (
        f", {report.folds_applied} fold(s) applied, "
        f"{report.folds_rejected} fold(s) rejected, "
        f"{report.folds_refused} fold(s) refused"
    )
    # Issue athenaeum#2705: classification_failed answers are applied by
    # re-ingesting their retained statement; an answer with nothing left to
    # apply is named here as unrecoverable, never silently held.
    summary += (
        f", {report.reingested} re-ingested, "
        f"{report.reingest_dismissed} dismissed, "
        f"{report.unrecoverable} unrecoverable."
    )
    print(summary)
    for note in report.notes:
        print(f"Note: {note}")
    if report.carried_over:  # athenaeum#4416
        print(
            f"{len(report.carried_over)} answer(s) carried over into intake without the "
            "note they were about:" + "".join(f"\n  - {line}" for line in report.carried_over)
        )
    # athenaeum#4242: answers closed unapplied are named, never silent.
    if report.closed:
        print(
            f"{len(report.closed)} answer(s) could not be applied and were closed:"
            + "".join(f"\n  - {reason}" for reason in report.closed)
        )
    # athenaeum#4158: printed only when there is something to say.
    if report.comparator_applied or report.coordinates_archived or report.could_not_apply:
        print(
            f"Rulings: {report.comparator_applied} comparator ruling(s) applied, "
            f"{report.coordinates_archived} coordinate block(s) archived, "
            f"{len(report.could_not_apply)} could not be applied"
            + "".join(f"\n  - applied {ruling}" for ruling in report.rulings_applied)
            + "".join(f"\n  - held {reason}" for reason in report.could_not_apply)
        )
    # athenaeum#3526: an answer that re-ingests an off-corpus recall is refused, and left
    # pending, while no off-corpus surface is configured. Said here, not only in the log.
    if report.erasure_refused:
        print(
            f"{report.erasure_refused} answer(s) refused and left pending: they re-ingest an "
            "off-corpus recall and no off-corpus surface is configured "
            "(set off_corpus.enabled and off_corpus.adapter)."
        )
    print(timing)
    # athenaeum#4361: a merge that could not be made for this reason must not look done.
    from athenaeum.triage_settled import damaged_ledger

    wrong = {o.message for o in decision_report.outcomes if o.error_code == "hold_not_recorded"}
    if damage := damaged_ledger(store):
        wrong = {damage.replace(" of _", f" of {target / 'wiki'}/_", 1)}
    for reason in sorted(wrong):
        print(f"error: {reason}", file=sys.stderr)
    return 1 if wrong else 0


def cmd_ingest_merges(args: argparse.Namespace) -> int:
    """Archive resolved blocks from `wiki/_pending_merges.md` (issue athenaeum#299).

    See :func:`athenaeum.pending_merges.ingest_resolved_merges` for the
    semantics. Mirrors :func:`cmd_ingest_answers`'s CLI shape.
    """
    from athenaeum.pending_merges import ingest_resolved_merges

    target, target_exists = _probe_target(args.path)
    if not target_exists:
        print(f"Knowledge directory not found: {target}", file=sys.stderr)
        print(
            f"Run 'athenaeum init --path {args.path}' first, then retry.",
            file=sys.stderr,
        )
        return 1

    merges_path = target / "wiki" / "_pending_merges.md"

    from athenaeum.storage import facade_for, load_config

    merges_config = load_config(target)
    unusable = _refuse_unusable_config(merges_config)
    if unusable is not None:
        return unusable
    # athenaeum#3855: the archive rewrites run under the store of the knowledge root.
    store = facade_for(target, merges_config)
    lock = _acquire_or_exit(store, args, merges_config)  # issue athenaeum#309
    if isinstance(lock, int):
        return lock
    try:
        count = ingest_resolved_merges(merges_path, store=store, config=merges_config)
    except Exception as exc:  # noqa: BLE001 — surface a clean CLI error
        print(
            f"Fatal error ingesting merges ({type(exc).__name__}): {exc}",
            file=sys.stderr,
        )
        return 2
    finally:
        lock.release()

    print(f"Archived {count} resolved merge(s).")
    return 0


def cmd_reresolve_questions(args: argparse.Namespace) -> int:
    """Re-resolve open, proposal-less pending questions (issue athenaeum#188).

    Mirrors :func:`cmd_ingest_answers`: loads config, builds the LLM client
    via the provider seam (``build_llm_client``, athenaeum#330 — a subscription
    ``claude-cli`` client or an Anthropic SDK client per ``llm.provider``;
    ``None`` when the api backend has no key, where offline is a no-op), and
    delegates to :func:`athenaeum.tiers.reresolve_open_questions`.
    """
    from athenaeum.decision_provider import (
        DecisionProviderConfigError,
        build_decision_client,
        preflight_decision_provider,
        resolve_decision_provider,
    )
    from athenaeum.provider import ProviderConfigError, build_llm_client
    from athenaeum.provider_gate import store_allowed_providers
    from athenaeum.storage import facade_for, load_config
    from athenaeum.tiers import reresolve_open_questions

    target, target_exists = _probe_target(args.path)
    if not target_exists:
        print(f"Knowledge directory not found: {target}", file=sys.stderr)
        return 1

    pending_path = target / "wiki" / "_pending_questions.md"
    cfg = load_config(target)
    unusable = _refuse_unusable_config(cfg)
    if unusable is not None:
        return unusable
    store = facade_for(target, cfg)  # athenaeum#3855: the question rewrites run under the store

    # Issue athenaeum#1997: resolve + preflight the Jev decision-provider knob
    # ONCE here (never per-contradiction inside propose_resolution) so a
    # missing JEV_API_KEY fails loudly at startup, mirroring the
    # build_llm_client/preflight_provider pattern immediately below. Default
    # (``llm.decision_providers.resolve`` unset) resolves to "none" and
    # ``decision_backend`` stays ``None`` — byte-identical to pre-athenaeum#1997.
    try:
        decision_provider_cfg = resolve_decision_provider(cfg, "resolve")
    except DecisionProviderConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    decision_preflight_err = preflight_decision_provider(decision_provider_cfg.provider)
    if decision_preflight_err:
        print(f"error: {decision_preflight_err}", file=sys.stderr)
        return 1
    try:
        decision_backend = build_decision_client(decision_provider_cfg, aspect="compile")
    except DecisionProviderConfigError as exc:
        # athenaeum#3478: e.g. a non-https JEV_BASE_URL; report, don't traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 1

    # Issue athenaeum#330: construct via the provider seam (api key -> SDK client;
    # claude-cli -> subscription CLI client; None when the api backend has no
    # key, preserving the offline no-op below).
    # Issue athenaeum#786: routed via the ``resolve`` knob — ``reresolve_open_questions``
    # only invokes ``resolutions.propose_resolution`` (knob="resolve"). Same
    # rationale as ``cmd_ingest_answers`` above; no ``llm.providers.resolve``
    # key resolves identically to the pre-athenaeum#786 global-only call (AC6).
    anthropic_client = None
    try:
        anthropic_client = build_llm_client(
            cfg, aspect="compile", knob="resolve", allowed_providers=store_allowed_providers(cfg)
        )
    except ProviderConfigError as exc:
        # Issue athenaeum#540 (M14): a provider MISCONFIGURATION (e.g. a typo in the
        # backend name) is raised loudly by build_llm_client precisely so it
        # never silently falls back to a different backend. Surface it and
        # exit nonzero rather than swallowing it into the offline fallback and
        # exiting 0 — the exact silent-backend-fallback provider.py forbids.
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 — a genuine construction error (e.g. no
        # API key for the api backend) is the intended offline fallback: leave
        # the client None and let the caller degrade. Only ProviderConfigError
        # (a misconfig) is fatal, handled above.
        pass

    lock = _acquire_or_exit(store, args, cfg)  # issue athenaeum#309
    if isinstance(lock, int):
        return lock
    try:
        count = reresolve_open_questions(
            pending_path,
            store=store,
            client=anthropic_client,
            config=cfg,
            decision_backend=decision_backend,
            decision_redact_outbound=decision_provider_cfg.redact_outbound,
        )
    except Exception as exc:  # noqa: BLE001 — surface a clean CLI error
        print(
            f"Fatal error re-resolving questions ({type(exc).__name__}): {exc}",
            file=sys.stderr,
        )
        return 2
    finally:
        lock.release()

    if anthropic_client is None and decision_backend is None:
        print("No ANTHROPIC_API_KEY; offline — left proposal-less questions as-is.")
    else:
        print(f"Re-resolved {count} proposal-less question(s).")
    return 0
