# SPDX-License-Identifier: Apache-2.0
"""The merge provenance ledger: what each executed merge relied on (issue athenaeum#425).

One append-only file, ``wiki/_merge_provenance.jsonl``, with the writer
(:func:`record_merge_provenance`) and the reader (:func:`read_merge_provenance`)
beside the record's shape (:func:`build_merge_provenance_record`).

Layering: tier 4, records. :mod:`athenaeum.provenance` keeps the pure rules for a
claim's own ``source:``; this module keeps a stored ledger (athenaeum#3353).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from athenaeum.clock import now_iso
from athenaeum.storage import AccessDenied, BackendKeyError, append_file, local, read_file

log = logging.getLogger(__name__)


#: Schema version stamped on every record so a future reader can migrate.
#:
#: Bumped to 2 by issue athenaeum#716 (lane 716-B): a ``fold-into-existing``
#: record now carries five additional keys (``folded_sources``,
#: ``aliases_added``, ``links_rewritten``, ``canonical_content_hash``,
#: ``coordinates_widened`` — see :func:`build_merge_provenance_record`)
#: making the record SUFFICIENT to reverse the fold, per the issue's design
#: rule ("a merge may destroy renderings, never observations"). The reader
#: (:func:`read_merge_provenance`) stays tolerant of v1 records, which
#: simply lack these keys — no migration is performed on read.
MERGE_PROVENANCE_VERSION = 2


#: The ``write_kind`` of a row that says pages were taken back out of a merge (athenaeum#4558).
WRITE_KIND_UNFOLD = "unfold"

#: The ``write_kind`` of a row that says contact records were folded with a merge, of the
#: people in its ``page_uids`` (athenaeum#4558). Like the one above, it is no merge.
WRITE_KIND_CONTACTS = "contact-records"

NO_MERGE_KINDS = frozenset({WRITE_KIND_UNFOLD, WRITE_KIND_CONTACTS})

#: Sidecar filename, alongside ``_pending_merges.md`` under ``wiki/``.
MERGE_PROVENANCE_FILENAME = "_merge_provenance.jsonl"


def default_merge_provenance_path(wiki_dir: Path) -> Path:
    """Default provenance ledger path: ``<wiki_dir>/_merge_provenance.jsonl``."""
    return Path(wiki_dir) / MERGE_PROVENANCE_FILENAME


def build_merge_provenance_record(
    *,
    merge_id: str,
    write_kind: str,
    canonical_slug: str,
    source_paths: list[str],
    ts: datetime | None = None,
    auto_applied: bool = False,
    folded_sources: list[str] | None = None,
    aliases_added: list[str] | None = None,
    links_rewritten: list[dict[str, str]] | None = None,
    canonical_content_hash: str | None = None,
    coordinates_widened: dict[str, Any] | None = None,
    widen_answers: dict[str, str] | None = None,
    coordinates_kept: dict[str, Any] | None = None,
    applied: bool = True,
    error_code: str | None = None,
    canonical_aliases: list[str] | None = None,
    canonical_pre_fold_undo: str | None = None,
    canonical_text_sha256: str | None = None,
    page_uids: list[dict[str, str]] | None = None,
    unfolded: list[str] | None = None,
) -> dict[str, Any]:
    """Build one merge-provenance record.

    ``applied``/``error_code`` (issue athenaeum#2072): record a RESOLUTION
    that did not actually write the fold — today, only the
    ``fold_source_already_tombstoned`` case (a tombstoned source's
    ``folded_into`` is set once and can never be re-pointed at a different
    canonical, so the fold is permanently refused and the stale proposal is
    archived without ever running). ``applied=True`` (the default — every
    pre-athenaeum#2072 caller) omits both keys entirely, so every existing
    record stays byte-identical; a caller that passes ``applied=False``
    gets ``"applied": false`` plus the refusal's ``error_code`` written so
    an auditor reading the ledger can tell this entry apart from a record
    of an actual mutation.

    ``canonical_slug`` is the target wiki page's slug (the page the sources
    were folded/merged into). ``source_paths`` are the source memory/page
    paths the merge relied on, recorded verbatim (whatever path shape
    :class:`athenaeum.pending_merges.PendingMerge.sources` carried).

    ``auto_applied`` (issue athenaeum#602): ``True`` iff this merge was finalized by
    the T2 reasoning tier's auto-finalize path
    (:func:`athenaeum.merge_resolution.resolve_merge` called with
    ``auto_applied=True``) rather than by a human clicking approve. This is
    the SINGLE durable marker distinguishing an unreviewed, machine-approved
    write from a human-approved one — always present (default ``False``) so
    every pre-athenaeum#602 and human-approved record reads unambiguously as "a human
    approved this" and every T2 auto-finalize reads unambiguously as "nobody
    reviewed this write". See ``athenaeum decisions provenance`` (:mod:`athenaeum
    ._cmd_merges`) for the human-facing surface that renders this field.

    The five ``folded_sources``/``aliases_added``/``links_rewritten``/
    ``canonical_content_hash``/``coordinates_widened`` keyword-only
    parameters are issue athenaeum#716 (lane 716-B) additions, written on a
    ``fold-into-existing`` record so it is SUFFICIENT to reverse the
    operation (the design rule: "a merge may destroy renderings, never
    observations" — fold no longer deletes a source, it tombstones it, and
    this ledger entry is what a later ``unfold`` reads to undo the body
    overwrite, the alias grant, and the inbound-link rewrite). All five
    default to ``None`` and are OMITTED from the record (not written as
    ``null``) when ``None`` — a ``create-merged`` record, which has none of
    this fold-specific detail, stays byte-identical to a pre-athenaeum#716
    record; only a ``fold-into-existing`` caller
    (:func:`athenaeum.merge_resolution.resolve_merge`) passes them:

    - ``folded_sources``: the tombstoned source paths, canonical EXCLUDED.
    - ``aliases_added``: the slugs unioned into the canonical's ``aliases:``.
    - ``links_rewritten``: one ``{"path", "from_slug", "to_slug"}`` dict per
      inbound wikilink actually rewritten (``path`` relative to wiki_root).
    - ``canonical_content_hash``: :func:`athenaeum.content_hashing.content_hash` of
      the canonical page's text AS WRITTEN BY THIS FOLD (after the body
      write and the alias write) — the comparison basis a later unfold uses
      to decide direct-unfold vs queued-diff-proposal.
    - ``widen_answers`` (issue athenaeum#2115): ``{dimension_name:
      answer_id}`` for each coordinate whose value came from an answered
      ``fold_widen_impossible`` question; ``coordinates_kept``: ``{dimension_name:
      {"kept": value, "differing": [values]}}`` for each coordinate the
      canonical kept on a human-approved fold while sources differed.
    - ``page_uids`` (athenaeum#4462): one ``{"page", "uid"}`` per page of the fold that has
      a ``uid``, the canonical included; ``page`` is the file name stem.
    - ``unfolded`` (athenaeum#4558): on a row of the kind :data:`WRITE_KIND_UNFOLD` only, the
      pages a direct unfold takes back out of the merge *merge_id*, as its ``folded_sources``
      names them. Such a row has no ``source_paths``: it is no merge.
    - ``coordinates_widened``: ``{dimension_name: widened_coordinate}`` for
      every separator dimension this fold actually widened; ``{}`` when
      none were (e.g. all sources already shared the canonical's coordinate).
    """
    record: dict[str, Any] = {
        "v": MERGE_PROVENANCE_VERSION,
        "ts": now_iso(ts),
        "merge_id": merge_id,
        "write_kind": write_kind,
        "canonical_slug": canonical_slug,
        "source_paths": list(source_paths),
        "auto_applied": auto_applied,
    }
    if folded_sources is not None:
        record["folded_sources"] = list(folded_sources)
    if aliases_added is not None:
        record["aliases_added"] = list(aliases_added)
    if links_rewritten is not None:
        record["links_rewritten"] = list(links_rewritten)
    if canonical_content_hash is not None:
        record["canonical_content_hash"] = canonical_content_hash
    # athenaeum#4151: what unfold needs to take a fold's aliases back off the
    # canonical, and to restore it from its pre-image.
    if canonical_aliases is not None:
        record["canonical_aliases"] = list(canonical_aliases)
    if canonical_pre_fold_undo is not None:
        record["canonical_pre_fold_undo"] = canonical_pre_fold_undo
    if canonical_text_sha256 is not None:
        record["canonical_text_sha256"] = canonical_text_sha256
    # athenaeum#4462: an undone fold is still recognized after a page got a new file name.
    if page_uids:
        record["page_uids"] = [dict(entry) for entry in page_uids]
    if unfolded is not None:
        record["unfolded"] = list(unfolded)
    if not applied:
        record["applied"] = False
        if error_code is not None:
            record["error_code"] = error_code
    if coordinates_widened is not None:
        record["coordinates_widened"] = dict(coordinates_widened)
    # Issue athenaeum#2115: omitted unless non-empty, so every record that
    # predates (or does not need) them stays byte-identical.
    if widen_answers:
        record["widen_answers"] = dict(widen_answers)
    if coordinates_kept:
        record["coordinates_kept"] = dict(coordinates_kept)
    return record


def _append_jsonl_line(path: Path, line: str) -> None:
    """Append one line to *path* durably (``O_APPEND`` + fsync), via
    :func:`athenaeum.storage.append_file` — one ``O_APPEND`` write and an fsync, a new
    file ``0644``, as the shared ``append_line_durable`` it replaces made it (design note
    §2.4 / §6.2)."""
    append_file(path, line.encode("utf-8"), whole_lines=True)


def _is_refusal(exc: BaseException) -> bool:
    """Whether *exc* is a storage refusal, which is a decision and never an I/O failure."""
    return isinstance(exc, (AccessDenied, BackendKeyError, local.LocalRefusal))


def record_merge_provenance(
    wiki_dir: Path,
    *,
    merge_id: str,
    write_kind: str,
    canonical_slug: str,
    source_paths: list[str],
    provenance_path: Path | None = None,
    ts: datetime | None = None,
    auto_applied: bool = False,
    folded_sources: list[str] | None = None,
    aliases_added: list[str] | None = None,
    links_rewritten: list[dict[str, str]] | None = None,
    canonical_content_hash: str | None = None,
    coordinates_widened: dict[str, Any] | None = None,
    widen_answers: dict[str, str] | None = None,
    coordinates_kept: dict[str, Any] | None = None,
    applied: bool = True,
    error_code: str | None = None,
    canonical_aliases: list[str] | None = None,
    canonical_pre_fold_undo: str | None = None,
    canonical_text_sha256: str | None = None,
    page_uids: list[dict[str, str]] | None = None,
    unfolded: list[str] | None = None,
) -> bool:
    """Append one provenance record for an executed merge. Best-effort.

    ``applied``/``error_code`` (issue athenaeum#2072): forwarded verbatim to
    :func:`build_merge_provenance_record` — see that function's docstring.
    ``applied=True`` (the default) omits both from the record, so every
    pre-athenaeum#2072 caller is unaffected.

    Called from :func:`athenaeum.merge_resolution.resolve_merge` on a
    successful ``approve`` (both write kinds). Never raises on an I/O failure, but a storage
    refusal (``LocalRefusal``, ``AccessDenied``, ``BackendKeyError``) propagates — a provenance
    write must not block the merge whose file-level side effects have
    already happened by the time this runs; failures are logged and
    swallowed, mirroring the spend ledger's crash-safety discipline.
    Returns ``True`` when a record was written.

    ``auto_applied`` (issue athenaeum#602): forwarded verbatim to
    :func:`build_merge_provenance_record` — see that function's docstring.

    ``folded_sources``/``aliases_added``/``links_rewritten``/
    ``canonical_content_hash``/``coordinates_widened`` (issue athenaeum#716,
    lane 716-B): forwarded verbatim to :func:`build_merge_provenance_record`
    — see that function's docstring. All default to ``None`` (omitted from
    the record), so a ``create-merged`` caller is unaffected.
    """
    try:
        record = build_merge_provenance_record(
            merge_id=merge_id,
            write_kind=write_kind,
            canonical_slug=canonical_slug,
            source_paths=source_paths,
            ts=ts,
            auto_applied=auto_applied,
            folded_sources=folded_sources,
            aliases_added=aliases_added,
            links_rewritten=links_rewritten,
            canonical_content_hash=canonical_content_hash,
            coordinates_widened=coordinates_widened,
            widen_answers=widen_answers,
            coordinates_kept=coordinates_kept,
            applied=applied,
            error_code=error_code,
            canonical_aliases=canonical_aliases,
            canonical_pre_fold_undo=canonical_pre_fold_undo,
            canonical_text_sha256=canonical_text_sha256,
            page_uids=page_uids,
            unfolded=unfolded,
        )
        target = (
            provenance_path
            if provenance_path is not None
            else default_merge_provenance_path(wiki_dir)
        )
        _append_jsonl_line(target, json.dumps(record, separators=(",", ":")) + "\n")
        return True
    except Exception as exc:  # a ledger write must never break a merge
        if _is_refusal(exc):
            # A storage refusal is a decision, not an I/O failure: it is never swallowed.
            raise
        log.debug(
            "merge provenance ledger write skipped (%s): %s", type(exc).__name__, exc
        )
        return False


def read_merge_provenance(
    wiki_dir: Path,
    *,
    provenance_path: Path | None = None,
    canonical_slug: str | None = None,
    merge_id: str | None = None,
) -> list[dict[str, Any]]:
    """Read merge-provenance records, tolerating a torn/partial trailing line.

    Optional ``canonical_slug`` / ``merge_id`` filter the returned records
    (exact match). Returns ``[]`` when the ledger does not exist. Malformed
    lines (a crash mid-write, or hand-editing) are skipped, not fatal.
    """
    target = (
        provenance_path
        if provenance_path is not None
        else default_merge_provenance_path(wiki_dir)
    )
    try:
        raw = read_file(target)
        if raw is None:
            return []
        raw_text = raw.decode("utf-8")
    except OSError as exc:
        if _is_refusal(exc):
            raise
        return []
    records: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn trailing write or hand-edit; skip
        if not isinstance(record, dict):
            continue
        if canonical_slug is not None and record.get("canonical_slug") != canonical_slug:
            continue
        if merge_id is not None and record.get("merge_id") != merge_id:
            continue
        records.append(record)
    return records


def people_with_folded_records(wiki_dir: Path) -> set[str]:
    """Whose contact records a merge folded (athenaeum#4558): the uids of those who were merged
    away, and the page names of those who stayed."""
    out: set[str] = set()
    for row in read_merge_provenance(wiki_dir):
        if row.get("write_kind") == WRITE_KIND_CONTACTS:
            out.add(str(row.get("canonical_slug") or ""))
            uids = (e.get("uid") for e in row.get("page_uids") or [] if isinstance(e, dict))
            out |= {str(uid or "") for uid in uids}
    return out - {""}
