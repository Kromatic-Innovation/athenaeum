# SPDX-License-Identifier: Apache-2.0
"""Merge-queue maintenance verbs, registered under ``athenaeum decisions``.

Handlers and argparse builders for the five maintenance commands over the
resolver's merge-proposal sidecar (``wiki/_pending_merges.md``) and its
executed-merge ledger (``wiki/_merge_provenance.jsonl``):

- ``provenance``  EXECUTED merges from ``wiki/_merge_provenance.jsonl``
                   (issue athenaeum#425) — which source pages a merge relied on,
                   queryable by ``--canonical-slug`` / ``--merge-id``.
- ``revalidate``  re-validate existing unresolved proposals against the
                   CURRENT suppression gate and archive stale ones (issue
                   athenaeum#481). Also archives a proposal whose sources were
                   ALL folded into its own target as satisfied, distinct from
                   one that's genuinely stale (issue athenaeum#2522). Dry-run
                   by default; ``--apply`` writes.
- ``recompare``   re-run the five-verdict comparator over every unresolved
                   proposal and ledger a verdict per source pair (issue
                   athenaeum#715). Dry-run by default; ``--apply`` writes to the
                   LEDGER only — never to ``_pending_merges.md``.
- ``scrub-pii``   redact contact data out of proposal bodies IN PLACE
                   (issue athenaeum#1276) — a zero-LLM purge path, so a stale
                   ``draft_merged_body`` left behind by ``storage migrate-pii``
                   can be cleaned without approving, rejecting or withdrawing
                   the merge, and without paying for a nightly ``run``.
                   Dry-run by default; ``--apply`` writes.
- ``propose-fold`` propose folding source pages INTO a named canonical page
                   (issue athenaeum#747) — the operator-facing entry point for
                   the fold path, deriving merge_target_name / write_kind so
                   no hand-built proposal is needed. Dry-run by default;
                   ``--apply`` queues via the existing ``write_pending_merge``.

These verbs were reachable as ``athenaeum merges <verb>`` until issue
athenaeum#2456 moved them wholesale under ``athenaeum decisions`` (same
flags, output and exit codes), and issue athenaeum#2457 then removed the
``merges`` noun outright in 0.24.0 along with the ``questions`` noun. This
module keeps the handlers and the ``_add_*_subparser`` builders;
:mod:`athenaeum._cmd_decisions` is their only registrar, and the
list/next/count views of the queue live there, in the unified decisions
listing. The browse-the-queue rendering this module used to own
(``list``/``next``/``count`` over ``_pending_merges.md``) is gone with the
noun — :func:`athenaeum.decisions.list_pending_decisions` serves it.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import cost
down.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _resolve_knowledge_root,
    _resolve_wiki_root,
    add_path_json_args,
    exit_when_compile_disabled,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.merge_provenance import NO_MERGE_KINDS, read_merge_provenance
from athenaeum.models import match_frontmatter
from athenaeum.pending_merges import (
    _universal_newlines,
    is_file,
    list_files,
    read_file_text,
    resolved_path,
)
from athenaeum.queue_file import QueueUnreadable, require
from athenaeum.queue_scrub import QueueScrub, queue_path, scrub_queue
from athenaeum.storage import (
    BackendKeyError,
    ConflictError,
    facade_for,
    load_config,
    local,
)

if TYPE_CHECKING:
    from athenaeum.pending_merges import RevalidationResult
    from athenaeum.queue_tombstones import QueueRetirementResult
    from athenaeum.storage import RunLock, StorageFacade


def _frontmatter_block(text: str) -> str | None:
    """The leading ``---`` frontmatter block of *text* VERBATIM, or ``None``.

    The returned block includes its closing ``---`` delimiter line, so
    ``block + body`` reconstructs a page byte-for-byte. ``None`` means *text*
    carries no leading frontmatter block at all — the body-only shape
    (issue athenaeum#2125).
    """
    match = match_frontmatter(text)
    return None if match is None else text[: match.end()]


def _uid_text(value: object) -> str:
    """A frontmatter ``uid:`` as comparable text — ``""`` when absent.

    ``parse_frontmatter`` already coerces an all-decimal uid loaded as ``int``
    back to ``str``; this only normalises surrounding whitespace and the
    absent case, so "no uid" compares equal to "no uid" and unequal to any
    real one (issue athenaeum#2125 AC2).
    """
    return "" if value is None else str(value).strip()


def _format_provenance_record(record: dict) -> str:
    """Human-readable rendering for one executed-merge provenance record."""
    lines = [
        f"## [{record.get('ts', '?')}] merge {record.get('merge_id', '?')} "
        f"({record.get('write_kind', '?')})",
        f"  canonical: {record.get('canonical_slug', '?')}",
        "  sources:",
    ]
    for src in record.get("source_paths") or []:
        lines.append(f"    - {src}")
    return "\n".join(lines)


def _resolve_wiki_page(store: StorageFacade, ref: str) -> Path | None:
    """Resolve an operator-supplied page reference to an existing wiki file.

    Accepts a bare slug (``maria-springer``), a slugged filename
    (``maria-springer.md``), or a path (absolute, or relative to the wiki
    root / cwd). Returns the resolved existing file, or ``None`` when no
    candidate exists (issue athenaeum#747).
    """
    wiki_root = store.directory("wiki")
    candidates: list[Path] = []
    p = Path(ref)
    if p.is_absolute():
        candidates.append(p)
    else:
        candidates.append(wiki_root / ref)
        if not ref.endswith(".md"):
            candidates.append(wiki_root / f"{ref}.md")
        candidates.append(p)
    for c in candidates:
        if is_file(c):
            return resolved_path(c)
    return None


def _resolve_page_by_uid(store: StorageFacade, ref: str) -> list[Path]:
    """Live pages whose own ``uid:`` equals *ref* (issue athenaeum#2082).

    Looks only at ``<ref>-*.md`` files and ignores tombstones (``status:
    folded``), so a bare uid names the one live page it identifies. Returns
    every live match so the caller can refuse a genuinely ambiguous uid.
    """
    wiki_root = store.directory("wiki")
    from athenaeum.models import is_tombstone, parse_frontmatter

    if not ref or "/" in ref or ref.endswith(".md"):
        return []
    live: list[Path] = []
    try:
        matches = [
            m
            for m in list_files(storage.dir_view(wiki_root), recursive=False)
            if fnmatch.fnmatchcase(m.name, f"{ref}-*.md")
        ]
    except (OSError, local.LocalRefusal, BackendKeyError):
        return []
    for m in matches:
        if m.name.startswith("_"):
            continue
        try:
            meta, _ = parse_frontmatter(read_file_text(m))
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            continue
        if not isinstance(meta, dict) or str(meta.get("uid", "")).strip() != ref:
            continue
        if is_tombstone(meta):
            continue
        live.append(resolved_path(m))
    return live


def _cmd_propose_fold(args: argparse.Namespace) -> int:
    """``athenaeum decisions propose-fold --into A --source B [--source C ...]``.

    Operator-facing entry point for the fold path (issue athenaeum#747). Proposes
    folding one or more source pages INTO a named canonical page, deriving
    every field the fold mechanics depend on so a hand-constructed proposal —
    the exact origin of the athenaeum#748 ``write_kind`` misclassification — is
    unnecessary:

    - ``merge_target_name`` is read from the canonical page's ``name:``
      frontmatter (never taken as a string), so the target slug and the page
      cannot disagree.
    - ``write_kind`` is DERIVED by :func:`write_pending_merge` (athenaeum#748),
      never accepted from the caller.
    - ``draft_merged_body`` defaults to the canonical page's current text
      VERBATIM (a fold's value is alias bookkeeping + source deletion, not a
      body rewrite); ``--draft-file`` overrides for a genuine content merge.
      That draft is whole PAGE text — frontmatter included — because
      ``resolve_merge`` writes it as the page; issue athenaeum#2125 therefore
      accepts both shapes explicitly: a frontmatter-less file is a body-only
      override that INHERITS the canonical's frontmatter verbatim, and a file
      that does carry frontmatter must agree with the canonical on ``uid:``.

    Dry-run by default (writes nothing, prints the plan); ``--apply`` queues
    the proposal via the existing :func:`write_pending_merge` path. Approval
    stays the separate, unchanged ``resolve_merge`` step — no second write
    path is introduced.
    """
    from athenaeum.audit_on_touch import audit_on_touch
    from athenaeum.merge_privacy import merge_texts
    from athenaeum.models import is_tombstone, parse_frontmatter, slugify
    from athenaeum.pending_merges import (
        classify_write_kind,
        filename_slug_by_uid,
        find_fold_target_collisions,
        find_merge_rejection_conflict,
        fold_key_for_canonical,
        identity_slug,
        merge_proposal_id,
        parse_pending_merges,
        write_pending_merge,
    )

    wiki_root = _resolve_wiki_root(args)

    # athenaeum#3919: the write-kind classification reads the wiki through the store.
    # Opened at the first use, after every argument check has passed.
    _opened: list[Any] = []

    def _store() -> Any:
        if not _opened:
            knowledge_root = _resolve_knowledge_root(args)
            _opened.append(facade_for(knowledge_root, load_config(knowledge_root)))
        return _opened[0]

    def _wiki_view() -> storage.Resolved:
        """The store and location the collision check reads the wiki through.

        Called only after the page references resolved (``tests/test_hubs_store_forwarding_3919``
        pins that no store opens before). An invalid storage configuration stops it, as it
        stops :func:`_store` (athenaeum#4109).
        """
        return storage.Resolved(_store(), None)

    def _fail(message: str) -> int:
        if args.json:
            sys.stdout.write(json.dumps({"ok": False, "error": message}) + "\n")
        else:
            print(f"error: {message}", file=sys.stderr)
        return 2

    # 1. Resolve the canonical --into page.
    def _resolve_ref(flag: str, ref: str) -> Path | str:
        """Path of the live page *ref* names, or an error message string.

        Issue athenaeum#2082: an exact path/slug resolves as before; failing
        that a bare ``uid:`` resolves to the ONE live page carrying it
        (tombstones ignored). A tombstone named explicitly is refused — it
        is a redirect, never a fold participant.
        """
        found = _resolve_wiki_page(storage.facade_for(wiki_root.parent), ref)
        if found is None:
            by_uid = _resolve_page_by_uid(storage.facade_for(wiki_root.parent), ref)
            if len(by_uid) > 1:
                return (
                    f"{flag} {ref!r} is ambiguous: uid matches "
                    + ", ".join(p.name for p in by_uid)
                    + ". Pass the exact `<uid>-<slug>.md` path."
                )
            if not by_uid:
                return f"{flag} {ref!r} is not an existing wiki page under {wiki_root}"
            found = by_uid[0]
        found_meta, _ = parse_frontmatter(read_file_text(found))
        if is_tombstone(found_meta):
            return (
                f"{flag} {ref!r} is a tombstone ({found.name} has `status: folded`); "
                "point it at the live page it was folded into."
            )
        return found

    resolved_into = _resolve_ref("--into", args.into)
    if isinstance(resolved_into, str):
        return _fail(resolved_into)
    into_path = resolved_into

    into_meta, _ = parse_frontmatter(read_file_text(into_path))
    name = into_meta.get("name") if isinstance(into_meta, dict) else None
    if not name or not str(name).strip():
        return _fail(
            f"canonical page {into_path} has no usable `name:` frontmatter to "
            "derive the merge target name from"
        )
    merge_target_name = str(name)
    target_slug = slugify(merge_target_name)
    notes: list[str] = []
    display_name: str | None = None

    # The fold classifies by slugify(name); the canonical page's own
    # filename must resolve back to this SAME page by identity (bare-slug,
    # or `<uid>-<slug>.md` keyed on its own `uid:`). A page whose filename
    # matches neither form can't be trusted to be the one true page for this
    # slug — refuse with a clear, actionable error rather than queue a
    # proposal that will not fold — this is the athenaeum#748 misclassification,
    # prevented at proposal time.
    #
    # Issue athenaeum#2082: identity is the uid, not the slug. A page renamed
    # in place (`81461ddb-alissa.md`, now `name: Alissa Hsu Lynch`) whose
    # filename prefix is its OWN `uid:` is accepted; the fold is then keyed on
    # the FILENAME slug — the one `resolve_merge` can find it by — and the
    # drift is recorded as a note on the proposal.
    if identity_slug(into_path, into_meta) != target_slug:
        drift_slug = filename_slug_by_uid(into_path, into_meta)
        if drift_slug is None:
            bare_form = f"{target_slug}.md"
            return _fail(
                f"canonical page {into_path.name} has name {merge_target_name!r}, "
                f"which slugifies to {target_slug!r}, but the page's filename is "
                f"neither {bare_form!r} nor `<uid>-{target_slug}.md` for its own "
                "`uid:` frontmatter. Point --into at the page whose filename "
                "matches its own `uid:`/`name:` identity before folding."
            )
        notes.append(
            f"name/slug drift: canonical {into_path.name} has name "
            f"{merge_target_name!r} (slug {target_slug!r}) but its filename slug "
            f"is {drift_slug!r}; identified by uid, fold keyed on {drift_slug!r}."
        )
        merge_target_name = drift_slug
        target_slug = drift_slug

    # 2. Resolve the source pages.
    source_paths: list[Path] = []
    for s in args.source:
        resolved_sp = _resolve_ref("--source", s)
        if isinstance(resolved_sp, str):
            return _fail(resolved_sp)
        sp = resolved_sp
        if sp == into_path:
            return _fail(
                f"--source {s!r} is the same page as --into; a page cannot be folded into itself"
            )
        source_paths.append(sp)

    # Ambiguity guard (issue athenaeum#1635): refuse if ANOTHER live page also
    # identity-resolves to this same slug — e.g. both a bare-slug file and a
    # uid-prefixed file exist for the same name, or two uid-prefixed pages
    # share a name. Only one file can be the fold target for this slug, so a
    # second candidate makes the target genuinely ambiguous: name both
    # colliding pages rather than silently picking one. Issue athenaeum#2118:
    # the ``--source`` pages are being folded away, so they cannot make
    # their own target ambiguous and are excluded. Issue athenaeum#2518
    # factored the detection itself out to
    # :func:`athenaeum.pending_merges.find_fold_target_collisions` so the
    # fold-QUESTION answer path (``_cmd_pending._resolve_fold_question``)
    # gets the identical guard instead of a second hand-rolled copy.
    wiki_at = _wiki_view()
    colliding = find_fold_target_collisions(
        merge_target_name,
        wiki_at.store,
        canonical_path=into_path,
        other_paths=source_paths,
        location=wiki_at.location,
    )
    if colliding:
        others = ", ".join(colliding)
        # Issue athenaeum#2118: a canonical named by its exact `<uid>-<slug>.md`
        # filename (prefix == its own `uid:`) is unambiguous by filename STEM,
        # which is how the nightly name-collision path keys the same shape.
        # A bare-slug canonical has no such handle and stays refused.
        if filename_slug_by_uid(into_path, into_meta) is None:
            return _fail(
                f"canonical target {target_slug!r} is ambiguous: {into_path.name} "
                f"and {others} both resolve to it. Refusing to guess which page "
                "is canonical."
            )
        stem = into_path.stem
        # Mirror name_collisions._canonical_resolves_by_stem: the stem must
        # resolve back to the canonical's own file at approve time.
        stem_path = wiki_root / f"{slugify(stem)}.md"
        if (
            resolved_path(stem_path) != into_path
            or classify_write_kind(stem, _store()) != "fold-into-existing"
        ):
            return _fail(
                f"canonical target {target_slug!r} is ambiguous ({others} also "
                f"resolve to it) and the filename stem {stem!r} does not resolve "
                f"to {into_path.name}; refusing to guess which page is canonical."
            )
        notes.append(
            f"name collision: live page(s) {others} also own slug "
            f"{target_slug!r}; fold keyed on filename stem {stem!r} "
            "(as the nightly name-collision path does)."
        )
        merge_target_name = stem
        display_name = str(name)
    else:
        # Issue athenaeum#4043: a SOURCE sharing the slug is excluded from the
        # collision set above, but at approve time the target is still the
        # first page that owns the slug, so a source that sorts first would
        # be kept and the canonical page tombstoned into it. Key the fold on
        # the canonical page's filename stem instead, and refuse where the
        # stem does not resolve back to the canonical page.
        key, shared = fold_key_for_canonical(
            merge_target_name,
            wiki_at.store,
            canonical_path=into_path,
            source_paths=source_paths,
            location=wiki_at.location,
        )
        if key is None:
            return _fail(
                f"canonical target {target_slug!r} is ambiguous: --source page(s) "
                f"{', '.join(shared)} also resolve to it and the filename stem "
                f"{into_path.stem!r} does not resolve to {into_path.name}; "
                "refusing to guess which page is canonical."
            )
        if key != merge_target_name:
            notes.append(
                f"name collision: source page(s) {', '.join(shared)} also own slug "
                f"{target_slug!r}; fold keyed on filename stem {key!r} so the "
                f"fold keeps {into_path.name}."
            )
            merge_target_name = key
            display_name = str(name)

    # Sources are [canonical, *folded] — the canonical reappears in its own
    # source set (harmless: the fold write path excludes it from deletion).
    sources = [str(into_path)] + [str(p) for p in source_paths]

    # Issue athenaeum#2546 ("honoured everywhere" — propose-fold's own
    # refusal): refuse at PROPOSAL time, before anything is queued, when
    # --into and any --source (or two --sources) are linked by
    # merge_rejected_with — directly, or through a fold chain (alias-aware,
    # so a link against either page's pre-rename/pre-fold identity still
    # matches). Checked on both dry-run and --apply, same as every other
    # refusal above.
    #
    # Cooldown-aware (issue athenaeum#2546 review finding), consistent with
    # the wiki-dedupe clusterer and the fold-apply preflight below it in
    # pending_merges.py: "proposed again" after the configured
    # rejected_merge_cooldown_days lapses (issue athenaeum#2077) is exactly
    # what the nightly clusterer already does for the identical pair, so an
    # operator-driven propose-fold refusing unconditionally here would be
    # STRICTER than the automatic path for the same pair.
    conflict = find_merge_rejection_conflict([into_path, *source_paths])
    if conflict is not None:
        a, b = conflict
        from athenaeum.prior_rulings import rejection_still_binds

        binding_res = _wiki_view()
        if rejection_still_binds(
            binding_res.store,
            a.name,
            b.name,
            config=load_config(args.path),
            location=binding_res.location,
        ):
            return _fail(
                f"{a.name} and {b.name} are linked by merge_rejected_with (an "
                "operator previously rejected merging them); refusing to "
                "propose a fold that would unite them, directly or through this "
                "fold chain. Revoke the link first (athenaeum decisions "
                "revoke-merge-rejection) if the ruling no longer applies."
            )

    # 3. Draft page text — verbatim canonical text unless overridden.
    #
    # Issue athenaeum#2125: ``draft_merged_body`` is whole PAGE text
    # (frontmatter + body), not the body — ``resolve_merge`` writes it as the
    # page before stamping aliases. The flag's help called it a "body", so a
    # body-only ``--draft-file`` silently dropped the canonical's ``uid``,
    # ``type``, ``access``, ``tags`` and friends on approve, which makes the
    # page invisible to typed recall and non-public to the egress gate. Both
    # shapes are now explicit: a frontmatter-less draft inherits the
    # canonical's frontmatter verbatim, and a draft that carries frontmatter
    # must keep the canonical's identity (``uid:``) or it is refused here,
    # at proposal time, rather than degrading a page at approve time.
    canonical_text = read_file_text(into_path)
    if args.draft_file:
        draft_path = Path(args.draft_file).expanduser()
        if not local.probe(draft_path).is_file:
            return _fail(f"--draft-file {args.draft_file!r} does not exist")
        draft_text = _universal_newlines(local.export(draft_path).read().decode("utf-8"))
        if _frontmatter_block(draft_text) is None:
            # The `name:` guard above already refused any canonical without a
            # loadable frontmatter block, so there is always one to inherit;
            # the `or ""` keeps that an inheritance of nothing rather than a
            # second refusal path nothing can reach.
            canonical_block = _frontmatter_block(canonical_text) or ""
            if canonical_block and not canonical_block.endswith("\n"):
                canonical_block += "\n"
            draft_merged_body = canonical_block + draft_text
            draft_source = f"{draft_path} — body-only (canonical frontmatter inherited)"
        else:
            draft_meta, _ = parse_frontmatter(draft_text)
            draft_uid = _uid_text(draft_meta.get("uid") if isinstance(draft_meta, dict) else None)
            canonical_uid = _uid_text(into_meta.get("uid") if isinstance(into_meta, dict) else None)
            if draft_uid != canonical_uid:
                return _fail(
                    f"--draft-file {args.draft_file!r} carries frontmatter with uid "
                    f"{draft_uid or '(none)'}, but canonical page {into_path.name} has uid "
                    f"{canonical_uid or '(none)'}. A full-page draft must keep the "
                    "canonical's identity; drop the draft's frontmatter block to pass a "
                    "body-only draft that inherits it instead."
                )
            draft_merged_body = draft_text
            draft_source = f"{draft_path} — full page"
    else:
        draft_merged_body = canonical_text
        draft_source = "canonical page (verbatim)"

    derived_write_kind = classify_write_kind(merge_target_name, _store())
    merges_path = wiki_root / "_pending_merges.md"
    merge_id, undone = merge_proposal_id(wiki_root, sources, merge_target_name)
    if undone:
        notes.append(f"this merge was made before as {undone} and undone.")
    rationale = (
        args.rationale
        or f"Operator-proposed fold of {len(source_paths)} page(s) into "
        f"{merge_target_name!r} via `merges propose-fold`."
    )
    if notes:
        rationale = rationale + " Note: " + " ".join(notes)

    plan = {
        "ok": True,
        "applied": bool(args.apply),
        "id": merge_id,
        "merge_target_name": merge_target_name,
        "display_name": display_name,
        "canonical_page": str(into_path),
        "sources": sources,
        "folded_sources": [str(p) for p in source_paths],
        "write_kind": derived_write_kind,
        "draft_source": draft_source,
        "rationale": rationale,
        "notes": notes,
    }

    def _on_file() -> Any:
        return next((pm for pm in parse_pending_merges(merges_path) if pm.id == merge_id), None)

    earlier = _on_file()
    if earlier is not None and earlier.resolved:
        # athenaeum#4462: the writer skips an id it has seen, so nothing would be queued.
        return _fail(
            f"nothing queued: this fold was already proposed as {merge_id} and answered "
            f"({earlier.decision or 'no decision recorded'}). `athenaeum ingest-merges` moves "
            "answered proposals to the archive; after that it can be proposed again."
        )

    if not args.apply:
        if args.json:
            sys.stdout.write(json.dumps(plan) + "\n")
            return 0
        print(f"Dry-run — proposing fold into {merge_target_name!r}:")
        print(f"  canonical page: {into_path}")
        print(f"  derived write_kind: {derived_write_kind}")
        for note in notes:
            print(f"  note: {note}")
        print(f"  draft page text: {draft_source}")
        print("  folded sources:")
        for p in source_paths:
            print(f"    - {p}")
        print("\nNo changes written. Re-run with --apply to queue the proposal.")
        return 0

    try:
        write_pending_merge(
            merges_path,
            audit=audit_on_touch,
            withhold=merge_texts,
            merge_target_name=merge_target_name,
            sources=sources,
            rationale=rationale,
            draft_merged_body=draft_merged_body,
            confidence=1.0,
            write_kind=None,  # derived (athenaeum#748) — never taken from the caller
            display_name=display_name,
            store=_store(),
        )
    except ValueError as exc:
        return _fail(str(exc))
    queued = _on_file()
    if queued is None or queued.resolved:
        return _fail(f"nothing queued: proposal {merge_id} is not open; one of the pages changed")

    if args.json:
        sys.stdout.write(json.dumps(plan) + "\n")
        return 0
    print(
        f"Queued fold proposal {merge_id} into {merge_target_name!r} "
        f"({len(source_paths)} source(s)). Approve with the resolver "
        "(`resolve_merge`) — approval is unchanged."
    )
    return 0


def _cmd_revoke_merge_rejection(args: argparse.Namespace) -> int:
    """``athenaeum decisions revoke-merge-rejection --a PAGE --b PAGE``.

    Issue athenaeum#2546 AC3: an explicit operator action that reverses a
    ``resolve_merge(reject)`` ruling (the ``merge_rejected_with:`` link
    recorded on both pages, athenaeum#715/athenaeum#2546) — the "equivalent
    documented path" to ``decisions challenge-coordinate``, which is
    purpose-built to stale-mark comparator verdicts whose basis names a
    revoked COORDINATE answer (issue athenaeum#1994/#717) and has no
    concept of a declared-relationship frontmatter field to reuse here.

    Removes, from EACH page that carries one, the ``merge_rejected_with:``
    entry naming the OTHER page BY EITHER SIDE'S FULL IDENTITY (its current
    ``name:`` OR any of its ``aliases:``) — not just the current name.
    Without that widening, a link written against a page's PRE-rename name
    would be unrevocable by naming the page's new identity: the reading
    path (:func:`athenaeum.declared_relationships.declared_relationship`)
    is alias-aware so the link keeps being honoured forever, but a
    current-name-only strip here could never find the old-named entry to
    remove it — exactly the asymmetry this command exists to avoid. Reuses
    :func:`athenaeum.declared_relationships.identity_slugs` rather than
    re-deriving the union.

    Dry-run by default — prints what WOULD change, writes nothing;
    ``--apply`` writes. Refuses (exit 2) when neither page carries a link
    naming the other, so a typo'd pair never silently reports success.
    """
    from athenaeum.declared_relationships import DeclaredRelationshipFacts, identity_slugs
    from athenaeum.models import parse_frontmatter, render_frontmatter, slugify
    from athenaeum.pending_merges import cas_rewrite

    wiki_root = _resolve_wiki_root(args)

    def _fail(message: str) -> int:
        if args.json:
            sys.stdout.write(json.dumps({"ok": False, "error": message}) + "\n")
        else:
            print(f"error: {message}", file=sys.stderr)
        return 2

    def _resolve(flag: str, ref: str) -> Path | str:
        found = _resolve_wiki_page(storage.facade_for(wiki_root.parent), ref)
        if found is None:
            by_uid = _resolve_page_by_uid(storage.facade_for(wiki_root.parent), ref)
            if len(by_uid) > 1:
                return f"{flag} {ref!r} is ambiguous: uid matches " + ", ".join(
                    p.name for p in by_uid
                )
            if not by_uid:
                return f"{flag} {ref!r} is not an existing wiki page under {wiki_root}"
            found = by_uid[0]
        return found

    resolved_a = _resolve("--a", args.a)
    if isinstance(resolved_a, str):
        return _fail(resolved_a)
    resolved_b = _resolve("--b", args.b)
    if isinstance(resolved_b, str):
        return _fail(resolved_b)
    path_a, path_b = resolved_a, resolved_b
    if path_a == path_b:
        return _fail("--a and --b name the same page")

    def _meta_and_identity(path: Path) -> tuple[dict, set[str]]:
        meta, _ = parse_frontmatter(read_file_text(path))
        if not isinstance(meta, dict):
            meta = {}
        name = meta.get("name")
        aliases_raw = meta.get("aliases")
        aliases = (
            [str(x) for x in aliases_raw if isinstance(x, str)]
            if isinstance(aliases_raw, list)
            else []
        )
        facts = DeclaredRelationshipFacts(
            name=str(name) if isinstance(name, str) and name.strip() else path.stem,
            aliases=aliases,
        )
        return meta, identity_slugs(facts)

    meta_a, identity_a = _meta_and_identity(path_a)
    meta_b, identity_b = _meta_and_identity(path_b)

    def _drop_entry(meta: dict, other_identity: set[str]) -> tuple[dict, bool]:
        raw = meta.get("merge_rejected_with")
        if not isinstance(raw, list):
            return meta, False
        kept = [r for r in raw if slugify(str(r)) not in other_identity]
        if len(kept) == len(raw):
            return meta, False
        new_meta = dict(meta)
        if kept:
            new_meta["merge_rejected_with"] = kept
        else:
            new_meta.pop("merge_rejected_with", None)
        return new_meta, True

    new_meta_a, changed_a = _drop_entry(meta_a, identity_b)
    new_meta_b, changed_b = _drop_entry(meta_b, identity_a)

    if not changed_a and not changed_b:
        return _fail(
            f"{path_a.name} and {path_b.name} carry no merge_rejected_with "
            "link naming each other; nothing to revoke"
        )

    plan = {
        "ok": True,
        "applied": bool(args.apply),
        "a": str(path_a),
        "b": str(path_b),
        "a_changed": changed_a,
        "b_changed": changed_b,
    }
    if args.apply:

        def _revoke(other_identity: set[str]) -> Callable[[str | None], str | None]:
            def rewrite(current: str | None) -> str | None:
                # Built from the page as it is when written, so an edit made since
                # the plan above was drawn up is kept.
                if current is None:
                    return None
                current_meta, current_body = parse_frontmatter(current)
                if not isinstance(current_meta, dict):
                    current_meta = {}
                new_meta, changed = _drop_entry(current_meta, other_identity)
                return render_frontmatter(new_meta) + current_body if changed else None

            return rewrite

        if changed_a:
            cas_rewrite(path_a, _revoke(identity_b))
        if changed_b:
            cas_rewrite(path_b, _revoke(identity_a))

    if args.json:
        sys.stdout.write(json.dumps(plan) + "\n")
        return 0
    verb = "Revoked" if args.apply else "Would revoke"
    print(f"{verb} the merge_rejected_with link between {path_a.name} and {path_b.name}.")
    return 0


def _report_revalidate_locked(
    args: argparse.Namespace, merges: "RevalidationResult", queue: "QueueRetirementResult"
) -> None:
    """Say what a locked-out ``revalidate --apply`` left undone: all of it."""
    proposals = [r.id for r in merges.retired] + [s.id for s in merges.satisfied]
    pending = {
        "merge_proposals": proposals,
        "items": [i.id for i in (*queue.retired, *queue.trimmed)],
    }
    if args.json:
        payload = {"applied": False, "error": "lock_held", "done": [], "not_done": pending}
        sys.stdout.write(json.dumps(payload) + "\n")
        return
    print(
        f"Nothing was changed: the run lock is held. Not done: "
        f"{len(pending['merge_proposals'])} merge proposal(s), "
        f"{len(pending['items'])} queue item(s)."
    )


def _cmd_revalidate(args: argparse.Namespace) -> int:
    """``athenaeum decisions revalidate [--apply]`` — issue athenaeum#481.

    Re-validate existing unresolved ``_pending_merges.md`` blocks against the
    CURRENT suppression gate and archive stale ones. Dry-run by default,
    mirroring ``authority convert``'s shape: it reports what WOULD be retired
    and writes nothing unless ``--apply`` is passed.
    """
    from athenaeum.pending_merges import revalidate_pending_merges
    from athenaeum.queue_tombstones import reopen_pairs, retire_tombstoned_items

    knowledge_root = resolved_path(
        (getattr(args, "path", None) or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    )
    merges_path = knowledge_root / "wiki" / "_pending_merges.md"
    config = load_config(knowledge_root)
    apply = getattr(args, "apply", False)

    opened = storage.facade_for(knowledge_root, config)
    wiki = storage.dir_view(knowledge_root / "wiki")
    # athenaeum#4154: the same question for coordinate batches and
    # comparator-raised questions.
    queue = retire_tombstoned_items(wiki)
    lock: "RunLock | None" = None
    if apply and (queue.retired or queue.trimmed):
        # Taken before anything is written, so a held lock leaves nothing half done.
        acquired = _acquire_or_exit(opened, args, config)
        if isinstance(acquired, int):
            try:
                left = revalidate_pending_merges(merges_path, store=opened, config=config)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            _report_revalidate_locked(args, left, queue)
            return acquired
        lock = acquired
    try:
        result = revalidate_pending_merges(
            merges_path, store=opened, config=config, apply=apply
        )
        if lock is not None:
            held = lock
            queue = retire_tombstoned_items(
                wiki,
                apply=True,
                before_rewrite=lambda r: reopen_pairs(opened, r, lock=held),
            )
    except ValueError as exc:
        # athenaeum#3919: a wiki/ that is not this store's own, such as a symlink
        # that leaves the knowledge root.
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if lock is not None:
            lock.release()

    if args.json:
        sys.stdout.write(
            json.dumps(
                {
                    "applied": result.applied,
                    "kept": result.kept,
                    "retired": [
                        {
                            "id": r.id,
                            "merge_target_name": r.merge_target_name,
                            "n_sources": r.n_sources,
                            "confidence": r.confidence,
                            "reason": r.reason,
                        }
                        for r in result.retired
                    ],
                    # Issue athenaeum#2522: a block whose sources were all
                    # folded into ITS OWN target is archived as satisfied,
                    # not stale -- a distinct bucket from "retired" so a
                    # caller can tell "already done" from "needs a human".
                    "satisfied": [
                        {
                            "id": s.id,
                            "merge_target_name": s.merge_target_name,
                            "n_sources": s.n_sources,
                            "confidence": s.confidence,
                            "folded_into": s.folded_into,
                        }
                        for s in result.satisfied
                    ],
                    "retired_items": [
                        {"id": i.id, "type": i.type, "reason": i.reason} for i in queue.retired
                    ],
                    "trimmed_items": [
                        {"id": i.id, "removed_pairs": list(i.removed), "reason": i.reason}
                        for i in queue.trimmed
                    ],
                    "items_applied": queue.applied,
                }
            )
            + "\n"
        )
        return 0

    verb = "Retired" if queue.applied else "Would retire"
    for item in queue.retired:
        print(f"{verb} {item.type} item {item.id}: {item.reason}")
    for item in queue.trimmed:
        print(
            f"{verb} {len(item.removed)} pair(s) from coordinate item {item.id}: "
            f"{item.reason}"
        )

    if not result.retired and not result.satisfied:
        if not (queue.retired or queue.trimmed):
            print("0 stale proposals — nothing to retire against the current gate")
        return 0

    if result.satisfied:
        verb = "Archived" if result.applied else "Would archive"
        print(
            f"{verb} {len(result.satisfied)} already-satisfied proposal(s) "
            "(every source already folded into its own target):"
        )
        for s in result.satisfied:
            print(
                f"  - {s.merge_target_name!r} ({s.n_sources} sources) "
                f"-> folded into {s.folded_into!r}"
            )

    if result.retired:
        verb = "Retired" if result.applied else "Would retire"
        print(
            f"{verb} {len(result.retired)} stale proposal(s) against the current suppression gate:"
        )
        for r in result.retired:
            print(f"  - {r.merge_target_name!r} ({r.n_sources} sources): {r.reason}")

    if not result.applied and (result.retired or result.satisfied):
        print(
            "\nDry-run — no changes written. Re-run with --apply to archive "
            "them to _pending_merges_archive.md."
        )
    return 0


def _cmd_scrub_pii(args: argparse.Namespace) -> int:
    """``athenaeum decisions scrub-pii [--apply]`` — issue athenaeum#1276.

    Redact contact data out of ``_pending_merges.md`` proposal bodies IN
    PLACE. A proposal stores its ``draft_merged_body`` verbatim, so migrating
    an entity page's PII off-corpus (``storage migrate-pii``) used to leave a
    plain-text copy of the same addresses in the sidecar — defeating the
    migration invisibly, and blocking ``storage lint-pii`` on findings that
    are genuine contact data and so cannot be allowlisted either.

    This is the PURGE PATH that issue athenaeum#1276 asked for, and its two
    properties are the point:

    * **Zero LLM cost.** Detection is the same deterministic pair of
      detectors ``lint-pii`` gates on — no model call, no network, nothing
      like the entity phase that dominates a nightly run's spend.
    * **It does not force the merge decision.** Approving, rejecting or
      withdrawing a proposal were previously the only ways to clear its body.
      This redacts the values and leaves the proposal exactly as unresolved
      as it was.

    Dry-run by default, mirroring ``revalidate``/``recompare``: it reports
    what WOULD be redacted and writes nothing unless ``--apply`` is passed.
    """
    from athenaeum.pending_merges_pii import scrub_pending_merges

    knowledge_root = resolved_path(
        (getattr(args, "path", None) or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    )
    merges_path = knowledge_root / "wiki" / "_pending_merges.md"
    config = load_config(knowledge_root)
    # Opened first so the queue rewrite is gated by the store of this root (athenaeum#3853).
    store = facade_for(knowledge_root, config)
    try:
        require(merges_path)  # all four files, also those without a proposal to look at
        result = scrub_pending_merges(
            merges_path,
            allowlist_path=getattr(args, "allowlist", None),
            apply=getattr(args, "apply", False),
            config=config,
        )
    except QueueUnreadable as exc:
        print(f"error: could not read the decision queue: wiki/{exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeDecodeError) as exc:
        # An unreadable/undecodable sidecar is an operator-fixable condition
        # (permissions, a truncated write, a non-UTF-8 byte), not a bug — and
        # this command's whole job is contact data, so it must fail LOUDLY and
        # non-zero rather than traceback or, worse, report a reassuring
        # "0 proposals carry contact data". Same handling as
        # ``_cmd_storage._scrub_merge_sidecar``'s.
        print(f"error: could not read {merges_path}: {exc}", file=sys.stderr)
        return 1
    try:
        queue = scrub_queue(
            store,
            config,
            apply=getattr(args, "apply", False),
            progress=lambda line: print(line, file=sys.stderr, flush=True),
        )
    except (OSError, local.LocalRefusal, BackendKeyError, ConflictError, ValueError) as exc:
        # The text of the error can name a file, never a value.
        print(
            f"error: the other queue files were not finished ({type(exc).__name__}: {exc}); "
            "run the command again once that is settled",
            file=sys.stderr,
        )
        return 1

    if args.json:
        sys.stdout.write(
            json.dumps(
                {
                    "applied": result.applied,
                    "queue_files": queue.values,
                    "queue_values": queue.total,
                    "in_answers": queue.in_answers,
                    "waiting_for_answer_to_apply": queue.waiting,
                    "left_in_place": queue.left,
                    "unreadable": queue.unreadable,
                    "blocks_scanned": result.blocks_scanned,
                    "values_redacted": result.values_redacted,
                    "scrubbed": [
                        {
                            "id": s.id,
                            "merge_target_name": s.merge_target_name,
                            "values_redacted": len(s.values),
                        }
                        for s in result.scrubbed
                    ],
                    "residual": [
                        {
                            "id": r.id,
                            "merge_target_name": r.merge_target_name,
                            "values": len(r.values),
                        }
                        for r in result.residual
                    ],
                }
            )
            + "\n"
        )
        return 1 if queue.skipped else 0

    # Counts, never the values themselves: this command exists to get contact
    # data OUT of a file under wiki/, so echoing it to a terminal (and into
    # whatever captures that terminal) would put it straight back in reach.
    if not result.scrubbed:
        print(f"0 proposals carry contact data ({result.blocks_scanned} scanned)")
    else:
        verb = "Redacted" if result.applied else "Would redact"
        print(
            f"{verb} {result.values_redacted} contact value(s) across "
            f"{len(result.scrubbed)} proposal(s) of {result.blocks_scanned} scanned:"
        )
        for scrubbed in result.scrubbed:
            print(f"  - {scrubbed.merge_target_name!r}: {len(scrubbed.values)} value(s)")
    for residual in result.residual:
        print(
            f"NOTE: {residual.merge_target_name!r} names "
            f"{len(residual.values)} contact value(s) on an identity-bearing "
            "line (header/sources), left in place — rewriting it would re-id "
            "the proposal and repoint its fold target. Rename the underlying "
            "page (`storage migrate-pii --rename-name-email`, issue "
            "athenaeum#505) and re-propose.",
            file=sys.stderr,
        )
    if result.scrubbed and not result.applied:
        print(
            "\nDry-run — no changes written. Re-run with --apply to redact "
            "them in place (the merge decisions stay open)."
        )
        # Detection is `lint-pii`'s, so its false positives are this
        # command's false positives — a 13-digit record id reads as a phone
        # (issue athenaeum#500). Adjudicating one in the allowlist is the
        # designed remedy (issue athenaeum#936); redacting a true non-personal
        # fact is the athenaeum#691 mistake, and there is no undo here short of
        # git. So point at the command that prints the actual values before
        # anything is written.
        print(
            "Values are not echoed here (that would put them back in reach). "
            "To review them first, run `athenaeum storage lint-pii` and "
            "adjudicate any false positive in `wiki/_pii-allowlist.yml` — an "
            "allowlisted value is left untouched."
        )
    _print_queue_scrub(queue)
    return 1 if queue.skipped else 0


def _print_queue_scrub(queue: QueueScrub) -> None:
    """The part of ``decisions scrub-pii`` about the other queue files. Counts only."""
    verb = "Withheld" if queue.applied else "Would withhold"
    if queue.total:
        print(f"{verb} {queue.total} value(s) in {len(queue.values)} other queue file(s):")
        for name, count in sorted(queue.values.items()):
            print(f"  - {queue_path(name)}: {count}")
        if queue.applied:
            print("Earlier commits of the knowledge folder still hold them.")
        else:
            print("Dry-run: nothing was written. Re-run with --apply.")
    else:
        print("0 values to withhold in the other queue files")
    if queue.waiting:
        print(
            f"NOTE: {queue.waiting} value(s) are in answered questions not applied yet. Run "
            "`athenaeum ingest-answers`, then this command again.",
            file=sys.stderr,
        )
    if queue.in_answers:
        print(
            f"NOTE: {queue.in_answers} value(s) are in answers somebody typed; they were left.",
            file=sys.stderr,
        )
    if queue.left:
        print(
            f"NOTE: {queue.left} value(s) were left: in a name or path of a question, in text "
            "that is no question, or in a question listed below. Look at the file by hand.",
            file=sys.stderr,
        )
    for where in queue.unreadable:
        if where in queue.skipped:
            print(
                f"error: {queue_path(where)} cannot be read, so nobody looked for values in it",
                file=sys.stderr,
            )
            continue
        print(f"NOTE: {queue_path(where)} was left as it is.", file=sys.stderr)


def _verdict_counts(result) -> dict[str, int]:
    """Per-aggregate-verdict proposal counts for ``merges recompare`` output
    (``no-verdict`` for a proposal that reached none), so a re-run can be
    scored against external labels without re-parsing every row
    (issue athenaeum#2080 AC2)."""
    counts: dict[str, int] = {}
    for r in result.proposals:
        key = r.aggregate or "no-verdict"
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


@exit_when_compile_disabled("decisions recompare")
def _cmd_recompare(args: argparse.Namespace) -> int:
    """``athenaeum decisions recompare [--apply]`` — issue athenaeum#715.

    Re-run the five-verdict comparator over every UNRESOLVED proposal in
    ``_pending_merges.md`` and record a verdict per source PAIR in the verdict
    ledger. Dry-run by default, mirroring ``revalidate``'s shape.

    ``--apply`` writes verdicts TO THE LEDGER. It never approves, rejects, or
    archives a proposal, and this command never opens ``_pending_merges.md``
    for writing — see :mod:`athenaeum.recompare`'s docstring for why that is
    a structural guarantee rather than a policy.
    """
    from athenaeum.recompare import recompare_pending_merges

    knowledge_root = resolved_path(
        (getattr(args, "path", None) or DEFAULT_KNOWLEDGE_ROOT).expanduser()
    )
    config = load_config(knowledge_root)
    apply = getattr(args, "apply", False)
    limit = getattr(args, "limit", 0) or None

    from athenaeum.killswitch import DisabledError
    from athenaeum.provider import ProviderConfigError, build_llm_client
    from athenaeum.provider_gate import store_allowed_providers

    client = None
    try:
        # Issue athenaeum#786: Gate 2 is routed through the ``classify`` knob,
        # exactly as :func:`athenaeum.comparator.content_relation` resolves it.
        client = build_llm_client(
            config=config,
            aspect="compile",
            knob="classify",
            allowed_providers=store_allowed_providers(config),
        )
    except DisabledError:
        raise  # the kill switch is not an offline degrade; the entry point exits
    except ProviderConfigError as exc:
        # Issue athenaeum#540 (M14): a provider MISCONFIGURATION is raised loudly
        # by build_llm_client precisely so it never silently falls back to a
        # different backend. Surface it and exit nonzero.
        print(f"Provider misconfigured: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — a genuine construction error (e.g.
        # no API key for the api backend) is the intended offline degrade: leave
        # the client None, so Gate 1 still decides what it can and every pair it
        # cannot settle reports NO verdict rather than a fabricated one.
        print(
            f"No LLM client ({exc}); Gate 2 unavailable — pairs Gate 1 cannot "
            "settle will report no verdict.",
            file=sys.stderr,
        )

    # athenaeum#3919: the run reads the wiki through the root's store, opened from its
    # settings (athenaeum#4109), dry run or apply.
    store = facade_for(knowledge_root, config)

    if apply:
        # Issue athenaeum#2456: a bare `with RunLock(knowledge_root)` had no
        # `LockHeld` handling, so a contended lock died with a traceback and
        # exit 1 instead of the standard EXIT_LOCK_HELD (75) every other
        # mutating command returns. `_acquire_or_exit` is that standard path:
        # it prints the holder to stderr and returns 75 on contention,
        # BEFORE any write is attempted.
        lock = _acquire_or_exit(store, args, config)
        if isinstance(lock, int):
            return lock
        try:
            result = recompare_pending_merges(
                store,
                config=config,
                client=client,
                apply=True,
                limit=limit,
                lock=lock,
            )
        finally:
            lock.release()
    else:
        result = recompare_pending_merges(
            store, config=config, client=client, apply=False, limit=limit
        )

    if getattr(args, "json", False):
        sys.stdout.write(
            json.dumps(
                {
                    "applied": result.applied,
                    "total": result.total,
                    "compared": result.compared,
                    "skipped_fresh": result.skipped_fresh,
                    "skipped_waiting": result.skipped_waiting,
                    "skipped_unstated": result.skipped_unstated,
                    "skipped_missing_source": result.skipped_missing_source,
                    "reopened_legacy_scope": result.reopened_legacy_scope,
                    "verdict_counts": _verdict_counts(result),
                    "pii_hazard_ids": result.pii_hazard_ids,
                    "proposals": [
                        {
                            "id": r.proposal_id,
                            "merge_target_name": r.merge_target_name,
                            "aggregate": r.aggregate,
                            "route": r.route,
                            "pii_hazard": r.pii_hazard,
                            "pii_hazard_reasons": r.pii_hazard_reasons,
                            "pair_verdicts": r.pair_verdicts,
                            "stored_confidence": r.stored_confidence,
                            "notes": r.notes,
                        }
                        for r in result.proposals
                    ],
                }
            )
            + "\n"
        )
        return 0

    verb = "Recorded" if result.applied else "Would record"
    print(
        f"{verb} verdicts for {result.total} unresolved proposal(s): "
        f"{result.compared} pair comparison(s), {result.skipped_fresh} skipped "
        f"as already-fresh, {result.skipped_missing_source} unreadable source(s)."
    )
    if result.skipped_waiting:
        print(
            f"{result.skipped_waiting} pair(s) wait for the wiki comparison pass: "
            "changed pages, or a second try of an unshown conflict."
        )
    if result.skipped_unstated:
        print(
            f"{result.skipped_unstated} pair(s) set aside: neither try stated its "
            "claims, so they wait for a page to change."
        )
    if result.reopened_legacy_scope:
        print(
            f"{result.reopened_legacy_scope} pair(s) re-decided: their memoized "
            "verdict was a Gate-1 scope separator from before athenaeum#2080's fix."
        )
    counts = _verdict_counts(result)
    print(
        "Aggregate verdicts: " + (", ".join(f"{k}={v}" for k, v in counts.items()) or "none") + "."
    )
    if result.pii_hazard_ids:
        print(
            f"\n{len(result.pii_hazard_ids)} PII-HAZARD proposal(s) — never "
            "approved by this re-run, never auto-applied, routed to a human:"
        )
        for r in result.proposals:
            if r.pii_hazard:
                print(f"  - {r.merge_target_name!r} ({r.proposal_id})")
                for reason in r.pii_hazard_reasons:
                    print(f"      {reason}")
    for r in result.proposals:
        if r.pii_hazard:
            continue
        print(f"  {r.aggregate or 'no-verdict':16s} {r.merge_target_name!r}")
        for note in r.notes:
            print(f"      note: {note}")
    if not result.applied:
        print(
            "\nDry-run — nothing written to the ledger. Re-run with --apply to "
            "record these verdicts. This command never approves, rejects, or "
            "archives a proposal in either mode."
        )
    return 0


def _cmd_provenance(args: argparse.Namespace) -> int:
    """``athenaeum decisions provenance`` — issue athenaeum#425.

    List EXECUTED merges from ``wiki/_merge_provenance.jsonl`` — which source
    pages a completed merge relied on, queryable by ``--canonical-slug`` /
    ``--merge-id``. Factored out of the removed ``merges`` dispatcher (issue
    athenaeum#2456) so ``athenaeum decisions provenance`` delegates to this
    SAME function rather than a second copy.
    """
    wiki_root = _resolve_wiki_root(args)
    merge_id = getattr(args, "merge_id", None)
    records = read_merge_provenance(
        wiki_root,
        canonical_slug=getattr(args, "canonical_slug", None),
        merge_id=merge_id,
    )
    records = [r for r in records if r.get("write_kind") not in NO_MERGE_KINDS]
    if args.json:
        sys.stdout.write(json.dumps(records) + "\n")
        return 0
    if not records:
        print("0 recorded")
        return 0
    for idx, record in enumerate(records):
        if idx > 0:
            print()
        print(_format_provenance_record(record))
    return 0


def _folded_into_a_private_page(page: str, target: str) -> str:
    return (
        f"{page} was folded into {target!r}, which a privacy rule keeps in a private store, or "
        "which may be in one that cannot be read now. This command does not put such a page "
        "back. Nothing was changed, and no question was asked, because the list of questions is "
        "in the wiki"
    )


def _cmd_unfold(args: argparse.Namespace) -> int:
    """``athenaeum decisions unfold PAGE`` -- reverse a fold or a supersession.

    A folded page (``status: folded``) goes through
    :func:`athenaeum.unfold.unfold_page` (restored directly when the canonical
    is untouched since the fold, otherwise a queued proposal); a page retired by
    a supersession (``superseded_by``) goes through
    :func:`athenaeum.supersession_undo.take_back`, which also goes on with one that an
    earlier run could not undo in full. Dry-run by default: reports what
    would happen and writes nothing; ``--apply`` performs it. Exit 1 when something is
    left, named with the reason: a part of a supersession, a fold that only got a proposal,
    a link that two folds share (athenaeum#4462), contact records it cannot tell apart
    (athenaeum#4558). On a restored page whose contact records wait it goes on with them.
    Exit 2 when the page is neither folded nor superseded.
    """
    from athenaeum import supersession_undo, unfold
    from athenaeum.fold_bodies import FoldBodyAgedOut, is_body_stripped
    from athenaeum.models import is_tombstone, parse_frontmatter, tombstone_target
    from athenaeum.storage_move import find_folded_texts
    from athenaeum.triage_kinds import KIND_MERGE
    from athenaeum.triage_measure import count_taken_back
    from athenaeum.triage_settled import release_answer, settled_kind, still_settled

    wiki_root = _resolve_wiki_root(args)

    def _emit(payload: dict[str, Any], text: str, code: int = 0) -> int:
        if args.json:
            sys.stdout.write(json.dumps(payload) + "\n")
        else:
            print(text, file=sys.stderr if code else sys.stdout)
        return code

    store = storage.facade_for(wiki_root.parent)
    path = _resolve_wiki_page(store, args.page)
    if path is None:
        by_uid = _resolve_page_by_uid(store, args.page)
        path = by_uid[0] if len(by_uid) == 1 else None
    if path is None:
        config = load_config(wiki_root.parent)
        if (kept := find_folded_texts(config, store, args.page)) is not None:
            location, names = kept
            msg = (
                f"{args.page!r} was folded, and a privacy rule has moved it to {location!r}, so "
                "this command does not put it back. Its text from before the fold is in "
                f"{', '.join(names)} there: copy it over the page beside it to have the page whole "
                "again"
            )
            if waiting := unfold.waiting_contact_records(store, wiki_root, args.page):
                msg += (
                    ". The contact records that were folded with it are left as they are, too: "
                    + ", ".join(waiting)
                )
            return _emit(
                {"ok": False, "kind": "fold", "error": msg, "store": location, "texts": names},
                f"error: {msg}",
                1,
            )
        msg = f"{args.page!r} is not an existing wiki page under {wiki_root}"
        if waiting := unfold.waiting_contact_records(store, wiki_root, args.page):
            msg += f". Contact records of this person are still folded: {', '.join(waiting)}"
        return _emit({"ok": False, "error": msg}, f"error: {msg}", 1 if waiting else 2)

    try:
        meta, _body = parse_frontmatter(read_file_text(path))
    except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError) as exc:
        msg = f"cannot read {path.name}: {exc}"
        return _emit({"ok": False, "error": msg}, f"error: {msg}", 2)
    meta = meta if isinstance(meta, dict) else {}
    apply = bool(getattr(args, "apply", False))
    if apply:
        # athenaeum#3854: the restore / un-supersede writes run under the store.
        knowledge_root = _resolve_knowledge_root(args)
        store = facade_for(knowledge_root, load_config(knowledge_root))

    if is_tombstone(meta):
        kind = "fold"
        canonical = tombstone_target(meta)
        if not apply:
            record = unfold.find_fold_record(store, path, canonical) if canonical else None
            canonical_path = unfold._path_for_slug(store, canonical) if canonical else None
            direct, reason = unfold.can_unfold_directly(record, canonical_path)
            if not direct and canonical and canonical_path is None:
                if unfold.target_is_private(store, record, canonical):
                    msg = _folded_into_a_private_page(path.name, canonical)
                    return _emit({"ok": False, "kind": kind, "error": msg}, f"error: {msg}", 1)
            plan = "restore directly" if direct else f"queue a proposal ({reason})"
            if direct and is_body_stripped(meta, _body):
                plan += " (the body comes back from the undo area, within the undo window)"
            if direct:
                contacts = unfold.undo_contacts(store, wiki_root, path, apply=False)
                plan += _contacts_said(contacts, would=True)
            return _emit(
                {"ok": True, "kind": kind, "page": path.name, "applied": False, "plan": plan},
                f"Dry-run -- would {plan}: {path.name} (folded into {canonical}). "
                "Re-run with --apply to do it.",
            )
        lock = _acquire_or_exit(facade_for(knowledge_root), args, load_config(knowledge_root))
        if isinstance(lock, int):
            return lock
        try:
            result = unfold.unfold_page(path, store=store, lock=lock)
        except FoldBodyAgedOut as exc:
            return _emit({"ok": False, "error": str(exc)}, f"error: {exc}", 2)
        finally:
            lock.release()
        if result.action == unfold.UNFOLD_PRIVATE:
            msg = _folded_into_a_private_page(path.name, str(result.canonical_slug))
            return _emit({"ok": False, "kind": kind, "error": msg}, f"error: {msg}", 1)
        contacts = result.details.pop("contact_records", {})
        said = f"{result.action}: {path.name} ({result.details})" + _contacts_said(contacts)
        left = ""
        if result.action != unfold.UNFOLD_DIRECT:
            left = (
                f"{path.name} is still folded: only a question was queued "
                f"({result.details.get('reason')})"
            )
        elif shared := result.details.get("links_skipped_ambiguous"):
            left = (
                "a link that two folds share was left as it is; correct it by hand in: "
                + ", ".join(shared)
            )
        if left:
            said += f"\nnot done: {left}"
        if contacts:
            result.details["contact_records"] = contacts
        if contacts.get("left"):
            left = "; ".join(filter(None, [left, _contacts_left(contacts)]))
        held: dict[str, Any] = {}
        merge_id = str(result.details.get("merge_id") or "")
        if settled_kind(store, merge_id) == KIND_MERGE and still_settled(store, merge_id):
            # athenaeum#4362: triage approved it, and a person takes it back.
            count_taken_back(store, merge_id)
            if result.action == unfold.UNFOLD_DIRECT and "still_folded" not in result.details:
                release_answer(store, merge_id)
            held = {"held": still_settled(store, merge_id)}
            said += f"\ntriage approved merge {merge_id} without a person; its pages are " + (
                "still held from automatic folds, because not every page of it is restored"
                if held["held"]
                else "no longer held from automatic folds"
            )
        return _emit(
            {
                "ok": not left,
                "kind": kind,
                "page": path.name,
                "applied": True,
                "action": result.action,
                "details": result.details,
                **({"error": left} if left else {}),
                **held,
            },
            said,
            1 if left else 0,
        )
    if not meta.get("superseded_by"):
        # Live again, and its contact records may still wait (athenaeum#4558).
        lock = None
        if apply:
            lock = _acquire_or_exit(facade_for(knowledge_root), args, load_config(knowledge_root))
            if isinstance(lock, int):
                return lock
        try:
            contacts = unfold.undo_contacts(store, wiki_root, path, apply=apply)
        finally:
            if lock is not None:
                lock.release()
        if contacts:
            left = _contacts_left(contacts) if contacts.get("left") else ""
            return _emit(
                {
                    "ok": not left,
                    "kind": "fold",
                    "page": path.name,
                    "applied": apply,
                    "details": {"contact_records": contacts},
                    **({"error": left} if left else {}),
                },
                f"{path.name} is live already" + _contacts_said(contacts, would=not apply),
                1 if left and apply else 0,
            )
    kind = "supersession"
    if apply:
        lock = _acquire_or_exit(facade_for(knowledge_root), args, load_config(knowledge_root))
        if isinstance(lock, int):
            return lock
        try:
            taken = supersession_undo.take_back(store, path, lock=lock)
        except supersession_undo.TakeBackNotPossible as exc:
            return _emit({"ok": False, "kind": kind, "error": str(exc)}, f"error: {exc}", 1)
        except supersession_undo.NothingToTakeBack:
            pass
        else:
            return _emit(
                {
                    "kind": kind,
                    "page": path.name,
                    "applied": True,
                    "action": taken["status"],
                    **taken,
                },
                "\n".join(_taken_back_lines(path.name, taken)),
                0 if taken["ok"] else 1,
            )
        finally:
            lock.release()
    elif winner := supersession_undo.superseded_by(store, path):
        return _emit(
            {"ok": True, "kind": kind, "page": path.name, "applied": False},
            f"Dry-run -- would take back the supersession of {path.name} by {winner}: the page, "
            "the contested flags that the answer lifted, its question and its ruling. "
            "Re-run with --apply to do it.",
        )
    msg = f"{path.name} is neither a folded page nor a superseded page; nothing to reverse"
    return _emit({"ok": False, "error": msg}, f"error: {msg}", 2)


def _contacts_left(contacts: dict[str, Any]) -> str:
    files = ", ".join(contacts.get("files") or [])
    if contacts.get("stopped"):
        return (
            f"the contact records were taken back only in part ({contacts['left']}, see the log). "
            f"Nothing is lost: run the command again. It is about: {files}"
        )
    return f"these contact records were not changed: {contacts['left']}" + (
        f". Look at these files beside the contact records: {files}" if files else ""
    )


def _contacts_said(contacts: dict[str, Any], *, would: bool = False) -> str:
    """What is said of the contact records of an unfolded page (athenaeum#4558)."""
    said = ""
    if names := contacts.get("restored"):
        said = f"\ncontact records {'to restore' if would else 'restored'}: {', '.join(names)}"
    if contacts.get("mark_on_both"):
        said += (
            "\nthe do-not-email mark is on the records of both people, because nothing says whose "
            "it is: take it off the one it is not about"
        )
    if contacts.get("left"):
        said += f"\nnot done: {_contacts_left(contacts)}"
    return said


def _taken_back_lines(name: str, taken: dict[str, Any]) -> list[str]:
    """The plain-text report of a supersession that was taken back."""
    if taken["ok"]:
        now = taken["superseded_by"]
        lines = [
            f"restored: {name} is superseded by {now} again, as before"
            if now
            else f"restored: {name} is live again"
        ]
    else:
        lines = [
            f"partial: {taken['left']} thing(s) of the supersession of {name} are left, named "
            "below; run the command again when that is settled"
        ]
    for outcome, page_text, question_text in (
        ("restored", "put back as before", "open again"),
        ("kept", "NOT put back", "NOT opened again"),
    ):
        for item in taken[outcome]:
            reason = f": {item['reason']}" if "reason" in item else ""
            if "question" in item:
                lines.append(f"question {item['question']}: {question_text}{reason}")
            elif "file" in item:
                lines.append(f"{item['file']}{reason}")
            else:
                if not item["fields"]:
                    lines.append(f"{item['page']}{reason}")
                    continue
                fields = ", ".join(item["fields"])
                lines.append(f"{item['page']}: {fields}: {page_text}{reason}")
    if taken["marked_stale"]:
        lines.append("the pair is compared again on the next run: its ruling does not stand")
    return lines


# Issue athenaeum#2456: each of the five functions below builds ONE verb's
# subparser. They were shared by `add_merges_subparser` (under
# `merges_target`) and `_cmd_decisions.add_decisions_subparser` (the
# identical flags under `decisions_target`) so the two spellings could not
# drift apart; issue athenaeum#2457 removed the `merges` noun, leaving
# `add_decisions_subparser` as the only registrar. Each returns the built
# parser, matching `subparsers.add_parser`'s own return convention, though no
# caller currently needs the return value.


def _add_revalidate_subparser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    revalidate_p = sub.add_parser(
        "revalidate",
        help=(
            "Re-validate existing unresolved merge proposals against the CURRENT suppression gate "
            "and archive stale ones, and retire coordinate items and comparator questions that "
            "name a tombstone. Dry-run by default; pass --apply to write. With queue items to "
            "retire, --apply exits 75 and changes nothing while another run holds the lock."
        ),
    )
    add_path_json_args(revalidate_p)
    revalidate_p.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Archive proposals the current gate would suppress, and the queue items that "
            "name a tombstone. Default: dry-run — report only, write nothing."
        ),
    )
    return revalidate_p


def _add_recompare_subparser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    recompare_p = sub.add_parser(
        "recompare",
        help=(
            "Re-run the five-verdict comparator over every unresolved merge proposal and record a "
            "verdict per source pair in the verdict ledger. Dry-run by default; --apply writes to "
            "the LEDGER only — this command never approves, rejects, or archives a proposal, and "
            "PII-hazard proposals always route to a human regardless of verdict. --apply acquires "
            "the run lock and exits 75 if another process already holds it."
        ),
    )
    add_path_json_args(recompare_p)
    recompare_p.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Append the computed verdicts to the verdict ledger. Default: "
            "dry-run — compare and report, write nothing."
        ),
    )
    recompare_p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Only re-run the first N unresolved proposals (default: 0 = all).",
    )
    return recompare_p


def _add_scrub_pii_subparser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    scrub_p = sub.add_parser(
        "scrub-pii",
        help=(
            "Take private values out of the files of the review queue: pending questions and "
            "their archive, the drop log, refused pages and merge-proposal bodies. No model is "
            "called and no question or merge is decided. A dry run gives counts; --apply writes."
        ),
    )
    add_path_json_args(scrub_p)
    scrub_p.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Redact the detected values in place. Default: dry-run — report only, write nothing."
        ),
    )
    scrub_p.add_argument(
        "--allowlist",
        type=Path,
        default=None,
        help=(
            "Adjudicated PII allowlist (default: `wiki/_pii-allowlist.yml`). A value with a "
            "reasoned entry there is not PII and is left untouched; an anchored regex `pattern` "
            "entry is honoured the same way."
        ),
    )
    return scrub_p


def _add_propose_fold_subparser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    fold_p = sub.add_parser(
        "propose-fold",
        help=(
            "Propose folding one or more source pages INTO a named canonical page. Derives "
            "merge_target_name from the canonical page's `name:` and write_kind from the corpus — "
            "no hand-built proposal. Dry-run by default; --apply to queue."
        ),
    )
    add_path_json_args(fold_p)
    fold_p.add_argument(
        "--into",
        required=True,
        help=(
            "The canonical page to fold sources into (a slug, a `<slug>.md` "
            "filename, or a path). Must be an existing wiki page whose "
            "filename identity-resolves to its `name:` slug: either "
            "`<slug>.md`, or `<uid>-<slug>.md` where `<uid>` is that page's "
            "own `uid:` frontmatter. When other live pages share that slug, a "
            "`<uid>-<slug>.md` canonical is keyed on its filename stem instead "
            "of being refused (as the nightly name-collision path does)."
        ),
    )
    fold_p.add_argument(
        "--source",
        action="append",
        default=[],
        required=True,
        metavar="PAGE",
        help=(
            "A source page to fold away (repeatable). Each must be an existing "
            "wiki page and must not equal --into."
        ),
    )
    fold_p.add_argument(
        "--draft-file",
        default=None,
        help=(
            "Override the merged draft PAGE TEXT (frontmatter + body) with this "
            "file's contents, for a genuine content merge. A file that starts "
            "with a `---` frontmatter block is stored verbatim and must carry "
            "the canonical page's own `uid:`, or it is refused. A file with no "
            "frontmatter block is a body-only override and inherits the "
            "canonical page's current frontmatter verbatim. Default: the "
            "canonical page's current text VERBATIM."
        ),
    )
    fold_p.add_argument(
        "--rationale",
        default=None,
        help="Optional human rationale recorded on the proposal.",
    )
    fold_p.add_argument(
        "--apply",
        action="store_true",
        help="Queue the proposal. Default: dry-run — print the plan, write nothing.",
    )
    return fold_p


def _add_revoke_merge_rejection_subparser(
    sub: argparse._SubParsersAction,
) -> argparse.ArgumentParser:
    revoke_p = sub.add_parser(
        "revoke-merge-rejection",
        help=(
            "Revoke a merge_rejected_with link between two pages — the explicit operator action "
            "that reverses a prior `resolve_merge(reject)` ruling. Dry-run by default; --apply to "
            "write."
        ),
    )
    add_path_json_args(revoke_p)
    revoke_p.add_argument(
        "--a",
        required=True,
        metavar="PAGE",
        help="One of the two pages (a slug, a `<slug>.md` filename, or a path).",
    )
    revoke_p.add_argument(
        "--b",
        required=True,
        metavar="PAGE",
        help="The other of the two pages.",
    )
    revoke_p.add_argument(
        "--apply",
        action="store_true",
        help="Write the removal. Default: dry-run — print the plan, write nothing.",
    )
    return revoke_p


def _add_unfold_subparser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    unfold_p = sub.add_parser(
        "unfold",
        help=(
            "Reverse a fold or a supersession: restore a folded page, or a superseded page "
            "with the contested flags, the question and the ruling of the answer that retired "
            "it. The ruling and the answer behind a fold are taken back with it. Dry-run by "
            "default; --apply to write. Exits 1 and names what is left when something could not "
            "be undone: part of a supersession (run it again to go on), a page that only got a "
            "question because its canonical page changed, a link that two folds share, or contact "
            "records that cannot be told apart (run it again when that is settled)."
        ),
    )
    add_path_json_args(unfold_p)
    unfold_p.add_argument(
        "page",
        metavar="PAGE",
        help="The folded or superseded page (a slug, a `<slug>.md` filename, or a path).",
    )
    unfold_p.add_argument(
        "--apply",
        action="store_true",
        help="Perform the reversal. Default: dry-run -- print the plan, write nothing.",
    )
    _add_lock_args(unfold_p)
    return unfold_p


def _add_provenance_subparser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    provenance_p = sub.add_parser(
        "provenance",
        help=(
            "List EXECUTED merges from `wiki/_merge_provenance.jsonl` — which source pages each "
            "merge relied on."
        ),
    )
    add_path_json_args(provenance_p)
    provenance_p.add_argument(
        "--canonical-slug",
        default=None,
        help="Filter to records for this canonical target slug.",
    )
    provenance_p.add_argument(
        "--merge-id",
        default=None,
        help="Filter to the record for this merge id.",
    )
    return provenance_p
