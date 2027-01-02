# SPDX-License-Identifier: Apache-2.0
"""``athenaeum attribution {show,place,ack-observe-report}`` -- the human end
of the attribution seam (issues athenaeum#2212, athenaeum#2220).

Design ``docs/design/attribution-verification.md`` §8.1/§9.3 names these
three commands:

- ``show <suspect-id>`` prints one parked suspect, and is **the only place a
  raw contact value is shown**. It is the "one way out" a human who needs
  the value reads it through. ``athenaeum query``/``recall`` cannot answer
  this question: a suspect is not an entity, and may name a uid with no
  record and no page.
- ``place <suspect-id> --as own|other:<uid>|alias:<relation>|merge:<uid>``
  files a human answer through the SAME placement executor the model's
  answers go through (:func:`athenaeum.pii.place_contact_value`), with
  ``decided_by: human`` and -- per §8.1 -- no calibrated probability, model
  id or prompt sha in the provenance.
- ``ack-observe-report <report-id>`` (issue athenaeum#2220, design §9.3)
  records the operator's acknowledgement that one
  ``contact-surface-lint --attribution`` observe report is clean. The
  ``auto`` preflight (:func:`athenaeum.pii_attribution.attribution_enforced_classes`)
  enforces a question class only once a calibration record AND an
  acknowledged, non-stale report both cover it -- this command is the only
  way to produce the second half of that pair. Refuses (exit 1) when
  *report-id* names no report :func:`athenaeum.pii_attribution.
  read_attribution_observe_reports` can find, so an operator cannot
  silently "acknowledge" a typo.

**The design §7.2 re-check is injected for some ``--as`` forms and only
REPORTED for others.** The asymmetry is deliberate; do not simplify it away.

- ``own`` and ``alias`` file onto the target the value was WITHHELD from, and
  design §9.4 does not merely name ``place --as own`` as the rollback for a
  parked value, it asserts the outcome: "it is reversible exactly like any
  other parked value -- ``place <suspect-id> --as own`` files it on the
  target it was withheld from". D1-narrow is enforced in every mode, so an
  injected re-check would re-withhold exactly the value §9.4 promises is
  recoverable and make that sentence false. §7.2's "never back to the model"
  names the purpose too: it prevents a MODEL loop, and routing a human's own
  answer into the human queue terminates nowhere. So for these two forms the
  checks are run and REPORTED on stderr, and the placement proceeds with
  ``recheck=None`` -- the "a caller that has already re-checked this exact
  (value, uid) pair itself" case :func:`athenaeum.pii.place_contact_value`
  sanctions.
- ``other:<uid>`` and ``merge:<uid>`` land on a THIRD PARTY's record, which
  §9.4's rollback rationale says nothing about, and where §7.2's stated
  purpose does land: it "stops a placement that would itself create a fresh
  conflict". A human re-attributing to ``uid-X`` while ``uid-Y`` already
  holds the value creates exactly that conflict, so for these forms the real
  re-check is INJECTED. A ``suspect`` answer writes nothing and this command
  exits non-zero, naming what the human can do instead.

  (For ``merge:`` the injection is inert today and deliberately so:
  ``place_contact_value`` re-checks only a verdict that WRITES, and
  ``same-entity`` writes no contact value at all. Passing the re-check anyway
  keeps the bypass decision at the §9.4 line rather than at an incidental
  property of the executor, and is already correct if a later issue makes
  that verdict write.)

**Neither command opens the surface itself.** Both go through
:func:`athenaeum.pii_attribution.read_suspect`, which applies ``pii``'s
fail-closed readable-surface gate first, so an unreachable surface raises
rather than reporting "no such suspect"
(``docs/design/one-way-in-one-way-out.md`` §3: "a caller that opens a store
path itself is a defect, not a shortcut").

Exit codes (see ``docs/reference/exit-codes.md``):

    0  -- success.
    1  -- errors: no such suspect, a malformed ``--as``, an unknown uid, an
          ``athenaeum.yaml`` that cannot be used, an unreadable excluded
          surface, a placement the executor declined
          or refused to make, or (``ack-observe-report``) an unknown
          report id.
    2  -- usage (no subcommand given).
    75 -- ``EXIT_LOCK_HELD``: ``place``/``ack-observe-report`` could not
          take the run lock.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` -- see
``cli.py``'s module docstring.

Layering: L5.
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum._cli_shared import (
    _acquire_or_exit,
    _add_lock_args,
    _refuse_unusable_config,
    _resolve_knowledge_root,
)
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import (
    Destination,
    attribution_place,
    attribution_roots_for_read,
    facade_for,
)
from athenaeum.storage import local as _local_storage
from athenaeum.storage import read_file as _read_file

if TYPE_CHECKING:
    from collections.abc import Callable

    from athenaeum.models import EntityIndex
    from athenaeum.pii import ContactPlacement
    from athenaeum.storage import RunLock, StorageFacade


def _read_page_text(path: Path) -> str:
    """The text of the page at *path*, as ``Path.read_text`` returned it."""
    raw = _read_file(path)
    if raw is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


#: ``--as`` prefixes that take an argument, and the verdict each selects.
#: Design §7.1's outcome table, minus the three verdicts no human answers
#: through this command: ``other-unknown`` is what a suspect already IS,
#: ``non-personal`` is a disposition the deterministic checks own, and
#: ``unclear`` is not an answer.
_AS_FORMS = "own | other:<uid> | alias:<relation> | merge:<uid>"

#: The verdicts whose design §7.2 re-check is REPORTED but not injected --
#: the two forms that file onto the target the value was withheld from, which
#: is the outcome design §9.4 asserts is always recoverable. Every other
#: form gets the real re-check injected. See the module docstring for the
#: §9.4-versus-§7.2 reasoning; this is not a simplification candidate.
_RECHECK_BYPASS_VERDICTS: tuple[str, ...] = ("own", "alias")


class _AsFormError(ValueError):
    """A ``--as`` value that is not one of :data:`_AS_FORMS`."""


def _parse_as_form(raw: str) -> tuple[str, str | None, str | None]:
    """Parse ``--as`` into ``(verdict, owner_uid, alias_relation)``.

    Strict, with no normalisation beyond stripping surrounding whitespace: a
    human answer that files the WRONG thing is exactly what this command
    exists to avoid, so an unrecognised form is rejected rather than guessed
    at. The relation vocabulary is :data:`athenaeum.pii.IDENTIFIER_RELATIONS`
    -- the four the design names, read from ``pii`` so the CLI cannot drift
    from the writer.

    Raises:
        _AsFormError: on an unknown form, a missing argument after the
            colon, or a relation outside the vocabulary.
    """
    from athenaeum.pii import IDENTIFIER_RELATIONS

    value = (raw or "").strip()
    if value == "own":
        return "own", None, None
    prefix, _, argument = value.partition(":")
    argument = argument.strip()
    if prefix not in ("other", "alias", "merge"):
        raise _AsFormError(f"unknown --as form {raw!r}; expected one of: {_AS_FORMS}")
    if not argument:
        expected = "a relation" if prefix == "alias" else "a uid"
        raise _AsFormError(f"--as {prefix}: needs {expected}; expected one of: {_AS_FORMS}")
    if prefix == "other":
        return "other-known", argument, None
    if prefix == "merge":
        return "same-entity", argument, None
    if argument not in IDENTIFIER_RELATIONS:
        raise _AsFormError(
            f"unknown identifier relation {argument!r}; expected one of "
            f"{list(IDENTIFIER_RELATIONS)}"
        )
    return "alias", None, argument


def _root_path(place: "Destination | Path") -> Path:
    """The directory of a place: a store-issued destination's root, or the path itself."""
    return place.root if isinstance(place, Destination) else place


def _attribution_root(
    store: "StorageFacade", config: dict[str, Any] | None, contacts_place: "Destination | Path"
) -> Path:
    """Where the parked values are, after moving any an earlier version left in ``wiki/``."""
    from athenaeum.pii import PII_ENTITY_CLASS

    return _root_path(
        attribution_place(
            store, config, surface_class=PII_ENTITY_CLASS, given=contacts_place
        )
    )


def _resolve_roots(
    args: argparse.Namespace,
) -> tuple[Path, dict[str, Any] | None, "Destination | Path"]:
    """``(knowledge_root, config, contacts_place)``, config-resolved.

    *contacts_place* is the destination the store issues for the contacts surface, or
    the ``--contacts-root`` path when one is given.

    ``--contacts-root`` is accepted for the same reason
    ``_cmd_pii_restore`` accepts one: an operator inspecting a surface that
    is not the one this machine's config resolves to.
    """
    from athenaeum.pii import PII_ENTITY_CLASS
    from athenaeum.storage import facade_for, load_config, record_destination

    knowledge_root = _resolve_knowledge_root(args)
    config = load_config(knowledge_root)
    contacts_place: "Destination | Path" = (
        _local_storage.probe(args.contacts_root.expanduser()).resolved
        if getattr(args, "contacts_root", None)
        else record_destination(
            facade_for(knowledge_root, config), config, page_type=PII_ENTITY_CLASS
        )
    )
    return knowledge_root, config, contacts_place


#: What is shown for a suspect whose value cannot be read any more.
NO_RECORD = "(its private record is gone or cannot be read, or its contact record lost it)"


def _suspect_to_json(suspect: Any) -> dict[str, Any]:
    return {
        "suspect_id": suspect.suspect_id,
        "path": str(suspect.path),
        "value": suspect.value or None,
        "value_key": suspect.value_key,
        "target_uid": suspect.target_uid,
        "target_name": suspect.target_name,
        "writer": suspect.writer,
        "source": suspect.source_ref,
        "disposition": suspect.disposition,
        "checks": list(suspect.checks),
        "candidates": list(suspect.candidates),
        "shadow": suspect.shadow,
        "judgement": suspect.judgement,
    }


def _render_suspect(suspect: Any) -> str:
    lines = [
        f"## {suspect.suspect_id}",
        f"  value:       {suspect.value or NO_RECORD}",
        f"  value_key:   {suspect.value_key}",
        f"  target:      {suspect.target_name or '(unnamed)'} (uid={suspect.target_uid})",
        f"  writer:      {suspect.writer or '(unrecorded)'}",
        f"  source:      {suspect.source_ref if suspect.source_ref is not None else '(none)'}",
        f"  disposition: {suspect.disposition or '(unrecorded)'}",
        f"  checks:      {', '.join(suspect.checks) or '(none)'}",
        f"  candidates:  {', '.join(suspect.candidates) or '(none)'}",
        f"  shadow:      {suspect.shadow}",
        f"  path:        {suspect.path}",
    ]
    if suspect.judgement:
        lines.append("  judgement:")
        for key in sorted(suspect.judgement):
            lines.append(f"    {key}: {suspect.judgement[key]}")
    return "\n".join(lines)


def cmd_attribution(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum attribution {show,place,ack-observe-report}``."""
    target = getattr(args, "attribution_target", None)
    if target == "show":
        return _cmd_show(args)
    if target == "place":
        return _cmd_place(args)
    if target == "ack-observe-report":
        return _cmd_ack_observe_report(args)
    print(
        "usage: athenaeum attribution {show,place,ack-observe-report} "
        f"<suspect-id|report-id> [--as {_AS_FORMS}]",
        file=sys.stderr,
    )
    return 2


def _cmd_show(args: argparse.Namespace) -> int:
    from athenaeum.pii import PII_ENTITY_CLASS, ExcludedSurfaceUnavailable
    from athenaeum.pii_attribution import SuspectIdError, read_suspect
    from athenaeum.suspect_records import reader

    knowledge_root, config, contacts_place = _resolve_roots(args)
    unusable = _refuse_unusable_config(config or {}, as_json=args.json)
    if unusable is not None:
        return unusable
    contacts_root = _root_path(contacts_place)
    suspect = None
    store = facade_for(knowledge_root, config)
    try:
        # Reads the old place too: showing a value moves nothing.
        for contacts_root in attribution_roots_for_read(
            store,
            config,
            surface_class=PII_ENTITY_CLASS,
            given=contacts_place,
        ):
            suspect = read_suspect(
                contacts_root, args.suspect_id, read=reader(store, config)
            )
            if suspect is not None:
                break
    except SuspectIdError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ExcludedSurfaceUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if suspect is None:
        print(
            f"error: no parked suspect {args.suspect_id!r} under {contacts_root}",
            file=sys.stderr,
        )
        return 1
    if args.json:
        sys.stdout.write(json.dumps(_suspect_to_json(suspect)) + "\n")
    else:
        print(_render_suspect(suspect))
    return 0


def _cmd_ack_observe_report(args: argparse.Namespace) -> int:
    """``athenaeum attribution ack-observe-report <report-id>`` (issue athenaeum#2220).

    Takes the run lock (same posture as ``place``: this appends a durable
    ack row, and the ``auto`` preflight reads it at run start, so two
    concurrent acknowledgements must not race the same way two concurrent
    placements must not).
    """
    from athenaeum import pii_attribution

    knowledge_root, config, contacts_place = _resolve_roots(args)

    lock: "RunLock | int" = _acquire_or_exit(facade_for(knowledge_root), args, config)
    if isinstance(lock, int):
        return lock
    # athenaeum#3858: the ack row runs under the store
    store = facade_for(knowledge_root, config)
    try:
        contacts_root = _attribution_root(store, config, contacts_place)
        try:
            ack = pii_attribution.acknowledge_attribution_observe_report(
                contacts_root, args.report_id
            )
        except pii_attribution.ObserveReportAckError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    finally:
        lock.release()

    if args.json:
        sys.stdout.write(
            json.dumps({"ack_id": ack.ack_id, "report_id": ack.report_id, "ts": ack.ts}) + "\n"
        )
    else:
        print(
            f"acknowledged observe report {ack.report_id} as clean "
            f"(ack {ack.ack_id} at {ack.ts})"
        )
    return 0


def _merge_proposer(
    store: StorageFacade,
    suspect_id: str,
    owner_name: str,
    target_name: str,
) -> Any:
    """Build the L4 adapter from the executor's ``propose_merge`` onto
    ``pending_merges.write_pending_merge``.

    ``pii`` and ``pii_attribution`` are L3 and cannot reach
    :mod:`athenaeum.pending_merges` (L4), so the adapter lives here, at L5,
    where both are importable. Design §7.1: a ``same-entity`` answer is a
    dedupe question, so it goes to the EXISTING pending-merges queue and no
    contact value is written.

    The block body carries only the executor's ``rationale``, which already
    holds the MASKED value -- ``_pending_merges.md`` lives in the wiki, so
    the unmasked ``value`` the executor also passes is deliberately dropped
    here rather than rendered (design §3).

    ``confidence=1.0`` because this proposal is a human assertion, not a
    model score, matching ``_cmd_merges``'s own hand-filed proposals.

    **The draft is the fold target's current page text, VERBATIM.** The
    merge target is the OWNER's existing page, so ``write_pending_merge``
    derives ``write_kind="fold-into-existing"`` (athenaeum#748) and approval
    runs ``merge_resolution._apply_fold_into_existing``, whose step 1 writes
    ``draft_merged_body`` straight over that page. A ``same-entity`` verdict
    is a dedupe ruling about two person pages (design §7.1) and "a merge may
    destroy renderings, never observations" — losing the owner's content is
    not an outcome this answer asks for. So this mirrors
    ``_cmd_merges._cmd_propose_fold``'s own no-``--draft-file`` default
    (which is inline there, not a shared helper): the canonical page's whole
    PAGE text, frontmatter included, because that is what the fold writes
    back (athenaeum#2125). Approval then contributes exactly what a
    ``same-entity`` ruling is for — the alias bookkeeping and the source
    tombstone — and leaves the body alone.
    """
    from athenaeum.audit_on_touch import audit_on_touch
    from athenaeum.merge_privacy import merge_texts
    from athenaeum.pending_merges import resolve_target_page, write_pending_merge
    from athenaeum.storage import content_reader_for, load_entity_index

    wiki_dir = store.directory("wiki")

    def _propose(*, target_uid: str, owner_uid: str, value: str, rationale: str) -> Any:
        del value  # never enters the wiki (design §3); the rationale is masked
        index = load_entity_index(
            store, reader=content_reader_for(wiki_dir.parent)
        )
        owner_page = index.get_by_uid(owner_uid)
        sources = [
            str(path)
            for path in (index.get_by_uid(target_uid), owner_page)
            if path is not None
        ]
        # ``resolve_target_page`` -- not a second guess at which file the
        # fold will write -- is the ONE target resolution shared by
        # proposal-time ``classify_write_kind`` and approve-time
        # ``resolve_merge`` (athenaeum#1642), so reading the draft from it
        # cannot disagree with the page the approve actually overwrites. It
        # answers ``None`` only when no page owns the slug, i.e. the derived
        # kind is ``create-merged`` and there is nothing to preserve; the
        # owner's own page is still the right content to carry into the new
        # canonical, and ``_cmd_place`` has already refused a uid with no
        # page at all, so the empty fallback is unreachable.
        fold_target = resolve_target_page(owner_name, store) or owner_page
        draft_merged_body = _read_page_text(fold_target) if fold_target is not None else ""
        block = write_pending_merge(
            wiki_dir / "_pending_merges.md",
            audit=audit_on_touch,
            withhold=merge_texts,
            merge_target_name=owner_name,
            display_name=owner_name,
            sources=sources,
            rationale=(
                f"{rationale} Filed by a human answering attribution suspect "
                f"{suspect_id} (`athenaeum attribution place --as merge:{owner_uid}`); "
                f"the value was headed for {target_name}."
            ),
            draft_merged_body=draft_merged_body,
            confidence=1.0,
            write_kind=None,  # derived (athenaeum#748) — never taken from the caller
            store=store,
        )
        if not block:
            # athenaeum#4154: a tombstoned source queues nothing; say so rather
            # than close the suspect with no proposal filed.
            raise _NothingFiled("no merge proposal filed: a source page is a tombstone")
        return block

    return _propose


class _NothingFiled(Exception):
    """The merge proposer queued nothing for this placement (athenaeum#4154)."""


def _page_meta(index: "EntityIndex", uid: str) -> dict[str, Any] | None:
    from athenaeum import pii

    page = index.get_by_uid(uid)
    return None if page is None else pii.read_bounce_record(page)


def _name_of(index: "EntityIndex", uid: str) -> str:
    return str((_page_meta(index, uid) or {}).get("name") or "").strip() or uid


def _merged_into(store: StorageFacade, index: "EntityIndex", uid: str) -> str:
    """Who *uid* is now, when a merge took its page away; ``""`` when none did.

    Raises:
        _NothingFiled: a merge did, and it leads to no page or to more than one.
    """
    from athenaeum.contact_record_repair import who_stayed
    from athenaeum.models import is_tombstone

    meta = _page_meta(index, uid)
    if meta is not None and not is_tombstone(meta):
        return ""
    ends = who_stayed(store, uid)
    if ends is None:
        return ""
    if len(ends) != 1:
        raise _NothingFiled(
            f"not placed: {uid} was merged into another page, and which one it is now cannot "
            "be told. Name the person with `--as other:<uid>`"
        )
    return next(iter(ends))


def _there_already(context: Any, suspect: Any, stayed: str) -> "ContactPlacement | None":
    """The placement on *stayed*, into whom the target was merged, when that contact record
    has the value; ``None`` when it does not, or nobody was merged."""
    from athenaeum import pii, pii_attribution

    held_in = (
        pii_attribution.already_placed(context, suspect.value, stayed) if stayed else None
    )
    if held_in is None:
        return None
    return pii.ContactPlacement(
        outcome=pii.PLACEMENT_FILED,
        verdict="own",
        path=_root_path(context.contacts_place) / held_in.record,
        placed_uid=stayed,
        field=held_in.field,
        usage_class=pii.USAGE_CLASS_UNCLASSIFIED,
        detail=(
            f"{suspect.target_uid} was merged into {stayed}, whose contact record has the "
            "value already. Nothing is to be done."
        ),
    )


def _cmd_place(args: argparse.Namespace) -> int:
    from athenaeum import pii, pii_attribution
    from athenaeum.clock import now_iso
    from athenaeum.pii import ExcludedSurfaceUnavailable
    from athenaeum.storage import content_reader_for, load_entity_index
    from athenaeum.suspect_records import reader

    knowledge_root, config, contacts_place = _resolve_roots(args)
    unusable = _refuse_unusable_config(config or {}, as_json=args.json)
    if unusable is not None:
        return unusable
    wiki_root = knowledge_root / "wiki"
    # athenaeum#3170: refuse undeclared vault data before writing a record.
    from athenaeum.vault_declaration import refuse_if_undeclared

    refused = refuse_if_undeclared(config, facade_for(knowledge_root))
    if refused is not None:
        return refused
    # athenaeum#3858: the record, ledger and attribution-key writes run under the store.
    store = facade_for(knowledge_root, config)
    contacts_root = _attribution_root(store, config, contacts_place)

    try:
        verdict, owner_uid, alias_relation = _parse_as_form(args.as_)
    except _AsFormError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    try:
        suspect = pii_attribution.read_suspect(
            contacts_root, args.suspect_id, read=reader(store, config)
        )
    except (pii_attribution.SuspectIdError, ExcludedSurfaceUnavailable) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if suspect is None:
        print(
            f"error: no parked suspect {args.suspect_id!r} under {contacts_root}",
            file=sys.stderr,
        )
        return 1
    if not suspect.value:
        print(
            f"error: suspect {args.suspect_id!r} was not placed. Its value cannot be read: "
            f"{NO_RECORD.strip('()')}",
            file=sys.stderr,
        )
        return 1

    index = (
        load_entity_index(store, reader=content_reader_for(knowledge_root, config))
        if _local_storage.probe(wiki_root).is_dir
        else None
    )
    owner_name: str | None = None
    if owner_uid is not None:
        owner_page = index.get_by_uid(owner_uid) if index is not None else None
        if owner_page is None:
            print(
                f"error: uid {owner_uid!r} resolves to no wiki page under {wiki_root}; "
                "refusing to file a contact value against a uid that does not exist",
                file=sys.stderr,
            )
            return 1
        owner_meta = pii.read_bounce_record(owner_page)
        raw_name = owner_meta.get("name")
        owner_name = str(raw_name).strip() if isinstance(raw_name, str) else owner_uid

    context = pii_attribution.build_attribution_context(
        store, config, entity_index=index, contacts_root=contacts_place
    )

    target_uid, target_name, stayed = suspect.target_uid, suspect.target_name, ""
    if verdict in _RECHECK_BYPASS_VERDICTS and index is not None:
        try:
            stayed = _merged_into(store, index, target_uid)
        except _NothingFiled as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if stayed:
            target_uid, target_name = stayed, _name_of(index, stayed)

    # Design §7.2's re-check. For the two forms design §9.4's rollback covers
    # (`own`, `alias`) it is run HERE and only REPORTED, because the human IS
    # the authority the deterministic checks escalated to (design §8.1) and
    # an injected re-check would re-withhold exactly the value §9.4 promises
    # is recoverable. For `other:` / `merge:`, which land on a third party's
    # record, the real check is INJECTED instead: §7.2's "stops a placement
    # that would itself create a fresh conflict" is precisely about that
    # case. The module docstring carries the full reasoning.
    injected_recheck: "Callable[..., Any] | None" = None
    if verdict in _RECHECK_BYPASS_VERDICTS:
        recheck = pii_attribution.check_contact_attribution(
            suspect.value,
            target_uid=target_uid,
            target_name=target_name,
            target_type=None,
            source_ref=suspect.source_ref,
            writer=pii_attribution.WRITER_RE_ATTRIBUTION,
            context=context,
        )
        if recheck.disposition != pii_attribution.DISPOSITION_PASS:
            print(
                f"note: the deterministic checks still say "
                f"{recheck.disposition!r} for this value on "
                f"{target_uid} "
                f"({', '.join(c.check_id for c in recheck.checks) or 'no checks'}); "
                "filing anyway, because a human answer is the authority those "
                "checks escalate to, and design §9.4 makes this the documented "
                "rollback for a withheld value.",
                file=sys.stderr,
            )
    else:
        injected_recheck = functools.partial(
            pii_attribution.check_contact_attribution, context=context
        )

    lock: "RunLock | int" = _acquire_or_exit(facade_for(knowledge_root), args, config)
    if isinstance(lock, int):
        return lock
    try:
        if suspect.merged_into and not stayed:  # the merge was undone
            pii_attribution.settle_suspect(context, suspect.suspect_id, None)
        there = _there_already(context, suspect, stayed) if verdict == "own" else None
        placement = there or pii.place_contact_value(
            contacts_place,
            suspect.value,
            verdict=verdict,
            target_uid=target_uid,
            target_name=target_name,
            owner_uid=owner_uid,
            owner_name=owner_name,
            alias_relation=alias_relation,
            original_source=suspect.source_ref,
            writer=pii_attribution.WRITER_RE_ATTRIBUTION,
            # Design §8.1: a human answer is filed "with `decided_by: human`
            # in the provenance and no calibrated probability" — and, by the
            # same reasoning, no model id and no prompt sha: there was no
            # model call to attribute it to.
            model=None,
            prompt_sha256=None,
            calibrated_p=None,
            decided_by="human",
            observed_at=now_iso(),
            apply=True,
            recheck=injected_recheck,
            propose_merge=(
                _merge_proposer(
                    store,
                    suspect.suspect_id,
                    owner_name or (owner_uid or ""),
                    suspect.target_name or suspect.target_uid,
                )
                if verdict == "same-entity"
                else None
            ),
        )
        if placement.path is not None:
            pii_attribution.settle_suspect(
                context, suspect.suspect_id, placement.placed_uid, stayed
            )
    except _NothingFiled as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        lock.release()

    if args.json:
        sys.stdout.write(
            json.dumps(
                {
                    "suspect_id": suspect.suspect_id,
                    "verdict": placement.verdict,
                    "outcome": placement.outcome,
                    "placed_uid": placement.placed_uid,
                    "field": placement.field,
                    "usage_class": placement.usage_class,
                    "path": str(placement.path) if placement.path else None,
                    "detail": placement.detail,
                }
            )
            + "\n"
        )
    else:
        print(
            f"{suspect.suspect_id}: {placement.verdict} -> {placement.outcome}"
            + (f" on {placement.placed_uid}" if placement.placed_uid else "")
            + (f" ({placement.field}, {placement.usage_class})" if placement.field else "")
        )
        if placement.detail:
            print(f"  {placement.detail}")

    if placement.outcome in (
        pii.PLACEMENT_FILED,
        pii.PLACEMENT_PARKED,
        pii.PLACEMENT_MERGE_PROPOSED,
        pii.PLACEMENT_LOGGED,
    ):
        return 0
    if placement.outcome == pii.PLACEMENT_QUEUED:
        # The injected re-check refused (design §7.2). Say what the human can
        # do about it, because the obvious next move -- re-running the same
        # command -- cannot work, while the §9.4 rollback always can.
        fired = ", ".join(placement.recheck_checks) or "no checks"
        print(
            f"error: not filed. Filing this value on {placement.placed_uid} would "
            f"itself create a fresh conflict there: the deterministic checks say "
            f"{placement.recheck_disposition!r} for it on that record ({fired}). "
            f"Design §7.2 sends such a placement to the human queue rather than "
            f"writing it, so re-running this command will refuse again.",
            file=sys.stderr,
        )
        print(
            f"  Either file it on the original target instead -- "
            f"`athenaeum attribution place {suspect.suspect_id} --as own`, which "
            f"design §9.4 makes the always-available rollback -- or settle the "
            f"competing holder first: `athenaeum attribution show "
            f"{suspect.suspect_id}` names the candidates.",
            file=sys.stderr,
        )
        return 1
    # Only when the suspect does not lose the value that way.
    advice = (
        ". Take it off there, then place it again"
        if placement.write_outcome == pii.OBSERVED_CONTACT_OTHER_ENTITY
        and pii_attribution.suspect_has_value(context, suspect.suspect_id)
        else ""
    )
    print(
        f"error: the answer was not filed ({placement.outcome}): {placement.detail}{advice}",
        file=sys.stderr,
    )
    return 1


def add_attribution_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum attribution`` and its three modes on *subparsers*."""
    parser = subparsers.add_parser(
        "attribution",
        help=(
            "Read and answer parked contact-value attribution suspects. "
            "`show` prints one suspect through the excluded-surface read gate "
            "(the only place a raw contact value is shown); `place` files a "
            "human answer through the placement executor."
        ),
    )
    parser.set_defaults(func=cmd_attribution)
    sub = parser.add_subparsers(dest="attribution_target")

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("suspect_id", help="Suspect id: <value_key>-<target_uid>.")
        p.add_argument(
            "--path",
            type=Path,
            default=DEFAULT_KNOWLEDGE_ROOT,
            help="Knowledge directory (default: ~/knowledge).",
        )
        p.add_argument(
            "--contacts-root",
            type=Path,
            default=None,
            help="Excluded 'pii' surface root, resolved from config by default.",
        )
        p.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON instead of plain text.",
        )

    show_p = sub.add_parser(
        "show",
        help=(
            "Print one parked suspect, including its raw contact value. This "
            "is the sanctioned read for that value."
        ),
    )
    _add_common(show_p)

    place_p = sub.add_parser(
        "place",
        help=(
            "File a human answer for one parked suspect through the placement "
            "executor, with decided_by: human and no calibrated probability."
        ),
    )
    _add_common(place_p)
    place_p.add_argument(
        "--as",
        dest="as_",
        required=True,
        metavar="ANSWER",
        help=(
            f"The answer to file: {_AS_FORMS}. `own` confirms the value is "
            "the target's; `other:<uid>` re-attributes it to that uid; "
            "`alias:<relation>` files it as an alias with one of the four "
            "identifier relations; `merge:<uid>` proposes a same-entity merge "
            "and writes no contact value."
        ),
    )
    _add_lock_args(place_p)

    ack_p = sub.add_parser(
        "ack-observe-report",
        help=(
            "Acknowledge one contact-surface-lint --attribution observe "
            "report as clean, for the `auto` preflight (design §9.3)."
        ),
    )
    ack_p.add_argument(
        "report_id", help="Report id, as printed by `contact-surface-lint --attribution`."
    )
    ack_p.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge).",
    )
    ack_p.add_argument(
        "--contacts-root",
        type=Path,
        default=None,
        help="Excluded 'pii' surface root, resolved from config by default.",
    )
    ack_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of plain text.",
    )
    _add_lock_args(ack_p)
