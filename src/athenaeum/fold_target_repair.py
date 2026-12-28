# SPDX-License-Identifier: Apache-2.0
"""``athenaeum repair --fold-targets``: rewrite a dangling bare-slug
``folded_into`` (issue athenaeum#2545).

A fold used to stamp a tombstone's ``folded_into`` with the bare slug of its
canonical's ``name:`` frontmatter (:func:`athenaeum.pending_merges`'s own
``target_slug``), which names no file when the canonical lives at the
corpus's real ``<uid>-<slug>.md`` shape. Issue athenaeum#2545 fixed the fold
write path to stamp the canonical's resolved filename STEM instead, but a
tombstone already on disk from before that fix still carries the old,
dangling bare-slug value — this module is the one-shot repair for those.

Dry-run by default, same contract as ``athenaeum repair``'s other modes
(``--bounce-fold``, ``--contact-records``): pass ``apply=True`` /
``--apply`` to write. A dangling value whose bare slug resolves to more than
one (or zero) live page is left completely untouched and reported
separately — this module never guesses at an ambiguous rewrite.

Issue athenaeum#2545 (review follow-up): a rewritten tombstone's
``folded_into`` must stay in lockstep with the merge-provenance ledger's
``canonical_slug`` for the SAME reason the fold write path itself does
(see ``merge_resolution.resolve_merge``'s own ``canonical_slug=
target_path.stem`` alignment) — :func:`athenaeum.unfold.find_fold_record`
looks the ledger up by an EXACT match on that value, so patching only the
tombstone would silently re-break the direct-unfold path this repair is
meant to restore. :func:`_rewrite_ledger_canonical_slugs` below rewrites
every ledger record sharing the OLD bare slug to the NEW stem — safe
because that bare slug was always derived identically
(``slugify(merge_target_name)``) for every fold into the one canonical
identity it names, so a shared value never spans two different
canonicals. This is a deliberate, narrow exception to the ledger's
otherwise append-only discipline (:mod:`athenaeum.provenance`'s own
``read_merge_provenance`` already documents tolerating a hand-edit for the
same reason this repair tool exists at all: fixing a value a fold wrote
wrong before issue athenaeum#2545).

Layering: L4 domain/pipeline. Imports :mod:`athenaeum.models` (L1),
:mod:`athenaeum.storage.filestore` (L0), :mod:`athenaeum.provenance` (L1), and
:mod:`athenaeum.pending_merges` (L4, for
:func:`athenaeum.pending_merges.find_identity_pages` — the SAME identity
resolver a fold's approve path uses to pick its target, so this repair can
never resolve a slug to a different page than a real fold would have) at
module scope.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum.merge_provenance import default_merge_provenance_path
from athenaeum.models import (
    FOLDED_INTO_FIELD,
    is_tombstone,
    parse_frontmatter,
    render_frontmatter,
    tombstone_target,
)
from athenaeum.pending_merges import find_identity_pages
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    ConflictError,
    DirView,
    NoCallerError,
    dir_view,
    local,
    require_writable_paths,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Storage failures that mean "this file could not be read" (the old ``OSError`` branches).
_READ_ERRORS = (OSError, local.LocalRefusal)

#: A refusal on a write is never an error entry: it propagates.
_REFUSALS = (AccessDenied, NoCallerError, local.LocalRefusal)

#: Bounded retries for a read-modify-write that loses a compare-and-swap.
_MAX_RETRIES = 5


@dataclass
class FoldTargetRepairReport:
    """Result of one :func:`repair_dangling_fold_targets` pass."""

    pages_scanned: int = 0
    #: Tombstones whose ``folded_into`` names no file directly.
    dangling: int = 0
    #: Rewrites made (``apply=True``) or that WOULD be made (dry-run).
    changes: list[tuple[Path, str, str]] = field(default_factory=list)
    #: Dangling values left untouched: (tombstone name, folded_into value,
    #: live-candidate filenames — 0 or >1).
    ambiguous: list[tuple[str, str, list[str]]] = field(default_factory=list)
    errors: list[tuple[Path, str]] = field(default_factory=list)
    #: Merge-provenance ledger records whose ``canonical_slug`` was (or, on
    #: a dry run, would be) rewritten to match — see the module docstring.
    ledger_records_updated: int = 0

    @property
    def repaired(self) -> int:
        """How many of ``changes`` were actually written."""
        return len(self.changes)


def _rewrite_ledger_canonical_slugs(
    store: StorageFacade, rewrites: dict[str, str], *, apply: bool,
    location: str | None = None,
) -> int:
    """Rewrite ``_merge_provenance.jsonl``'s ``canonical_slug`` for every
    record whose current value is a key of *rewrites*, to the matching
    value. Returns the number of records that were (``apply=True``) or
    would be (``apply=False``) changed. A blank, malformed, or non-dict
    JSON line is kept byte-for-byte — the same fail-open tolerance
    :func:`athenaeum.merge_provenance.read_merge_provenance` already extends to
    a torn trailing write or a hand-edit.
    """
    if not rewrites:
        return 0
    wiki_root = store.directory("wiki", location=location)
    files = dir_view(wiki_root).files
    ledger_name = default_merge_provenance_path(wiki_root).name
    for attempt in range(_MAX_RETRIES):
        try:
            found = files.meta(ledger_name)
            raw = files.read(ledger_name)
            if found is None or raw is None:
                return 0
            raw_text = raw.decode("utf-8")
        except (*_READ_ERRORS, UnicodeDecodeError):
            return 0
        out_lines: list[str] = []
        changed = 0
        for line in raw_text.splitlines():
            stripped = line.strip()
            record: object = None
            if stripped:
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    record = None
            if isinstance(record, dict):
                old = record.get("canonical_slug")
                if isinstance(old, str) and old in rewrites:
                    changed += 1
                    if apply:
                        record["canonical_slug"] = rewrites[old]
                        out_lines.append(json.dumps(record))
                        continue
            out_lines.append(line)
        if not (apply and changed):
            return changed
        trailing_newline = "\n" if raw_text.endswith("\n") else ""
        try:
            files.put(
                ledger_name,
                ("\n".join(out_lines) + trailing_newline).encode("utf-8"),
                expect=found.version,
            )
        except ConflictError:
            # A record was appended (or the ledger rewritten) since the read: plan again
            # against the fresh ledger so that neither the new records nor the count lost.
            if attempt == _MAX_RETRIES - 1:
                raise
            continue
        return changed
    return 0


def repair_dangling_fold_targets(
    store: StorageFacade,
    *,
    apply: bool = False,
    location: str | None = None,
) -> FoldTargetRepairReport:
    """Scan every tombstone under the store's wiki for a dangling ``folded_into``
    and rewrite it to the resolved live page's filename stem.

    A value is "dangling" when ``<value>.md`` does not exist directly —
    the shape every pre-athenaeum#2545 fold-into-existing produced whenever
    its canonical lived at ``<uid>-<slug>.md``. For each dangling value,
    :func:`athenaeum.pending_merges.find_identity_pages` is asked for every
    live page owning that slug (by name, bare-slug or uid-prefixed, exactly
    as a fold's approve path resolves a target): exactly one match is
    rewritten to that page's filename stem; zero or more than one is left
    untouched and reported on :attr:`FoldTargetRepairReport.ambiguous`.

    ``apply=False`` (the default) computes and reports every change without
    writing anything. ``apply=True`` writes each non-ambiguous rewrite via
    :func:`athenaeum.storage.filestore.atomic_write_text`, preserving every other
    frontmatter key and the page body verbatim — the same "stamp copies,
    never replaces" discipline :func:`athenaeum.models.stamp_tombstone`
    itself follows. It also rewrites the merge-provenance ledger's matching
    ``canonical_slug`` entries to the same new value
    (:func:`_rewrite_ledger_canonical_slugs`), so a repaired tombstone's
    ``folded_into`` and the ledger record a later unfold looks it up by
    never fall back out of sync — the exact coupling issue athenaeum#2545's
    own fold-path fix had to preserve.
    """
    report = FoldTargetRepairReport()
    wiki_path = store.directory("wiki", location=location)
    view = dir_view(wiki_path)
    if not view.present():
        return report
    names = sorted(
        m.key.name
        for m in view.pages.list(hidden=True)
        if "/" not in m.key.name and not m.key.name.startswith("_")
    )
    for name in names:
        path = wiki_path / name
        report.pages_scanned += 1
        _repair_one(view, store, name, path, report, apply=apply, location=location)

    rewrites = {old: new for _path, old, new in report.changes}
    try:
        report.ledger_records_updated = _rewrite_ledger_canonical_slugs(
            store, rewrites, apply=apply,
            location=location,
        )
    except _REFUSALS:
        raise
    except (OSError, ConflictError) as exc:
        report.errors.append((default_merge_provenance_path(wiki_path), str(exc)))
    return report


def _repair_one(
    view: DirView,
    store: StorageFacade,
    name: str,
    path: Path,
    report: FoldTargetRepairReport,
    *,
    apply: bool,
    location: str | None = None,
) -> None:
    """Plan (and with *apply* write) the rewrite of one page's ``folded_into``.

    The page is read at its version and written with ``expect=version``; when another
    writer got in between, the page is read and planned again from the fresh text (the
    stale plan is never replayed), up to ``_MAX_RETRIES`` times. A page that stopped
    needing a rewrite meanwhile is simply left alone.
    """
    wiki_root = store.directory("wiki", location=location)
    dangling_counted = False
    for attempt in range(_MAX_RETRIES):
        try:
            found = view.pages.meta(name)
            raw = view.pages.read(name)
            if found is None or raw is None:
                raise FileNotFoundError(name)
            text = raw.decode("utf-8")
        except (*_READ_ERRORS, UnicodeDecodeError, BackendKeyError) as exc:
            report.errors.append((path, str(exc)))
            return
        meta, body = parse_frontmatter(text)
        if not is_tombstone(meta):
            return
        folded_into = tombstone_target(meta)
        if not folded_into:
            return
        # Already resolvable directly (the post-athenaeum#2545 stem form, or
        # a bare slug that happens to BE a real filename) — nothing to do.
        if local.probe(wiki_root / f"{folded_into}.md").is_file:
            return
        if not dangling_counted:
            report.dangling += 1
            dangling_counted = True
        candidates = find_identity_pages(folded_into, store, location=location)
        if len(candidates) != 1:
            report.ambiguous.append((name, folded_into, [c.name for c in candidates]))
            return
        new_value = candidates[0].stem
        if new_value == folded_into:
            return
        if not apply:
            report.changes.append((path, folded_into, new_value))
            return
        # Issue athenaeum#2621: never rewrite a tombstone on a read-only surface.
        require_writable_paths([path], wiki_root.parent, op="fold-target repair")
        new_meta = dict(meta) if isinstance(meta, dict) else {}
        new_meta[FOLDED_INTO_FIELD] = new_value
        try:
            view.pages.put(
                name,
                (render_frontmatter(new_meta) + body).encode("utf-8"),
                expect=found.version,
            )
        except ConflictError as exc:
            if attempt == _MAX_RETRIES - 1:
                report.errors.append((path, str(exc)))
                return
            continue
        except _REFUSALS:
            raise
        except OSError as exc:
            report.errors.append((path, str(exc)))
            return
        report.changes.append((path, folded_into, new_value))
        return
