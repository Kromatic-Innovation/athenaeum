# SPDX-License-Identifier: Apache-2.0
"""The drop ledger — records every raw file the librarian's entity loop
consumes WITHOUT creating or updating anything (issue athenaeum#2609).

**The gap this closes.** Before this module existed, a raw file whose
Tier-2 classify response dropped every entity (``[]``, often because
``wiki/_schema/observation-filter.md`` says there is nothing here worth a
page), or whose content never-ingest permanently refuses, took the exact
same code path as a successful compile: logged ``"Deleted"``, counted
toward ``processed_count``, and ticked the entity heartbeat's ``unchanged``
counter. No ledger, queue item, or run-summary entry named WHAT was
dropped or WHY. A user experienced that as silent data loss (see
``docs/measurements/clean-machine-first-recall-linux-2026-11-14.md``'s Fact
A: an invented preference compiled to 0 entities and vanished with no
message).

**Mechanism only.** This module makes every not-kept decision visible and
recoverable, whatever :mod:`athenaeum.rules` / the observation filter /
``athenaeum.never_ingest`` decide should be dropped — it changes no
capture policy (that is issue athenaeum#2598, explicitly out of scope here).

**Stage vocabulary.** :data:`DROP_STAGE_CLASSIFY` / :data:`DROP_STAGE_NEVER_INGEST`
/ :data:`DROP_STAGE_OTHER` are the three stages the entity loop can actually
tell apart by construction. ``DROP_STAGE_CLASSIFY`` covers BOTH "Tier 2's
classify call returned zero entities" and "the observation filter is why it
returned zero" — the two are mechanically indistinguishable from the entity
loop's vantage point: the filter is a prompt fragment injected INTO the
classify call (see :mod:`athenaeum.tiers`'s ``tier2_classify``,
``docs/modules/intake.md``'s "The observation filter" section); there is no
separate return value or flag recording that the filter specifically is why
a response came back empty. Rather than invent an unobservable distinction,
every all-skip classify outcome (the code-artifact filter, the
address-named-entity filter, a Tier 1 old-format skip reaching the unlink
branch, or a bare empty classify response) is tagged ``DROP_STAGE_CLASSIFY``
unless it carries its own ``result.skipped`` entry, in which case it is
tagged :data:`DROP_STAGE_OTHER` and that entry's text becomes the reason.
A never-ingest refusal is tagged :data:`DROP_STAGE_NEVER_INGEST`
unconditionally — it is the one drop cause the entity loop CAN name
precisely (``ProcessingResult.retain_raw_by_design``).

**Excerpt safety.** :func:`safe_excerpt` reuses the SAME contact-address
detectors the PII/excluded-field routing already applies elsewhere
(:func:`athenaeum.contact_patterns.find_inline_emails` / ``find_inline_phones`` /
``mask_contact_address`` — the identical trio :func:`athenaeum.pii.
mask_contact_address`'s own docstring cites for "any context outside the
excluded surface") before truncating to :data:`DROP_EXCERPT_MAX_CHARS`. A
drop row is not the excluded surface, so a contact address must never land
in it verbatim — this is the SAME mask an escalation uses to name an
address a human can recognize without the full value ever reaching
``_pending_questions.md`` (issue athenaeum#2209). The excerpt is taken from
``RawFile.content`` AFTER ``athenaeum.storage.value_routing.
screen_raw_for_read`` has already run (every ``process_one`` caller runs
it first, unconditionally, before any tier reads the body) — so a routed/
redacted sensitive value is also never captured here.

**Where it lives.** The ledger is the install's own state in its store
(athenaeum#3661): ``_drops.jsonl`` in the ``ledgers`` namespace
(``wiki/_drops.jsonl``). Every function takes that *store* (``storage.facade_for`` of
the knowledge root). ``athenaeum storage migrate`` moves an older install's ledger
(:mod:`athenaeum.drops_migrate`).

**Recovery is within the undo window, or through the storage medium after it.** Under
``librarian.drop_action: quarantine`` a dropped raw file's bytes are copied into the
shared rolling undo area (:func:`athenaeum.storage.put_undo`) before the raw file is
removed, the same on a git store, a synced folder and a plain directory; a copy that
cannot be written leaves the raw file where it is. ``athenaeum drops restore`` re-queues
that copy while it is inside the window (``librarian.undo_window_days``). After the
window the undo copy is purged; what is left is the ledger's capped excerpt, and the
raw file only if the storage medium's own history or backup kept it. A quarantined file
an earlier release left in the store's ``quarantine`` namespace
(``wiki/_quarantine/drop-quarantine/...``) is still read by the restore, as a read-only
fallback: nothing writes there any more, and an upgrade never deletes it.

Layering: tier 6 (routines). Imports :mod:`athenaeum.pii` (the excerpt-masking
detectors) and :mod:`athenaeum.queue_privacy`; every byte goes through the store facade
the caller passes. Imported by :mod:`athenaeum.librarian` (L4) and
:mod:`athenaeum._cmd_drops` (L5), both strictly above.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from athenaeum import note_names
from athenaeum.clock import now_iso
from athenaeum.contact_patterns import (
    find_inline_emails,
)
from athenaeum.models import note_blocks
from athenaeum.page_labels import QUESTION_PREFIX, STRICTER_NOTE, WITHHELD, split_note_card
from athenaeum.pii import (
    find_inline_phones,
    is_service_address,
    mask_contact_address,
)
from athenaeum.queue_privacy import QueuePrivacy, cut_text
from athenaeum.storage import note_is_private, raw_text, withheld_marker

log = logging.getLogger(__name__)

__all__ = [
    "DROP_EXCERPT_MAX_CHARS",
    "DROP_LEDGER_FILENAME",
    "DROP_QUARANTINE_DIRNAME",
    "DROP_STAGE_CLASSIFY",
    "DROP_STAGE_NEVER_INGEST",
    "DROP_STAGE_OTHER",
    "DROP_STAGES",
    "DropRecord",
    "count_for_run",
    "find_drop",
    "iter_drops",
    "latest_run_id",
    "quarantine_name",
    "quarantine_raw_file",
    "record_drop",
    "restore_drop",
    "safe_excerpt",
]

#: The drop ledger's name in the store's ``ledgers`` namespace (its artifact-registry
#: row is ``drop-ledger``). One JSONL row per drop, append-only.
DROP_LEDGER_FILENAME = "_drops.jsonl"

#: Issue athenaeum#2609: the directory an earlier release's ``librarian.drop_action:
#: quarantine`` wrote in the store's ``quarantine`` namespace (registry row
#: ``drop-quarantine``), the first segment of every name there. Since athenaeum#3618 nothing
#: writes it (the bytes go to the shared undo area); :func:`restore_drop` still reads it and
#: ``athenaeum storage migrate`` still fills it from the old cache directory.
DROP_QUARANTINE_DIRNAME = "drop-quarantine"

#: Capped length (characters) of the content excerpt a drop row stores.
#: Short on purpose: the ledger is a durable, append-only, git-committed-
#: adjacent record, not a second copy of raw intake -- it exists to tell an
#: operator WHAT was dropped and WHY, not to double as a backup (that is
#: what ``librarian.drop_action: quarantine`` is for).
DROP_EXCERPT_MAX_CHARS = 500

#: Tier 2's classify call returned nothing worth a page (empty response, or
#: every candidate filtered before a Tier-3 action existed) -- see this
#: module's docstring for why the observation filter is folded into this
#: same stage rather than distinguished from it.
DROP_STAGE_CLASSIFY = "classify"

#: ``ProcessingResult.retain_raw_by_design`` -- a never-ingest manifest match
#: (:mod:`athenaeum.never_ingest`). The raw file is RETAINED on disk (never
#: deleted, by that module's own contract) and re-evaluated every run, but
#: this run's content still produced no page -- worth its own drop row.
DROP_STAGE_NEVER_INGEST = "never-ingest"

#: Every other all-skip outcome that carries its own ``result.skipped``
#: entry (today: a Tier-1 old-entity-format match with no create/update).
DROP_STAGE_OTHER = "other"

#: Every stage :func:`record_drop` will accept.
DROP_STAGES = (DROP_STAGE_CLASSIFY, DROP_STAGE_NEVER_INGEST, DROP_STAGE_OTHER)


@dataclass(frozen=True)
class DropRecord:
    """One drop-ledger row (issue athenaeum#2609)."""

    ts: str
    run_id: str
    raw_ref: str
    stage: str
    reason: str | None
    excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "run_id": self.run_id,
            "raw_ref": self.raw_ref,
            "stage": self.stage,
            "reason": self.reason,
            "excerpt": self.excerpt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DropRecord | None":
        raw_ref = data.get("raw_ref")
        if not isinstance(raw_ref, str) or not raw_ref:
            return None
        return cls(
            ts=str(data.get("ts", "")),
            run_id=str(data.get("run_id", "")),
            raw_ref=raw_ref,
            stage=str(data.get("stage", DROP_STAGE_OTHER)),
            reason=data.get("reason") if isinstance(data.get("reason"), str) else None,
            excerpt=str(data.get("excerpt", "")),
        )


def quarantine_name(raw_ref: str) -> str:
    """The name of *raw_ref*'s quarantined copy in the store's ``quarantine`` namespace."""
    return f"{DROP_QUARANTINE_DIRNAME}/{raw_ref}"


def safe_excerpt(
    content: str,
    max_chars: int = DROP_EXCERPT_MAX_CHARS,
    *,
    withhold: Callable[[str], str] | None = None,
) -> str:
    """Build a drop-ledger-safe excerpt of *content*.

    Reuses the existing contact-address detectors
    (:func:`athenaeum.contact_patterns.find_inline_emails` / ``find_inline_phones``) and
    masks every match with :func:`athenaeum.pii.mask_contact_address` BEFORE
    truncating — so a long address that straddles the truncation point is
    still masked (the detectors run over the full text, not the already-cut
    excerpt), and a service identifier (``git@github.com``, a calendar
    group address) is left alone via :func:`athenaeum.pii.is_service_address`,
    matching every other consumer of this detector pair. Whitespace-
    stripped before (NOT after) the length cap, so the cap is an honest
    character count of visible content.

    *withhold* is the step for queue text (:class:`athenaeum.queue_privacy.QueuePrivacy`); a
    value it leaves is masked as above. The text is not cut inside a value or a pointer.
    """
    text = cut_text((content or "").strip(), 8 * max_chars)
    if withhold is not None:
        text = withhold(text)
    for email in find_inline_emails(text):
        if is_service_address(email):
            continue
        text = text.replace(email, mask_contact_address(email))
    for phone in find_inline_phones(text):
        text = text.replace(phone, mask_contact_address(phone))
    return cut_text(text, max_chars)


def _withheld(store: Any, shorten: Callable[..., str], text: str) -> str:
    """*text* of a row, shortened. A log row stops no run: when its values cannot be put
    away, the row says so and holds no text."""
    try:
        return shorten(text, withhold=QueuePrivacy(store, None).text)
    except Exception as exc:  # noqa: BLE001 -- the text is left out, whatever failed
        log.warning("drops: text was left out (%s)", type(exc).__name__)
        return withheld_marker("privacy")


def record_drop(
    store: Any,
    *,
    raw_ref: str,
    content: str,
    stage: str,
    reason: str | None,
    run_id: str,
    now: datetime | None = None,
    note: str = "",
) -> DropRecord:
    """Append one drop row to *store*'s drop ledger and return it (issue athenaeum#2609).

    *content* is reduced to a capped, PII-masked excerpt via
    :func:`safe_excerpt` before it ever reaches the ledger line -- the
    ledger never holds the raw file's full, unmasked body. The store screens
    the row's free-text fields (``excerpt``, ``reason``) as it appends it.

    Callers are responsible for checking :func:`athenaeum.config.
    resolve_drop_log` first -- this function always writes when called (it
    has no opinion about the off switch, matching every other ledger
    writer in this codebase: the resolve_*_enabled check lives at the call
    site, not duplicated into every writer).

    A note that belongs in a private place, or may, is neither named nor quoted
    (:mod:`athenaeum.note_names`). *note* is its whole text, for a *content* that is a part of
    it, when the file is gone already: a part says neither label nor type.
    """
    if stage not in DROP_STAGES:
        raise ValueError(f"stage={stage!r} not in {DROP_STAGES}")
    # A card, or a memory file with no name, says nothing of the note.
    named = not raw_ref.startswith(QUESTION_PREFIX) and not raw_ref.endswith(f"/{WITHHELD}")
    text = (note or raw_text(store, raw_ref) or content) if named else ""
    shown = note_names.public_ref(store, raw_ref, text) if named else raw_ref
    record = DropRecord(
        ts=now_iso(now),
        run_id=run_id,
        raw_ref=shown,
        stage=stage,
        reason=_withheld(store, lambda t, withhold: withhold(t), reason) if reason else reason,
        excerpt=(
            note_names.WITHHELD_TEXT
            if note_names.is_note_id(shown)
            else _withheld(store, safe_excerpt, content)
        ),
    )
    line = json.dumps(record.to_dict(), sort_keys=True)
    store.ledgers.append(DROP_LEDGER_FILENAME, (line + "\n").encode("utf-8"), whole_lines=True)
    return record


def iter_drops(store: Any) -> list[DropRecord]:
    """Read every well-formed row of *store*'s drop ledger, oldest first.

    Tolerates a torn trailing line (a crash mid-write) or a hand-edit —
    skipped, not fatal, mirroring every other JSONL ledger reader in this
    codebase (e.g. :func:`athenaeum.pii._read_jsonl`). Returns ``[]`` when
    the ledger does not exist.
    """
    if store.ledgers.meta(DROP_LEDGER_FILENAME) is None:
        return []
    text = store.ledgers.read(DROP_LEDGER_FILENAME).decode("utf-8", errors="replace")
    records: list[DropRecord] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        rec = DropRecord.from_dict(data) if isinstance(data, dict) else None
        if rec is not None:
            records.append(rec)
    return records


def find_drop(store: Any, raw_ref: str) -> DropRecord | None:
    """The MOST RECENT drop row for *raw_ref*, or ``None`` if it was never dropped."""
    match: DropRecord | None = None
    for rec in iter_drops(store):
        if rec.raw_ref == raw_ref:
            match = rec
    return match


def with_notes(store: Any, records: list[DropRecord]) -> list[DropRecord]:
    """*records*, each for a private note with the note's name and the start of its text, for
    the owner of this machine, while there is an undo copy of the note."""
    at = {r.raw_ref: note_names.epoch(r.ts) for r in records if note_names.is_note_id(r.raw_ref)}
    found = note_names.removed_notes(store, at) if at else {}
    return [
        replace(r, raw_ref=note[0], excerpt=cut_text(note[1], DROP_EXCERPT_MAX_CHARS))
        if (note := found.get(r.raw_ref)) is not None
        else r
        for r in records
    ]


def row_is_open(store: Any, raw_ref: str, excerpt: str) -> bool:
    """Whether a row with *raw_ref* and *excerpt* names or quotes a note that belongs in a
    private place, or may. The note itself says so while it is in ``raw/``. Without it the
    excerpt does, and what an excerpt does not say is not known."""
    if raw_ref.startswith((QUESTION_PREFIX, note_names.NOTE_ID)) or raw_ref.endswith(
        f"/{WITHHELD}"
    ):
        return False
    text = raw_text(store, raw_ref)
    if text:
        return note_is_private(store, raw_ref, text)
    return note_is_private(store, raw_ref, excerpt, whole=bool(note_blocks(excerpt)[0]))


def count_open_rows(store: Any) -> int:
    """How many rows name or quote a note that belongs in a private place, or may. Written
    before such notes were left out, or before the rule was set."""
    return sum(row_is_open(store, rec.raw_ref, rec.excerpt) for rec in iter_drops(store))


def latest_run_id(store: Any) -> str | None:
    """The ``run_id`` of the most recently written drop row, or ``None``."""
    records = iter_drops(store)
    return records[-1].run_id if records else None


def count_for_run(store: Any, run_id: str) -> int:
    """How many drop rows *run_id* wrote."""
    return sum(1 for rec in iter_drops(store) if rec.run_id == run_id)


def quarantine_raw_file(store: Any, raw: Any, *, cache_dir: Path | str | None = None) -> str:
    """Copy a dropped raw file's bytes into the shared undo area, then remove the raw file
    (issue athenaeum#2609, ``librarian.drop_action: quarantine``; athenaeum#3618). Returns
    the undo entry id, which :func:`restore_drop` finds again by the raw file's reference.

    The source file no longer exists at ``raw.path`` after this call — this is a MOVE, not
    a copy, matching ``librarian.drop_action: delete``'s own "the raw no longer lives under
    raw/" contract; only where the recoverable copy lives differs. It is the same on every
    storage medium: nothing here asks whether the store keeps history.

    The copy is written first and the raw file removed only after the undo area accepted
    it: a copy that cannot be written (the area refused, a full disk, a raw file outside
    the store) raises and leaves the raw file in place. The caller (``librarian.py``'s
    entity loop) is responsible for calling this BEFORE recording the drop-ledger row, not
    after — see that call site's own comment — so that a failure here never leaves the
    ledger claiming a quarantine that did not happen.
    """
    from athenaeum.storage import dir_view, put_undo_for_path, undo_operation

    source = dir_view(raw.path.parent).files
    # One operation: the explicit copy (in the caller's cache directory) is the delete's
    # undo copy, so the storage layer does not file a second one (athenaeum#3790).
    with undo_operation():
        undo_id = put_undo_for_path(store, raw.path, cache_dir=cache_dir, refuse_outside=True)
        source.delete(raw.path.name)
    return undo_id


def _entries_not_after_drop(ids: list[str], ts: str) -> list[str]:
    """Keep the undo entries written no later than the drop row *ts* (newest first).

    The quarantine copy is written just before the ledger row, so an entry newer than the
    row is an unrelated later removal of a file with the same reference (athenaeum#3618).
    The row's time has second precision (truncated), so the whole second it names counts,
    plus one more second of grace for the gap between the two writes.
    An unparseable *ts* keeps every entry.
    """
    try:
        row_time = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        cutoff_ms = int((row_time.timestamp() + 2.0) * 1000)
    except ValueError:
        return ids
    kept: list[str] = []
    for undo_id in ids:
        try:
            when_ms = int(undo_id.split("-", 1)[0])
        except ValueError:
            kept.append(undo_id)
            continue
        if when_ms < cutoff_ms:
            kept.append(undo_id)
    return kept


def _card_of(store: Any, listed: str) -> tuple[str, str] | None:
    """``(note ref, note text)`` from the card the ledger name *listed* stands for, or
    ``None`` when this caller cannot read it."""
    from athenaeum import storage

    pointer = storage.note_pointer(listed.removeprefix(QUESTION_PREFIX))
    value = None
    for location in storage.read_locations(STRICTER_NOTE, storage.root_config(store)):
        value = value or store.vault.note_cards([pointer], location).get(pointer)
    if value is None:
        return None
    # The store marks a value it reveals with one invisible character, which is not the note's.
    name, text = split_note_card(value.removeprefix("\u2063"))
    ref = PurePosixPath(name)
    if ref.is_absolute() or ".." in ref.parts or len(ref.parts) < 2:
        return None
    return name, text


def _restorable(store: Any, raw_ref: str) -> tuple[DropRecord, str, str | None]:
    """The newest drop row of the note *raw_ref* names, the note's own ref, and the card's
    text for a stricter note.

    Raises:
        LookupError: there is no such row, or what it names cannot be told.
    """
    if raw_ref.endswith(f"/{WITHHELD}"):
        raise LookupError(
            "this drop is of a memory file with a stricter label, so the ledger keeps neither "
            "its name nor its text. The file was not removed: it is in its memory folder, "
            "and every run looks at it again"
        )
    found: tuple[DropRecord, str, str | None] | None = None
    hidden = note_names.id_of(store, raw_ref)
    unread = False
    for record in iter_drops(store):
        if record.raw_ref.startswith(QUESTION_PREFIX):
            card = _card_of(store, record.raw_ref)
            if card is None:
                unread = True
                if record.raw_ref == raw_ref:
                    raise LookupError(
                        f"the card of {raw_ref!r} cannot be read, so which note it is is not "
                        "known. Nothing was written; run this where the private location "
                        "can be read"
                    )
            elif raw_ref in (record.raw_ref, card[0]):
                found = (record, card[0], card[1])
        elif record.raw_ref in (raw_ref, hidden):
            found = (record, raw_ref, None)
    if found is None:
        more = "; the card of another drop cannot be read, so it may be that one" if unread else ""
        raise LookupError(f"{raw_ref!r} has no recorded drop in the store's drop ledger{more}")
    named = PurePosixPath(found[1])
    if named.is_absolute() or ".." in named.parts:
        raise LookupError(
            f"the ledger row of {raw_ref!r} names a place outside raw/. Nothing was written"
        )
    return found


def restore_drop(
    store: Any, raw_ref: str, *, cache_dir: Path | str | None = None
) -> Path:
    """Re-queue a dropped file's content as fresh raw intake (issue
    athenaeum#2609, ``athenaeum drops restore``).

    Recovery source, in preference order:

    1. The shared undo area (``librarian.drop_action: quarantine``, athenaeum#3618) --
       the file's untruncated bytes, while the entry is inside the undo window.
    2. The store's quarantine, read-only: a file an earlier release quarantined there
       (athenaeum#3661), if still there. It is consumed on restore, as it always was.
    3. The drop ledger's own stored excerpt -- capped and PII-masked (see
       :func:`safe_excerpt`), the only copy available when
       ``librarian.drop_action: delete`` (the default) was in effect, or the
       undo copy has aged out of the window. This is honestly a PARTIAL
       recovery when the original content exceeded
       :data:`DROP_EXCERPT_MAX_CHARS` or contained a masked contact address
       — re-queuing it is still strictly better than the pre-athenaeum#2609
       "the content is simply gone" outcome, and is what the ledger's own
       AC text asks to be re-queued ("a dropped file's content").

    For a note with a stricter label the ledger names the note's card. *raw_ref* may be
    that name or the note's own; the card says which note it is, and holds its text for
    when no other copy is left.

    Raises :class:`LookupError` when *raw_ref* was never dropped (nothing to
    restore), and when the card of a stricter note cannot be read; nothing is written
    then. Writes a NEW raw-intake file under
    ``<store raw>/<raw_ref's source>/`` with a fresh
    ``<timestamp>-<uuid8>.md`` name (the same shape
    :func:`athenaeum.intake.discover_raw_files` expects) — never reuses the
    original filename, so this is unambiguously a re-QUEUE, not an in-place
    undelete. Returns the new file's path.
    """
    record, raw_ref, card_text = _restorable(store, raw_ref)
    if note_names.is_note_id(record.raw_ref):
        at = {raw_ref: note_names.epoch(record.ts)}
        copy = note_names.removed_notes(store, at, cache_dir=cache_dir).get(raw_ref)
        if copy is None:
            raise LookupError(
                f"{raw_ref!r} belongs, or may belong, in a private place, so the ledger has "
                "neither its name nor its text, and this machine has no copy of it: none was "
                "made here, or the undo window is over. Nothing was written"
            )
        raw_ref, card_text = copy

    source = raw_ref.split("/", 1)[0]
    raw_dir = store.directory("raw")
    from athenaeum.storage import (
        AccessDenied,
        BackendKeyError,
        UndoError,
        dir_view,
        find_undo_for_path,
        local,
        read_undo,
    )

    name = quarantine_name(raw_ref)
    held = False
    content: str | None = None
    try:
        # The ref is the one the raw file had when it was dropped, by its text alone.
        ids = find_undo_for_path(store, raw_dir / raw_ref, cache_dir=cache_dir)
    except ValueError:
        ids = []
    ids = _entries_not_after_drop(ids, record.ts)
    for undo_id in ids:  # newest first
        try:
            content = read_undo(undo_id, cache_dir=cache_dir).decode("utf-8")
        except (AccessDenied, local.LocalRefusal, BackendKeyError):
            raise
        except (UndoError, OSError, UnicodeDecodeError):
            continue
        break
    if content is None:
        held = store.quarantine.meta(name) is not None
        # The excerpt of a stricter note is only the pointer to its card.
        kept = record.excerpt if card_text is None else card_text
        content = store.quarantine.read(name).decode("utf-8") if held else kept
    # ``Path.read_text`` / ``write_text`` translated line endings to ``\n``; keep that.
    content = content.replace("\r\n", "\n").replace("\r", "\n")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = raw_dir / source / f"{stamp}-{uuid.uuid4().hex[:8]}.md"
    # The old write was ``Path.write_text``: a new file took the umask (mode is applied
    # before it), not the 0600 default.
    dir_view(raw_dir).files.put(
        f"{source}/{dest.name}", content.encode("utf-8"), expect=None, mode=0o666
    )

    if held:
        store.quarantine.delete(name)

    log.info("drops restore: %s -> %s", raw_ref, dest)
    return dest
