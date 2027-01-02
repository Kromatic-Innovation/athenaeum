# SPDX-License-Identifier: Apache-2.0
"""Move-then-retire lifecycle for raw auto-memory (issue athenaeum#261, slice B of athenaeum#259).

L4 domain/pipeline.

Contract: decides, per merged cluster, whether its raw intake can be safely
deleted (moved into the wiki entry, then removed) or must be held pending
a human contradiction call — and performs that retire safely.
Factoring rule: this module owns RETIREMENT DECISIONS AND THE REMOVAL/COMMIT
MECHANICS only; it does not decide what goes IN the wiki entry (that is
``merge.py``'s synthesis) and does not itself run any comparison (that is
the comparator's job, upstream of this pass, recorded into the verdict
ledger) — it only reads merge.py's synthesis and the ledger's recorded
verdicts to pick move-vs-hold.

``raw/auto-memory/`` is an *expiring intake queue*, not a permanent source.
Per nightly run, once the C3 merge has compiled each cluster into a canonical
``wiki/auto-<topic>.md`` entry, this pass reads the comparator's verdict
ledger for that cluster's members (see :func:`_move_eligibility`) and
decides the fate of every cluster's raw intake:

- **non-contradictory** → the fact is *moved* into the wiki entry (with an
  origin-traced footnote and a ``retired: true`` marker) and the raw files are
  retired (copied to the undo area, then removed) so they no longer re-enter the
  nightly loop.
- **contradictory** → the raw files are *held* in the queue for human
  confirmation. They are NEVER deleted while a contradiction is pending.

Hard rules (see issue athenaeum#261):

- A delete must NEVER race a pending confirmation. A raw file is retired only
  when its cluster produced no contradiction AND its members resolved to live
  files that were merged into the wiki entry. If in doubt, keep it.
- Recovery is within the shared undo window, or through the storage medium
  after it. Every raw file is copied into the shared undo area
  (:func:`athenaeum.storage.put_undo`) before it is removed, on every storage
  medium; a file whose undo copy cannot be written is kept. Nothing here asks
  whether the store is git: a store with no history is retired like any other.
  A held raw file (athenaeum#3178) is copied to the undo area and removed, never
  refused and never committed.
- On a versioned store the provenance snapshot (commit A) still commits the
  screened raw intake before deletion, and the wiki updates + raw deletions then
  land TOGETHER in a single commit (commit B). That git history is the medium's
  own backup; it is no longer the gate.
- ``--dry-run`` computes the exact same plan, logs a structured report, and
  writes NOTHING (no wiki edits, no removal, no undo copy, no commit).
- Idempotent: a second run with no new intake finds no resolvable members for
  already-retired clusters → nothing to move → no commit.

Origin tracing reuses slice A's :func:`athenaeum.transcript_verify.verify_user_stated`
to upgrade a source from the honest ``inferred`` default to ``user-stated`` /
``external`` when the session transcript confirms it. The ultimate-source
invariant still holds: a footnote never cites the raw ``auto-memory/...``
filename.

Contradiction detection (issue athenaeum#1256). The C4 detector
(``athenaeum.contradictions.detect_contradictions``) is retired; this module
no longer reads a per-cluster detector verdict off ``entry.contradiction``.
Move-eligibility is decided by :func:`_move_eligibility`, which reads the
comparator's recorded verdicts straight from the verdict ledger
(``athenaeum.verdicts.get_verdict_status``) for every candidate pair among a
cluster's resolved members, instead of consuming an upstream contradiction
result. See athenaeum#1946 for the known, operator-accepted consequence: the
cluster-domain comparator lane has no live caller today, so every pair is
unledgered and every multi-member cluster holds until that lane is wired up.

Layering (L4 domain/pipeline). ``retire.py`` imports ``athenaeum.merge``
(``MergedWikiEntry``, ``render_merged_entry``, ``resolve_member_path``) at
module TOP level — a normal downward dependency. This module has NO deferred
imports of its own and, after issue athenaeum#545 dissolved the librarian-centered
named-8 coupling, ``retire.py`` is NOT part of any import SCC: it imports no
module that imports it back. ``librarian.py`` still function-locally imports
this module's ``run_retire_pass`` (``_run_retire_pass``), but that is a
one-way edge kept deferred for best-effort isolation, not cycle-breaking.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Container
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Callable

from athenaeum.answers import parse_pending_questions
from athenaeum.config import resolve_extra_intake_roots
from athenaeum.config_core import resolve_cache_dir
from athenaeum.decay_sweep import _READ_ERRORS, _read_text
from athenaeum.live_session_guard import is_live, resolve_owning_session_id
from athenaeum.memory_index import INDEX_FILENAME, rewrite_index
from athenaeum.merge import (
    MergedWikiEntry,
    note_compiled,
    render_merged_entry,
    resolve_member_path,
    settle_entry,
)
from athenaeum.models import DEFAULT_SOURCE_TYPE, parse_frontmatter
from athenaeum.page_text import member_sections
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.privacy_decide import UndecidedText
from athenaeum.queue_file import QueueUnreadable
from athenaeum.run_settings import (
    resolve_live_session_guard_enabled,
    resolve_live_session_guard_quiet_window_seconds,
)
from athenaeum.session_recovery import SessionRecoverer
from athenaeum.storage import (
    ConflictError,
    DirView,
    HeldPublicWrite,
    HistoryError,
    IntakeRoot,
    Repository,
    StorageFacade,
    Store,
    dir_view,
    facade_for,
    intake_root_containing,
    intake_root_leads_to,
    intake_roots_in_use,
    load_config,
    local,
    open_history_store,
    put_undo_for_path,
    repository,
    require_writable_paths,
    undo_operation,
)
from athenaeum.transcript_verify import default_projects_root, verify_user_stated
from athenaeum.verdicts import get_verdict_status, make_pair_key, page_id_for_path

log = logging.getLogger(__name__)

# Disposition labels for the per-file plan, surfaced in the dry-run report.
MOVE = "move"
HOLD = "hold"
SKIP = "skip"
# Issue athenaeum#1728: a distinct disposition from the ordinary contradiction/
# pending HOLD -- this file WOULD otherwise be move-eligible, but the
# live-session guard held it because the Claude Code session that owns its
# scope has not (yet, provably) closed. Kept distinct so a dry-run consumer
# can tell "blocked on a human contradiction call" from "blocked on session
# timing, retry next run" at a glance.
HOLD_LIVE_SESSION = "hold_live_session"

# Issue athenaeum#2497: recognizes the held-write-back stamp athenaeum.answer_ingest
# (issue athenaeum#1804) appends to an ANSWERED block whose write-back could not
# happen yet — ``**Write-back**: held — <refs> as of <ts>; ...``. Mirrors
# ``athenaeum.answers.WRITEBACK_STATUS_RE`` (same anchoring, same captured
# token) rather than importing it: that regex belongs to ``answers.py``,
# and this module's athenaeum#2497 file set excludes editing ``answers.py``.
# Duplicated so the detection reads the exact field the writer stamps, not a
# bare substring scan of the block.
_WRITE_BACK_STATE_RE = re.compile(
    r"^\s*\*\*Write-back\*\*:\s*(?P<state>\S+)", re.MULTILINE
)

# Issue athenaeum#2497: a line starting a new top-level sidecar record in both
# ``_pending_questions.md`` and ``_pending_merges.md`` — each block's header is
# a markdown level-2 heading (``## ...``). Used only to detect that some raw
# text is block-SHAPED content neither sanctioned parser accounted for (a
# block that failed to parse), never to split or re-parse a block's fields.
_BLOCK_HEADER_SIGNAL_RE = re.compile(r"^## ", re.MULTILINE)


@dataclass
class FileDisposition:
    """One raw file's planned fate in the move-then-retire pass."""

    path: str
    disposition: str  # MOVE | HOLD | SKIP
    cluster_id: str
    reason: str = ""


@dataclass
class RetireReport:
    """Structured outcome of one retire pass (used for the dry-run report)."""

    dry_run: bool = False
    committed: bool = False
    moved: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    wiki_updated: list[str] = field(default_factory=list)
    dispositions: list[FileDisposition] = field(default_factory=list)
    # Issue athenaeum#388: ``<scope>/<file>.md`` pointers dropped from each affected
    # scope's sibling ``MEMORY.md`` index because this pass retired the member.
    index_pruned: list[str] = field(default_factory=list)
    # Issue athenaeum#1728: members that WOULD have moved this pass but were held
    # by the live-session guard because their scope's owning Claude Code
    # session has not (yet, provably) closed. A subset of ``held`` -- kept
    # separately so the run summary / dry-run report can name this reason
    # explicitly (``N held: live session``) rather than folding it into the
    # undifferentiated contradiction/pending-confirmation count.
    held_live_session: list[str] = field(default_factory=list)


def _repository(store: StorageFacade) -> Repository:
    """The repository that holds the store's directory; :class:`HistoryError` when there is none."""
    knowledge_path = store.directory()
    repo = repository(knowledge_path)
    if repo is None:
        raise HistoryError(f"{knowledge_path} is not inside a git repository")
    return repo


def _commit_paths_if_staged(
    store: StorageFacade, rel_paths: list[str], message: str
) -> bool:
    """Stage ONLY ``rel_paths`` and commit iff that produces staged changes.

    Quine C2/nit3: the provenance snapshot must not ``git add -A`` — that
    sweeps unrelated working-tree edits and any prior staged deletion into a
    misleadingly-labelled "provenance" commit. We stage exactly the
    auto-memory raw intake paths being snapshotted and commit only if the
    add actually staged something (already-committed unchanged files stage
    nothing → no empty commit). Returns True when a commit was made.
    """
    if not rel_paths:
        return False
    # athenaeum#3178: a raw file neither screened nor processed is never staged;
    # the screened text of the rest is what the provenance snapshot commits
    # (``Repository.commit_paths`` leaves the held ones out).
    knowledge_path = store.directory()
    made = _repository(store).commit_paths(
        [knowledge_path / rel for rel in rel_paths], message
    )
    if made is None:
        return False
    log.info("retire: git commit: %s", message)
    return True


def _prune_empty_dirs(store: StorageFacade, rel_paths: list[str]) -> None:
    """Remove each directory the removal of *rel_paths* left empty, up to the store's root.

    ``git rm`` does this as it removes a file; a plain delete does not, so the history
    path does it by hand to leave the tree as ``git rm`` did.
    """
    root = store.directory()
    view = dir_view(root)
    for rel in rel_paths:
        parts = Path(rel).parent.parts
        for depth in range(len(parts), 0, -1):
            try:
                view.remove_empty_dir("/".join(parts[:depth]))
            except ConflictError:
                break  # not empty: it and everything above it stay


def _hold_after_page_conflict(
    report: RetireReport, entry: MergedWikiEntry, members: list[Path]
) -> None:
    """Re-classify *entry*'s moved members as held: its wiki page changed under the pass."""
    _hold_members(
        report, entry, members, "changed during the pass", page=f"wiki/{entry.filename}"
    )


def _hold_members(
    report: RetireReport,
    entry: MergedWikiEntry,
    members: list[Path],
    why: str,
    *,
    page: str | None = None,
) -> None:
    """*page* names the entry in the report. Without it the cluster does: a file name may
    have the value the entry is held for (athenaeum#4002)."""
    page = page or f"the page of cluster {entry.cluster_id}"
    held = {str(m) for m in members}
    report.moved = [m for m in report.moved if m not in held]
    report.held.extend(sorted(held))
    if entry.filename in report.wiki_updated:
        report.wiki_updated.remove(entry.filename)
    for disp in report.dispositions:
        if disp.path in held and disp.disposition == MOVE:
            disp.disposition = HOLD
            disp.reason = f"{page} {why} — held, retried next run"
    log.warning("retire: %s %s; held %d member(s)", page, why, len(held))


def _move_eligibility(
    entry: MergedWikiEntry, store: StorageFacade, members: list[Path]
) -> tuple[bool, str]:
    """Decide whether a cluster may be MOVED, and the HOLD reason if not.

    Issue athenaeum#1256: the C4 contradiction detector is retired, so
    ``entry.contradiction`` is no longer populated by the merge pass and is
    NOT consulted here. Eligibility is instead decided by reading the
    comparator's recorded verdicts straight from the verdict ledger
    (:func:`athenaeum.verdicts.get_verdict_status`) for every candidate pair
    among *members* — operator decision on athenaeum#1256 (2026-09-15),
    verbatim: "A cluster is eligible only when every pair has a current
    verdict and none is ``contradiction``. A missing row, a stale row,
    ``contradiction``, ``underdetermined``, Gate 2 unavailable, or a
    T1-screened-out pair all mean HOLD."

    **The vacuous-quantifier hazard this guards against.** "None of the
    pairs is ``contradiction``" is vacuously true both for a genuine
    singleton (zero candidate pairs) and for a cluster whose pairs were all
    T1-screened-out or never ledgered (zero verdicts, but NOT a singleton).
    Those two must not collapse onto the same code path: the "fewer than two
    members" vacuous-pass check below runs ONCE, before any pair is formed,
    and every pair this function DOES form is then required individually to
    carry a fresh, non-``contradiction``, non-``underdetermined`` verdict —
    this never filters down to "the pairs that happen to have a verdict"
    and folds ``all(...)`` over that (smaller) subset, which would let an
    all-unledgered multi-member cluster pass by accident.

    **This lane holds conservatively until comparator rows exist.** The
    cluster-domain comparator (:mod:`athenaeum.cluster_comparator`) has no
    live caller in the pipeline today (see its own module docstring,
    "Dark by design") — so in production every multi-member cluster will
    HOLD, loudly, with a reason naming the missing ledger row, until that
    lane is wired up. This is a known, operator-accepted state (issue
    athenaeum#1946), not a bug in this function.

    Args:
        entry: The cluster's :class:`MergedWikiEntry`.
        store: The wiki store (or wiki directory path): the SAME root the ledger is read from
            (``athenaeum.verdicts.get_verdict_status(wiki_root, ...)``) and
            that member ids are computed against
            (``athenaeum.verdicts.page_id_for_path(path, root=wiki_root)``)
            — this must be the identical value a comparator write path would
            pass as its own ``wiki_root=`` (see
            :func:`athenaeum.cluster_comparator.run_cluster_comparator`'s
            docstring), or pair keys silently fail to match and every pair
            reads as unledgered.
        members: This cluster's resolved member paths THIS run (the same
            list :func:`_resolve_members` already computed at the call
            site) — candidate pairs are formed over this set, not over
            ``entry.resolved_members``, so a member that failed to resolve
            this run is not treated as a phantom candidate.

    Returns:
        ``(True, "")`` when eligible, else ``(False, <loud reason>)``.
    """
    if len(members) < 2:
        # Genuinely zero candidate pairs (a true singleton, or fewer than
        # two members resolved this run) — vacuously eligible. This check
        # MUST run before any pair is formed; see the vacuous-quantifier
        # note above.
        return True, ""

    wiki_root = store.directory("wiki")
    for member_a, member_b in combinations(members, 2):
        id_a = page_id_for_path(member_a, root=wiki_root)
        id_b = page_id_for_path(member_b, root=wiki_root)
        pair_key = make_pair_key(id_a, id_b)
        status = get_verdict_status(store, pair_key)

        if not status["decided"]:
            # No ledger row at all. Indistinguishable, from this read alone,
            # among "never attempted", "Gate 2 unavailable", and
            # "T1-screened-out" (cluster_comparator.py's own docstring names
            # this exact ambiguity) — all three mean HOLD, so the reason is
            # named loudly rather than implying a detector verdict is
            # missing (there is no detector anymore, by design).
            return False, (
                f"no comparator verdict ledgered for pair {pair_key} — the "
                "cluster-domain comparator lane has no live caller yet "
                "(athenaeum#1946); holding conservatively until a verdict "
                "row exists for every pair in this cluster"
            )

        if not status["fresh"]:
            return False, (
                f"comparator verdict for pair {pair_key} is stale "
                f"({status['stale_reason'] or 'unspecified reason'}) — "
                "holding until re-compared"
            )

        verdict = status["verdict"]
        if verdict == "contradiction":
            return False, (
                f"comparator verdict for pair {pair_key} is contradiction — "
                "not safe to retire"
            )
        if verdict == "underdetermined":
            return False, (
                f"comparator verdict for pair {pair_key} is underdetermined "
                "— not safe to retire"
            )
        # verdict in {"duplicate", "distinct", "specialization"} — clean,
        # this pair clears the rule; keep checking the rest of the cluster.

    return True, ""


def _write_back_is_pending(raw_block: str) -> bool:
    """True while an answered block's write-back has not happened.

    :func:`athenaeum.answer_ingest.ingest_answers` archives a block it processes, so
    one still in ``_pending_questions.md`` with no ``**Write-back**:`` stamp has
    not been processed yet, and a ``held`` stamp means its source did not
    resolve. Either way the member it names is still needed (athenaeum#4044).
    Any other stamp (``waived``, ...) means nothing is left to write. Reads the
    exact field the writer stamps, not a bare ``"held" in raw_block`` check,
    which would also match the word in a free-text answer.
    """
    match = _WRITE_BACK_STATE_RE.search(raw_block)
    return match is None or match.group("state").lower() == "held"


def _unaccounted_sidecar_text(sidecar_path: Path, parsed_raw_blocks: list[str]) -> str:
    """Raw text in ``sidecar_path`` that no successfully-parsed block covers.

    Issue athenaeum#2497: both sanctioned parsers (``parse_pending_questions`` /
    ``parse_pending_merges``) silently DROP a block that fails to parse —
    a malformed header, a missing required field — from their returned
    list entirely, so that block's raw text (and any member it names) is
    invisible to :func:`_unresolved_pending_text` even though the block is
    still sitting in the file, genuinely unresolved, pending a human fix.
    This recovers that text WITHOUT re-implementing either parser: it reads
    the sidecar's raw text once, strips out every block the parser DID
    successfully turn into a record (``parsed_raw_blocks``), and checks
    whether what remains still looks like block content (a line starting
    ``## ``, the level-2 heading both sidecars use for every record). A
    remainder that looks like a stray block means something went unparsed;
    the ENTIRE remainder is returned so :func:`_member_referenced_in_pending`
    can substring-match a member against it, same as the old pre-athenaeum#2455
    reader did for the whole file — restoring the "if in doubt, keep it"
    floor for exactly the content the sanctioned parsers cannot see, without
    touching either parser.

    The condition is logged (not printed) so a malformed sidecar is visible
    to whoever runs the retire pass, rather than silently changing which
    members get held.

    Returns ``""`` for a missing/unreadable file or when nothing is left
    unaccounted for.
    """
    try:
        text = _read_text(sidecar_path)
    except OSError:
        return ""
    remainder = text
    for block in parsed_raw_blocks:
        remainder = remainder.replace(block, "", 1)
    if not _BLOCK_HEADER_SIGNAL_RE.search(remainder):
        return ""
    log.warning(
        "retire: %s has a block neither sanctioned parser could read "
        "(malformed header or missing required field) — holding any member "
        "it names conservatively until a human fixes it: %r",
        sidecar_path,
        remainder.strip()[:200],
    )
    return remainder


def _unresolved_pending_text(store: StorageFacade) -> str:
    """Concatenated raw-block text of pending-confirmation entries still IN FLIGHT.

    Quine S1: the retire decision must also respect prior-run human
    confirmations still genuinely in flight. Issue athenaeum#2455: this used to
    substring-match the ENTIRE raw text of both sidecars, so a member named
    anywhere in a long-RESOLVED block (a question someone already answered,
    a merge someone already approved/rejected) was held back from
    retirement forever. It now reads both sidecars through the sanctioned
    parsers — :func:`athenaeum.answers.parse_pending_questions` and
    :func:`athenaeum.pending_merges.parse_pending_merges` (AGENTS.md names
    these the only sanctioned readers of their respective files; this was
    the last hand-rolled reader) — and keeps only each entry still IN
    FLIGHT. A member referenced ONLY by a genuinely resolved block no
    longer appears in this text, so it no longer holds the member back
    (still conservative for anything genuinely open — "if in doubt, keep
    it"). "In flight" is, as of athenaeum#2497, broader than "unanswered":

    - Every UNANSWERED entry (``PendingQuestion.answered is False`` /
      ``PendingMerge.resolved is False``) — unchanged from athenaeum#2455.
    - An ANSWERED question whose write-back has not happened: not processed by
      ``ingest-answers`` yet, or HELD (see :func:`_write_back_is_pending`).
      Retiring the member it names would destroy the input the write-back
      still needs. A processed question has left the file.
    - Any sidecar block that failed to parse at all (see
      :func:`_unaccounted_sidecar_text`) — the old substring reader held
      every member named anywhere in the raw file, including inside a
      block too malformed for either sanctioned parser to read; the
      sanctioned-parser cutover otherwise UNHOLDS those members by
      omission, the opposite of this function's own "if in doubt, keep it"
      stance.

    Both parsers already return ``[]`` for a missing sidecar (their own
    ``.exists()`` guard), so a missing file still contributes nothing here.
    An unreadable-but-present file (``OSError`` from the parser's
    ``read_text``) is caught per-file so one broken sidecar can't also
    blank out the other's holds.
    """
    parts: list[str] = []
    wiki_root = store.directory("wiki")
    questions_path = wiki_root / "_pending_questions.md"
    try:
        pending_questions = parse_pending_questions(questions_path)
        parts.extend(
            pq.raw_block
            for pq in pending_questions
            if not pq.answered or _write_back_is_pending(pq.raw_block)
        )
        parts.append(
            _unaccounted_sidecar_text(
                questions_path, [pq.raw_block for pq in pending_questions]
            )
        )
    except QueueUnreadable:
        raise  # what it holds back is not known, so nothing may be retired
    except OSError:
        pass
    merges_path = wiki_root / "_pending_merges.md"
    try:
        pending_merges = parse_pending_merges(merges_path)
        parts.extend(pm.raw_block for pm in pending_merges if not pm.resolved)
        parts.append(
            _unaccounted_sidecar_text(
                merges_path, [pm.raw_block for pm in pending_merges]
            )
        )
    except QueueUnreadable:
        raise  # what it holds back is not known, so nothing may be retired
    except OSError:
        pass
    return "\n".join(parts)


def _member_referenced_in_pending(member: Path, pending_text: str) -> bool:
    """True when a member is referenced by an open (unresolved) pending entry.

    Matches both writer formats: the ``<scope>/<filename>`` ref used in
    ``_pending_questions.md`` ("Members involved: …" / "**Member paths**:")
    and the absolute path used in ``_pending_merges.md`` ("**Sources**:").
    ``pending_text`` is expected to already be filtered to unresolved
    entries only — see :func:`_unresolved_pending_text`.
    """
    if not pending_text:
        return False
    ref = f"{member.parent.name}/{member.name}"
    return ref in pending_text or str(member) in pending_text


def _member_landed(member: Path, body: str) -> bool:
    """True when a member's section is present in the synthesized body (Quine S2).

    ``synthesize_body`` drops a member whose paragraphs were all seen verbatim
    in an earlier member (or whose body is empty). If a member's fact did not
    land in the wiki entry, its raw must NOT be git rm'd. The section header is
    the deterministic ``## From `<scope>/<filename>` `` form.
    """
    header = f"## From `{member.parent.name}/{member.name}`"
    return any(s.startswith(header + "\n") for s in member_sections(body))


def _member_claim(am_path: Path, fallback: str) -> str:
    """Return the member file's body text (frontmatter stripped) for verification."""
    try:
        text = _read_text(am_path)
    except _READ_ERRORS:
        return fallback
    _, body = parse_frontmatter(text)
    body = body.strip()
    return body or fallback


def _source_index_map(entry: MergedWikiEntry) -> dict[tuple[str, object], int]:
    """Map ``(session, turn)`` → 1-based index into ``entry.sources``."""
    out: dict[tuple[str, object], int] = {}
    for i, src in enumerate(entry.sources, start=1):
        key = (str(src.get("session", "")), src.get("turn"))
        out.setdefault(key, i)
    return out


def _attach_inline_markers(
    entry: MergedWikiEntry, index_map: dict[tuple[str, object], int]
) -> str:
    """Append a per-fact ``[^src-N]`` marker to each member's body section.

    Slice A rendered the footnotes as a trailing appendix only; slice B wires
    the per-fact inline attachment the policy deferred. The section header
    format is the deterministic one produced by
    :func:`athenaeum.merge.synthesize_body`
    (``## From `<scope>/<filename>` ``), so the match is exact, not heuristic.
    Members whose section was dropped (empty / all-duplicate paragraphs) are
    skipped silently.
    """
    sections = member_sections(entry.body)
    for am in entry.resolved_members:
        key = (str(am.origin_session_id or ""), am.origin_turn)
        idx = index_map.get(key)
        if idx is None:
            continue
        header = f"## From `{am.origin_scope}/{am.path.name}`"
        marked = f"{header} [^src-{idx}]"
        # Replace only the header line (followed by a newline) once.
        for at, section in enumerate(sections):
            if section.startswith(header + "\n"):
                sections[at] = marked + section[len(header) :]
                break
    return "".join(sections)


# Issue athenaeum#262 (slice C of athenaeum#259): the contradiction rationales that represent a
# genuine RESOLVED verdict worth persisting on the moved fact's footnote. A
# plain clean move (``singleton`` / empty rationale) carries no verdict; only
# these settled outcomes do. ``confirmation-pass-cleared`` is the merge.py
# label for a detector over-fire that the Opus confirmation pass cleared as
# ``not_a_conflict`` — we persist the resolver's verdict, not the internal
# label.
_VERDICT_RATIONALES: dict[str, str] = {
    "confirmation-pass-cleared": "not_a_conflict",
    "not_a_conflict": "not_a_conflict",
    "declared-supersession": "declared-supersession",
    "declared-refinement": "declared-refinement",
    # Issue athenaeum#715: the honest, non-directional counterpart to
    # declared-refinement — a human rejected a merge proposal for this pair.
    "declared-merge-rejection": "declared-merge-rejection",
    # merge.py prunes a chunk to <2 members when every undeclared pair has been
    # removed (a declared refines/supersedes resolution lived in the text). The
    # surviving entry is move-eligible and genuinely settled, so its declared
    # resolution is persisted too (Quine #3a). The specific class (refinement
    # vs supersession) is not carried on this rationale, so it records the
    # generic "declared-resolution".
    "declared-pruned-to-singleton": "declared-resolution",
}


def _resolved_verdict(entry: MergedWikiEntry) -> str | None:
    """Return the persistable resolved verdict for a moved entry, or None.

    Issue athenaeum#262: when a contradiction was settled (the confirmation pass
    cleared a detector over-fire, or the members declared a
    supersession/refinement) the resulting verdict is recorded on the wiki
    fact's footnote so a future memory can reuse it instead of re-paying to
    re-adjudicate. A plain clean move (no contradiction, ``singleton``)
    returns None — there is no verdict to persist.
    """
    c = entry.contradiction
    if c is None:
        return None
    return _VERDICT_RATIONALES.get((c.rationale or "").strip())


def _enrich_entry(entry: MergedWikiEntry, projects_root: Path | None) -> None:
    """Upgrade footnote provenance via transcript verification + attach markers.

    For each resolved member we ask
    :func:`athenaeum.transcript_verify.verify_user_stated` whether the
    transcript confirms the claim. A verified result (``user-stated`` /
    ``external`` / ``document``) UPGRADES the matching source; we never
    downgrade an already-verified source back to ``inferred`` (append-only
    provenance). Then per-fact inline markers are attached and the entry is
    flagged ``retired``.

    Issue athenaeum#262 (slice C of athenaeum#259): every moved member also stamps the granular
    ``claim`` text (and a resolved ``verdict``, when one exists) onto its
    source so the wiki footnote becomes the diff target the contradiction
    engine compares future intake against — the retired raw atom is gone.
    Append-only: an existing ``claim`` / ``verdict`` is never overwritten.
    """
    index_map = _source_index_map(entry)
    by_key = {
        (str(src.get("session", "")), src.get("turn")): src for src in entry.sources
    }
    verdict = _resolved_verdict(entry)
    for am in entry.resolved_members:
        if am.origin_session_id is None:
            continue
        claim = _member_claim(am.path, am.description or am.name)
        src = by_key.get((str(am.origin_session_id), am.origin_turn))
        if src is not None:
            # Persist the granular diff target FIRST — independent of whether
            # transcript verification upgrades the provenance below.
            if claim and "claim" not in src:
                src["claim"] = claim
            if verdict and "verdict" not in src:
                src["verdict"] = verdict
        stype, sref = verify_user_stated(
            am.origin_scope,
            am.origin_session_id,
            am.origin_turn,
            claim=claim,
            projects_root=projects_root,
        )
        if stype == DEFAULT_SOURCE_TYPE:
            # Unverifiable / transcript rolled off — leave the source's
            # existing (possibly already-verified) provenance untouched.
            continue
        if src is None:
            continue
        src["source_type"] = stype
        if sref:
            src["source_ref"] = sref

    entry.body = _attach_inline_markers(entry, index_map)
    entry.retired = True


def _resolve_members(entry: MergedWikiEntry, indexed_roots: list[Path]) -> list[Path]:
    resolved: list[Path] = []
    for mp in entry.member_paths:
        hit = resolve_member_path(mp, indexed_roots)
        if hit is not None:
            resolved.append(hit)
    return resolved


def _plan_index_sweep(
    retiring: list[tuple[MergedWikiEntry, list[Path]]],
    *,
    require_absent: bool,
) -> dict[Path, tuple[str, list[str]]]:
    """Plan the ``MEMORY.md`` rewrite for each scope this pass is retiring (athenaeum#388).

    Returns ``{index_path: (new_text, dropped_targets)}`` for every affected
    scope whose sibling index actually loses a pointer. Only pointers to members
    THIS pass retired are swept (conservative — a pre-existing dangling pointer
    from an earlier run is left alone so a nightly retire commit stays scoped
    to its own deletions). Scopes with no index, an unreadable index, or
    nothing to drop are omitted.

    Fail-closed on ``require_absent`` (issue athenaeum#682). ``MEMORY.md`` is loaded into
    **every** Claude Code session and is written in place (a scope's raw index
    is hardlinked to the operator's live ``~/.claude/projects/<scope>/memory/
    MEMORY.md``), so dropping a pointer whose target still exists silently
    deletes a live memory. A name-only match (``retired_names.__contains__``)
    proves *intent to retire*, not *absence*: a member can be in the retired set
    while its file survives on disk (a hardlink git rm could not unlink, a member
    restored between passes, or a name that resolved to a still-present sibling).
    So on the real write path we require ``require_absent=True``: a pointer is
    dropped ONLY when its target was retired this pass **and** the sibling file
    is genuinely gone from disk. If the file is present — for any reason — the
    pointer is kept. A false negative (a truly dangling pointer survives one
    pass) is a harmless residual stale line, correctable by hand if it ever
    matters; a false positive silently removes a memory. Callers MUST pass
    ``require_absent=True``
    *after* the ``git rm`` so on-disk absence reflects the deletion. The dry-run
    reporter passes ``require_absent=False`` to *predict* what a real run would
    sweep (nothing is deleted on a dry run, so absence cannot yet be observed).
    """
    retired_by_scope: dict[Path, set[str]] = {}
    for _entry, members in retiring:
        for m in members:
            retired_by_scope.setdefault(m.parent, set()).add(m.name)

    plan: dict[Path, tuple[str, list[str]]] = {}
    for scope_dir, retired_names in retired_by_scope.items():
        planned = _plan_one_index(
            dir_view(scope_dir), retired_names, require_absent=require_absent
        )
        if planned is not None:
            new_text, dropped, _version = planned
            plan[scope_dir / INDEX_FILENAME] = (new_text, dropped)
    return plan


def _plan_one_index(
    scope: DirView, retired_names: set[str], *, require_absent: bool
) -> tuple[str, list[str], str | None] | None:
    """Plan one scope's ``MEMORY.md`` rewrite: ``(new_text, dropped, version_read)``.

    ``version_read`` is the index's storage version taken BEFORE its bytes were read, so
    a write guarded by ``expect=version_read`` is refused if anyone replaced or appended
    to the index in between (athenaeum#3255). ``None`` when nothing is to be rewritten.
    """
    scope_dir = scope.root
    index_path = scope_dir / INDEX_FILENAME
    if not local.probe(index_path).is_file:
        return None
    try:
        stat = scope.files.meta(INDEX_FILENAME)
        text = _read_text(index_path)
    except _READ_ERRORS:
        return None
    should_drop: Callable[[str], bool]
    if require_absent:
        # Fail closed (athenaeum#682): retired this pass AND now absent on disk.
        def should_drop(target: str) -> bool:
            return target in retired_names and not local.probe(scope_dir / target).exists
    else:
        should_drop = retired_names.__contains__
    new_text, dropped = rewrite_index(text, should_drop)
    if not dropped:
        return None
    return new_text, dropped, None if stat is None else stat.version


# Bounded re-plan attempts when a concurrent writer replaces a file between our read and write.
_REPLAN_ATTEMPTS = 5


def _sweep_one_index(scope: DirView, retired_names: set[str]) -> list[str] | None:
    """Rewrite one scope's index guarded by the version read; re-plan on a lost race.

    Returns the dropped targets (``None`` when there is nothing to drop). A
    :class:`ConflictError` (a concurrent append or edit between read and write) re-reads
    and re-plans against the fresh text, so the other writer's change is kept; after
    :data:`_REPLAN_ATTEMPTS` the conflict propagates rather than overwriting blind.
    """
    for _attempt in range(_REPLAN_ATTEMPTS):
        planned = _plan_one_index(scope, retired_names, require_absent=True)
        if planned is None:
            return None
        new_text, dropped, version = planned
        try:
            scope.files.put(INDEX_FILENAME, new_text.encode("utf-8"), expect=version)
        except ConflictError:
            continue
        return dropped
    raise ConflictError(f"{scope.root / INDEX_FILENAME} kept changing under the retire sweep")


def _repo_members(
    retiring: list[tuple[MergedWikiEntry, list[Path]]], outside: Container[Path]
) -> list[tuple[MergedWikiEntry, list[Path]]]:
    """*retiring* without the members that live in a declared intake root (not in the repo)."""
    return [(e, [m for m in ms if m not in outside]) for e, ms in retiring]


def _delete_in_intake_root(
    store: StorageFacade, root: IntakeRoot, name: str
) -> None:
    """Delete *name* from the declared intake root *root*, through the root's own directory.

    Operator ruling (athenaeum#3544): retire's delete is the one write a declared root
    allows. It is addressed to the directory at the root's real path, never to the
    symlink under ``raw/`` (the store's leaf-symlink rule stays whole), and only while
    that directory still is the one the root was pinned to. A link stored in the root is
    removed itself, never followed.
    """
    knowledge_path = store.directory()
    if not intake_root_leads_to(knowledge_path, root):
        raise HistoryError(
            f"refusing to retire {name!r}: {root.target} is no longer the directory "
            f"declared for {root.link}"
        )
    dir_view(local.probe(root.target).resolved).files.delete(name)


def _put_undo_copy(
    facade: StorageFacade,
    member: Path,
    cache_dir: Path,
) -> None:
    """Copy *member* into the shared undo area before it is removed (athenaeum#3618).

    The same on every storage medium, and for a held raw file too: the copy is read
    through the facade, which reads a held file, and goes to the cache directory, never
    into the store, so it is never staged or committed. Raises when the copy cannot be
    written; the caller then keeps the member.
    """
    put_undo_for_path(facade, member, cache_dir=cache_dir, refuse_outside=True)


def _keep_after_failed_delete(
    report: RetireReport,
    entry: MergedWikiEntry,
    member: Path,
    exc: Exception,
    *,
    step: str = "the delete in its declared intake root",
) -> None:
    """Report *member* as kept: its undo copy or its delete failed (athenaeum#3618)."""
    path = str(member)
    reason = (
        f"kept: {step} failed ({type(exc).__name__}: {exc}); the next pass merges it again"
    )
    log.warning("retire: %s %s", path, reason)
    report.moved = [m for m in report.moved if m != path]
    for disposition in report.dispositions:
        if disposition.path == path:
            disposition.disposition = SKIP
            disposition.reason = reason
            return
    report.dispositions.append(FileDisposition(path, SKIP, entry.cluster_id, reason))


# One undo copy per object this operation replaces: the explicit copy filed below is
# the operation's copy, so the storage layer does not file a second (athenaeum#3790).
@undo_operation()
def run_retire_pass(
    entries: list[MergedWikiEntry],
    knowledge: StorageFacade,
    *,
    config: dict[str, object] | None = None,
    dry_run: bool = False,
    projects_root: Path | None = None,
    store: Store | None = None,
    live_session_guard: bool | None = None,
    live_session_guard_quiet_window_seconds: int | None = None,
    cache_dir: Path | None = None,
) -> RetireReport:
    """Move non-contradictory raw into the wiki, hold contradictory, retire moved.

    Args:
        entries: The :class:`MergedWikiEntry` list returned by
            :func:`athenaeum.merge.merge_clusters_to_wiki` THIS run. Each
            entry carries ``member_paths`` / ``resolved_members``;
            move-eligibility is decided by reading the comparator's verdict
            ledger (see :func:`_move_eligibility`), not by a per-entry
            contradiction flag (the C4 detector that used to set one is
            retired — issue athenaeum#1256).
        knowledge: The knowledge store (``wiki/`` + ``raw/`` + ``.git`` live
            in its directory). Named ``knowledge`` rather
            than ``store`` because *store* below is the injectable pass store.
        config: Optional resolved ``athenaeum.yaml`` dict; resolves the intake
            roots used to map ``member_paths`` back to live files.
        dry_run: When True, compute + log the plan and return without writing
            anything (no wiki edits, no ``git rm``, no commit).
        projects_root: Transcript root for origin verification (injectable in
            tests). Defaults to ``~/.claude/projects`` inside
            :func:`verify_user_stated`.
        store: The store the pass reads, removes through and (on a versioned
            store) commits to, injectable for tests. Defaults to the store
            the *knowledge* store. Its history, or the lack of one, no
            longer gates the pass: every raw file is copied to the shared undo
            area under *cache_dir* before it is removed (athenaeum#3618).
        live_session_guard: Issue athenaeum#1728 opt-out for the live-session guard
            (see :mod:`athenaeum.live_session_guard`). ``None`` resolves via
            yaml ``librarian.live_session_guard`` (default on); an explicit
            ``True``/``False`` (e.g. the CLI ``--no-live-session-guard`` flag)
            wins. When on, a member is held (never moved this pass) while
            its scope's owning Claude Code session is not provably closed —
            a delete must never race a session that might still amend the
            fact it is about to move into the wiki.
        live_session_guard_quiet_window_seconds: Issue athenaeum#1728 override for
            the guard's fallback quiet window. ``None`` resolves via yaml
            ``librarian.live_session_guard_quiet_window_seconds`` (default
            1800s / 30 minutes).
        cache_dir: Root holding the live-session guard's session-end markers
            (``<cache_dir>/live-session-markers/<scope>.json``) and the shared
            undo area (``<cache_dir>/undo/``), injectable for tests. Defaults to
            :func:`athenaeum.config_core.resolve_cache_dir`.

    Returns:
        A :class:`RetireReport` describing what was (or, on dry-run, would be)
        moved, held, and committed.
    """
    report = RetireReport(dry_run=dry_run)
    knowledge_path = knowledge.directory()
    resolved_config = config if config is not None else load_config(knowledge_path)
    indexed_roots = resolve_extra_intake_roots(knowledge_path, config=resolved_config)
    wiki_root = knowledge_path / "wiki"
    kr = local.probe(knowledge_path).resolved
    # Declared intake roots outside the knowledge directory (athenaeum#3544): a member there
    # may be retired, by deleting it in the root's own directory. It is not in this
    # repository, so no commit holds it and no index beside it is rewritten.
    declared_roots = intake_roots_in_use(resolved_config, kr)
    outside: dict[Path, tuple[IntakeRoot, str]] = {}
    pending_text = _unresolved_pending_text(knowledge)

    # Issue athenaeum#1728: resolve the live-session guard (explicit arg > yaml
    # `librarian.live_session_guard` > default ON) once, up front, so every
    # member evaluated below uses the same run-wide guard config.
    guard_enabled = (
        live_session_guard
        if live_session_guard is not None
        else resolve_live_session_guard_enabled(resolved_config)
    )
    guard_quiet_window = (
        live_session_guard_quiet_window_seconds
        if live_session_guard_quiet_window_seconds is not None
        else resolve_live_session_guard_quiet_window_seconds(resolved_config)
    )
    guard_cache_dir = cache_dir if cache_dir is not None else resolve_cache_dir()
    guard_projects_root = projects_root if projects_root is not None else default_projects_root()
    if guard_enabled and not local.probe(guard_projects_root).is_dir:
        # Issue athenaeum#1728 Quine review: a wrong/relocated ``CLAUDE_CONFIG_DIR``
        # (or an injected test root that doesn't exist) makes every scope
        # read as "no transcripts" -- the guard then releases EVERY hold
        # silently, which is exactly the silent-degrade class this repo
        # tries to kill elsewhere (e.g. the degraded-verdict HOLD above).
        # One WARNING per run names the path so the operator can tell
        # "genuinely quiet" from "guard is blind".
        log.warning(
            "retire: live-session-guard projects_root %s does not exist -- "
            "every scope will read as having no live session; if this is "
            "unexpected, check CLAUDE_CONFIG_DIR",
            guard_projects_root,
        )
    guard_recoverer = SessionRecoverer(guard_projects_root)

    # (entry, members_to_retire) — only the members whose fact actually landed
    # in the wiki body AND that live under knowledge_root are retire-eligible.
    retiring: list[tuple[MergedWikiEntry, list[Path]]] = []
    for entry in entries:
        members = _resolve_members(entry, indexed_roots)

        eligible, hold_reason = _move_eligibility(entry, knowledge, members)
        if not eligible:
            # HOLD: contradictory OR a degraded/absent verdict — a delete must
            # never race a pending confirmation, and a degraded verdict is not
            # trustworthy enough to retire on.
            for m in members:
                report.held.append(str(m))
                report.dispositions.append(
                    FileDisposition(str(m), HOLD, entry.cluster_id, hold_reason)
                )
            continue

        if not members:
            # No live members resolved (already retired / removed) — nothing
            # to move. Idempotency falls out of this branch.
            continue

        # Quine S1: never retire raw still referenced by an open pending entry.
        if any(_member_referenced_in_pending(m, pending_text) for m in members):
            for m in members:
                report.held.append(str(m))
                report.dispositions.append(
                    FileDisposition(
                        str(m),
                        HOLD,
                        entry.cluster_id,
                        "open pending confirmation references this cluster — "
                        "not retired",
                    )
                )
            continue

        # Quine S2 + S3: a member is retire-eligible only when its fact landed
        # in the wiki body AND it lives under knowledge_root (git-recoverable
        # from this repo). Otherwise retain its raw.
        retire_members: list[Path] = []
        for m in members:
            if not _member_landed(m, entry.body):
                report.dispositions.append(
                    FileDisposition(
                        str(m),
                        SKIP,
                        entry.cluster_id,
                        "section dropped (empty/duplicate) — raw retained",
                    )
                )
                continue
            try:
                local.probe(m).resolved.relative_to(kr)
            except ValueError:
                held_in = intake_root_containing(declared_roots, local.probe(m).resolved)
                if held_in is None:
                    report.dispositions.append(
                        FileDisposition(
                            str(m),
                            SKIP,
                            entry.cluster_id,
                            "member outside knowledge_root — raw retained",
                        )
                    )
                    continue
                outside[m] = held_in  # retired below, by a delete in its own root

            # Issue athenaeum#1728: a delete must never race a live session either —
            # the same "if in doubt, keep it" rule the contradiction/pending
            # holds above already enforce, extended to session timing. Only
            # evaluated for members that already cleared every other
            # eligibility check, so a disabled guard costs nothing extra.
            if guard_enabled:
                m_mtime = local.probe(m).mtime or 0.0
                owner_session_id = resolve_owning_session_id(m, m.parent.name, guard_recoverer)
                held_live, live_reason = is_live(
                    m.parent.name,
                    m_mtime,
                    cache_dir=guard_cache_dir,
                    projects_root=guard_projects_root,
                    quiet_window_seconds=guard_quiet_window,
                    owner_session_id=owner_session_id,
                )
                if held_live:
                    report.held.append(str(m))
                    report.held_live_session.append(str(m))
                    report.dispositions.append(
                        FileDisposition(str(m), HOLD_LIVE_SESSION, entry.cluster_id, live_reason)
                    )
                    continue

            retire_members.append(m)
            report.moved.append(str(m))
            report.dispositions.append(
                FileDisposition(
                    str(m),
                    MOVE,
                    entry.cluster_id,
                    f"non-contradictory — moved into wiki/{entry.filename}",
                )
            )

        if retire_members:
            retiring.append((entry, retire_members))
            report.wiki_updated.append(entry.filename)

    if dry_run:
        # Issue athenaeum#388: report the index pointers a real run WOULD sweep, without
        # touching disk. Computed from the retired member set, so it needs no
        # deletion to have happened — ``require_absent=False`` predicts the
        # sweep because a dry run deletes nothing, so on-disk absence (the real
        # run's athenaeum#682 fail-closed guard) cannot yet be observed.
        for index_path, (_new_text, dropped) in _plan_index_sweep(
            _repo_members(retiring, outside), require_absent=False
        ).items():
            report.index_pruned.extend(
                f"{index_path.parent.name}/{t}" for t in dropped
            )
        _log_report(report)
        return report

    if store is None:
        # A store the caller passed as the knowledge argument is the pass's store.
        store = knowledge
    # Git history is the medium's own backup where the store has it: the snapshot and
    # commit below stay on a versioned store. It is not a gate: a store with no history
    # is retired like any other, with the shared undo copy as its restore point.
    # A facade answers capabilities per location (a method), so its history is read
    # from the history store over the same config and root (athenaeum#3919). A store in
    # memory has none.
    caps = (
        open_history_store(resolved_config, knowledge_path)
        if isinstance(store, StorageFacade)
        else store
    ).capabilities
    use_git = caps.versioned and not caps.declares_no_history

    if not retiring:
        # Holds only (or empty) — nothing to commit. No-op run.
        _log_report(report)
        return report

    # Issue athenaeum#2621: refuse whole, before any commit or write, when a
    # wiki page this pass would rewrite lives on a read-only surface.
    require_writable_paths(
        [wiki_root / entry.filename for entry, _members in retiring],
        knowledge_path,
        resolved_config,
        op="retire",
    )

    # The version of every page this pass will rewrite, read now so the write below is
    # guarded: a page edited in between is held, never overwritten (athenaeum#3255).
    page_versions: dict[str, str | None] = {}
    for entry, _members in retiring:
        found = dir_view(wiki_root).pages.meta(entry.filename)
        page_versions[entry.filename] = None if found is None else found.version

    # Commit A — provenance snapshot. Commits the raw intake about to be
    # retired (scoped add, Quine C2) so every file we are about to git rm is
    # recoverable from history. Issue athenaeum#682: ALSO snapshot each affected scope's
    # ``MEMORY.md`` BEFORE it is rewritten, so the pre-prune index bytes are a
    # committed, git-recoverable backup taken strictly before any modification.
    # This is a genuine "back up before write" for a file that — because the raw
    # index is hardlinked to the operator's live ``~/.claude/projects/<scope>/
    # memory/MEMORY.md`` — is a live Claude Code runtime file with no staging.
    index_backup_rel: list[str] = []
    for _e, members in _repo_members(retiring, outside):
        for m in members:
            idx = m.parent / INDEX_FILENAME
            idx_probe = local.probe(idx)
            if idx_probe.is_file:
                rel = str(idx_probe.resolved.relative_to(kr))
                if rel not in index_backup_rel:
                    index_backup_rel.append(rel)
    snapshot_rel = [
        str(local.probe(m).resolved.relative_to(kr))
        for _e, members in _repo_members(retiring, outside)
        for m in members
    ]
    if use_git:
        # A held raw file is left out of the snapshot (athenaeum#3178) and is not refused
        # for it: its restore point is the undo copy taken before it is removed.
        _commit_paths_if_staged(
            knowledge,
            snapshot_rel + index_backup_rel,
            "librarian: auto-memory raw intake provenance snapshot",
        )

    # Move: enrich each retiring entry's wiki page (verified footnotes +
    # per-fact markers + retired flag) and overwrite it.
    wiki_rel: list[str] = []
    written: list[tuple[MergedWikiEntry, list[Path]]] = []
    compiled: dict[str, str] = {}
    pages = dir_view(wiki_root).pages
    for entry, members in retiring:
        _enrich_entry(entry, projects_root)
        page = wiki_root / entry.filename
        try:
            if isinstance(store, StorageFacade):
                settle_entry(entry, store)  # the claims just added came from the raw files
            data = render_merged_entry(entry).encode("utf-8")
            pages.put(entry.filename, data, expect=page_versions[entry.filename])
        except (HeldPublicWrite, UndecidedText) as exc:
            # athenaeum#4002: the raw members stay, and the next pass tries again.
            log.warning("retire: cluster %s is held: %s", entry.cluster_id, exc)
            _hold_members(report, entry, members, "has a value nobody cleared")
            continue
        except ConflictError:
            # The page changed after this pass read it. Overwriting would drop that edit;
            # a render of this entry cannot be re-planned onto it. Unless the page already
            # holds exactly these bytes, HOLD the entry: its raw members stay, and the
            # next pass merges against the page as it now is.
            if pages.read(entry.filename) != data:
                _hold_after_page_conflict(report, entry, members)
                continue
        written.append((entry, members))
        wiki_rel.append(str(local.probe(page).resolved.relative_to(kr)))
        compiled[entry.filename] = data.decode("utf-8")
    if isinstance(store, StorageFacade):
        note_compiled(store, compiled)
    retiring = written

    # Retire: remove the moved raw files. Issue athenaeum#682: this happens BEFORE the
    # index sweep so the sweep's fail-closed absence check (below) observes the
    # post-deletion disk state — a member whose file genuinely went away is pruned; one
    # that survived is kept. Each member is first copied into the shared undo area
    # (athenaeum#3618); one whose copy cannot be written is kept, never removed.
    undone: list[tuple[MergedWikiEntry, list[Path]]] = []
    for entry, members in retiring:
        kept_members: list[Path] = []
        for member in members:
            try:
                undo_facade = (
                    store
                    if isinstance(store, StorageFacade)
                    else facade_for(knowledge_path, resolved_config)
                )
                _put_undo_copy(undo_facade, member, guard_cache_dir)
            except Exception as exc:  # noqa: BLE001 - fail closed: no copy, no removal
                _keep_after_failed_delete(report, entry, member, exc, step="its undo copy")
                continue
            kept_members.append(member)
        undone.append((entry, kept_members))
    retiring = undone
    del_rel = [
        str(local.probe(m).resolved.relative_to(kr))
        for _e, members in _repo_members(retiring, outside)
        for m in members
    ]
    # A member git never tracked (a raw file the raw-screening hold keeps out of commits,
    # athenaeum#3178) has nothing to record once it is deleted, and naming it in the
    # commit would make ``git add`` fail. Found BEFORE the delete: the hold skips a path
    # whose file is gone.
    untracked_rel: set[str] = set()
    if use_git and del_rel:
        untracked_rel = {
            path
            for code, path in _repository(knowledge).status(del_rel)
            if code == "??"
        }
    # A delete never follows a symlink: a link is removed itself, and the view refuses a
    # member reached through a linked directory. Under history the removal is staged
    # by the one commit below.
    for rel in del_rel:
        dir_view(kr).files.delete(rel)
    # A member in a declared intake root is deleted in that root's own directory. Its
    # sibling ``MEMORY.md`` is not rewritten (that would be a second write there).
    # Its failure never aborts the pass: the pages and in-repository deletions above are
    # already written, and stopping before the commit below would leave them half
    # applied. The member stays where it is, reported as SKIP, and the next pass merges
    # it against the page as it now is.
    for entry, members in retiring:
        for member in (m for m in members if m in outside):
            root, name = outside[member]
            try:
                _delete_in_intake_root(knowledge, root, name)
            except Exception as exc:  # noqa: BLE001 - one failed delete must not abort the pass
                _keep_after_failed_delete(report, entry, member, exc)
    if use_git:
        # ``git rm`` pruned every directory it left empty, and so does this.
        _prune_empty_dirs(knowledge, del_rel)
    # Issue athenaeum#2736: ``git rm`` prunes every directory it leaves empty --
    # including the configured intake root itself (``raw/auto-memory``) once its
    # last scope is retired. A missing root then reads as a misconfiguration
    # ("extra_intake_root not found") on the very next resolve. The root is
    # operator-configured, not a by-product of a file, so put it back.
    for _root in indexed_roots:
        dir_view(_root).ensure_dir()

    # Issue athenaeum#388/#682: rewrite each retired member's sibling ``MEMORY.md`` in the
    # SAME commit as the deletion, so the always-on index never keeps a pointer
    # to a file this pass removed. Fail closed (athenaeum#682): a pointer is dropped ONLY
    # when its target was retired this pass AND is now genuinely absent on disk
    # — a present target (e.g. a hardlinked live memory git rm could not unlink)
    # keeps its pointer, and every drop is logged BY NAME, not merely counted.
    index_rel: list[str] = []
    retired_by_scope: dict[Path, set[str]] = {}
    for _entry, members in _repo_members(retiring, outside):
        for m in members:
            retired_by_scope.setdefault(m.parent, set()).add(m.name)
    for scope_dir, retired_names in retired_by_scope.items():
        swept = _sweep_one_index(dir_view(scope_dir), retired_names)
        if not swept:
            continue
        index_path = scope_dir / INDEX_FILENAME
        index_rel.append(str(local.probe(index_path).resolved.relative_to(kr)))
        report.index_pruned.extend(f"{index_path.parent.name}/{t}" for t in swept)
        for target in swept:
            log.info(
                "retire: pruned %s pointer %s/%s (target absent on disk)",
                INDEX_FILENAME,
                index_path.parent.name,
                target,
            )

    # Commit B — wiki updates + index rewrites + raw deletions TOGETHER (single
    # recoverable commit). Scoped staging (Quine C2): exactly the deleted members,
    # the wiki entries and the indexes we rewrote, not ``-A``.
    if use_git:
        made = _repository(knowledge).commit_paths(
            [
                kr / rel
                for rel in (*del_rel, *wiki_rel, *index_rel)
                if rel not in untracked_rel
            ],
            f"librarian: move-then-retire ({len(report.moved)} moved, "
            f"{len(report.held)} held)",
        )
        report.committed = made is not None
    log.info(
        "retire: moved %d raw file(s) into %d wiki entr(y/ies); held %d; committed",
        len(report.moved),
        len(report.wiki_updated),
        len(report.held),
    )
    return report


def _log_report(report: RetireReport) -> None:
    prefix = "[DRY RUN] " if report.dry_run else ""
    log.info(
        "%sretire plan: %d to move, %d held (%d held: live session), "
        "%d wiki entr(y/ies) updated, %d index pointer(s) pruned",
        prefix,
        len(report.moved),
        len(report.held),
        len(report.held_live_session),
        len(report.wiki_updated),
        len(report.index_pruned),
    )
    for disp in report.dispositions:
        log.info(
            "  %s%s: %s (cluster %s) — %s",
            prefix,
            disp.disposition,
            disp.path,
            disp.cluster_id,
            disp.reason,
        )
