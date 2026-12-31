# SPDX-License-Identifier: Apache-2.0
"""Tier-0 structured upsert for configured entity types (issue athenaeum#2360).

A pre-structured raw whose ``type`` is listed under
``librarian.structured_upsert`` and whose ``uid`` already resolves to a wiki
page is merged onto that page deterministically: no LLM, no model-authored
text. The merge rules are pure config (see
:class:`athenaeum.models.StructuredUpsertSpec`); nothing here knows about any
particular entity type.

Why this exists: every other path that can carry a later update to a known uid
falls short for a page with a fixed H2 layout. ``tier0_passthrough`` declines
an indexed uid, ``tier0_handle_upsert`` only moves source-handle keys, and the
uid-bind path (athenaeum#1982) hands a truncated observation to a Tier-3 merge
that may not touch frontmatter and rewrites body text. This module replaces
named H2 sections, appends new lines to others, unions list keys, sets scalar
keys, and ratchets ordered keys, all under the page's own H1 and identity
frontmatter.

Layering: L2 primitive, a sibling of :mod:`athenaeum.intake`. Imports only
the settings modules (L2), :mod:`athenaeum.models` / :mod:`athenaeum.schemas`
(L1), :mod:`athenaeum.page_text` (L0) and :mod:`athenaeum.storage.filestore` (L0); imported by
the L4 librarian and batch.

Lives in its own module (re-exported from :mod:`athenaeum.librarian`) so that
:mod:`athenaeum.batch` can call it without importing the librarian, the same
reason ``tier0_passthrough`` was hoisted into :mod:`athenaeum.intake`.

Contract:

- ``uid``/``type``/``created``/``access`` and the page's preamble (its H1) are
  never modified.
- No delta means no write and no ``updated`` bump: re-applying a raw is a no-op.
- A raw of a configured type that cannot be applied is REFUSED, never passed
  on: the caller records it as skipped and leaves the raw on disk, so it can
  never fall through to the uid-bind path or the LLM tiers (which would
  flatten the structure this exists to preserve).
- A raw that would put another record's values into a declared
  ``librarian.field_groups.<type>`` group the page already holds is likewise
  REFUSED (issue athenaeum#2197, ``REASON_FIELD_GROUP_MISFIT``). A group's
  declared ``identity`` fields decide which record a raw belongs to
  (athenaeum#4049); a group with none treats one agreeing field as the same
  record. When a misfit does fire, the whole raw is refused, not merged
  piecemeal, so neither value is lost. The outcome's ``field_group_misfits`` names what collided;
  :mod:`athenaeum.schema_amendment_proposals` is what turns that into a
  growing pending-decisions proposal.
- A type's ``drop_sections`` rules (issue athenaeum#2587) let a raw RETIRE
  sections, not just add or replace them: when the raw fills in any of a
  rule's ``when_any`` sections, every section in its ``drop`` list is
  removed from the page outright, even one the type's current ``sections``
  no longer lists at all. Without this, a raw that restructures a page's
  layout (e.g. replacing ``Ingredients``/``Steps`` with a different section
  set) would leave the old sections sitting next to the new ones forever.
- The provenance keys the ``remember`` MCP tool itself stamps when its
  caller omits ``sources`` (``model``, ``originSessionId``, ``source``;
  issue athenaeum#2587) are accepted on every configured type
  unconditionally -- never refused for being undeclared, and never merged
  onto the page, since the page already carries its own provenance. Every
  structured raw written through the common, caller-unchanged ``remember``
  path carries these keys, so refusing them would refuse that whole path.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.bounce_contract import check_tier0_bounce_conformance
from athenaeum.intake import INTAKE_FORMAT_KEY
from athenaeum.merge_settings import (
    STRUCTURED_UPSERT_PROTECTED_KEYS,
    STRUCTURED_UPSERT_PROVENANCE_KEYS,
    resolve_structured_upsert,
)
from athenaeum.models import StructuredUpsertSpec, parse_frontmatter, render_frontmatter
from athenaeum.note_rights import rights_of
from athenaeum.page_names import page_uid, uid_is_not_looked_up
from athenaeum.page_settings import (
    _field_group_identities,
    _warn_field_group,
    resolve_page_type_field_groups,
)
from athenaeum.page_text import Section as _Section
from athenaeum.page_text import as_list as _as_list
from athenaeum.page_text import ends_in_open_fence as _ends_in_open_fence
from athenaeum.page_text import norm_line as _norm_line
from athenaeum.page_text import split_sections as _split_sections
from athenaeum.privacy_decide import UndecidedText, settle_note
from athenaeum.privacy_rules import active_rules
from athenaeum.schemas import validate_wiki_meta
from athenaeum.storage import (
    ReadOnlySurfaceError,
    local,
    read_file,
    require_writable_path,
    write_file,
)
from athenaeum.store_links import admit_page_write
from athenaeum.strict_notes import hold_for_uid
from athenaeum.stricter_note import guard_for
from athenaeum.stuck_ledger import PRIVATE_STORE_AWAY

if TYPE_CHECKING:
    from athenaeum.models import EntityIndex, RawFile

log = logging.getLogger(__name__)

#: Frontmatter keys that are the page's identity: the page's own value always wins.
_IDENTITY_KEYS = STRUCTURED_UPSERT_PROTECTED_KEYS | {"name"}

STATUS_APPLIED = "applied"
STATUS_NOOP = "noop"
STATUS_REFUSED = "refused"

#: ``skipped`` entries recorded for a refused raw are ``structured-upsert-<reason>``.
#: The page is in a private store, or belongs in one that cannot take it (athenaeum#4486).
REASON_PRIVATE_STORE = "private-store"
REASON_UID_WITH_VALUE = "uid-with-value"
#: That store is not there now. The note is tried again until it is.
REASON_PRIVATE_STORE_AWAY = PRIVATE_STORE_AWAY
REASON_TYPE_MISMATCH = "type-mismatch"
REASON_INELIGIBLE = "ineligible"
REASON_UNRESOLVED_UID = "unresolved-uid"
REASON_UNAPPLIABLE = "unappliable"
#: The page the uid names lives on a ``read_only`` surface (athenaeum#2621).
REASON_READ_ONLY_SURFACE = "read-only-surface"
REASON_STORE_BOUNDARY = "store-boundary"
#: The merged page would have a value a privacy rule flags and nobody cleared (athenaeum#4002).
REASON_HELD = "held-for-privacy"
#: Issue athenaeum#2197: the raw's value for a declared single-valued field
#: group's field differs from a different value the page already holds.
#: Refused (never applied, never partially merged) so the existing page is
#: untouched and the raw stays on disk -- see ``tier0_structured_upsert``'s
#: ``field_group_misfits`` output, which names what to propose.
REASON_FIELD_GROUP_MISFIT = "field-group-misfit"


@dataclass(frozen=True)
class FieldGroupMisfit:
    """One declared single-valued field-group slot a raw would have written
    on a record it is not confirmed to belong to (issue athenaeum#2197; the
    rule is :func:`_detect_field_group_misfits`'s). ``existing_value`` is
    ``None`` where the raw would have filled a field the record lacks.

    Pure data -- :func:`athenaeum.schema_amendment_proposals.record_field_group_misfits`
    is what turns a list of these into a growing pending-decisions proposal.
    """

    page_type: str
    field_group: str
    field: str
    existing_value: Any
    incoming_value: Any


@dataclass(frozen=True)
class StructuredUpsertOutcome:
    """What :func:`tier0_structured_upsert` did with a configured-type raw."""

    status: str
    uid: str = ""
    name: str = ""
    reason: str = ""
    #: Non-empty only for a :data:`REASON_FIELD_GROUP_MISFIT` refusal (issue
    #: athenaeum#2197) -- every declared-group field the raw's value collided
    #: with. Empty for every other status/reason, including every
    #: pre-athenaeum#2197 caller's outcome.
    field_group_misfits: tuple[FieldGroupMisfit, ...] = ()
    #: Why, for the log: set for a note kept for a private store (athenaeum#4486).
    detail: str = ""

    @property
    def skipped_label(self) -> str:
        return f"structured-upsert-{self.reason}"


def _read_text(path: Path) -> str:
    """The page's text, as ``Path.read_text(encoding="utf-8")`` returned it
    (universal newlines); a missing page raises :class:`FileNotFoundError`."""
    data = read_file(path)
    if data is None:
        raise FileNotFoundError(f"no such page: {path}")
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _raw_section_map(sections: list[_Section]) -> dict[str, str]:
    out: dict[str, str] = {}
    for sec in sections:
        content = sec.text.strip()
        if content:
            out[sec.key] = f"{out[sec.key]}\n{content}" if sec.key in out else content
    return out


def _merge_body(
    spec: StructuredUpsertSpec,
    page_body: str,
    raw_body: str,
    allow_replace: bool = True,
) -> str | None:
    """Merged body text, or ``None`` when the body needs no change.

    Raises :class:`ValueError` when the raw carries content nothing would
    place, since dropping it silently would lose it once the raw is consumed:
    non-empty text under an H2 the spec does not configure, non-empty text
    between the H1 and the first H2, or a body that ends inside an unclosed
    code fence (every later heading would be swallowed into the fence).

    *allow_replace* ``False`` leaves existing ``replace_sections`` untouched
    (a lower-ranked raw must not overwrite a higher-ranked page's content)
    and skips every ``drop_sections`` rule for the same reason.
    """
    if _ends_in_open_fence(raw_body):
        raise ValueError("raw body ends inside an unclosed code fence")
    raw_preamble, raw_sections = _split_sections(raw_body)
    loose = []
    seen_h1 = False
    for ln in raw_preamble.splitlines():
        if not ln.strip():
            continue
        if not seen_h1 and ln.startswith("# "):  # only the first, unindented H1
            seen_h1 = True
        else:
            loose.append(ln)
    if loose:
        raise ValueError("raw has text between the H1 and the first H2 that no section holds")
    raw_map = _raw_section_map(raw_sections)
    canon = {title.casefold(): i for i, title in enumerate(spec.sections)}
    stray = sorted(k for k in raw_map if k not in canon)
    if stray:
        raise ValueError(f"raw has non-empty section(s) not in `sections`: {stray}")

    preamble, page_sections = _split_sections(page_body)
    changed = False
    # Section drop rules (issue athenaeum#2587): a layout change (e.g. an
    # Ingredients/Steps page converted to a household Shopping/Prep/Cooking/
    # Serve layout) must REMOVE the old sections, not merely leave them
    # stale next to the new ones. A rule fires when the raw carries non-empty
    # content for any of its `when_any` sections; every one of its `drop`
    # sections is then removed from the page outright, whether or not it is
    # even a section `sections` still knows about. Gated by *allow_replace*
    # like `replace_sections`: a lower-ranked raw must not retire a
    # higher-ranked page's sections either.
    if allow_replace and spec.drop_sections:
        to_drop: set[str] = set()
        for trigger, drop in spec.drop_sections:
            if any(raw_map.get(key) for key in trigger):
                to_drop |= drop
        if to_drop:
            kept = [sec for sec in page_sections if sec.key not in to_drop]
            if len(kept) != len(page_sections):
                changed = True
            page_sections = kept
    for idx, title in enumerate(spec.sections):
        key = title.casefold()
        raw_content = raw_map.get(key, "")
        if not raw_content:
            continue
        existing = next((s for s in page_sections if s.key == key), None)
        if existing is None:
            new = _Section(title=title, heading=f"## {title}\n", text=f"\n{raw_content}\n")
            pos = None
            for j, sec in enumerate(page_sections):
                ci = canon.get(sec.key)
                if ci is not None and ci < idx:
                    pos = j + 1
            if pos is None:
                for j, sec in enumerate(page_sections):
                    ci = canon.get(sec.key)
                    if ci is not None and ci > idx:
                        pos = j
                        break
            page_sections.insert(len(page_sections) if pos is None else pos, new)
            changed = True
            continue
        current = existing.text.strip()
        if key in spec.replace_sections:
            if allow_replace and raw_content != current:
                existing.text = f"\n{raw_content}\n"
                changed = True
        elif key in spec.append_sections:
            seen = {_norm_line(ln) for ln in current.splitlines() if ln.strip()}
            fresh: list[str] = []
            for ln in raw_content.splitlines():
                n = _norm_line(ln)
                if n and n not in seen:
                    seen.add(n)
                    fresh.append(ln.rstrip())
            if fresh:
                base = f"{current}\n" if current else ""
                existing.text = f"\n{base}" + "\n".join(fresh) + "\n"
                changed = True
    if not changed:
        return None

    blocks = []
    for sec in page_sections:
        content = sec.text.strip("\n")
        head = sec.heading.rstrip("\n")
        blocks.append(f"{head}\n\n{content}\n" if content else f"{head}\n")
    pre = preamble.rstrip("\n")
    lead = f"{pre}\n\n" if pre.strip() else preamble
    return lead + "\n".join(blocks)


def _rank_regressed(
    spec: StructuredUpsertSpec, existing: dict[str, Any], raw: dict[str, Any]
) -> bool:
    """True when the raw ranks below the page on any ordered key.

    A raw value that is missing or not in the rank list counts as the lowest rank
    (when the page holds a ranked value), so it can never replace a ranked page's
    sections.
    """
    for key, ranks in spec.ordered_keys:
        current = str(existing.get(key, ""))
        if current not in ranks:
            continue
        incoming = str(raw.get(key, ""))
        if incoming not in ranks or ranks.index(incoming) < ranks.index(current):
            return True
    return False


def _detect_field_group_misfits(
    type_groups: dict[str, tuple[str, ...]],
    spec: StructuredUpsertSpec,
    page_type: str,
    existing: dict[str, Any],
    raw: dict[str, Any],
    identities: dict[str, tuple[str, ...]],
) -> list[FieldGroupMisfit]:
    """Declared single-valued field-group conflicts between *raw* and *existing*
    (issue athenaeum#2197, athenaeum#4049).

    ``type_groups`` empty (no groups declared for *page_type*) always returns
    ``[]`` regardless of field names or values: there are no implicit groups.

    A group with declared ``identity`` fields (*identities*) is judged on those
    alone. The raw is an update to the record on the page only when every
    identity field is in the group, non-empty on both sides and equal. An
    identity field holding different values is a misfit. When the record is
    not confirmed and the page already holds some of the group, anything the
    merge would change in the group is a misfit, filling an empty field
    included, since that would mix two records.

    A group with no declared identity keeps the older rule over
    ``spec.set_keys``: a field differing from a non-empty value on the page is
    a misfit only when no other field of the group agrees. One agreeing field,
    a stage as much as a name, lets the rest be overwritten; declaring
    ``identity`` is what closes that.
    """
    if not type_groups:
        return []
    field_to_group = {
        field_name: group_name
        for group_name, fields in type_groups.items()
        if group_name not in identities
        for field_name in fields
    }
    # Per group: candidate (key, existing, incoming) diffs, and whether any
    # OTHER field in the same group agrees (non-empty on both sides, equal)
    # -- the signal that this raw updates the record already on the page
    # rather than naming a different one.
    group_diffs: dict[str, list[tuple[str, Any, Any]]] = {}
    group_has_agreement: dict[str, bool] = {}
    for key in spec.set_keys:
        group_name = field_to_group.get(key)
        if group_name is None:
            continue
        incoming_value = raw.get(key)
        if incoming_value in (None, "", [], {}):
            continue
        existing_value = existing.get(key)
        if existing_value in (None, "", [], {}):
            continue
        if existing_value == incoming_value:
            group_has_agreement[group_name] = True
        else:
            group_diffs.setdefault(group_name, []).append((key, existing_value, incoming_value))

    misfits: list[FieldGroupMisfit] = []
    for group_name, diffs in group_diffs.items():
        if group_has_agreement.get(group_name):
            continue
        for key, existing_value, incoming_value in diffs:
            misfits.append(
                FieldGroupMisfit(
                    page_type=page_type,
                    field_group=group_name,
                    field=key,
                    existing_value=existing_value,
                    incoming_value=incoming_value,
                )
            )

    empty: tuple[object, ...] = (None, "", [], {})

    def identity_value(value: object) -> object:
        # The one normalisation: surrounding space, and one Unicode form.
        return unicodedata.normalize("NFC", value.strip()) if isinstance(value, str) else value

    merged = _merge_frontmatter(spec, existing, raw)
    for group_name, identity in identities.items():
        fields = type_groups.get(group_name, ())
        if all(existing.get(key) in empty for key in fields):
            continue
        held = {key: identity_value(existing.get(key)) for key in identity}
        given = {key: identity_value(raw.get(key)) for key in identity}
        conflicting = [
            key
            for key in identity
            if held[key] not in empty and given[key] not in empty and held[key] != given[key]
        ]
        confirmed = bool(identity) and all(
            key in fields and held[key] not in empty and given[key] == held[key]
            for key in identity
        )
        if confirmed:
            continue
        changed = [key for key in fields if merged.get(key) != existing.get(key)]
        for key in dict.fromkeys([*conflicting, *changed]):
            misfits.append(
                FieldGroupMisfit(
                    page_type=page_type,
                    field_group=group_name,
                    field=key,
                    existing_value=existing.get(key),
                    incoming_value=raw.get(key),
                )
            )
    return misfits


def _merge_frontmatter(
    spec: StructuredUpsertSpec,
    existing: dict[str, Any],
    raw: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(existing)
    for key in spec.union_keys:
        if key in STRUCTURED_UPSERT_PROTECTED_KEYS:
            continue
        current = _as_list(merged.get(key))
        have = {str(v) for v in current}
        added = []
        for item in _as_list(raw.get(key)):
            if str(item) not in have:
                have.add(str(item))
                added.append(item)
        if added:
            merged[key] = current + added
    for key in spec.set_keys:
        value = raw.get(key)
        if key in STRUCTURED_UPSERT_PROTECTED_KEYS or value in (None, "", [], {}):
            continue
        if merged.get(key) != value:
            merged[key] = value
    for key, ranks in spec.ordered_keys:
        value = raw.get(key)
        if key in STRUCTURED_UPSERT_PROTECTED_KEYS or value is None:
            continue
        if str(value) not in ranks:
            continue
        held = str(merged.get(key, ""))
        current_rank = ranks.index(held) if held in ranks else -1
        if ranks.index(str(value)) > current_rank:
            merged[key] = str(value)
    return merged


def kept_for_private_store(
    raw: RawFile,
    index: EntityIndex,
    store: storage.StorageFacade,
    config: dict[str, object] | None,
    location: str | None,
) -> StructuredUpsertOutcome | None:
    """The refusal of a note whose ``uid`` is that of a page in a private store, or whose own
    page belongs in one that cannot take it now, or whose ``uid`` holds a value its writer may
    not read; ``None`` for any other (athenaeum#4486).

    For every page type: the note must reach no later step, which would start a public page.
    A bounce report is let through: it is about an address and marks a contact record.
    """
    settings = config or storage.store_config(store)
    if uid_is_not_looked_up(raw, settings):
        why = "its uid holds a value its writer may not read, so no page was looked for"
        return StructuredUpsertOutcome(STATUS_REFUSED, "", "", REASON_UID_WITH_VALUE, detail=why)
    if location not in (None, storage.DEFAULT_ADAPTER_NAME):
        return None
    if check_tier0_bounce_conformance(raw.content).conforms:
        return None
    meta, _body = parse_frontmatter(raw.content)
    if not isinstance(meta, dict):
        return None
    # The lookups read the list of pages in private stores, which may not be readable.
    try:
        uid = page_uid(
            str(meta.get("uid") or "").strip(),
            lambda wanted: index.get_by_uid(wanted) is not None,
            store=store,
            config=settings,
            location=location,
            private_too=True,
        )
        if uid:
            meta["uid"] = uid
        if uid and index.get_by_uid(uid) is None:
            if storage.private_page_holds(store, settings, uid, raw.content):
                return StructuredUpsertOutcome(STATUS_NOOP, uid, "")
            storage.place_of_new_page(store, settings, meta)
    except ReadOnlySurfaceError as exc:
        away = not isinstance(exc, storage.PrivatePageExists)
        reason = REASON_PRIVATE_STORE_AWAY if away else REASON_PRIVATE_STORE
        return StructuredUpsertOutcome(STATUS_REFUSED, "", "", reason, detail=str(exc))
    hold = hold_for_uid(raw, index, settings, uid=uid)
    if hold is None:
        return None
    reason = hold.label.removeprefix("structured-upsert-")
    return StructuredUpsertOutcome(STATUS_REFUSED, "", "", reason, detail=hold.reason)


def tier0_structured_upsert(
    raw: RawFile,
    index: EntityIndex,
    store: storage.StorageFacade,
    valid_types: list[str],
    config: dict[str, object] | None = None,
    dry_run: bool = False,
    *,
    location: str | None = None,
) -> StructuredUpsertOutcome | None:
    """Merge a configured-type raw onto the existing page its ``uid`` names.

    Returns ``None`` when this step does not apply (nothing configured, no
    parseable frontmatter, or the raw's ``type`` is not configured): the caller
    carries on exactly as it did before this step existed. Otherwise returns an
    outcome: ``applied`` (page rewritten), ``noop`` (no delta: nothing written,
    ``updated`` untouched), or ``refused`` (logged at WARNING; the caller must
    record it as skipped, leave the raw on disk, and stop).

    *store* (and the *location* of the wiki in it, ``None`` for the default one) is
    what the merged page's store-boundary check runs against; the target path comes
    from *index*.
    """
    private = kept_for_private_store(raw, index, store, config, location)
    if private is not None and private.status == STATUS_NOOP:
        log.info("  Raw %s: its private page has all of it already", raw.ref)
        return private
    if private is not None:
        log.warning("  Raw %s is kept: %s", raw.ref, private.detail)
        return private
    specs = resolve_structured_upsert(config)
    if not specs:
        return None
    meta, raw_body = parse_frontmatter(raw.content)
    if not meta:
        return None
    # athenaeum#3316: `intake_format` is the engine's own key, dropped exactly as the
    # compile path drops it; it is not producer content for the allowlist to refuse.
    meta.pop(INTAKE_FORMAT_KEY, None)
    etype = str(meta.get("type", "") or "").strip()
    spec = specs.get(etype)
    if spec is None:
        return None

    uid = page_uid(
        str(meta.get("uid", "") or "").strip(),
        lambda wanted: index.get_by_uid(wanted) is not None,
        store=store,
        config=config,
        location=location,
    )
    if uid:
        meta["uid"] = uid  # the page's own: a flagged one the note says is not written
    name = str(meta.get("name", "") or "").strip()

    def refuse(
        reason: str,
        detail: str,
        *,
        misfits: tuple[FieldGroupMisfit, ...] = (),
    ) -> StructuredUpsertOutcome:
        log.warning(
            "  T0 structured-upsert: raw %s (type %s, uid %r) refused: %s; "
            "leaving the raw on disk, not falling through to the LLM tiers",
            raw.ref,
            etype,
            uid,
            detail,
        )
        return StructuredUpsertOutcome(STATUS_REFUSED, uid, name, reason, misfits)

    if not uid or not name or etype not in valid_types:
        return refuse(REASON_INELIGIBLE, "needs a non-empty uid and name and a schema-valid type")
    page_path = index.get_by_uid(uid)
    if page_path is None or not local.probe(page_path).exists:
        return refuse(REASON_UNRESOLVED_UID, "uid does not resolve to an existing page")
    wiki_path = store.directory("wiki", location=location)
    # Issue athenaeum#2621: a page on a read-only mount is never rewritten.
    try:
        require_writable_path(page_path, wiki_path.parent, config, op="structured upsert")
    except ReadOnlySurfaceError as exc:
        return refuse(REASON_READ_ONLY_SURFACE, f"{type(exc).__name__}: {exc}")
    existing_meta, existing_body = parse_frontmatter(_read_text(page_path))
    if not existing_meta:
        return refuse(REASON_UNRESOLVED_UID, f"page {page_path.name} has no frontmatter")
    existing_type = str(existing_meta.get("type", "") or "").strip()
    if existing_type != etype:
        return refuse(
            REASON_TYPE_MISMATCH,
            f"page {page_path.name} is type {existing_type!r}, raw is {etype!r}",
        )

    # athenaeum#4490: the whole note, its frontmatter too, is kept off a looser page.
    guard = guard_for(
        raw,
        store,
        config,
        root=wiki_path.parent,
        location=location,
    )
    if guard is not None and not guard.accepts(_read_text(page_path)):
        if not dry_run:
            guard.keep_off(page_path, index=index)
        return StructuredUpsertOutcome(STATUS_APPLIED, uid, name)

    # Every raw frontmatter key must be handled: identity keys (the page's own
    # values win; a differing raw ``name`` is ignored because name and H1 are
    # identity), the provenance keys the ``remember`` MCP tool itself stamps
    # when its caller omits ``sources`` (issue athenaeum#2587 -- accepted on
    # every type unconditionally, and dropped rather than merged, since the
    # page already carries its own provenance), or a key the spec merges
    # (union/set/ordered) or deliberately ignores (keep). Anything else would
    # be silently lost when the raw is consumed, so refuse it, naming the keys.
    known = (
        _IDENTITY_KEYS
        | STRUCTURED_UPSERT_PROVENANCE_KEYS
        | set(spec.union_keys)
        | set(spec.set_keys)
        | {k for k, _ in spec.ordered_keys}
        | set(spec.keep_keys)
    )
    unknown = sorted(str(k) for k in meta if k not in known)
    if unknown:
        return refuse(
            REASON_UNAPPLIABLE,
            f"raw carries frontmatter key(s) the config neither merges nor keeps: {unknown}",
        )

    # Issue athenaeum#2197: a declared single-valued field-group conflict is
    # checked BEFORE any merge is computed -- the whole raw is refused
    # (never partially applied) so the page keeps both the existing and the
    # not-yet-adopted incoming value intact, and the raw itself (the only
    # copy of the colliding record) stays on disk rather than being
    # consumed. Types with no `librarian.field_groups` entry get an empty
    # `type_groups`, so this is a complete no-op for every pre-athenaeum#2197
    # deployment and every page type that declares no groups.
    type_groups = resolve_page_type_field_groups(config).get(etype, {})
    identities = _field_group_identities(config).get(etype, {})
    for group_name, identity in identities.items():
        if kept := [key for key in identity if key in spec.keep_keys]:
            _warn_field_group(
                etype,
                group_name,
                f"identity field(s) {kept} are listed under keep_keys, so a raw's "
                "value never reaches the page and the group stops taking updates",
            )
    misfits = _detect_field_group_misfits(
        type_groups, spec, etype, existing_meta, meta, identities
    )
    if misfits:
        return refuse(
            REASON_FIELD_GROUP_MISFIT,
            "declared field group(s) "
            f"{sorted({m.field_group for m in misfits})} already hold a "
            "record this raw is not confirmed to belong to: the identity "
            "differs or is formatted differently, or is missing -- its values "
            "are not written onto it",
            misfits=tuple(misfits),
        )

    raw_name = str(meta.get("name", "") or "").strip()
    page_name = str(existing_meta.get("name", "") or "").strip()
    if raw_name != page_name:
        log.info(
            "  T0 structured-upsert: raw name %r differs from page name %r; keeping the page's",
            raw_name,
            page_name,
        )

    def merged_body(text: str) -> str | None:
        return _merge_body(
            spec,
            existing_body,
            text,
            allow_replace=not _rank_regressed(spec, existing_meta, meta),
        )

    try:
        new_body = merged_body(raw_body)
        if not dry_run:
            # athenaeum#4002: the note's own text is settled, never what the page has.
            taken = {key: meta[key] for key in (*spec.union_keys, *spec.set_keys) if key in meta}
            given, writer = raw_body if new_body is not None else "", rights_of(raw)
            fields, settled = settle_note(
                taken,
                given,
                store=store,
                page=uid,
                page_type=etype,
                page_name=page_name,
                source_ref=raw.ref,
                entity_index=index,
                writer=rights_of(raw),
            )
            if (fields != taken or settled != given) and not all(
                writer.may_read(rule.name) for rule in active_rules(config)
            ):
                # What the page has already is not added again, and that would show.
                return refuse(REASON_HELD, "it has a value that its writer may not read")
            meta = {**meta, **fields}
            if new_body is not None and settled != raw_body:
                new_body = merged_body(settled)
    except UndecidedText as exc:
        return refuse(REASON_HELD, str(exc))
    except ValueError as exc:
        return refuse(REASON_UNAPPLIABLE, str(exc))
    merged_meta = _merge_frontmatter(spec, existing_meta, meta)
    # A note never changes the label of a page.
    if guard is not None and guard.labels is not None:
        key = guard.labels.key
        merged_meta.pop(key, None)
        if key in existing_meta:
            merged_meta[key] = existing_meta[key]
    if new_body is None and merged_meta == existing_meta:
        log.info("  T0 structured-upsert: %s (%s): no delta, no-op", name, uid)
        return StructuredUpsertOutcome(STATUS_NOOP, uid, name)

    merged_meta["updated"] = date.today().isoformat()
    try:
        validate_wiki_meta(merged_meta, declared_types=valid_types)
    except ValueError as exc:  # pydantic.ValidationError subclasses ValueError
        return refuse(REASON_UNAPPLIABLE, f"merged frontmatter fails the schema: {exc}")
    merged_text = (
        render_frontmatter(merged_meta)
        + "\n"
        + (new_body if new_body is not None else existing_body)
    )
    if not dry_run:
        if store.would_hold(page_path, merged_text.encode("utf-8")):
            return refuse(REASON_HELD, "the merged page has a value nobody has cleared")
        # athenaeum#2619: a refusal leaves the raw on disk like every other refusal here.
        if not admit_page_write(
            store, page_path, merged_text, index=index, config=config,
            source="structured-upsert", location=location,
        ):
            return refuse(
                REASON_STORE_BOUNDARY,
                "the merged page would link to a page on a more private store",
            )
        write_file(page_path, merged_text.encode("utf-8"))
    log.info("  T0 structured-upsert: %s → %s (merged)", name, page_path.name)
    return StructuredUpsertOutcome(STATUS_APPLIED, uid, name)
