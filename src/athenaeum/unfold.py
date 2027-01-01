# SPDX-License-Identifier: Apache-2.0
"""Unfold — the compensating repair path for a fold (issue athenaeum#716, lane C).

A fold (:mod:`athenaeum.merge_resolution`'s ``fold-into-existing`` write path)
tombstones a source page into a canonical one: the source's own file is
stamped ``status: folded`` / ``folded_into: <canonical-slug>`` / ``embedded:
false`` (:func:`athenaeum.models.stamp_tombstone`, issue athenaeum#716 lane A)
rather than deleted, inbound wikilinks pointing at the source are rewritten to
the canonical, and a merge-provenance record is appended
(:mod:`athenaeum.provenance`, owned by issue athenaeum#716 lane B).

Unfold is this module's single job: given a tombstone page, decide whether
restoring it is safe to do **directly** or must become a **queued,
human-adjudicated proposal**, then do whichever is correct.

**Unfold is a COMPENSATING operation, never claimed to be a perfect
inverse.** Two separate reasons, both named explicitly rather than papered
over:

1. :func:`athenaeum.models.stamp_tombstone` OVERWRITES whatever ``status:``
   value a page held before the fold (e.g. a pre-existing
   ``"contradiction-flagged"``) with the literal string ``"folded"``. A
   redirect stub (athenaeum#3619) gets its whole page back from the undo
   area, the old ``status:`` included. A tombstone that still holds its body
   has no such copy: :func:`_restore_live_meta` can only CLEAR the three
   stamped keys, so a page that was contested AND later folded loses its
   contested flag on unfold.
2. The canonical page accumulates independent edits after the fold. The
   longer that goes on, the less a "restore the source" operation means —
   fidelity decays with time, which is exactly why the direct/queued split
   below exists.

**The direct/queued split is a CONTENT-HASH comparison, never a timestamp or
mtime heuristic** (see :func:`can_unfold_directly`): the canonical's current
text hash (:func:`athenaeum.verdicts.content_hash_for_path`) is compared
against the ``canonical_content_hash`` the fold recorded on its own
provenance entry. Equal -> the canonical has not been touched since the fold
-> unfold executes directly (tombstone cleared, inbound links re-pointed,
re-embedded by virtue of the file changing — see "Re-embedding" below).
Unequal, or the record predates issue athenaeum#716's pinned fields entirely
(the real-corpus case: every fold recorded before lane B landed) -> queued,
carrying a best-effort diff for a human (see "Known ledger-contract gap"
below).

**Re-embedding.** This module never calls an embedding backend directly (and
could not: ``ANTHROPIC_API_KEY`` is unset in this lane's test container, and
the local sentence-transformer path is :mod:`athenaeum.search`'s concern, not
this module's). Restoring a tombstone rewrites the page's frontmatter
(clearing ``embedded: false``) and therefore changes both its mtime and its
content hash — the next incremental index build
(:meth:`athenaeum.search.SearchBackend.build_index`) picks up exactly that
delta and re-embeds the page because :func:`athenaeum.storage.page_is_embedded`
now evaluates true for it again. "Re-embeds" is satisfied by restoring the
precondition the indexer already acts on, not by this module reimplementing
indexing.

**Known ledger-contract gap (cross-lane finding, not papered over): the
pinned ``canonical_content_hash`` field is a HASH, not a TEXT SNAPSHOT.**
The issue's own acceptance criterion asks a queued proposal to carry "a diff
of the canonical's current text against its post-fold text" — but the fixed
ledger contract this module reads never stores the canonical's post-fold
text anywhere (only its hash, which is one-way). There is therefore no way
for ANY reader of this ledger, this module included, to reconstruct "the
canonical as it stood right after the fold" to diff against. This module's
best-effort substitute (:func:`_best_effort_diff`) instead diffs the
canonical's CURRENT text against the TOMBSTONED SOURCE's own current text
(i.e. "what you would get back" vs. "what exists today") — a real, useful
diff for a human adjudicating the proposal, but it is explicitly labeled as
such in the queued item's context rather than mislabeled as the diff the
issue describes. Closing this gap for real requires lane B (or a follow-up)
to persist a canonical text snapshot (or a stable reference to one, e.g. a
git blob sha) on the fold record — a ledger-schema change, not something
this module can work around.

**Known ledger-contract gap #2: a shared sibling file linking to two
DIFFERENT sources folded into the SAME canonical cannot always be
disambiguated on unfold.** ``links_rewritten`` entries are
``{path, from_slug, to_slug}`` — once two different sources' links in the
same file are both rewritten to the same ``to_slug``, the post-rewrite text
is byte-identical at each occurrence, and the ledger does not record which
occurrence came from which source (e.g. a line number or occurrence index).
:func:`_rewrite_links_back` detects this exact ambiguity (another
``links_rewritten`` entry for the same ``(path, to_slug)`` pair with a
DIFFERENT ``from_slug``) and refuses to touch that file rather than risk
re-pointing a sibling source's still-folded link — the file is reported in
the result's ``details["links_skipped_ambiguous"]`` for a human to fix by
hand.

Layering: L4 domain/pipeline. Imports :mod:`athenaeum.models` (L1),
:mod:`athenaeum.verdicts` (L2), :mod:`athenaeum.provenance` (L1),
:mod:`athenaeum.storage.filestore` (L0), :mod:`athenaeum.config_core` (L2), and
:mod:`athenaeum.storage.filestore` (L0/L1) at module scope; :mod:`athenaeum.answers`'s
:func:`~athenaeum.answers.raise_pending_question` (L4) is imported
function-locally in :func:`_queue_unfold_proposal`, mirroring
:mod:`athenaeum.verdict_effects`'s own deferred-import style for its queue
routing. Does NOT import :mod:`athenaeum.merge_resolution` — that module owns
the FOLD write path (and is a sibling lane's concurrent surface for this
issue); this module only ever READS its provenance ledger via
:func:`athenaeum.merge_provenance.read_merge_provenance`.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

from athenaeum import merge_provenance, storage
from athenaeum.clock import now_iso
from athenaeum.config_core import resolve_cache_dir
from athenaeum.fold_bodies import (
    FOLD_BODY_MIGRATED_FIELD,
    FOLD_BODY_UNDO_FIELD,
    check_restorable,
    is_body_stripped,
    restore_page,
)
from athenaeum.models import (
    alias_key,
    aliases_of,
    is_tombstone,
    parse_frontmatter,
    render_frontmatter,
    slugify,
    tombstone_target,
)
from athenaeum.storage import (
    BackendKeyError,
    ConflictError,
    HeldPublicWrite,
    RunLock,
    UndoError,
    dir_view,
    local,
    read_undo,
    shown_openly,
)
from athenaeum.verdicts import (
    LedgerIndex,
    content_hash_for_path,
    ledger_exists,
    make_pair_key,
    mark_pairs_stale,
    page_id_for_path,
)

log = logging.getLogger(__name__)

#: Storage failures a read of one page treats as "unreadable" (the old ``OSError``
#: branches), alongside ``UnicodeDecodeError``. A refusal on a *write* is never in
#: this tuple: it propagates.
_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError)

#: Bounded retries for a read-modify-write that loses a compare-and-swap.
_MAX_RETRIES = 5

#: Mirrors :mod:`athenaeum.merge_resolution`'s private ``_WIKILINK_REWRITE_RE``
#: byte-for-byte (``[[slug]]`` / ``[[slug|alias text]]``). Duplicated, not
#: imported: that name is private to a module this lane is forbidden to
#: touch (a sibling lane owns it concurrently for this same issue), and the
#: regex itself is a small, stable, self-documenting primitive -- cheaper to
#: restate here than to destabilize the boundary by reaching into a private
#: name of a module outside this lane's surface.
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|\n]+?)(\|[^\[\]\n]*)?\]\]")

#: :class:`UnfoldResult.action` values.
UNFOLD_DIRECT = "direct"
UNFOLD_QUEUED = "queued"
#: The page it was folded into is in a private store: nothing is done and nobody is asked.
UNFOLD_PRIVATE = "private"

#: Repair-debt counters sidecar, under the resolved cache dir (mirrors
#: :mod:`athenaeum.zero_yield`'s ``STATE_NAME`` convention exactly — a single
#: small JSON state file, not an append-only ledger, because only the
#: running totals matter, never individual events).
REPAIR_DEBT_COUNTERS_NAME = "repair_debt_counters.json"


@dataclass(frozen=True)
class UnfoldResult:
    """What :func:`unfold_page` did for one tombstone.

    ``action`` is :data:`UNFOLD_DIRECT` (tombstone cleared, links re-pointed
    in place) or :data:`UNFOLD_QUEUED` (a human-adjudicated proposal was
    raised; the tombstone itself is untouched) or :data:`UNFOLD_PRIVATE`. ``details``
    always explains
    why, same "no silent no-ops" discipline
    :mod:`athenaeum.verdict_effects` documents for its own ``EffectResult``.
    """

    action: str
    tombstone_path: str
    canonical_slug: str | None
    details: dict[str, Any] = field(default_factory=dict)


class RepairDebtCounters(TypedDict):
    """Shape returned by :func:`load_repair_debt_counters`."""

    unfold_direct: int
    unfold_queued: int


# ---------------------------------------------------------------------------
# Slug / path helpers
# ---------------------------------------------------------------------------


def _page_slug(path: Path) -> str:
    return slugify(path.stem)


def _top_level_pages(store: storage.StorageFacade) -> list[str]:
    """Sorted names of the top-level ``*.md`` files of the wiki (no ``_`` prefix)."""
    wiki_root = store.directory("wiki")
    view = dir_view(wiki_root)
    if not view.present():
        return []
    return sorted(
        m.key.name
        for m in view.pages.list(hidden=True)
        if "/" not in m.key.name and not m.key.name.startswith("_")
    )


def _read_text_versioned(path: Path) -> tuple[str, str]:
    """``(text, version)`` of the page at *path*; the version is taken before the read,
    so a write racing the read makes a later ``put(expect=version)`` conflict."""
    path = Path(path)
    files = dir_view(path.parent).files
    found = files.meta(path.name)
    raw = files.read(path.name)
    if found is None or raw is None:
        raise FileNotFoundError(str(path))
    return raw.decode("utf-8"), found.version


def _wiki_relpath(store: storage.StorageFacade, path: Path) -> str:
    wiki_root = store.directory("wiki")
    try:
        return str(
            local.probe(Path(path)).resolved.relative_to(local.probe(Path(wiki_root)).resolved)
        )
    except (OSError, ValueError):
        return str(path)


def _path_for_slug(store: storage.StorageFacade, slug: str) -> Path | None:
    """The live wiki page whose slug is *slug*, or ``None``.

    Tries the direct filename first (``<slug>.md``). Issue athenaeum#2545: a
    tombstone's ``folded_into`` carries either the canonical's full filename
    STEM (``<uid>-<slug>``, every fold stamped from issue athenaeum#2545 on)
    or its bare name-slug (``<slug>``, every tombstone stamped before that
    fix). The direct check above already resolves the stem form outright —
    the canonical's own filename literally IS that stem. For the bare-slug
    form, fall back to any live page whose filename is ``*-<slug>.md`` (the
    corpus's other naming convention) before the final per-page scan
    comparing :func:`_page_slug` for every top-level ``*.md`` file — which
    mirrors how :mod:`athenaeum.merge_resolution`'s own inbound-link rewriter
    resolves a wikilink target to a file. A tie (more than one ``*-<slug>.md``
    candidate) is broken by sorted filename, same arbitrary-but-deterministic
    choice :func:`athenaeum.pending_merges.resolve_target_page` makes.
    """
    wiki_root = store.directory("wiki")
    direct = wiki_root / f"{slug}.md"
    if local.probe(direct).is_file:
        return direct
    try:
        names = _top_level_pages(store)
    except _READ_ERRORS:
        names = []
    suffix = f"-{slug}.md"
    for name in names:
        if name.endswith(suffix):
            return wiki_root / name
    for name in names:
        candidate = wiki_root / name
        if _page_slug(candidate) == slug:
            return candidate
    return None


def _source_matches(raw: str, store: storage.StorageFacade, tombstone_path: Path) -> bool:
    """Whether a ledger-recorded source path *raw* names *tombstone_path*.

    Defensive against the exact path SHAPE a landed lane-B ``folded_sources``
    / pre-existing ``source_paths`` entry uses (relative to ``wiki_root``,
    absolute, or just a bare filename) — this lane cannot see lane B's
    landed form, so it accepts any of the shapes the pre-existing
    ``source_paths`` field (``list(target_pm.sources)``, verbatim caller
    input) is already known to carry.
    """
    raw_path = Path(raw)
    if raw_path.name == tombstone_path.name:
        return True
    wiki_root = store.directory("wiki")
    try:
        tombstone_resolved = local.probe(tombstone_path).resolved
    except OSError:
        tombstone_resolved = tombstone_path
    try:
        if raw_path.is_absolute():
            return local.probe(raw_path).resolved == tombstone_resolved
        return local.probe(Path(wiki_root) / raw_path).resolved == tombstone_resolved
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Ledger lookup + the direct/queued predicate
# ---------------------------------------------------------------------------


def find_fold_record(
    store: storage.StorageFacade,
    tombstone_path: Path,
    canonical_slug: str,
) -> dict[str, Any] | None:
    """The most recent ``fold-into-existing`` provenance record that folded
    *tombstone_path* into *canonical_slug*, or ``None`` if none names it.

    Matches against the issue athenaeum#716 pinned ``folded_sources`` field
    (canonical excluded) when present, falling back to the pre-existing
    ``source_paths`` field for an older record that lacks it — exactly the
    "older records lack these keys" case the pinned contract names. A tie
    (more than one record matches — should not happen on a well-formed
    ledger, but the ledger is append-only and tolerates a hand-edit) is
    broken by the most recent ``ts``.
    """
    wiki_path = store.directory("wiki")
    records = merge_provenance.read_merge_provenance(wiki_path, canonical_slug=canonical_slug)
    matches: list[dict[str, Any]] = []
    for record in records:
        if record.get("write_kind") != "fold-into-existing":
            continue
        # Issue athenaeum#2072: a refused fold (``fold_source_already_tombstoned``)
        # is recorded with ``applied: false`` so the ledger shows the outcome,
        # but it never folded anything -- it can never be the record to unfold.
        if record.get("applied") is False:
            continue
        candidates = record.get("folded_sources")
        if not isinstance(candidates, list):
            candidates = record.get("source_paths")
        if not isinstance(candidates, list):
            continue
        if any(
            isinstance(raw, str) and _source_matches(raw, store, tombstone_path)
            for raw in candidates
        ):
            matches.append(record)
    if not matches:
        return None
    matches.sort(key=lambda r: str(r.get("ts", "")))
    return matches[-1]


def can_unfold_directly(
    record: dict[str, Any] | None, canonical_path: Path | None
) -> tuple[bool, str]:
    """Whether *record* authorizes a DIRECT unfold. Returns ``(ok, reason)``.

    The untouched-since-fold test is exactly
    ``content_hash_for_path(canonical_path) == record["canonical_content_hash"]``
    — a content-hash comparison, never mtime or any other timestamp (issue
    athenaeum#716 AC). ``reason`` is always populated, success or not, so a
    caller never has to guess why.
    """
    if record is None:
        return False, "no_ledger_record"
    folded_sources = record.get("folded_sources")
    links_rewritten = record.get("links_rewritten")
    canonical_hash = record.get("canonical_content_hash")
    if (
        not isinstance(folded_sources, list)
        or not isinstance(links_rewritten, list)
        or not isinstance(canonical_hash, str)
        or not canonical_hash
    ):
        # Issue athenaeum#716's pinned fields are absent: an older record (it
        # predates lane B's ledger change, or was hand-edited). No rewrite
        # list means inbound links cannot be re-pointed, so this fold is not
        # directly unfoldable even if the canonical happens to be untouched.
        return False, "ledger_record_missing_unfold_fields"
    if canonical_path is None or not local.probe(canonical_path).is_file:
        return False, "canonical_missing"
    current_hash = content_hash_for_path(canonical_path)
    if current_hash is None:
        return False, "canonical_unreadable"
    if current_hash != canonical_hash and _untouched_version(record, canonical_path) is None:
        return False, "canonical_modified_since_fold"
    return True, "fresh"


def target_is_private(
    store: storage.StorageFacade, record: dict[str, Any] | None, canonical_slug: str
) -> bool:
    """Whether the page *canonical_slug*, which is not in the wiki, is in a private store, or
    may be: one that cannot be looked into. Its name then goes into no question."""
    config = storage.store_config(store)
    named = (record or {}).get("page_uids") or []
    uids = {str(e.get("uid") or "") for e in named if e.get("page") == canonical_slug}
    try:
        if any(storage.private_page_with(store, config, uid) for uid in uids - {""}):
            return True
    except (*_READ_ERRORS, storage.StorageConfigError, storage.AccessDenied):
        return True
    return storage.private_page_called(store, config, canonical_slug)


# ---------------------------------------------------------------------------
# Taking a fold back off the canonical (athenaeum#4151)
# ---------------------------------------------------------------------------


def _unfolded_slugs(record: dict[str, Any], view: Any) -> tuple[set[str], int]:
    """``(alias keys the live-again sources take back, how many are still folded)``.

    A source takes back its own slug and its own ``aliases:``, except a name a still
    folded source also carries. A source that cannot be read counts as still folded.
    """
    canonical_slug = record.get("canonical_slug")
    live: set[str] = set()
    held: set[str] = set()
    folded = 0
    for raw in record.get("folded_sources") or []:
        path = Path(str(raw))
        if not path.is_absolute():
            path = view.root / path
        try:
            meta, _ = parse_frontmatter(_read_text_versioned(path)[0])
        except (*_READ_ERRORS, UnicodeDecodeError):
            folded += 1
            continue
        names = {_page_slug(path)} | {alias_key(a) for a in aliases_of(meta)}
        if is_tombstone(meta) and tombstone_target(meta) == canonical_slug:
            folded += 1
            held |= names
        else:
            live |= names
    return live - held, folded


def _without_unfolded(
    aliases: list[str], record: dict[str, Any], unfolded: set[str]
) -> list[str]:
    """*aliases* minus those the fold added for a source that is live again."""
    added = {str(a) for a in record.get("aliases_added") or []}
    return [a for a in aliases if not (a in added and alias_key(a) in unfolded)]


def _with_alias_list(meta: dict[str, object], body: str, aliases: list[str]) -> str:
    out = dict(meta)
    if aliases:
        out["aliases"] = aliases
    else:
        out.pop("aliases", None)
    return render_frontmatter(out) + body


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _untouched_version(record: dict[str, Any], canonical_path: Path) -> str | None:
    """The canonical's version when nothing but earlier unfolds of this fold changed it.

    Compares the raw text, so a formatting-only edit counts as an edit. The page must be
    byte for byte what the fold wrote, or the rendering earlier unfolds leave: its alias
    list exactly theirs, and putting the fold's list back gives the fold's bytes. A
    record without ``canonical_text_sha256`` predates athenaeum#4151: ``None``.
    """
    wanted = record.get("canonical_text_sha256")
    fold_aliases = record.get("canonical_aliases")
    if not isinstance(wanted, str) or not isinstance(fold_aliases, list):
        return None
    try:
        text, version = _read_text_versioned(canonical_path)
    except (*_READ_ERRORS, UnicodeDecodeError):
        return None
    if _text_sha256(text) == wanted:
        return version
    meta, body = parse_frontmatter(text)
    unfolded, _ = _unfolded_slugs(record, dir_view(canonical_path.parent))
    if (
        aliases_of(meta) != _without_unfolded(fold_aliases, record, unfolded)
        or render_frontmatter(meta) + body != text
    ):
        return None
    rebuilt = _with_alias_list(meta, body, list(fold_aliases))
    return version if _text_sha256(rebuilt) == wanted else None


def _without_alias_lines(text: str, kept: list[str]) -> str | None:
    """*text* with only the dropped ``aliases:`` items removed, every other byte as it
    was; ``None`` when the list is not in the block form this can edit."""
    lines = text.split("\n")
    try:
        head = next(i for i, line in enumerate(lines) if line.rstrip() == "aliases:")
    except StopIteration:
        return None
    end = head + 1
    while end < len(lines) and lines[end].startswith("- "):
        end += 1
    wanted = [f"- {alias}" for alias in kept]
    items = [line for line in lines[head + 1 : end] if line.rstrip() in wanted]
    lines[head:end] = [lines[head], *items] if items else []
    out = "\n".join(lines)
    return out if aliases_of(parse_frontmatter(out)[0]) == kept else None


def _release_canonical(
    record: dict[str, Any],
    canonical_path: Path,
    cache_dir: Path | None,
    untouched: str | None,
) -> str | None:
    """After a direct unfold, take the unfolded page back off the canonical.

    Returns ``"restored"`` when the last folded page was unfolded and the canonical was
    put back from its pre-image, ``"aliases_removed"`` when only its aliases changed,
    else ``None``. *untouched* is :func:`_untouched_version` from before the unfold: the
    pre-image is written only over that version, so no edit is ever overwritten.
    """
    if not isinstance(record.get("canonical_aliases"), list):
        return None
    view = dir_view(canonical_path.parent)
    unfolded, still_folded = _unfolded_slugs(record, view)
    undo_id = record.get("canonical_pre_fold_undo")
    if not still_folded and isinstance(undo_id, str) and untouched is not None:
        try:
            before = read_undo(undo_id, cache_dir=cache_dir)
            with shown_openly((canonical_path.name, before)):  # the page had these names
                view.pages.put(canonical_path.name, before, expect=untouched)
            return "restored"
        except (UndoError, ConflictError, HeldPublicWrite):
            pass  # aged out, edited just now, or held: only the aliases come off

    def release(text: str) -> str:
        meta, body = parse_frontmatter(text)
        current = aliases_of(meta)
        kept = _without_unfolded(current, record, unfolded)
        if kept == current:
            return text
        edited = _without_alias_lines(text, kept)
        return edited if edited is not None else _with_alias_list(meta, body, kept)

    return "aliases_removed" if _rewrite_page(view, canonical_path.name, release) else None


# ---------------------------------------------------------------------------
# The direct-unfold write
# ---------------------------------------------------------------------------


def _duplicate_rulings(
    store: storage.StorageFacade,
    record: dict[str, Any],
    tombstone_path: Path,
    canonical_path: Path,
) -> list[str]:
    """The pairs of this page and another page of the merge still ruled ``duplicate``.

    A pair whose newest ruling says something else is not among them: that ruling came
    later and stands (athenaeum#4462).
    """
    if not ledger_exists(store):
        return []
    wiki_root = canonical_path.parent  # a fold's canonical page is a top-level one

    def ids(path: Path) -> set[str]:
        return {page_id_for_path(path), page_id_for_path(path, root=wiki_root)}

    mine = ids(tombstone_path)
    others = ids(canonical_path) | {slugify(str(record.get("canonical_slug") or ""))}
    for raw in record.get("folded_sources") or []:
        path = Path(str(raw))
        others |= ids(path if path.is_absolute() else wiki_root / path)
    ledger = LedgerIndex(store)
    pairs = {make_pair_key(a, b) for a in mine for b in others - mine if a and b}
    out: list[str] = []
    for pair in sorted(pairs):
        ruling = ledger.lookup(pair)
        if ruling is not None and ruling.verdict == "duplicate" and not ruling.stale:
            out.append(pair)
    return out


def _restore_live_meta(meta: dict[str, object]) -> dict[str, object]:
    """Reverse :func:`athenaeum.models.stamp_tombstone`'s three stamped keys.

    See the module docstring's point 1 ("Unfold is a COMPENSATING
    operation") for why this clears rather than restores a prior value.
    """
    restored = dict(meta)
    restored.pop("folded_into", None)
    restored.pop(FOLD_BODY_UNDO_FIELD, None)
    restored.pop(FOLD_BODY_MIGRATED_FIELD, None)
    if restored.get("status") == "folded":
        restored.pop("status", None)
    if restored.get("embedded") is False:
        restored.pop("embedded", None)
    return restored


def _rewrite_links_back(
    store: storage.StorageFacade, links_rewritten: list[Any], my_slug: str
) -> tuple[list[str], list[str]]:
    """Re-point every inbound wikilink THIS fold rewrote for *my_slug* back.

    Returns ``(touched, skipped_ambiguous)`` — see the module docstring's
    "Known ledger-contract gap #2" for why a file is ever skipped rather
    than rewritten.
    """
    wiki_root = store.directory("wiki")
    collision_keys: dict[tuple[Any, Any], set[Any]] = {}
    for entry in links_rewritten:
        if not isinstance(entry, dict):
            continue
        key = (entry.get("path"), entry.get("to_slug"))
        collision_keys.setdefault(key, set()).add(entry.get("from_slug"))

    touched: list[str] = []
    skipped: list[str] = []
    view = dir_view(wiki_root)
    for entry in links_rewritten:
        if not isinstance(entry, dict):
            continue
        if entry.get("from_slug") != my_slug:
            continue
        rel = entry.get("path")
        to_slug = entry.get("to_slug")
        if not isinstance(rel, str) or not isinstance(to_slug, str):
            continue
        key = (rel, to_slug)
        if len(collision_keys.get(key, set())) > 1:
            # Another source folded into the same canonical ALSO rewrote a
            # link in this exact file to this exact slug — the two
            # occurrences are textually indistinguishable now. Refuse
            # rather than risk flipping a sibling's still-folded link.
            if rel not in skipped:
                skipped.append(rel)
            continue

        def _replace(m: "re.Match[str]", _to_slug: str = to_slug, _my_slug: str = my_slug) -> str:
            link_target = m.group(1).strip()
            if slugify(link_target) != _to_slug:
                return m.group(0)
            alias_suffix = m.group(2) or ""
            return f"[[{_my_slug}{alias_suffix}]]"

        if _rewrite_page(view, rel, lambda text, _r=_replace: _WIKILINK_RE.sub(_r, text)):
            if rel not in touched:
                touched.append(rel)
    return touched, skipped


def _rewrite_page(view: Any, rel: str, transform: Any) -> bool:
    """Apply *transform* (``str -> str``) to the page *rel* of *view*; ``True`` if written.

    Versioned: the page is read at its version and written with ``expect=version``. When
    another writer got in between, the page is read again and *transform* runs against
    the fresh text (never a replay of the stale edit); after ``_MAX_RETRIES`` conflicts
    the :class:`ConflictError` propagates. An unreadable or non-UTF-8 page is skipped
    (``False``), as before; a refusal on the write propagates.
    """
    for attempt in range(_MAX_RETRIES):
        try:
            found = view.pages.meta(rel)
            raw = view.pages.read(rel)
            if found is None or raw is None:
                return False
            text = raw.decode("utf-8")
        except (*_READ_ERRORS, UnicodeDecodeError):
            return False
        new_text = transform(text)
        if new_text == text:
            return False
        try:
            view.pages.put(rel, new_text.encode("utf-8"), expect=found.version)
            return True
        except ConflictError:
            if attempt == _MAX_RETRIES - 1:
                raise
    return False


# ---------------------------------------------------------------------------
# The queued-proposal path
# ---------------------------------------------------------------------------


def _best_effort_diff(
    canonical_text: str,
    tombstone_text: str,
    *,
    canonical_label: str,
    tombstone_label: str,
) -> str:
    """A unified diff of *tombstone_text* (what would be restored) against
    *canonical_text* (what the canonical says today) — NOT a diff against the
    canonical's post-fold state, which the pinned ledger contract does not
    retain (see the module docstring's "Known ledger-contract gap")."""
    return "".join(
        difflib.unified_diff(
            tombstone_text.splitlines(keepends=True),
            canonical_text.splitlines(keepends=True),
            fromfile=tombstone_label,
            tofile=canonical_label,
        )
    )


_REASON_EXPLANATIONS: dict[str, str] = {
    "canonical_modified_since_fold": (
        "The canonical page has changed since the fold (content-hash "
        "mismatch) -- a direct unfold would silently discard those later "
        "edits. A human must adjudicate the diff below before this source "
        "is restored."
    ),
    "ledger_record_missing_unfold_fields": (
        "The matching merge-provenance record predates issue athenaeum#716's "
        "unfold fields (folded_sources/links_rewritten/"
        "canonical_content_hash) -- there is no rewrite list to re-point "
        "inbound links from, so this cannot be unfolded automatically even "
        "if the canonical is otherwise untouched."
    ),
    "no_ledger_record": (
        "No fold-into-existing provenance record names this page as a "
        "folded source -- it may predate the merge-provenance ledger "
        "(issue athenaeum#425) entirely. Restoring it requires a human to "
        "re-point any inbound links by hand."
    ),
    "canonical_missing": (
        "The fold's canonical target page no longer exists on disk -- "
        "restoring this source requires a human decision about where it "
        "should live now."
    ),
    "canonical_unreadable": (
        "The fold's canonical target page exists but could not be read -- "
        "a human should investigate before this source is restored."
    ),
    "tombstone_missing_fold_target": (
        "This page is stamped as a tombstone (status: folded) but carries "
        "no folded_into target -- a human needs to determine where it was "
        "folded into, if anywhere, before it can be restored."
    ),
}


def _queue_unfold_proposal(
    tombstone_path: Path,
    *,
    canonical_slug: str | None,
    store: storage.StorageFacade,
    pending_path: Path | None,
    reason: str,
    diff_text: str | None,
    now: datetime | None,
) -> dict[str, Any]:
    """Raise a queued unfold-adjudication proposal.

    Issue athenaeum#716 CORRECTIONS #6: reuses the existing ``type:
    "question"`` queue item end to end (via
    :func:`athenaeum.answers.raise_pending_question`, ``kind="question"``,
    its default) rather than adding a new ``decisions.py`` type or payload
    shape — the smallest-footprint option the corrections call out, so issue
    athenaeum#717's future unified-queue schema work has nothing of this
    lane's to absorb. All of this proposal's structured facts (the ledger
    reason, the canonical slug, the diff) are carried in the block's
    ``context``/description text rather than a structured payload field,
    since ``question_to_decision`` has no free-form payload slot today.
    """
    from athenaeum.queue_privacy import raise_question

    wiki_root = store.directory("wiki")
    pending_path = pending_path or (Path(wiki_root) / "_pending_questions.md")
    title = tombstone_path.stem
    target_desc = canonical_slug or "(no fold target recorded)"
    question = f'Restore "{title}" by unfolding it back out of "{target_desc}"?'
    context_lines = [
        f"Tombstone: {tombstone_path}",
        f"Fold target (canonical): {target_desc}",
        f"Not directly unfoldable: {reason}.",
        _REASON_EXPLANATIONS.get(reason, ""),
    ]
    if diff_text:
        context_lines += [
            "",
            "Diff: the page that would be restored vs. the canonical's "
            "CURRENT text (NOT a diff against the canonical's state "
            "immediately after the fold -- the ledger does not retain that "
            "snapshot, only its hash; see athenaeum#716 lane C's reported "
            "ledger-contract gap).",
            "```diff",
            diff_text.rstrip("\n"),
            "```",
        ]
    context = "\n".join(line for line in context_lines if line)
    return raise_question(
        store,
        None,
        pending_path,
        question,
        context,
        entity=title,
        source=_wiki_relpath(store, tombstone_path),
        now=now,
        kind="question",
    )


# ---------------------------------------------------------------------------
# Repair-debt counters (issue athenaeum#716 instrumentation AC)
# ---------------------------------------------------------------------------


def load_repair_debt_counters(cache_dir: Path | None = None) -> RepairDebtCounters:
    """Load the persisted unfold outcome counters. Missing/corrupt -> zeros
    (fail-open, mirroring :func:`athenaeum.zero_yield.load_state`)."""
    try:
        stored = _counters_state(resolve_cache_dir(cache_dir)).get()
    except (OSError, ValueError, local.LocalRefusal):
        return {"unfold_direct": 0, "unfold_queued": 0}
    return _counters_from(stored.value if stored is not None else None)


def _counters_state(cache_dir: Path) -> local.State:
    """The persisted counters (the ``repair_debt_counters`` state kind) under *cache_dir*."""
    return local.state("repair_debt_counters", cache_dir=cache_dir)


def _counters_from(data: object) -> RepairDebtCounters:
    """The counters held by a decoded document; anything unusable counts as zero."""
    fresh: RepairDebtCounters = {"unfold_direct": 0, "unfold_queued": 0}
    if not isinstance(data, dict):
        return fresh
    direct = data.get("unfold_direct")
    queued = data.get("unfold_queued")
    if not isinstance(direct, int) or isinstance(direct, bool) or direct < 0:
        direct = 0
    if not isinstance(queued, int) or isinstance(queued, bool) or queued < 0:
        queued = 0
    return {"unfold_direct": direct, "unfold_queued": queued}


def _record_unfold_outcome(cache_dir: Path | None, *, direct: bool) -> RepairDebtCounters:
    """Add one to the matching counter and persist it, versioned.

    A write that loses the compare-and-swap re-reads the counters and increments the
    fresh values (never the stale copy), up to ``_MAX_RETRIES`` times; then the
    :class:`local.VersionConflict` propagates. A corrupt file counts as zeros and is
    overwritten, as it always was. A refusal propagates.
    """
    state = _counters_state(resolve_cache_dir(cache_dir))
    for attempt in range(_MAX_RETRIES):
        expect: str | None | object = local.ANY
        try:
            stored = state.get()
        except ValueError:
            stored = None  # corrupt: unreadable, so overwritten (no version to compare)
        else:
            expect = stored.version if stored is not None else None
        counters = _counters_from(stored.value if stored is not None else None)
        if direct:
            counters["unfold_direct"] += 1
        else:
            counters["unfold_queued"] += 1
        try:
            state.put(
                {**counters, "updated": now_iso()},
                expect=expect,
                indent=2,
                sort_keys=True,
                trailing_newline=True,
            )
        except local.VersionConflict:
            if attempt == _MAX_RETRIES - 1:
                raise
            continue
        return counters
    raise AssertionError("unreachable")


def _write_restored_tombstone(
    tombstone_path: Path,
    canonical_slug: str,
    meta: dict[str, object],
    body: str,
    version: str,
) -> None:
    """Write the restored page over the tombstone read at *version*.

    On a conflict the tombstone is read again and the restored page is rebuilt from the
    fresh text, never from the stale copy. If the page is no longer a tombstone folded
    into *canonical_slug* the unfold no longer applies and the conflict propagates
    (``ValueError`` when it is no longer a tombstone at all). Bounded by ``_MAX_RETRIES``.
    """
    pages = dir_view(tombstone_path.parent).pages
    for attempt in range(_MAX_RETRIES):
        restored = render_frontmatter(_restore_live_meta(meta)) + body
        try:
            pages.put(tombstone_path.name, restored.encode("utf-8"), expect=version)
            return
        except ConflictError:
            if attempt == _MAX_RETRIES - 1:
                raise
            text, version = _read_text_versioned(tombstone_path)
            meta, body = parse_frontmatter(text)
            if not is_tombstone(meta):
                raise ValueError(
                    f"{tombstone_path} is not a tombstone (status != 'folded'); nothing to unfold"
                ) from None
            if tombstone_target(meta) != canonical_slug:
                raise


# ---------------------------------------------------------------------------
# The contact records that were folded with the page (athenaeum#4558)
# ---------------------------------------------------------------------------


def _record_unfold(
    store: storage.StorageFacade, wiki_dir: Path, record: dict[str, Any], page: Path
) -> None:
    """Write into the merge ledger that *page* is taken back out of the merge of *record*."""
    sources = [raw for raw in record["folded_sources"] if _source_matches(str(raw), store, page)]
    if not merge_provenance.record_merge_provenance(
        wiki_dir,
        merge_id=str(record.get("merge_id") or ""),
        write_kind=merge_provenance.WRITE_KIND_UNFOLD,
        canonical_slug=str(record.get("canonical_slug") or ""),
        source_paths=[],
        unfolded=sources,
    ):
        raise OSError("the merge ledger cannot be written, so nothing was changed")


def _contacts_place(store: storage.StorageFacade) -> storage.Destination | None:
    from athenaeum.contact_record_fold import resolve_contacts_destination

    return resolve_contacts_destination(store, storage.root_config(store))


def undo_contacts(
    store: storage.StorageFacade, wiki_dir: Path, page: Path, *, apply: bool
) -> dict[str, Any]:
    """Take the contact records of the live *page* back out of those they are folded into.

    Which ones is read from the ledger and the files of the private folder, not from the other
    page, so it goes on after a stop or a refusal whatever became of that page. ``{}`` when
    there are none, else ``restored`` with the names, or ``left`` with the reason and ``files``.
    A failure is told and does not stop the unfold.
    """
    from athenaeum.contact_record_undo import undo_contact_folds

    try:
        meta, _ = parse_frontmatter(_read_text_versioned(page)[0])
        uid, place = str(meta.get("uid") or "").strip(), _contacts_place(store)
        if place is None or not uid:
            return {}
        known = uid in merge_provenance.people_with_folded_records(wiki_dir)
        done = undo_contact_folds(place, uid, known=known, apply=apply)
    except (*_READ_ERRORS, ValueError, ConflictError) as exc:
        log.warning("contact records of an unfolded page: %s: %s", type(exc).__name__, exc)
        return {"left": f"they cannot be read ({type(exc).__name__}, see the log)"}
    out: dict[str, Any] = {"restored": done.restored} if done.restored else {}
    if done.both_marked:
        out["mark_on_both"] = True
    if done.left:
        out |= {"left": done.left, "files": done.files}
        out |= {"stopped": True} if done.stopped else {}
    return out


def waiting_contact_records(
    store: storage.StorageFacade, wiki_dir: Path, page: str
) -> list[str]:
    """The names of the folded contact records of the person whose uid or page name is *page*."""
    from athenaeum.contact_record_undo import folded_records_of

    place, name = _contacts_place(store), Path(page).name.removesuffix(".md")
    if place is None:
        return []
    uids = {name} | {
        str(entry.get("uid") or "")
        for row in merge_provenance.read_merge_provenance(wiki_dir)
        for entry in row.get("page_uids") or []
        if isinstance(entry, dict) and entry.get("page") == name
    }
    return [found for uid in sorted(uids - {""}) for found in folded_records_of(place, uid)]


# ---------------------------------------------------------------------------
# The single entry point
# ---------------------------------------------------------------------------


def unfold_page(
    tombstone_path: Path,
    *,
    store: storage.StorageFacade,
    pending_path: Path | None = None,
    cache_dir: Path | None = None,
    now: datetime | None = None,
    lock: RunLock | None = None,
) -> UnfoldResult:
    """Unfold *tombstone_path* — the single entry point (issue athenaeum#716).

    Reads the tombstone's own frontmatter to find its ``folded_into``
    target, looks up the matching merge-provenance record
    (:func:`find_fold_record`), and decides direct vs. queued
    (:func:`can_unfold_directly`) — see the module docstring for the full
    contract, including the two named ledger-contract gaps. Every call
    increments the persisted repair-debt counters
    (:func:`load_repair_debt_counters`) regardless of outcome.

    Raises :class:`ValueError` if *tombstone_path* is not stamped as a
    tombstone (``status: folded``) — there is nothing to unfold.

    A direct unfold first marks the ``duplicate`` rulings about this page and the others of
    the merge stale (athenaeum#4462), before any page changes: a run that stops there leaves
    the page folded, and the next one goes on. That needs *lock*, the held run lock of the
    store; with such a ruling and no lock it raises :class:`ValueError` and changes nothing.
    That the merge was undone is read from its ledger record and the live pages
    (:mod:`athenaeum.undone_folds`). A page that is deleted later cannot say so, so a row in the
    merge ledger does too, written before anything changes (athenaeum#4558).

    The contact records that were folded with the page come last (:func:`undo_contacts`). When
    they cannot be told apart they stay as they are, and ``details["contact_records"]`` says so.

    A tombstone keeps only the redirect stub: the folded page's body is in the shared
    undo area (athenaeum#3619, :mod:`athenaeum.fold_bodies`). A direct unfold writes the
    body back from there first, before anything else changes. When the entry has aged out
    of the undo window it raises :class:`athenaeum.fold_bodies.FoldBodyAgedOut` and
    touches nothing — never restoring an empty page; the message names the window and the
    storage medium to recover from.
    """
    tombstone_path = Path(tombstone_path)
    text, tombstone_version = _read_text_versioned(tombstone_path)
    meta, body = parse_frontmatter(text)
    if not is_tombstone(meta):
        raise ValueError(
            f"{tombstone_path} is not a tombstone (status != 'folded'); nothing to unfold"
        )

    my_slug = _page_slug(tombstone_path)
    canonical_slug = tombstone_target(meta)

    if canonical_slug is None:
        _queue_unfold_proposal(
            tombstone_path,
            canonical_slug=None,
            store=store,
            pending_path=pending_path,
            reason="tombstone_missing_fold_target",
            diff_text=None,
            now=now,
        )
        _record_unfold_outcome(cache_dir, direct=False)
        return UnfoldResult(
            action=UNFOLD_QUEUED,
            tombstone_path=str(tombstone_path),
            canonical_slug=None,
            details={"reason": "tombstone_missing_fold_target"},
        )

    canonical_path = _path_for_slug(store, canonical_slug)
    record = find_fold_record(store, tombstone_path, canonical_slug)
    ok, reason = can_unfold_directly(record, canonical_path)

    if ok:
        assert record is not None  # narrows for mypy; can_unfold_directly guarantees it
        links_rewritten = record.get("links_rewritten") or []
        assert canonical_path is not None  # can_unfold_directly checked it
        # Read while this page is still a tombstone (restoring its body makes it live):
        # it decides whether the canonical's pre-image may be written back.
        untouched = _untouched_version(record, canonical_path)
        rulings = _duplicate_rulings(store, record, tombstone_path, canonical_path)
        if rulings and lock is None:
            raise ValueError("a duplicate ruling has to be taken back, which needs the run lock")
        if is_body_stripped(meta, body):
            # An aged-out entry refuses here, with nothing changed.
            check_restorable(store, str(meta[FOLD_BODY_UNDO_FIELD]), cache_dir)
        _record_unfold(store, canonical_path.parent, record, tombstone_path)
        if rulings and lock is not None:
            reason = f"merge {record.get('merge_id')} was undone"
            mark_pairs_stale(store, dict.fromkeys(rulings, reason), lock=lock)
        if is_body_stripped(meta, body):
            restore_page(store, str(meta[FOLD_BODY_UNDO_FIELD]), cache_dir)
            text, tombstone_version = _read_text_versioned(tombstone_path)
            meta, body = parse_frontmatter(text)
        touched, skipped = _rewrite_links_back(store, links_rewritten, my_slug)
        if is_tombstone(meta):
            _write_restored_tombstone(tombstone_path, canonical_slug, meta, body, tombstone_version)
        details: dict[str, Any] = {
            "merge_id": record.get("merge_id"),
            "links_repointed": touched,
        }
        if rulings:
            details["rulings_taken_back"] = rulings
        if skipped:
            details["links_skipped_ambiguous"] = skipped
        released = _release_canonical(record, canonical_path, cache_dir, untouched)
        if released:
            details["canonical"] = released
        # Other pages of the same merge that are not restored yet (athenaeum#4362).
        if others := _unfolded_slugs(record, dir_view(canonical_path.parent))[1]:
            details["still_folded"] = others
        if contacts := undo_contacts(store, canonical_path.parent, tombstone_path, apply=True):
            details["contact_records"] = contacts
        _record_unfold_outcome(cache_dir, direct=True)
        return UnfoldResult(
            action=UNFOLD_DIRECT,
            tombstone_path=str(tombstone_path),
            canonical_slug=canonical_slug,
            details=details,
        )

    if canonical_path is None and target_is_private(store, record, canonical_slug):
        _record_unfold_outcome(cache_dir, direct=False)
        return UnfoldResult(
            action=UNFOLD_PRIVATE,
            tombstone_path=str(tombstone_path),
            canonical_slug=canonical_slug,
            details={"reason": "target_is_private"},
        )

    diff_text: str | None = None
    if (
        canonical_path is not None
        and local.probe(canonical_path).is_file
        and not is_body_stripped(meta, body)  # a stub has no body to diff
    ):
        try:
            canonical_text: str | None = _read_text_versioned(canonical_path)[0]
        except (*_READ_ERRORS, UnicodeDecodeError):
            canonical_text = None
        if canonical_text is not None:
            diff_text = _best_effort_diff(
                canonical_text,
                text,
                canonical_label=f"{canonical_slug} (current)",
                tombstone_label=f"{tombstone_path.name} (page that would be restored)",
            )

    _queue_unfold_proposal(
        tombstone_path,
        canonical_slug=canonical_slug,
        store=store,
        pending_path=pending_path,
        reason=reason,
        diff_text=diff_text,
        now=now,
    )
    _record_unfold_outcome(cache_dir, direct=False)
    details = {"reason": reason}
    if record is not None:
        details["merge_id"] = record.get("merge_id")
    return UnfoldResult(
        action=UNFOLD_QUEUED,
        tombstone_path=str(tombstone_path),
        canonical_slug=canonical_slug,
        details=details,
    )


__all__ = [
    "UNFOLD_DIRECT",
    "UNFOLD_PRIVATE",
    "UNFOLD_QUEUED",
    "REPAIR_DEBT_COUNTERS_NAME",
    "UnfoldResult",
    "RepairDebtCounters",
    "find_fold_record",
    "can_unfold_directly",
    "load_repair_debt_counters",
    "unfold_page",
]
