# SPDX-License-Identifier: Apache-2.0
"""Deterministic field-correction fast path (issue athenaeum#797).

Implements the conformance format specified in `docs/design/field-corrections.md`:
a `.jsonl` batch a writer MAY submit into the ordinary `raw/<source>/` intake
tree to have a field-level change applied at tier 0 (mechanical, no LLM),
instead of paying LLM compilation per fact or bypassing the librarian
entirely.

**The one rule this module must preserve** (`field-corrections.md` §1.1):
conformance sets how deep in the tier ladder a submission enters; it never
sets whether it enters. Every failure to conform is a fallthrough to a
higher tier, never a rejection — a `None`/empty return from any function
here means "the caller must route this to ordinary intake / reasoning",
never "drop it."

Layering: L2 primitive, same tier as :mod:`athenaeum.intake`. Imports only
leaf/service modules — :mod:`athenaeum.models`, :mod:`athenaeum.provenance`,
:mod:`athenaeum.precedence`, :mod:`athenaeum.registry`,
:mod:`athenaeum.schemas`, :mod:`athenaeum.storage.filestore`, :mod:`athenaeum.config`,
:mod:`athenaeum.storage`, :mod:`athenaeum.compiled_exempt` (module-scope,
issue athenaeum#1419 — see :func:`write_correction_handoff`; undeclared in
``tests/fixtures/layer_declarations.py`` same as every other importer of it),
:mod:`athenaeum.trust_graph` (module-scope, issue athenaeum#2331/TG3 — the
pure `compare_sources` override layer; L1, so this stays a forward-only
edge), :mod:`athenaeum.trust_policy` (the policy interface, athenaeum#4177),
and (function-local, per call site — see
:func:`_resolve_email_handle` and the §7.1 sensitivity-routing helpers)
:mod:`athenaeum.pii`. Must never import
:mod:`athenaeum.intake`,
:mod:`athenaeum.librarian`, :mod:`athenaeum.merge`, or :mod:`athenaeum.tiers`
— `intake.py` imports :func:`parse_batch_envelope` from here (the "valid
envelope" single definition, §3.1), and a back-edge would reintroduce the
import cycle those modules were split to avoid (issue athenaeum#545). The
run-loop wiring (`librarian._run_correction_phase`), the escalation writer
(`tiers.tier4_escalate`) and discovery (`intake.discover_raw_files`) all call
INTO this module; it never calls back.

This module is organized in the order `docs/design/field-corrections.md` presents
its sections:

- §3.1 valid-envelope recognition (:func:`parse_batch_envelope`) — the
  single definition shared by `intake.discover_raw_files`'s skip and this
  module's own batch processing, so the two can never drift (§3.1's own
  warning: a schema_version check dropped from one site but not the other
  reintroduces the "seen by nothing" bug this design exists to remove).
- §3.2/§3.3/§5.2 record shape, target resolution, ``correction_id``
  (:func:`hoist_record`, :func:`compute_correction_id`, :func:`resolve_target`).
- §4/§5.1/§6/§7 the tier-0 applier (:func:`process_correction_record`) —
  op semantics, the delta gate, the precedence policy + monotone
  suppression rule, and routing (sensitivity + schema evolution).
- §5.3/§5.4/§8/§8.1/§10.2 batch-level orchestration
  (:func:`apply_correction_batch`) — the audit ledger, retirement,
  fallthrough handoff, and escalation, called from
  `librarian._run_correction_phase`.

**Decisions the design doc leaves to the implementation** (documented here,
not silently baked in — see the athenaeum#797 completion report for the full list):

- The undated-tie / escalation date comparison (§6.2's "newer ``observed_at``
  wins") has no PERSISTED counterpart to compare against — ``field_sources``'
  per-value shape is ``{value, source}`` only (§4), no ``observed_at``. This
  module compares the correction's ``observed_at`` against the target page's
  (or sensitive-surface record's) ``updated:`` timestamp as the closest
  available proxy for "when the incumbent was last touched."
- §7.2 schema evolution only fires for an attribute that is BOTH on the
  §6.3 allowlist AND has an explicit ``librarian.corrections.schema_slots``
  entry. An allowlisted attribute with no ``schema_slots`` entry writes
  directly as ordinary frontmatter (schemas.py's per-type models already
  tolerate unknown keys via ``extra="allow"``, same mechanism as
  source-handle keys) — §7.2's three dispositions are for when the
  deployment explicitly asks for non-default routing, not the general case.
- Escalation reuses the EXISTING ``tiers.tier4_escalate`` / ``EscalationItem``
  writer rather than inventing a correction-specific one — ``EscalationItem``
  already defaults ``members=[]`` and ``proposal=None``, so a memberless
  correction entry renders through the unmodified existing path. This
  module adds its OWN ``correction_id`` dedup pass in front of that call
  (§8's dedup requirement — ``tier4_escalate``'s own dedup keys on a
  members-involved/passage-hash shape that a correction does not carry).
- §6.2's final "equal rank, indistinguishable dates" branch applies the
  correction rather than escalating when the incumbent's own per-field
  attribution (``field_sources.<field>``, never the page-level ``source:``
  fallback) and the incoming source name the same writer (issue
  athenaeum#1803) — the writer is superseding its own earlier value, not
  losing to a different claimant. See :func:`_same_writer`.
- The same tie-break compares against the page's ``updated:`` as it stood
  BEFORE the current batch first wrote the page (issue athenaeum#3621), not
  the stamp an earlier record of the same batch just left. Otherwise a batch
  applied on a later day than its ``observed_at`` would defer its own later
  fields against its first field's stamp. The pre-batch value is used only
  while the page still carries the stamp this batch wrote; a page touched by
  anything else since (including an earlier batch in the same run) is compared
  at its current stamp, so cross-writer arbitration is unchanged. Tracking is
  per batch (:func:`process_batch_file`); see :func:`_tiebreak_updated`.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    # Issue athenaeum#2210: type-only, same discipline this module already
    # applies to every other `athenaeum.pii` use (see the module docstring's
    # "Layering" note) — this module is L2 and must not import the L3
    # attribution seam at module scope.
    from athenaeum.pii_attribution import AttributionContext

from pydantic import ValidationError as PydanticValidationError

from athenaeum import access, storage
from athenaeum.compiled_exempt import mark_exempt
from athenaeum.config import (
    resolve_corrections_fields,
    resolve_corrections_max_batch_bytes,
    resolve_corrections_max_records_per_batch,
    resolve_corrections_max_records_per_run,
    resolve_corrections_retry_days,
    resolve_corrections_schema_slots,
    resolve_source_trust_edges,
    resolve_source_trust_enabled,
)
from athenaeum.models import (
    EntityIndex,
    WikiEntity,
    coerce_bucket,
    generate_uid,
    is_retired,
    is_tombstone,
    parse_frontmatter,
    parse_superseded_by,
    render_frontmatter,
    slugify,
    tombstone_target,
    validity_bound_str,
)
from athenaeum.precedence import source_rank
from athenaeum.provenance import parse_source
from athenaeum.registry import (
    LIST_HANDLE_KEYS,
    SOURCE_HANDLE_KEYS,
    build_registry,
    collect_handles,
)
from athenaeum.schemas import KNOWN_TYPES, validate_wiki_meta
from athenaeum.storage import (
    PREVIOUS_READ_MAPPING,
    BackendKeyError,
    ConflictError,
    HistoryError,
    StorageConfigError,
    StorageFacade,
    Store,
    UndeclaredVaultDataError,
    append_file,
    content_reader_for,
    dir_view,
    discard_rule_for_field_any_type,
    has_raw_hold,
    is_excluded,
    load_config,
    load_entity_index,
    load_schema_list,
    local,
    location_for_class,
    note_discard,
    open_history_store,
    put_undo_for_path,
    read_file,
    remove_file,
    repository,
    route_for,
    routes_yaml,
    undo_operation,
    write_file,
)
from athenaeum.storage.local import within_folder
from athenaeum.trust_graph import (
    INCOMPARABLE,
    OUTRANKED,
    OUTRANKS,
    UNKNOWN_EVIDENCE_KIND,
    SourceTrustEdge,
    compare_sources,
)
from athenaeum.trust_policy import (
    SourceQuestion,
    TrustPolicyRun,
    load_trust_policy_run,
)

log = logging.getLogger(__name__)

#: What a degrading read swallows: the old ``OSError`` plus the storage refusals
#: for a name or location it will not read.
_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError)


def _read_text(path: Path) -> str:
    """The file at *path* as text; a missing file is the ``FileNotFoundError`` it always was."""
    data = read_file(path)
    if data is None:
        raise FileNotFoundError(f"no such file: {path}")
    return data.decode("utf-8")


def _write_text(path: Path, text: str) -> None:
    """Replace the file at *path* with *text* through storage's atomic write."""
    write_file(path, text.encode("utf-8"))


#: A file that changed between its read and its write is read again and the edit
#: planned afresh, this many times in all, before the write is given up on.
_REPLAN_ATTEMPTS = 5


def _read_versioned(path: Path) -> tuple[str, str]:
    """``(text, version)`` of the file at *path*. The version is read before the bytes,
    so a write that names it never replaces a file that changed in between. A missing
    file is the ``FileNotFoundError`` it always was."""
    files = dir_view(path.parent).files
    page = files.meta(path.name)
    data = files.read(path.name)
    if page is None or data is None:
        raise FileNotFoundError(f"no such file: {path}")
    return data.decode("utf-8"), page.version


def _write_if_unchanged(path: Path, text: str, version: str | None) -> None:
    """Replace the file at *path* with *text* only while it is still at *version*;
    :class:`~athenaeum.storage.ConflictError` when another writer got there first."""
    assert version is not None, "a write to a page that was read carries its version"
    dir_view(path.parent).files.put(path.name, text.encode("utf-8"), expect=version)


def _exists(path: Path) -> bool:
    return local.probe(path).exists


def _universal_lines(text: str) -> list[str]:
    """*text* split into lines as a universal-newline text read splits them (ends kept)."""
    translated = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.findall(r"[^\n]*\n|[^\n]+", translated)

#: `schema_version` values this build accepts: the corrections-batch counterpart of
#: :data:`athenaeum.intake.PROSE_FORMAT_VERSIONS`. The current version is 1 and there is
#: no previous one. A batch declaring any other value is deliberately NOT a valid
#: envelope (`docs/design/field-corrections.md` §3.1 condition 3), and (athenaeum#3316)
#: discovery sets the file aside — left in place, never compiled, reported as
#: `unsupported_format` in the run summary — instead of compiling it as prose on a guess.
KNOWN_SCHEMA_VERSIONS: frozenset[int] = frozenset({1})

#: The exact ``reason`` text ``_raised()`` (inside
#: :func:`process_correction_record`) emits when a correction's ``field`` has
#: no ``fields_cfg`` entry at all — the attribute is DELIBERATELY absent from
#: the §6.3 allowlist, as opposed to merely being mis-permitted for this
#: writer. Issue athenaeum#1419: :func:`write_correction_handoff` matches on this
#: EXACT string to decide whether a raised record's ``value`` may reach the
#: compiled-prose surface at all — the allowlist exists precisely to keep
#: some attributes (e.g. ``emails``, moved to the ``excluded/`` PII surface
#: by athenaeum#427/#437) off the wiki, so quoting the rejected value in a note that
#: itself becomes ordinary raw intake would defeat the allowlist through the
#: escalation path. Any change to the message at its one call site below
#: must update this constant too, or the two silently drift apart.
ALLOWLIST_REJECTION_REASON = "attribute not on the allowlist"

#: The removed corrections-only routing table (athenaeum#3162).
REMOVED_SENSITIVE_FIELDS_KEY = "librarian.corrections.sensitive_fields"


class RemovedCorrectionsConfigError(ValueError):
    """``librarian.corrections.sensitive_fields`` is set to a non-empty value.

    Raised by :func:`refuse_removed_sensitive_fields` before any correction
    batch is read, so no correction is applied. The message carries the
    complete replacement configuration.
    """


def _removed_sensitive_fields_entries(config: dict[str, Any] | None) -> tuple[bool, dict[str, str]]:
    """``(is_set_non_empty, {field: class})`` read raw from the removed key."""
    if not isinstance(config, dict):
        return False, {}
    librarian_cfg = config.get("librarian")
    corrections_cfg = librarian_cfg.get("corrections") if isinstance(librarian_cfg, dict) else None
    raw = corrections_cfg.get("sensitive_fields") if isinstance(corrections_cfg, dict) else None
    if not raw:
        return False, {}
    entries: dict[str, str] = {}
    if isinstance(raw, dict):
        for name, cls in raw.items():
            if isinstance(name, str) and name.strip() and isinstance(cls, str) and cls.strip():
                entries[name.strip()] = cls.strip()
    return True, entries


def removed_sensitive_fields_message(config: dict[str, Any] | None) -> str | None:
    """The refusal text for a configuration still setting the removed key.

    ``None`` when the key is absent or empty. The replacement is COMPLETE: a
    ``storage.routes`` entry names every field it keeps off the page, so each
    list is the contact fields the previous release kept off the page for
    ``pii`` plus the fields the old key named for that class.
    """
    is_set, entries = _removed_sensitive_fields_entries(config)
    if not is_set:
        return None
    from athenaeum import pii

    lines = [
        f"`{REMOVED_SENSITIVE_FIELDS_KEY}` was removed in athenaeum#3162: a "
        "correction is now routed by the same storage settings as every other "
        "writer. Refusing to process corrections; no correction was applied.",
    ]
    if not entries:
        lines.append(
            "The key holds no usable `<field>: <class>` entries; delete it from athenaeum.yaml."
        )
        return "\n".join(lines)
    by_class: dict[str, list[str]] = {}
    for field_name, cls in entries.items():
        by_class.setdefault(cls, []).append(field_name)
    lines.append(
        "Delete that key and put this under `storage:` in athenaeum.yaml (merge it with "
        "any `storage:` block you already have):"
    )
    routes: list[tuple[str, tuple[str, ...] | None, str]] = []
    outside: list[str] = []
    replaced_mapping: list[str] = []
    for cls, names in by_class.items():
        # There is no built-in list of private fields, so the contact fields the
        # previous release kept off the page for ``pii`` are named explicitly.
        complete = list(pii.BUILTIN_CONTACT_FIELDS) if cls == pii.PII_ENTITY_CLASS else []
        complete.extend(n for n in names if n not in complete)
        page_type = next((p for p, c in PREVIOUS_READ_MAPPING.items() if c == cls), cls)
        if is_excluded(cls, config):
            location = location_for_class(cls, config)
            if page_type == cls:
                # A page type named by a route cannot also sit in storage.mapping,
                # so the mapping entry becomes the whole-page rule (athenaeum#3173).
                routes.append((page_type, None, location))
                replaced_mapping.append(f"storage.mapping.{cls}")
        else:
            outside.append(cls)
            location = "excluded"
        routes.append((page_type, tuple(complete), location))
    lines.append("")
    lines.append(routes_yaml(routes))
    lines.append("")
    if replaced_mapping:
        lines.append(
            "A page type named by a route cannot also sit in `storage.mapping`; delete "
            + ", ".join(f"`{k}`" for k in sorted(replaced_mapping))
            + " (the whole-page rule above replaces it)."
        )
    lines.append(
        "There is no built-in list of private fields, so "
        "each list above already includes the contact fields "
        f"({', '.join(pii.BUILTIN_CONTACT_FIELDS)}) for `pii`."
    )
    if outside:
        lines.append(
            "These classes are not mapped to a location outside the corpus, so `excluded` "
            "above stands in for the location you choose (a vault, `sensitive: true`): "
            f"{', '.join(json.dumps(c) for c in outside)}."
        )
    lines.append(
        "The old key applied to every page type; a route applies to the page type it "
        "names. Add a route for each other page type that carries these fields."
    )
    return "\n".join(lines)


def refuse_removed_sensitive_fields(config: dict[str, Any] | None) -> None:
    """Raise :class:`RemovedCorrectionsConfigError` if the removed key is set.

    Called once, where a run first discovers correction batches
    (:func:`run_correction_phase`, :func:`run_trust_dryrun`) and before the
    ratified-answer apply path, ahead of any read or write of a correction.
    """
    message = removed_sensitive_fields_message(config)
    if message is not None:
        raise RemovedCorrectionsConfigError(message)


def parse_batch_envelope(first_line: str) -> dict[str, Any] | None:
    """Parse a `.jsonl` file's first line as a correction-batch envelope.

    Returns the parsed envelope dict when ALL of
    `docs/design/field-corrections.md` §3.1's conditions hold:

    1. It parses as JSON.
    2. ``record == "batch"``.
    3. ``schema_version`` is present and is a version this build knows how
       to process (:data:`KNOWN_SCHEMA_VERSIONS`).
    4. ``batch_id`` and ``created_at`` are present (non-empty).

    Returns ``None`` otherwise — deliberately not an exception. This is THE
    single definition of "valid envelope," used by both
    `intake.discover_raw_files`'s skip (so a conformant batch is claimed by
    the correction phase instead of being double-processed as prose) and by
    the correction phase itself. A line that fails this check is ordinary
    raw intake — nothing here rejects a batch or a file; only discovery's
    caller decides where a non-envelope line ends up (ordinary intake,
    unchanged).
    """
    try:
        obj = json.loads(first_line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    if obj.get("record") != "batch":
        return None
    schema_version = obj.get("schema_version")
    # bool is an int subclass; exclude it explicitly (matches the
    # bool-is-an-int-subclass guard convention in athenaeum.config).
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        return None
    if schema_version not in KNOWN_SCHEMA_VERSIONS:
        return None
    if not obj.get("batch_id") or not obj.get("created_at"):
        return None
    return obj


# ---------------------------------------------------------------------------
# §3.2 record shape, §5.2 correction_id, §3.3 target resolution
# ---------------------------------------------------------------------------

#: The full set of keys a correction record may carry. An unknown key makes
#: the record non-conformant (§3.2) so it takes the fallthrough path — a
#: typo'd key must not quietly drop a constraint.
ALLOWED_RECORD_KEYS: frozenset[str] = frozenset(
    {
        "record",
        "correction_id",
        "target",
        "op",
        "field",
        "value",
        "source",
        "observed_at",
        "note",
        "usage_class",
        # Issue athenaeum#904 (AC2): optional decay annotations. Same shape as
        # `usage_class` — they ride alongside whatever field/value the
        # correction is actually proposing, applied to the TARGET entity's
        # page-level frontmatter regardless of op/field, never routed through
        # the field/value allowlist+precedence machinery.
        "bucket",
        "valid_until",
        # Issue athenaeum#2331 (TG3), failure class F5: a STRUCTURED
        # rule-origin marker, set unconditionally by
        # `rules.build_correction_record` for every record a shape rule
        # compiles (both the general compile path, `rules.py:924`, and the
        # preserved-log path, `rules.py:~2462`, share that one emit
        # function). Deliberately NOT keyed on the free-text `note` field
        # ("compiled by shape rule ...") — a human can override `note` via
        # `spec.note`, which would silently blind the F5 guard below. See
        # `_trust_edge_verdict`.
        "rule_origin",
    }
)

#: The ``op`` values a correction record may carry (§3.2). Shared by the processor
#: and ``athenaeum intake check``.
CORRECTION_OPS: tuple[str, ...] = ("set", "add", "remove")

#: Envelope ``defaults`` keys §3.2 permits to be hoisted into a record.
HOISTABLE_DEFAULT_KEYS: frozenset[str] = frozenset({"source", "observed_at", "op", "field"})

#: The closed §5.3 disposition vocabulary — every record ends in exactly one.
DISPOSITIONS: frozenset[str] = frozenset(
    {
        "applied",
        "noop",
        "deferred-lower-precedence",
        "escalated",
        "raised-tier",
        "routed-elsewhere",
        "held-schema-proposal",
        "recorded-as-prose",
        # athenaeum#3168: the field is discarded by a `storage.routes` rule with
        # `to: []`. The record keeps no value and no id computed from one.
        "discarded",
        # athenaeum#1988: a zero-match `handle: {email}` target, parked in
        # `_corrections_parked.json` for `corrections.retry_days` instead of
        # being handed off on first sight (§8.2). The ONE record shape this
        # disposition is ever assigned to is `resolution.reason ==
        # "email-handle-no-match"` -- every other unresolvable email-handle
        # reason (ambiguous, orphan-uid, record-without-uid, cross-type,
        # unavailable) still raises a tier immediately, unchanged.
        "parked",
    }
)

#: Dispositions §5.4 treats as terminal for the RECORD on the first pass
#: (a batch is retired once every record it carries is terminal).
_FIRST_PASS_TERMINAL: frozenset[str] = frozenset(
    {
        "applied",
        "noop",
        "routed-elsewhere",
        "deferred-lower-precedence",
        "recorded-as-prose",
        "discarded",
        "raised-tier",  # terminal for the BATCH once §8.1's handoff file is written
        "parked",  # terminal for the BATCH once the parked store owns the record (§8.2)
        "held-schema-proposal",  # terminal once the proposal is recorded
        "escalated",  # terminal once the question is recorded
    }
)


def hoist_record(raw_record: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """Hoist envelope ``defaults`` into *raw_record* — the record's own key
    wins (§3.2). Only :data:`HOISTABLE_DEFAULT_KEYS` are eligible; anything
    else on ``defaults`` (a submitter typo, e.g.) is ignored rather than
    silently smuggled into the effective record.
    """
    if not isinstance(defaults, dict):
        defaults = {}
    hoisted: dict[str, Any] = {
        k: v for k, v in defaults.items() if k in HOISTABLE_DEFAULT_KEYS
    }
    hoisted.update(raw_record)
    return hoisted


def compute_correction_id(
    *, schema_version: Any, target: Any, op: Any, field_name: Any, value: Any
) -> str:
    """§5.2: ``sha256(canonical_json([schema_version, target, op, field,
    value]))[:16]``, keys sorted, no insignificant whitespace.

    MUST be called with the EFFECTIVE (post-hoist, per :func:`hoist_record`)
    ``op``/``field``/``value`` — never the raw record's own possibly-absent
    copies — so an inlined record and an otherwise-identical record
    inheriting ``op``/``field`` from envelope ``defaults`` hash to the SAME
    id (the exact AC this function exists to satisfy). ``source`` and
    ``observed_at`` are deliberately excluded (§5.2): the same factual
    change proposed twice is the same correction regardless of when it was
    observed.
    """
    payload = [schema_version, target, op, field_name, value]
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def load_registry(
    store: StorageFacade,
) -> dict[str, Any]:
    """Load the store's ``registry.json`` ``entities`` map.

    Returns ``{}`` when the file is missing, unreadable, or malformed — a
    handle-shaped target simply cannot resolve (§3.3: "a target that
    resolves to zero entities... does not fail. It is a correction whose
    entity identity needs reasoning, so it goes up the ladder"), never a
    crash. A read-only look-up uses this map as it is; a correction's target
    is matched through :func:`load_target_registry`.
    """
    try:
        data = dir_view(store.directory()).files.read("registry.json")
        if data is None:
            return {}
        raw = json.loads(data.decode("utf-8"))
    except (*_READ_ERRORS, ValueError):
        return {}
    entities = raw.get("entities") if isinstance(raw, dict) else None
    return entities if isinstance(entities, dict) else {}


def load_target_registry(store: StorageFacade) -> dict[str, Any]:
    """:func:`load_registry` for resolving what a correction writes to.

    Its handle matches are checked against the live pages, which reads every
    page once when first needed.
    """
    return _Registry(load_registry(store), store)


#: The handle key resolved through the PII/contacts surface rather than
#: through ``registry.json`` (issue athenaeum#884).
#:
#: It is deliberately NOT a :data:`~athenaeum.registry.SOURCE_HANDLE_KEYS`
#: member and must never become one. ``registry.json`` is compiled from WIKI
#: frontmatter, and the athenaeum#502/#507 migrator scans every frontmatter value,
#: preserves only ``DURABLE_IDENTIFIER_FIELDS``, and explicitly folds
#: ``alt_emails`` onto the excluded record — so an email seeded as a registry
#: handle is migrated off the page on the next ``storage migrate-pii`` run and
#: its registry entry evaporates. The address lives on the PII surface by
#: design (athenaeum#427/#437), which is why the resolution has to read it there.
EMAIL_HANDLE_KEY = "email"
#: Handle keys whose value is an address. A target using one is looked up as an
#: ``email`` target is, and never creates a page. ``alt_emails`` is also a page
#: handle, but an address moved off its page stands on the contact record only.
ADDRESS_HANDLE_KEYS = frozenset({EMAIL_HANDLE_KEY, "alt_emails"})
#: Page handle keys holding an address, which may stand on the excluded record
#: only: a page without one says nothing about ``registry.json`` being wrong.
_OFF_PAGE_HANDLE_KEYS = frozenset({"alt_emails"})


@dataclass(frozen=True)
class EmailHandleResolution:
    """Outcome of resolving an ``email`` handle through the PII surface.

    ``path`` is set only for ``kind == "resolved"``. ``reason`` is a stable,
    machine-readable token recorded alongside the ``raised-tier`` disposition
    so the ledger can tell these apart — the amendment on athenaeum#884 is
    explicit that an orphan uid must not be conflated with an ordinary
    zero-match: **zero-match means the address is unknown; orphan-uid means
    the address is known and its person page is missing.** The second is a
    store-consistency signal worth surfacing rather than swallowing, and both
    look identical if all you record is "raised a tier".

    The disposition itself stays ``raised-tier`` for every non-resolved kind —
    :data:`DISPOSITIONS` is a closed §5.3 vocabulary, and every one of these
    genuinely does raise a tier. What differs is the reason, not the outcome.
    """

    kind: str
    path: Path | None = None
    reason: str | None = None


def _is_email_handle_target(target: Any) -> bool:
    """Whether *target* names its entity by an address (athenaeum#884)."""
    handle = target.get("handle") if isinstance(target, dict) else None
    return isinstance(handle, dict) and not ADDRESS_HANDLE_KEYS.isdisjoint(handle)


def _resolve_email_handle(
    value: str,
    *,
    index: EntityIndex,
    store: StorageFacade | None,
    config: dict[str, Any] | None,
    excluded_index: Any | None = None,
) -> EmailHandleResolution:
    """Resolve ``email -> contact record -> uid -> wiki page`` (issue athenaeum#884).

    The tier-0, LLM-free half of the operator's decision on athenaeum#858/#859: put
    the resolution inside the librarian rather than exposing a reverse-lookup
    read API, so the caller never needs the uid and no new caller gains
    contact-surface access.

    **Every step goes through :mod:`athenaeum.pii`.** This function never
    constructs a contacts-surface path itself
    (``docs/design/one-way-in-one-way-out.md`` §3) — it asks ``pii`` for the surface
    root, for the matching records, and for the uid on a record. The librarian
    is not an exception to the one-way-out rule; it is an implementation of it.

    Ambiguity is deduped by UID, not by record: several records carrying the
    SAME uid are one person described twice, not an ambiguous address, and
    raising a tier for that would send a resolvable case to reasoning. Several
    DISTINCT uids is the genuine "which person is this?" question, and that is
    the one routed up.
    """
    from athenaeum import pii

    if store is None:
        # No knowledge root supplied means this caller cannot reach the
        # excluded surface at all. Unresolvable, exactly as before this branch
        # existed — never an error, and never a create.
        return EmailHandleResolution(kind="unresolvable", reason="email-handle-unavailable")

    contacts_root = pii.contacts_surface_root(store, config)
    records = pii.resolve_contact_records(contacts_root, value, index=excluded_index)
    if not records:
        return EmailHandleResolution(kind="unresolvable", reason="email-handle-no-match")

    uids: list[str] = []
    for record in records:
        uid = pii.uid_on_record(record)
        if uid is not None and uid not in uids:
            uids.append(uid)

    if not uids:
        # The address is known but no record carries a uid — nothing to join
        # to a page. Distinct from both zero-match and orphan-uid.
        return EmailHandleResolution(
            kind="unresolvable", reason="email-handle-record-without-uid"
        )
    if len(uids) > 1:
        return EmailHandleResolution(
            kind="unresolvable", reason="email-handle-ambiguous"
        )

    path = index.get_by_uid(uids[0])
    if path is None or not _exists(path) or not index.has_entity_format(path):
        # The measured orphan population (roughly 47 of 12,960 records on the
        # 2026-08-12 snapshot): the address IS known, and its person page is
        # missing. Raise a tier, never create, never crash — and say WHY, so a
        # store-consistency problem is not filed away as "unknown address".
        return EmailHandleResolution(
            kind="unresolvable", reason="email-handle-orphan-uid"
        )

    return EmailHandleResolution(kind="resolved", path=path)


#: Per-run in-memory overlay of dry-run-created pages: ``entity_path ->
#: (meta, body)`` (issue athenaeum#873). A `dry_run` batch that CREATES an
#: entity (the athenaeum#865 tier-0 create-by-handle path) must not write
#: the page to disk, but a LATER record in the same batch keyed on the same
#: handle still needs to read it -- this dict is what makes that page
#: readable without touching the filesystem. Populated only by
#: :func:`process_correction_record`'s dry-run create branch; must be
#: constructed once per batch RUN (see `run_correction_phase`) and never
#: persisted. A real (non-dry) run never writes to it, so every check below
#: reduces to today's behaviour when it is empty or `None`.
DryRunPageOverlay = dict[Path, tuple[dict[str, Any], str]]


class SurfaceRecordIndexes:
    """One :class:`~athenaeum.pii.ExcludedRecordIndex` per excluded surface, for a run.

    Issue athenaeum#3995: resolving an ``email`` handle, and finding a routed
    field's record by uid, each scanned the whole surface once per correction
    record, so a batch cost grew with the corpus. A run builds one of these and
    passes it down; each surface is scanned at most once, on its first lookup.

    The indexes are kept in step with this run's own writes: every surface record
    the applier writes is passed to :meth:`note_write`, which re-indexes it
    (:meth:`~athenaeum.pii.ExcludedRecordIndex.reindex`), so an address a
    correction added resolves to it and one a correction removed no longer does.
    """

    def __init__(self) -> None:
        self._by_root: dict[Path, Any] = {}

    def for_root(self, root: Path) -> Any:
        """The index over *root*, created (not yet loaded) on first request."""
        from athenaeum import pii

        key = local.probe(root).resolved
        found = self._by_root.get(key)
        if found is None:
            found = pii.ExcludedRecordIndex(root)
            self._by_root[key] = found
        return found

    def contacts(self, store: storage.StorageFacade, config: dict[str, Any] | None) -> Any:
        """The index over the contacts surface the ``email`` handle joins through."""
        from athenaeum import pii

        return self.for_root(pii.contacts_surface_root(store, config))

    def note_write(self, root: Path, path: Path) -> None:
        """Bring the index over *root* in step with a write of *path*.

        An index not yet created has nothing stale to correct. *path* is named in
        the index's own spelling of the root, so a later write or removal of the
        same record finds the entry already there.
        """
        found = self._by_root.get(local.probe(root).resolved)
        if found is None:
            return
        try:
            path = found.contacts_root / Path(path).relative_to(root)
        except ValueError:
            pass
        found.reindex(path)


def _page_exists(path: Path, dry_run_pages: DryRunPageOverlay | None) -> bool:
    """Whether *path* is resolvable as a page: genuinely on disk, OR a
    dry-run create's notionally-written page recorded in *dry_run_pages*
    (issue athenaeum#873). ``dry_run_pages`` is only ever non-empty while
    processing a dry-run batch, so a real run's check is exactly
    ``path.exists()``, unchanged."""
    if _exists(path):
        return True
    return dry_run_pages is not None and path in dry_run_pages


def resolve_target(
    target: Any,
    *,
    index: EntityIndex,
    registry_entities: dict[str, Any],
    store: StorageFacade | None = None,
    config: dict[str, Any] | None = None,
    excluded_index: Any | None = None,
    dry_run_pages: DryRunPageOverlay | None = None,
) -> Path | None:
    """Resolve a §3.3 target shape to an existing entity-format page path.

    A page that is folded, retired or superseded is never returned
    (athenaeum#4196). A folded page is followed to the surviving page of the
    same type; anything else is ``None``.

    Returns ``None`` for anything that does not resolve UNAMBIGUOUSLY to
    exactly one existing entity-format page — a target resolving to zero or
    several entities is deliberately not a failure at this layer; the
    caller raises a tier (§8), it never rejects.

    Args:
        store: The knowledge base. Required only to resolve
            an ``email`` handle, which joins through the PII surface rather
            than ``registry.json`` (issue athenaeum#884). Optional and defaulting
            to ``None`` so every existing caller is untouched: without it an
            email handle simply does not resolve, which is exactly what
            happened before this branch existed.
        config: Resolved ``athenaeum.yaml``, passed to
            :func:`athenaeum.pii.contacts_surface_root` so the surface
            resolves per the operator's ``storage.mapping``.
        excluded_index: An already-built
            :class:`~athenaeum.pii.ExcludedRecordIndex` to resolve through,
            so a batch of corrections pays the surface scan once rather than
            once per record.
        dry_run_pages: The per-run dry-run page overlay (issue athenaeum#873),
            consulted only in the ``SOURCE_HANDLE_KEYS`` branch below — the
            only shape the athenaeum#865 create branch ever mints a page for
            (uid/name targets never create, so a page an overlay would carry
            can never be uid/name-addressed). Optional and defaulting to
            ``None`` so every existing caller is untouched.
    """
    return _resolve_live_page(
        target,
        index=index,
        registry_entities=registry_entities,
        store=store,
        config=config,
        excluded_index=excluded_index,
        dry_run_pages=dry_run_pages,
    ).path


@dataclass(frozen=True)
class _LivePage:
    """Where a target lands once folds are followed.

    ``path`` is ``None`` when nothing may be written; ``reason`` then says why
    where there is more to say than "no match". ``followed`` names both pages
    when ``path`` is not the page the target named. ``named`` is that dead page,
    set whether or not it could be followed.
    """

    path: Path | None = None
    reason: str | None = None
    followed: str | None = None
    named: Path | None = None


def _page_meta(path: Path, dry_run_pages: DryRunPageOverlay | None) -> dict[str, Any] | None:
    """The frontmatter of *path*, from the dry-run overlay first; ``None`` if unreadable."""
    if dry_run_pages is not None and path in dry_run_pages:
        return dry_run_pages[path][0]
    try:
        meta, _ = parse_frontmatter(_read_text(path))
    except _READ_ERRORS:
        return None
    return meta


def _dead_meta(meta: dict[str, Any]) -> tuple[str, str] | None:
    """``(state, pointer)`` of a page nothing may be written to, else ``None``.

    Read from the page itself: the index does not keep status or pointers.
    """
    if is_tombstone(meta):
        if is_retired(meta):
            return "retired", ""
        return "folded", tombstone_target(meta) or ""
    superseded_by = parse_superseded_by(meta)
    if superseded_by:
        return "superseded", superseded_by
    return None


def _pointer_pages(pointer: str, *, index: EntityIndex, origin: Path) -> list[Path]:
    """The pages a ``folded_into`` value on *origin* can mean, live or dead.

    One result resolves; several are ambiguous. A uid, or the only page with
    the comparator id of *pointer* (the slug of its filename, as the fold
    applier looks pages up) under its own ``<uid>-`` filename, is taken alone.
    Otherwise every page matching by id, ``<uid>-<slug>`` or name counts.
    """
    by_uid = index.get_by_uid(pointer)
    if by_uid is not None and by_uid != origin:
        return [by_uid]
    slug = slugify(pointer)
    if not slug:
        return []
    maps = _pointer_maps(index)
    claimants = [path for path in maps.by_file.get(slug, ()) if path != origin]
    if len(claimants) == 1 and claimants[0] in maps.own_filename:
        return claimants
    named = {path for path in maps.named.get(slug, ()) if path != origin}
    return sorted(named.union(claimants))


@dataclass
class _PointerMaps:
    """What :func:`_pointer_pages` looks a slug up in: one listing of the wiki."""

    by_file: dict[str, list[Path]]
    #: Indexed pages under ``<uid>-<slug>`` or whose name has that slug.
    named: dict[str, set[Path]]
    #: Indexed pages under their own ``<uid>-`` filename.
    own_filename: set[Path]


#: ``index id -> (index, maps)``, held by a pass (athenaeum#4164).
PointerMemo = dict[int, "tuple[EntityIndex, _PointerMaps]"]

_POINTER_MEMO: ContextVar[PointerMemo | None] = ContextVar(
    "athenaeum_correction_pointer_maps", default=None
)


@contextmanager
def sharing_pointer_maps(memo: PointerMemo) -> Iterator[None]:
    """Let the pointer lookups inside the block share one wiki listing per index.

    The caller clears *memo* when it drops the index, which it does after any
    write that could change what a pointer names.
    """
    token = _POINTER_MEMO.set(memo)
    try:
        yield
    finally:
        _POINTER_MEMO.reset(token)


def _pointer_maps(index: EntityIndex) -> _PointerMaps:
    memo = _POINTER_MEMO.get()
    if memo is not None:
        held = memo.get(id(index))
        if held is not None and held[0] is index:
            return held[1]
    indexed = {path: (uid, name) for uid, name, path in index.uid_pages()}
    wiki = index.wiki_directory()
    # Files with no uid are not indexed, but they claim an id too.
    paths = set(indexed)
    paths.update(wiki / m.key.name for m in storage.dir_view(wiki).pages.list(hidden=True))
    by_file: dict[str, list[Path]] = {}
    for path in paths:
        by_file.setdefault(slugify(path.stem), []).append(path)
    maps = _PointerMaps(by_file=by_file, named={}, own_filename=set())
    for path, (uid, name) in indexed.items():
        maps.named.setdefault(slugify(name), set()).add(path)
        if path.stem.startswith(f"{uid}-"):
            maps.own_filename.add(path)
            maps.named.setdefault(path.stem[len(uid) + 1 :], set()).add(path)
    if memo is not None:
        memo[id(index)] = (index, maps)
    return maps


def _follow_dead_page(
    start: Path, *, index: EntityIndex, dry_run_pages: DryRunPageOverlay | None
) -> _LivePage:
    """*start*, or the live page its folds lead to (athenaeum#4196).

    Only a fold is followed: it says one page is the other. Supersession retires
    a claim and does not say the winner is the same entity.
    """
    meta = _page_meta(start, dry_run_pages)
    dead = None if meta is None else _dead_meta(meta)
    if meta is None or dead is None:
        return _LivePage(path=start)
    start_type = str(meta.get("type", "") or "").strip()
    head = f"target page {start.name} is {dead[0]}"
    chain = [start]

    def held(why: str) -> _LivePage:
        return _LivePage(reason=f"{head}; {why}; nothing was written", named=start)

    while dead is not None:
        page, (state, pointer) = chain[-1], dead
        if state == "retired":
            return held(f"{page.name} is retired")
        if not pointer:
            return held(f"{page.name} is folded with no pointer, so the chain ends nowhere")
        found = _pointer_pages(pointer, index=index, origin=page)
        names = ", ".join(p.name for p in found)
        if state == "superseded":
            return held(
                f"{page.name} is superseded by {pointer!r} ({names or 'no such page'}), "
                "and a superseded page is not followed"
            )
        if not found:
            return held(
                f"{page.name} points to {pointer!r}, which names no other page, "
                "so the chain ends nowhere"
            )
        if len(found) > 1:
            return held(f"{pointer!r} on {page.name} names more than one page ({names})")
        if found[0] in chain:
            return held(
                f"its pointers form a cycle (pages: {', '.join(p.name for p in chain)})"
            )
        chain.append(found[0])
        meta = _page_meta(found[0], dry_run_pages)
        dead = None if meta is None else _dead_meta(meta)

    end = chain[-1]
    if not _page_exists(end, dry_run_pages) or not index.has_entity_format(end):
        return held(f"{end.name} is not an entity page")
    end_type = str((meta or {}).get("type", "") or "").strip()
    if start_type and end_type and start_type != end_type:
        return held(f"{end.name} is of type {end_type!r}, not {start_type!r}")
    return _LivePage(
        path=end, followed=f"{head}; followed to surviving page {end.name}", named=start
    )


def live_page(path: Path, *, index: EntityIndex) -> tuple[Path | None, str | None]:
    """Where a write addressed to the page at *path* belongs.

    ``(path, None)`` for a live page. For a dead one, the surviving page a fold
    leads to, or ``(None, why)`` when nothing may be written: the same rule a
    field correction follows (athenaeum#4196).
    """
    landed = _follow_dead_page(path, index=index, dry_run_pages=None)
    return landed.path, landed.reason


def page_uid(path: Path) -> str:
    """The ``uid`` a page declares, or ``""``."""
    return str((_page_meta(path, None) or {}).get("uid") or "").strip()


def dead_page_state(path: Path) -> str | None:
    """``folded``, ``superseded`` or ``retired``; ``None`` for a live page."""
    meta = _page_meta(path, None)
    dead = None if meta is None else _dead_meta(meta)
    return None if dead is None else dead[0]


def _resolve_live_page(
    target: Any,
    *,
    index: EntityIndex,
    registry_entities: dict[str, Any],
    store: StorageFacade | None = None,
    config: dict[str, Any] | None = None,
    excluded_index: Any | None = None,
    dry_run_pages: DryRunPageOverlay | None = None,
) -> _LivePage:
    """The body of :func:`resolve_target`, keeping why and what was followed."""
    if not isinstance(target, dict) or not target:
        return _LivePage()

    uid = target.get("uid")
    if uid is not None:
        if not isinstance(uid, str) or not uid.strip():
            return _LivePage()
        path = index.get_by_uid(uid.strip())
        if path is not None and _exists(path) and index.has_entity_format(path):
            return _follow_dead_page(path, index=index, dry_run_pages=dry_run_pages)
        return _LivePage()

    etype = target.get("type")
    name = target.get("name")
    handle = target.get("handle")

    if name is not None:
        if (
            not isinstance(etype, str)
            or not etype.strip()
            or not isinstance(name, str)
            or not name.strip()
        ):
            return _LivePage()
        resolved = index.lookup(name.strip())
        if resolved is None:
            return _LivePage()
        path = resolved.path
        if not _exists(path) or not index.has_entity_format(path):
            return _LivePage()
        return _follow_typed(path, etype.strip(), index=index, dry_run_pages=dry_run_pages)

    if isinstance(handle, dict) and handle:
        if len(handle) != 1:
            return _LivePage()  # ambiguous handle shape
        (key, value), = handle.items()
        if key in ADDRESS_HANDLE_KEYS:
            # Issue athenaeum#884: an email handle resolves through the PII
            # surface, NOT through registry.json — see EMAIL_HANDLE_KEY for
            # why it cannot be a registry handle key. Checked BEFORE the
            # SOURCE_HANDLE_KEYS allowlist below, which it is deliberately
            # not a member of.
            # A blank address is looked up as "", for the reason it gives.
            if not isinstance(value, str):
                value = ""
            found = _resolve_email_handle(
                value.strip(),
                index=index,
                store=store,
                config=config,
                excluded_index=excluded_index,
            )
            declared = etype.strip() if isinstance(etype, str) and etype.strip() else None
            if found.path is not None:
                landed = _follow_dead_page(found.path, index=index, dry_run_pages=dry_run_pages)
                if landed.path is not None and declared:
                    if _cross_type_guard(landed.path, declared) is None:
                        return _LivePage(reason="email-handle-cross-type", named=landed.named)
                return landed
            # An ``alt_emails`` address a page still lists resolves as any handle
            # does, unless the contact records say whose it is and cannot settle
            # it: several people, or one whose page is missing.
            if (
                key == EMAIL_HANDLE_KEY
                or found.reason in ("email-handle-ambiguous", "email-handle-orphan-uid")
                or not _handle_matches(registry_entities, key, value.strip(), declared or "")
            ):
                return _LivePage(reason=found.reason)
        if key not in SOURCE_HANDLE_KEYS or not isinstance(value, str) or not value.strip():
            return _LivePage()
        declared = etype.strip() if isinstance(etype, str) else ""
        matches = _handle_matches(registry_entities, key, value, declared)
        landed_all: list[_LivePage] = []
        for match in matches:
            path = index.get_by_uid(match)
            if (
                path is None
                or not _page_exists(path, dry_run_pages)
                or not index.has_entity_format(path)
            ):
                return _LivePage()
            landed_all.append(
                _follow_dead_page(path, index=index, dry_run_pages=dry_run_pages)
            )
        if not landed_all:
            return _LivePage()
        # Several uids carry the handle only unambiguously when they are one
        # page and the pages folded into it (athenaeum#4196).
        if len(landed_all) > 1:
            ends = {found.path for found in landed_all}
            if ends == {None}:
                return landed_all[0]
            if len(ends) != 1 or None in ends:
                return _LivePage()
        landed = next((f for f in landed_all if f.followed), landed_all[0])
        if landed.path is not None and isinstance(etype, str) and etype.strip():
            guarded = _cross_type_guard(landed.path, etype.strip(), dry_run_pages=dry_run_pages)
            if guarded is None:
                return _wrong_type(landed, etype.strip())
        return landed

    return _LivePage()


def _wrong_type(landed: _LivePage, declared_type: str) -> _LivePage:
    """The held outcome for *landed*, whose page is not of *declared_type*."""
    if landed.followed is None:
        return _LivePage()
    return _LivePage(
        reason=f"{landed.followed}, which is not of type {declared_type!r}; nothing was written",
        named=landed.named,
    )


def _follow_typed(
    path: Path,
    declared_type: str,
    *,
    index: EntityIndex,
    dry_run_pages: DryRunPageOverlay | None,
) -> _LivePage:
    """Follow *path*, then apply the cross-type guard to where it landed."""
    landed = _follow_dead_page(path, index=index, dry_run_pages=dry_run_pages)
    if landed.path is not None and _cross_type_guard(landed.path, declared_type) is None:
        return _wrong_type(landed, declared_type)
    return landed


def resolve_contact_page(
    target: dict[str, Any],
    *,
    index: EntityIndex,
    store: StorageFacade,
    config: dict[str, Any] | None,
    excluded_index: Any | None = None,
) -> Path | None:
    """The page an address belongs to, for a guard that writes nothing to it.

    Unlike :func:`resolve_target`, a superseded or retired page is still
    returned: the guard must go on naming it. A folded page is followed.
    """
    found = _resolve_live_page(
        target,
        index=index,
        registry_entities={},
        store=store,
        config=config,
        excluded_index=excluded_index,
    )
    if found.path is not None or found.named is None:
        return found.path
    declared = str(target.get("type", "") or "")
    return _cross_type_guard(found.named, declared) if declared else found.named


def target_needs_index(target: Any, registry_entities: dict[str, Any]) -> bool:
    """Whether resolving *target* can depend on the entity index (athenaeum#4184).

    ``False`` for a handle target that ``registry.json`` alone rules out (no
    match, or a handle shape :func:`resolve_target` refuses):
    :func:`resolve_target_for_apply` then answers the same for any index, so an
    empty one will do.
    """
    if not isinstance(target, dict):
        return False
    if target.get("uid") is not None or target.get("name") is not None:
        return True
    handle = target.get("handle")
    if not isinstance(handle, dict) or len(handle) != 1:
        return False
    (key, value), = handle.items()
    if key in ADDRESS_HANDLE_KEYS:
        return True  # joins through the contacts surface to a uid
    if key not in SOURCE_HANDLE_KEYS or not isinstance(value, str) or not value.strip():
        return False
    declared = target.get("type")
    return bool(
        _handle_matches(
            registry_entities, key, value, declared.strip() if isinstance(declared, str) else ""
        )
    )


def _handle_matches(
    registry_entities: dict[str, Any], key: str, value: str, declared_type: str = ""
) -> list[str]:
    """The registry uids whose ``handles.<key>`` carries *value* — shared by
    :func:`resolve_target` and :func:`resolve_target_for_apply` so the two
    can never drift on what "matches" means (issue athenaeum#865).

    Where several types carry one handle (a person page naming the company it
    works at), *declared_type* picks the pages of that type. A map from
    :func:`load_registry` is matched exactly as it stands. ``registry.json``
    is compiled separately and goes out of date both ways, so for a correction
    target (:func:`load_target_registry`) the pages as they are come first.
    """
    if not isinstance(registry_entities, _Registry):
        matches = _carrying(registry_entities, key, value)
        return _typed(registry_entities, matches, declared_type) or matches
    from athenaeum import contact_patterns

    # Spaces around a handle are not part of it, and an address matches
    # whatever its case, as on the contact records.
    said: Callable[[str], str] = str.strip
    if key in ADDRESS_HANDLE_KEYS:
        said = contact_patterns.normalize_identifier
    value = said(value)
    live = registry_entities.current()
    found = _carrying(live, key, value, said=said)
    if typed := _typed(live, found, declared_type):
        return typed
    # Listed only in the compiled file. A page that was read says itself which
    # handles it carries, except for an address, which is moved off pages.
    listed = {
        uid: entry
        for uid, entry in registry_entities.items()
        if uid not in found
        and (
            key in _OFF_PAGE_HANDLE_KEYS
            or (uid not in live and uid not in registry_entities.read)
        )
    }
    more = _carrying(listed, key, value, said=said)
    return _typed(listed, more, declared_type) or found + more


def _typed(entries: dict[str, Any], uids: list[str], declared_type: str) -> list[str]:
    return [uid for uid in uids if _is_of(entries[uid], declared_type)]


def _is_of(entity: dict[str, Any], declared_type: str) -> bool:
    """Whether a registry entry may be what a target of *declared_type* names."""
    return not declared_type or str(entity.get("type", "")) == declared_type


def _carrying(
    registry_entities: dict[str, Any],
    key: str,
    value: str,
    *,
    said: Callable[[str], str] | None = None,
) -> list[str]:
    """The uids carrying *value*, compared as *said* reads both sides."""
    matches: list[str] = []
    for candidate_uid, entity in registry_entities.items():
        if not isinstance(entity, dict):
            continue
        handles = entity.get("handles")
        if not isinstance(handles, dict):
            continue
        hv = handles.get(key)
        held = hv if isinstance(hv, list) else [hv]
        if any(isinstance(v, str) and (said(v) if said else v) == value for v in held):
            matches.append(candidate_uid)
    return matches


class _Registry(dict[str, Any]):
    """``registry.json``'s entities, matched against the live pages of its store."""

    def __init__(self, entries: dict[str, Any], store: StorageFacade) -> None:
        super().__init__(entries)
        self._store = store
        self._current: dict[str, Any] | None = None
        #: The uid of every page read, with a handle or without.
        self.read: set[str] = set()
        #: What this run wrote, or would write, since the pages were read.
        self._written: dict[str, Any] = {}

    def current(self) -> dict[str, Any]:
        """The entities as the pages stand, read once and then kept up to date."""
        if self._current is None:
            entities = build_registry(self._store, uids_read=self.read)["entities"]
            self._current = {**entities, **self._written}
        return self._current

    def note(self, uid: str, entry: dict[str, Any]) -> None:
        """This run wrote the page *uid*."""
        self[uid] = self._written[uid] = entry
        if self._current is not None:
            self._current[uid] = entry


def _note_written(registry_entities: dict[str, Any], meta: dict[str, Any]) -> None:
    """Let a later record of this run find the page just written by its handles."""
    uid = str(meta.get("uid") or "")
    handles = collect_handles(meta)
    if not uid or not (handles or uid in registry_entities):
        return
    entry = {
        "type": str(meta.get("type") or ""),
        "name": str(meta.get("name") or ""),
        "handles": handles,
    }
    if isinstance(registry_entities, _Registry):
        registry_entities.note(uid, entry)
    else:
        registry_entities[uid] = entry


@dataclass(frozen=True)
class TargetResolution:
    """§3.3 target resolution outcome, extended with the athenaeum#865 create
    branch. ``kind`` is exactly one of:

    - ``"existing"`` — resolved unambiguously to one existing entity-format
      page (``path`` set). Identical to what :func:`resolve_target` alone
      returns; every existing caller of *that* function is untouched.
    - ``"creatable"`` — a ``{"type", "handle"}`` target whose ``handle``
      key is a :data:`~athenaeum.registry.SOURCE_HANDLE_KEYS` member, whose
      ``type`` is a non-blank string, and which resolved to ZERO existing
      entities. The handle is a stable external key (§3.3's "external
      systems key on their own identifiers, not on athenaeum uids"), so a
      zero-match handle is the "this entity does not exist yet, and here is
      how a later submission finds it" signal — unlike a zero-match
      ``{"uid"}`` or ``{"type","name"}`` target, which stays unresolvable
      (a name match alone would manufacture a duplicate per spelling
      variant; there is nothing to dedupe a later submission against).
    - ``"unresolvable"`` — everything else: no match on the ``uid``/``name``
      shapes, an ambiguous (>1) handle match, a handle whose key is not on
      the allowlist, or a handle target with no/blank declared ``type``
      (the submitter must declare what to create). The caller raises a
      tier (§8), exactly as a bare :func:`resolve_target` miss always has.
    """

    kind: str
    path: Path | None = None
    entity_type: str | None = None
    handle_key: str | None = None
    handle_value: str | None = None
    #: Machine-readable detail recorded alongside the disposition (issue
    #: athenaeum#884). ``None`` for every pre-existing outcome, so nothing that
    #: reads this dataclass today sees a change. Set for the ``email`` handle
    #: branch so an orphan uid ("the address is known, its page is missing")
    #: is distinguishable in the ledger from an ordinary zero-match ("the
    #: address is unknown") — both raise a tier, and only the reason tells
    #: them apart.
    reason: str | None = None
    #: Set when ``path`` is the surviving page of a folded or superseded one
    #: the target named (athenaeum#4196); names both.
    followed: str | None = None


def resolve_target_for_apply(
    target: Any,
    *,
    index: EntityIndex,
    registry_entities: dict[str, Any],
    store: StorageFacade | None = None,
    config: dict[str, Any] | None = None,
    excluded_index: Any | None = None,
    dry_run_pages: DryRunPageOverlay | None = None,
) -> TargetResolution:
    """§3.3 resolution, extended with the athenaeum#865 tier-0 create branch.

    Delegates the "does an existing entity match" question to
    :func:`resolve_target` unchanged — this function only decides what a
    ``None`` from that call means: still unresolvable, or creatable.

    **The ``email``-handle carve-out (issue athenaeum#884) is load-bearing.** A
    zero-match ``handle: {email}`` target must NEVER enter athenaeum#865's tier-0
    create branch; it raises a tier per the ordinary §8 fallthrough. voltaire's
    *ordinary* conversation-intake path emits this target shape for every
    triaged correspondent with no significance gate in front of it, so a
    create-capable email handle would auto-create a person page per
    correspondent — cold senders and sales sequences included — which is
    exactly the "write everything and let the librarian decide" firehose the
    operator rejected. The guard below is written EXPLICITLY rather than left
    to rest on ``email`` being absent from ``SOURCE_HANDLE_KEYS``: that
    absence is load-bearing for a different reason (see
    :data:`EMAIL_HANDLE_KEY`), and a future widening of that tuple must not
    silently open the create branch to every address voltaire has ever seen.

    ``store`` / ``config`` / ``excluded_index`` are threaded to
    :func:`resolve_target` — see its docstring; all three are optional and
    every existing caller is unaffected. ``dry_run_pages`` (issue athenaeum#873)
    is threaded the same way — see :func:`resolve_target`'s docstring.
    """
    found = _resolve_live_page(
        target,
        index=index,
        registry_entities=registry_entities,
        store=store,
        config=config,
        excluded_index=excluded_index,
        dry_run_pages=dry_run_pages,
    )
    if found.path is not None:
        return TargetResolution(kind="existing", path=found.path, followed=found.followed)
    if found.reason is not None:
        # A held tombstone, or an email address that named no usable page.
        return TargetResolution(kind="unresolvable", reason=found.reason)

    if not isinstance(target, dict) or not target:
        return TargetResolution(kind="unresolvable")

    # Only a handle-shaped target ever creates (AC: "No name-only
    # creation") — a uid the writer invented, or a bare name match, has no
    # stable key for a later submission to dedupe against.
    if target.get("uid") is not None:
        return TargetResolution(kind="unresolvable")
    if target.get("name") is not None:
        return TargetResolution(kind="unresolvable")

    handle = target.get("handle")
    if not isinstance(handle, dict) or len(handle) != 1:
        return TargetResolution(kind="unresolvable")
    (key, value), = handle.items()
    if key in ADDRESS_HANDLE_KEYS:
        # THE CARVE-OUT (issue athenaeum#884). Never creatable, notwithstanding
        # athenaeum#865 — see this function's docstring for why. A non-resolving
        # email handle's reason is returned above.
        return TargetResolution(kind="unresolvable")
    if key not in SOURCE_HANDLE_KEYS:
        return TargetResolution(kind="unresolvable")
    if not isinstance(value, str) or not value.strip():
        return TargetResolution(kind="unresolvable")
    value = value.strip()

    declared = target.get("type")
    matches = _handle_matches(
        registry_entities, key, value, declared.strip() if isinstance(declared, str) else ""
    )
    if matches:
        # resolve_target already returned None, so this is >1 (ambiguous —
        # §3.3, raise) or a single match whose page is stale/missing/wrong
        # format (a registry/wiki inconsistency, not a "safe to create"
        # signal). Either way, not creatable.
        return TargetResolution(kind="unresolvable")

    etype = target.get("type")
    if not isinstance(etype, str) or not etype.strip():
        return TargetResolution(kind="unresolvable")

    if _holds_an_address(value):
        # The new page would be named after it, under whatever key it came.
        return TargetResolution(kind="unresolvable", reason="handle-value-is-an-address")

    return TargetResolution(
        kind="creatable",
        entity_type=etype.strip(),
        handle_key=key,
        handle_value=value,
    )


def _holds_an_address(value: str) -> bool:
    """Whether *value* carries an e-mail address, behind ``mailto:`` or not."""
    from athenaeum import contact_patterns

    return re.search(contact_patterns.EMAIL_PATTERN, value) is not None


def _cross_type_guard(
    path: Path, declared_type: str, *, dry_run_pages: DryRunPageOverlay | None = None
) -> Path | None:
    """Reject a target resolving to a page of a DIFFERENT type than declared
    (mirrors ``librarian.tier0_handle_upsert``'s same guard).

    Consults *dry_run_pages* FIRST (issue athenaeum#873): a dry-run create
    mints its page only in the overlay, never on disk, so a later record's
    cross-type check must read the notionally-written meta from there
    rather than a path that was never written.
    """
    overlaid = dry_run_pages.get(path) if dry_run_pages is not None else None
    if overlaid is not None:
        meta, _ = overlaid
    else:
        try:
            meta, _ = parse_frontmatter(_read_text(path))
        except _READ_ERRORS:
            return None
    existing_type = str(meta.get("type", "") or "").strip()
    if existing_type and existing_type != declared_type:
        return None
    return path


# ---------------------------------------------------------------------------
# §6.2 precedence policy + §6.3 monotone suppression
# ---------------------------------------------------------------------------


def _existing_scalar_source(meta: dict[str, Any], field_name: str) -> Any:
    """Incumbent attribution for a SCALAR field: ``field_sources.<field>``,
    falling back to page-level ``source:``, then ``None`` (unsourced)."""
    fs = meta.get("field_sources")
    if isinstance(fs, dict) and field_name in fs:
        return fs[field_name]
    return meta.get("source")


def _normalize_for_key(value: Any) -> Any:
    """Recursively replace ``date``/``datetime`` values with ISO-8601 strings.

    A value read from a page's YAML frontmatter and the same value arriving in
    a JSON correction batch must compare equal. YAML parses an unquoted
    ``2023-10-01`` to a :class:`datetime.date`, while JSON can only carry the
    string ``"2023-10-01"``. Without this, an ``op: remove`` of a list entry
    such as an employment-history dict never matches the stored entry, and
    the correction resolves to a silent ``noop``.
    """
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _normalize_for_key(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_normalize_for_key(v) for v in value]
    return value


def _value_key(value: Any) -> Any:
    """Value-identity key (§4).

    Scalars compare as themselves, except that a ``date``/``datetime`` compares
    as its ISO string. Dicts compare as canonical JSON (sorted keys, dates as
    ISO strings), so neither key order nor YAML's date parsing breaks equality
    between a stored entry and the same entry submitted in a batch. Used only
    for comparison, never persisted.
    """
    normalized = _normalize_for_key(value)
    if isinstance(normalized, dict):
        return json.dumps(normalized, sort_keys=True, separators=(",", ":"), default=str)
    if isinstance(normalized, list):
        return json.dumps(normalized, separators=(",", ":"), default=str)
    return normalized


def _list_field_sources(meta: dict[str, Any], field_name: str) -> list[dict[str, Any]]:
    fs = meta.get("field_sources")
    if isinstance(fs, dict):
        entries = fs.get(field_name)
        if isinstance(entries, list):
            return [e for e in entries if isinstance(e, dict)]
    return []


def _existing_list_source_for_value(meta: dict[str, Any], field_name: str, value: Any) -> Any:
    key = _value_key(value)
    for entry in _list_field_sources(meta, field_name):
        if _value_key(entry.get("value")) == key:
            return entry.get("source")
    return meta.get("source")


def _parse_observed_date(value: Any) -> date | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _same_writer(a: Any, b: Any) -> bool:
    """Whether *a* and *b* identify the same writer (issue athenaeum#1803):
    both parse via :func:`~athenaeum.provenance.parse_source` to a
    non-``None`` :class:`~athenaeum.provenance.SourceRef` with equal
    ``type`` and equal ``ref``. ``ts``/``confidence``/``notes`` are ignored
    — those describe the observation, not the claimant.

    ``None`` or unparseable input on either side is never the same writer
    — an unsourced or malformed source must not be mistaken for a
    supersession by whatever the other side happens to be.
    """
    try:
        ref_a = parse_source(a)
        ref_b = parse_source(b)
    except ValueError:
        return False
    if ref_a is None or ref_b is None:
        return False
    return ref_a.type == ref_b.type and ref_a.ref == ref_b.ref


def _is_monotone_clear(value: Any, op: str) -> bool:
    """Whether this op represents "unsetting" a monotone flag (§6.3) rather
    than "setting" it. ``remove`` is always an unset; ``set`` is an unset
    only when the proposed value is falsy (``None``/``""``/``False``/``0``)
    — a monotone flag's "off" state."""
    if op == "remove":
        return True
    return value in (None, "", False, 0)


#: Source-type tokens that, per the 9-tier ladder, already occupy
#: precedence rank 1 (`precedence.SOURCE_PRECEDENCE_TIERS`, athenaeum#2159).
#: Used only by the F5 guard below -- NOT a new copy of the tier list (the
#: issue's "no change to SOURCE_PRECEDENCE_TIERS" AC): this is a two-member
#: set naming exactly the two tokens the guard must never let a rule-
#: compiled correction outrank via an edge, not a ranking.
_RANK_1_SOURCE_TYPES: frozenset[str] = frozenset({"user", "witnessed"})


def _rule_meets_a_person(existing_source: Any, incoming_is_rule_compiled: bool) -> bool:
    """The F5 guard: a rule-compiled correction of a value a person stated."""
    if not incoming_is_rule_compiled:
        return False
    try:
        existing_ref = parse_source(existing_source)
    except ValueError:
        # Same defensive handling as `precedence.source_rank` for a
        # malformed source -- this guard must never be the first thing
        # in this module to raise on bad input it did not create.
        return False
    return existing_ref is not None and existing_ref.type in _RANK_1_SOURCE_TYPES


def _trust_edge_verdict(
    *,
    incoming_source: Any,
    existing_source: Any,
    trust_domain: dict[str, Any] | None,
    trust_edges: Sequence[SourceTrustEdge],
    incoming_is_rule_compiled: bool,
) -> tuple[str, str] | None:
    """Consult the trust-graph override layer for one (incoming, existing)
    pair, or return ``None`` to mean "fall through to the ordinary
    `source_rank` comparison, unchanged" (issue athenaeum#2331, TG3).

    ``None`` is returned, deliberately, in every one of these cases:

    - ``trust_domain`` is ``None`` or ``trust_edges`` is empty — the caller
      encodes "flag off" and "no edges configured" identically this way,
      satisfying AC1 ("either one off gives byte-identical behaviour")
      without this function needing to know which.
    - :func:`athenaeum.trust_graph.compare_sources` found no edge that
      actually matches this pair's domain, and fell back to its own
      `source_rank` comparison internally. That fallback's reason always
      reads ``"source_rank fallback: ..."`` — never ``"edge[...]"`` — per
      its own docstring contract, so checking the reason prefix distinguishes
      "an edge decided this" from "no edge applied" without this module
      re-deriving a description or duplicating `compare_sources`'s matching
      logic. This keeps every pair an operator's edges do NOT touch on
      exactly today's reason text, even with the flag on.

    Failure class F5 (`docs/design/trust-graph.md` §4): a rule-compiled
    correction (``incoming_is_rule_compiled``, from the record's structured
    ``rule_origin`` marker — never the free-text ``note``) must never be
    promoted over a ``user:``/``witnessed:`` incumbent by an edge. Both
    `rules.py` emit paths (the general compile path, `rules.py:924`, and
    the preserved-log path, `rules.py:~2462`) share the one
    `build_correction_record` function that stamps ``rule_origin``, so this
    one guard covers both. The guard skips the edges for this
    call only — the ordinary rank comparison below already defers/escalates
    correctly on its own, because `rules.MACHINE_TIER_SOURCE_TYPES`
    (`script`/`api`) is capped well below rank 1.
    """
    if trust_domain is None or not trust_edges:
        return None

    if _rule_meets_a_person(existing_source, incoming_is_rule_compiled):
        return None

    result = compare_sources(incoming_source, existing_source, trust_domain, edges=trust_edges)
    if not result.reason.startswith("edge["):
        # No edge actually fired for this pair/domain -- `compare_sources`
        # fell back to `source_rank` internally. Let the caller's own
        # (identical) rank comparison produce today's verdict and reason.
        return None
    if result.relation == OUTRANKS:
        return "apply", f"trust edge: {result.reason}"
    if result.relation == OUTRANKED:
        return "defer", f"trust edge: {result.reason}"
    if result.relation == INCOMPARABLE:
        return "escalate", f"trust edge: {result.reason}"
    return None  # pragma: no cover - EQUAL never carries an "edge[" reason


def _tiebreak_updated(
    batch_touches: "dict[Path, list[Any]] | None", path: Path, current: Any
) -> Any:
    """The ``updated:`` value §6.2's observed_at tie-break compares against
    (issue athenaeum#3621): the page's stamp BEFORE the current batch first wrote
    it, whenever the page still carries the stamp this batch itself wrote.
    Without a batch tracker, or when the stamp is not our own (something else
    touched the page since), it is the page's current stamp, unchanged."""
    entry = batch_touches.get(path) if batch_touches is not None else None
    if (
        entry is not None
        and entry[1] is not None
        and current == entry[1]
        and _parse_observed_date(entry[0]) is not None
    ):
        # An undated pre-batch page falls through to the current stamp, which
        # keeps the athenaeum#1803 same-day same-writer path as it was.
        return entry[0]
    return current


def _note_batch_write(
    batch_touches: "dict[Path, list[Any]] | None",
    path: Path,
    pre_updated: Any,
    stamp: Any,
) -> None:
    """Record that this batch is about to stamp ``path`` with ``stamp``; the
    pre-batch value is captured only on the batch's FIRST write to the page."""
    if batch_touches is None:
        return
    entry = batch_touches.get(path)
    if entry is None:
        batch_touches[path] = [pre_updated, stamp]
    else:
        entry[1] = stamp


def _effective_incoming_source(
    source: Any, envelope: dict[str, Any], config: dict[str, Any] | None
) -> Any:
    """The incoming claim's source re-typed to the token precedence ranks it by
    (athenaeum#3294). The engine label sits on the batch envelope. Unchanged on a
    single-principal store. Only the incoming claim is re-typed: a stored value
    keeps the rank its own source token gives it, so no remote claim can newly
    overwrite a value an operator already holds."""
    return access.effective_source(
        access.source.with_label({"source": source}, envelope.get("athenaeum_source")), config
    )


def decide_verdict(
    *,
    existing_source: Any,
    incoming_source: Any,
    existing_value: Any,
    incoming_value: Any,
    observed_at: str | None,
    monotone: bool,
    op: str,
    existing_updated: Any,
    incumbent_attributed: bool = False,
    trust_domain: dict[str, Any] | None = None,
    trust_edges: Sequence[SourceTrustEdge] = (),
    incoming_is_rule_compiled: bool = False,
) -> tuple[str, str]:
    """§6.2 conflict policy for a single value comparison.

    Returns ``(verdict, reason)`` where ``verdict`` is one of ``"apply"``,
    ``"defer"``, ``"noop"``, ``"escalate"``. Callers pre-filter the "value
    already present/absent" idempotency cases for ``add``/``remove`` (§4);
    this function only decides the case where a real value delta exists.

    The "incumbent is ``user:`` and the correction is not → defer" row of
    §6.2's table needs no separate branch: ``user`` and ``witnessed`` share
    precedence rank 1 (athenaeum#2159), so any incoming source outside that
    pair already has a HIGHER (worse) numeric rank and is deferred by the
    ordinary rank comparison below. (Stale comment fix, issue
    athenaeum#2331/TG3 — this paragraph used to say "user occupies rank 1
    alone"; the logic it describes was never wrong, only the prose.)

    ``trust_domain``/``trust_edges``/``incoming_is_rule_compiled`` (issue
    athenaeum#2331, TG3): the operator-overridable trust-graph layer, gated
    entirely by the caller. ``trust_domain`` is ``None`` or ``trust_edges``
    is empty (``librarian.source_trust_enabled`` default-off, or no edges
    configured — "either one off" per the issue) means this function is
    BYTE-IDENTICAL to its pre-TG3 self (AC1): neither is consulted for a
    ``monotone`` op (F9, failure class in `docs/design/trust-graph.md` §4),
    and even for a non-monotone op, :func:`_trust_edge_verdict` returns
    ``None`` whenever no edge actually fires for this pair, falling through
    to the ordinary rank comparison below unchanged. See
    :func:`_trust_edge_verdict` for the F5 (machine-tier-via-rules) guard.

    ``incumbent_attributed`` (issue athenaeum#1803, default ``False`` so every
    existing caller keeps today's behaviour): whether the caller resolved
    ``existing_source`` from an explicit per-field ``field_sources.<field>``
    entry, as opposed to falling back to the page-level ``source:``. Only
    consulted at the final "equal rank, indistinguishable dates" branch —
    see the module docstring's decisions list.

    Witness attestation plays no part in this decision. Two claims of
    equal rank are ordered by ``observed_at`` alone, whether or not either
    page carries a ``witness_ref`` (issue athenaeum#2334 added an
    attestation tie-break here; it has been removed).
    """
    if existing_value == incoming_value:
        return "noop", "identical value (delta gate)"

    incoming_rank = source_rank(incoming_source)
    existing_rank = source_rank(existing_source)

    if monotone:
        # F9 (docs/design/trust-graph.md §4): edges are NEVER consulted for
        # a monotone op. This branch returns unconditionally before
        # `trust_domain`/`trust_edges` are ever read.
        if _is_monotone_clear(incoming_value, op):
            if incoming_rank == 1:
                return "apply", "monotone unset at user: tier"
            return "defer", "monotone unset requires user: tier"
        return "apply", "monotone set by any permitted writer"

    edge_verdict = _trust_edge_verdict(
        incoming_source=incoming_source,
        existing_source=existing_source,
        trust_domain=trust_domain,
        trust_edges=trust_edges,
        incoming_is_rule_compiled=incoming_is_rule_compiled,
    )
    if edge_verdict is not None:
        return edge_verdict

    if incoming_rank < existing_rank:
        return "apply", f"incoming rank {incoming_rank} outranks existing rank {existing_rank}"
    if incoming_rank > existing_rank:
        return "defer", f"incoming rank {incoming_rank} outranked by existing rank {existing_rank}"

    return _break_equal_rank(
        observed_at=observed_at,
        existing_updated=existing_updated,
        incumbent_attributed=incumbent_attributed,
        existing_source=existing_source,
        incoming_source=incoming_source,
    )


def _break_equal_rank(
    *,
    observed_at: str | None,
    existing_updated: Any,
    incumbent_attributed: bool,
    existing_source: Any,
    incoming_source: Any,
) -> tuple[str, str]:
    """§6.2's date tie-break, for :func:`decide_verdict` and for a trust
    policy that answers ``equal`` (athenaeum#4177)."""
    # Equal rank, differing value: break on observed_at (§6.2's own
    # tie-break). No per-value observed_at is persisted (§4's per-value
    # shape is {value, source} only), so the page's own `updated:` stamp is
    # the closest available proxy for "when the incumbent was last touched"
    # — see the module docstring's decisions list.
    incoming_dt = _parse_observed_date(observed_at)
    existing_dt = _parse_observed_date(existing_updated)
    if incoming_dt is None or existing_dt is None:
        return "escalate", "equal rank, undated — reasoning must settle it"
    if incoming_dt > existing_dt:
        return "apply", "equal rank, newer observed_at wins"
    if incoming_dt < existing_dt:
        return "defer", "equal rank, existing is newer"
    if incumbent_attributed and _same_writer(existing_source, incoming_source):
        # athenaeum#1803: no competing claim — the writer named by the
        # incumbent's own per-field attribution is submitting again, so the
        # later-processed value is that writer's current view, not a
        # different claimant to arbitrate. Requires an explicit
        # field_sources.<field> entry (never the page-level `source:`
        # fallback, which is not this field's own attribution) — see
        # _same_writer and the module docstring's decisions list.
        return "apply", "equal rank, same day, same writer superseding its own value"
    return "escalate", "equal rank, indistinguishable dates"


def _policy_verdict(
    trust_run: TrustPolicyRun,
    question: SourceQuestion,
    *,
    engine: tuple[str, str],
    on_equal: Callable[[], str],
) -> tuple[str, str]:
    """Ask the trust policy about one comparison (athenaeum#4177). *engine* is
    athenaeum's own ``(verdict, reason)``, which stands in shadow mode and for
    "no opinion". *on_equal* is this place's verdict for two equal sources."""
    reply = trust_run.compare(question)
    if trust_run.mode != "active":
        return engine
    if reply.failed is not None:
        # No comparison to go on: a person is asked before anything is applied.
        if engine[0] == "apply":
            return "escalate", f"trust policy failed: {reply.failed}"
        return engine
    if reply.answer is None:
        return engine
    verdict = {OUTRANKS: "apply", OUTRANKED: "defer", INCOMPARABLE: "escalate"}.get(
        reply.answer.relation
    )
    return verdict or on_equal(), f"trust policy: {reply.answer.reason}"


# ---------------------------------------------------------------------------
# §7 routing helpers (sensitivity surface + schema-slot record shape)
# ---------------------------------------------------------------------------


def _read_surface_record(
    surface_root: Path, uid: str, *, surface_indexes: SurfaceRecordIndexes | None = None
) -> tuple[Path, dict[str, Any], str]:
    """Resolve *uid*'s record on the sensitivity-routed surface (athenaeum#872).

    Delegates to :func:`athenaeum.pii.read_surface_record`, the one reader the
    named-section writer (athenaeum#3179) shares; the name stays here because
    the corrections path and its tests call it. With *surface_indexes* the record
    is found through the run's index over *surface_root* (athenaeum#3995).
    """
    from athenaeum import pii

    index = surface_indexes.for_root(surface_root) if surface_indexes is not None else None
    return pii.read_surface_record(surface_root, uid, index=index)


def _routed_surface_root(
    store: storage.StorageFacade | None,
    config: dict[str, Any] | None,
    *,
    uid: str,
    field: str,
    location: str,
) -> Path:
    """The directory *field* of *uid* is written under: the one the store issues for it.

    *location* is the destination the route named; the store must answer with the same one
    (a different or missing answer is a config the two readers disagree on, which stops the
    write rather than picking either).
    """
    dest = storage.field_destination(store, config, uid=uid, field=field)
    if dest is None or dest.location != location:
        raise StorageConfigError(
            f"the placement of field {field!r} is {location!r} by its route but "
            f"{'the page' if dest is None else repr(dest.location)} by the placement table; "
            "nothing was written"
        )
    return dest.root


def _write_surface_record(path: Path, record: dict[str, Any], *, body: str = "") -> None:
    """Write a surface record; delegates to :func:`athenaeum.pii.write_surface_record`."""
    from athenaeum import pii

    pii.write_surface_record(path, record, body=body)


def _apply_usage_classification(
    surface_root: Path,
    value: Any,
    *,
    usage_class: str,
    source: Any,
    observed_at: str,
) -> None:
    """Assert *usage_class* for *value* on its contact record, through
    :func:`athenaeum.pii.classify_contact_value` (issue athenaeum#872) — the SAME
    store-level no-downgrade rule athenaeum#866 introduced enforces this, not a
    second implementation of it here. A no-op when no record on
    *surface_root* lists *value* — never mints (mirrors
    ``classify_contact_value``'s own refusal to mint); the caller only invokes
    this once the value is already listed, whether by this correction's own
    write moments earlier or an already-present match.
    """
    from athenaeum import pii

    pii.classify_contact_value(
        surface_root,
        str(value),
        usage_class=usage_class,
        source=source,
        observed_at=observed_at,
    )


def _record_as_prose(
    entity_path: Path,
    existing_meta: dict[str, Any],
    existing_body: str,
    *,
    field_name: str,
    value: Any,
    source: Any,
    note: str,
    version: str | None,
) -> None:
    """§7.2 case 3: no schema slot, one-off — append the fact as body prose. Raises
    :class:`~athenaeum.storage.ConflictError` when the page is no longer at *version*."""
    today = date.today().isoformat()
    lines = [
        f"- {today}: `{field_name}` = {value!r} (source: {source}"
        + (f"; {note}" if note else "")
        + ")"
    ]
    new_body = existing_body.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    merged_meta = dict(existing_meta)
    merged_meta["updated"] = today
    validate_wiki_meta(merged_meta)
    _write_if_unchanged(entity_path, render_frontmatter(merged_meta) + "\n" + new_body, version)


def _a_persons(source: Any) -> bool:
    """Whether *source* says a person stated it (the highest precedence)."""
    return source_rank(source) == 1


def _is_placeholder_name(meta: dict[str, Any]) -> bool:
    """Whether ``name`` is still the handle a tier-0 create seeded it with.

    No one gave that name: it has no source of its own, and a handle field with
    the same text is attributed to the page's own ``source``, as a create writes
    both. A page or a handle a person is the source of is never taken for one.
    """
    sources = meta.get("field_sources")
    page_source = meta.get("source")
    if not isinstance(sources, dict) or "name" in sources or _a_persons(page_source):
        return False
    name = str(meta.get("name") or "")
    for key in SOURCE_HANDLE_KEYS:
        held, attributed = meta.get(key), sources.get(key)
        if key in LIST_HANDLE_KEYS:
            values = held if isinstance(held, list) else []
            attributed = next(
                (
                    entry.get("source")
                    for entry in (attributed if isinstance(attributed, list) else [])
                    if isinstance(entry, dict) and str(entry.get("value")) == name
                ),
                None,
            )
        else:
            values = [held]
        if name and name in [str(v) for v in values if v is not None]:
            if attributed is not None and attributed == page_source:
                return True
    return False


def _build_created_entity_meta(
    *,
    entity_type: str,
    handle_key: str,
    handle_value: str,
    source: Any,
    today: str,
) -> dict[str, Any]:
    """Build the frontmatter dict for a tier-0 create-by-handle (athenaeum#865,
    the `resolve_target_for_apply` "creatable" branch).

    Mints a fresh ``uid`` via :func:`athenaeum.models.generate_uid` — the
    same 8-hex-char-uuid4 scheme every other create path in this repo uses
    (``tiers.tier3_create`` et al.); the caller checks it against the live
    index before writing, matching those paths' existing (uncollided-in-
    practice) convention.

    §3.2's record shape carries no ``name`` key, so no name reaches this
    function — the handle value itself seeds a placeholder ``name``, the
    minimum the schema requires for the page to exist at all. A later
    correction whose ``field`` is an allowlisted name-bearing attribute
    overwrites it through the ordinary apply path, same as any other field.

    Carries the handle key/value in the shape ``docs/extending/source-handles.md``
    §3 specifies — list-valued for a ``LIST_HANDLE_KEYS`` member, scalar
    otherwise — which is what lets a later submission resolve to this page
    instead of creating a second one (AC 3/AC 5). Provenance for the
    handle value, and a page-level ``source`` default for every other
    field the record goes on to set, both carry the batch's declared
    ``source`` verbatim — never a synthetic one (AC 5: "a human can see
    where it came from").
    """
    uid = generate_uid()
    meta: dict[str, Any] = {
        "uid": uid,
        "type": entity_type,
        "name": handle_value,
        "access": "internal",
        "created": today,
        "updated": today,
        "source": source,
    }
    if handle_key in LIST_HANDLE_KEYS:
        meta[handle_key] = [handle_value]
        meta["field_sources"] = {handle_key: [{"value": handle_value, "source": source}]}
    else:
        meta[handle_key] = handle_value
        meta["field_sources"] = {handle_key: source}
    return meta


# ---------------------------------------------------------------------------
# §4/§5/§6/§7 the tier-0 applier
# ---------------------------------------------------------------------------


@dataclass
class CorrectionRecordResult:
    """Outcome of processing one correction record."""

    correction_id: str
    disposition: str
    reason: str = ""
    target: Any = None
    op: str | None = None
    field: str | None = None
    value: Any = None
    source: Any = None
    observed_at: str | None = None
    note: str = ""
    entity_path: Path | None = None
    entity_name: str = ""
    monotone: bool = False
    unknown_keys: list[str] = dc_field(default_factory=list)
    #: The resolved entity's uid, set once the target resolved to a page
    #: (athenaeum#3180); empty before that.
    entity_uid: str = ""
    #: The record's ordinal position in its batch: the opaque reference the
    #: ledger and the handoff note use in place of ``correction_id``. ``None``
    #: for a result built outside a batch pass.
    ordinal: int | None = None
    #: Where a value withheld by an allowlist rejection went: ``"vault"`` or
    #: ``"nowhere"``; empty until :func:`store_withheld_corrections` ran.
    withheld_stored: str = ""


def process_correction_record(
    raw_record: dict[str, Any],
    envelope: dict[str, Any],
    *,
    index: EntityIndex,
    store: StorageFacade,
    registry_entities: dict[str, Any],
    config: dict[str, Any] | None,
    dry_run: bool = False,
    dry_run_pages: DryRunPageOverlay | None = None,
    ratified_source: Any | None = None,
    attribution_context: "AttributionContext | None" = None,
    surface_indexes: "SurfaceRecordIndexes | None" = None,
    trust_run: TrustPolicyRun | None = None,
) -> CorrectionRecordResult:
    """Process one correction record against a target entity (the tier-0 applier);
    see :func:`_process_correction_record` for the full contract. Never raises for a
    non-conformant record. The page is written only if it is still the version that was
    read: a page that changed is read again and the record re-decided (5 attempts), and
    a page that never settles ends ``raised-tier`` (the §8 hand-off), never overwritten.
    A caller applying many records passes one *surface_indexes* for all of them
    (athenaeum#3995), and the run's *trust_run* when a trust policy is selected."""
    return _process_correction_record(
        raw_record,
        envelope,
        index=index,
        store=store,
        registry_entities=registry_entities,
        config=config,
        dry_run=dry_run,
        dry_run_pages=dry_run_pages,
        ratified_source=ratified_source,
        attribution_context=attribution_context,
        replans=_REPLAN_ATTEMPTS,
        surface_indexes=surface_indexes,
        trust_run=trust_run,
    )


def record_shape_problems(
    raw_record: dict[str, Any], effective: dict[str, Any]
) -> list[tuple[str, str]]:
    """Every shape defect of one correction record, as ``(code, reason)`` in the
    order the applier meets them (the first is the one it raises on).

    Side-effect free and corpus-free: it reads only the record and its envelope
    defaults (*effective* is :func:`hoist_record`'s output). The applier and
    ``athenaeum intake check`` both call it, so neither restates a rule.
    ``code`` is a stable slug the checker maps to its finding codes.
    """
    problems: list[tuple[str, str]] = []
    if raw_record.get("record") != "correction":
        problems.append(("record-kind", "record is not a valid correction record"))
    unknown_keys = sorted(set(raw_record) - ALLOWED_RECORD_KEYS)
    if unknown_keys:
        problems.append(("unknown-keys", f"unknown key(s) on correction record: {unknown_keys}"))
    target = effective.get("target")
    if not isinstance(target, dict) or not target:
        problems.append(("target", "missing or malformed target"))
    if effective.get("op") not in CORRECTION_OPS:
        problems.append(("op", "missing or invalid op"))
    field_name = effective.get("field")
    if not isinstance(field_name, str) or not field_name.strip():
        problems.append(("field", "missing or invalid field"))
    if "value" not in effective:
        problems.append(("value", "missing value"))
    observed_at = effective.get("observed_at")
    if not isinstance(observed_at, str) or not observed_at.strip():
        problems.append(("observed-at", "missing observed_at"))
    try:
        parsed_source = parse_source(effective.get("source"))
    except ValueError:
        # §8: NOT a fail-open downgrade to rank 9 -- the source is the
        # authorization to write, so an unparseable source must reason,
        # never silently default to the weakest rank.
        problems.append(("source-unparseable", "unparseable source"))
    else:
        if parsed_source is None:
            problems.append(("source-missing", "missing source"))
    return problems


def field_definition_problem(
    field_name: Any,
    op: Any,
    submitter: Any,
    fields_cfg: dict[str, dict[str, Any]],
    *,
    check_writer: bool = True,
) -> tuple[str, str] | None:
    """The first allowlist / writer / op-versus-shape defect for *field_name*,
    as ``(code, reason)``, else ``None``. The field name is looked up as given
    (no stripping), exactly as the applier does. Shared with ``intake check``."""
    field_def = fields_cfg.get(field_name)
    if not isinstance(field_def, dict):
        return ("field-not-allowlisted", ALLOWLIST_REJECTION_REASON)
    shape = field_def.get("shape")
    writers = field_def.get("writers")
    if not isinstance(writers, list):
        return ("writer", f"writer {submitter!r} not permitted for field {field_name!r}")
    if check_writer and submitter not in writers:
        return ("writer", f"writer {submitter!r} not permitted for field {field_name!r}")
    if shape == "scalar" and op != "set":
        return ("op-shape", f"op {op!r} invalid for scalar attribute {field_name!r}")
    if shape == "list" and op not in ("add", "remove"):
        return ("op-shape", f"op {op!r} invalid for list attribute {field_name!r}")
    if shape not in ("scalar", "list"):
        return ("shape", f"unrecognized shape {shape!r} for attribute {field_name!r}")
    return None


def _process_correction_record(
    raw_record: dict[str, Any],
    envelope: dict[str, Any],
    *,
    index: EntityIndex,
    store: StorageFacade,
    registry_entities: dict[str, Any],
    config: dict[str, Any] | None,
    dry_run: bool,
    dry_run_pages: DryRunPageOverlay | None,
    ratified_source: Any | None,
    attribution_context: "AttributionContext | None",
    replans: int,
    batch_touches: "dict[Path, list[Any]] | None" = None,
    surface_indexes: SurfaceRecordIndexes | None = None,
    trust_run: TrustPolicyRun | None = None,
    reference: str | None = None,
) -> CorrectionRecordResult:
    """Process one correction record against a target entity — the tier-0
    applier. Never raises for a non-conformant record; every failure mode
    returns ``disposition="raised-tier"`` (§8) with a human-readable
    ``reason``, so the caller can hand it to the fallthrough path (§8.1)
    instead of dropping it.

    ``attribution_context`` (issue athenaeum#2210, keyword-only, ``None`` by
    default so every existing caller is byte-identical): when given, the
    contact-value attribution seam runs on the ``op == "add"`` branch, after
    the delta gate decides the value is genuinely new, for a field routed to
    an excluded surface (see that branch's own comment). A D1-narrow verdict
    makes the result ``noop`` with reason ``"attribution-non-personal"``
    instead of filing the value — enforced in every mode. Every other
    verdict only logs and parks a shadow suspect; this function's output is
    otherwise unchanged (design ``docs/design/attribution-verification.md``
    §9.1). :func:`process_correction_batch` and :func:`retry_parked_corrections`
    build one context per batch and thread it through; a caller processing a
    single ratified correction (:mod:`athenaeum.answers`) shares one per pass.

    ``dry_run_pages`` (issue athenaeum#873) is the per-run dry-run page overlay
    — see :data:`DryRunPageOverlay`. Optional and defaulting to ``None`` so
    every existing caller (dry_run or not) that does not pass one gets
    exactly today's behaviour: a dry-run create still previews correctly for
    a SINGLE record, it just cannot resolve a later record in the same
    batch to the page this one notionally created.

    ``ratified_source`` (issue athenaeum#1850, keyword-only, ``None`` by
    default so every existing caller is byte-identical): set by
    :func:`athenaeum.answers._apply_field_correction` to re-drive a
    synthesized record built from an operator-ratified escalation block.
    The operator has already settled the §6.2 conflict, so ratified mode
    changes exactly three things, each reachable ONLY through this
    parameter:

    1. It skips the ``submitter not in writers`` membership check (the
       operator is not a batch writer). The allowlist membership check and
       the shape/op checks still apply — ``writers`` still bounds which
       ATTRIBUTES a ratified correction may touch, per §6.3's "blast-radius
       bound, not a trust model".
    2. A ``creatable`` target resolution is rejected rather than acted on —
       a ratified correction never creates an entity (design doc §6.4).
    3. In the scalar branch, the verdict against an existing incumbent is
       decided by the delta gate alone (``noop`` iff the value already
       matches, ``apply`` otherwise) — :func:`decide_verdict` is never
       called, because the operator has already resolved the precedence
       question §6.2 exists to answer.
    """
    schema_version = envelope.get("schema_version")
    submitter = envelope.get("submitter")
    defaults = envelope.get("defaults")
    if not isinstance(defaults, dict):
        defaults = {}

    unknown_keys = sorted(set(raw_record) - ALLOWED_RECORD_KEYS)
    effective = hoist_record(raw_record, defaults)

    target = effective.get("target")
    op = effective.get("op")
    field_name = effective.get("field")
    value = effective.get("value")
    source = effective.get("source")
    # What a write stores: the source re-typed to the token it ranks by, so a demoted
    # remote claim of `user` is stored as `claude:...` and never becomes a tier-1
    # incumbent (athenaeum#3294). `source` itself stays as declared, for the
    # correction id and the result.
    stored_source = _effective_incoming_source(source, envelope, config)
    observed_at = effective.get("observed_at")
    note = str(effective.get("note") or "")

    correction_id = compute_correction_id(
        schema_version=schema_version,
        target=target,
        op=op,
        field_name=field_name,
        value=value,
    )

    # athenaeum#3168: a field a `to: []` rule discards ends `discarded`. The
    # result carries no value, no target (a handle can be the value) and no
    # correction id (it is computed from the value): the ledger, the handoff
    # note and the logs see only a count and the rule's name.
    discard_rule: str | None = None
    page_type_known = False
    # Before the target resolves its page type is unknown. A field some rule
    # discards for any page type must not reach a handoff note or the ledger
    # with its value on a failure in that window, so such a failure discards.
    discard_any_type = discard_rule_for_field_any_type(field_name, config)

    def _discarded(rule: str) -> CorrectionRecordResult:
        if not dry_run:
            note_discard(rule)
        return CorrectionRecordResult(
            correction_id="",
            disposition="discarded",
            reason=f"field discarded by {rule}",
            op=op if isinstance(op, str) else None,
            field=field_name if isinstance(field_name, str) else None,
        )

    def _raised(reason: str) -> CorrectionRecordResult:
        if discard_rule is not None:
            return _discarded(discard_rule)
        if not page_type_known and discard_any_type is not None:
            return _discarded(discard_any_type)
        return CorrectionRecordResult(
            correction_id=correction_id,
            disposition="raised-tier",
            reason=reason,
            target=target,
            op=op,
            field=field_name,
            value=value,
            source=source,
            observed_at=observed_at,
            note=note,
            unknown_keys=unknown_keys,
        )

    def _parked(reason: str) -> CorrectionRecordResult:
        # athenaeum#1988 §8.2: same payload shape as `_raised` -- the parked
        # store and a later handoff both need the full record, not just the
        # reason -- but a distinct disposition so the §8.1 handoff path and
        # idempotency bookkeeping never see it by accident.
        if discard_any_type is not None and not page_type_known:
            return _discarded(discard_any_type)
        return CorrectionRecordResult(
            correction_id=correction_id,
            disposition="parked",
            reason=reason,
            target=target,
            op=op,
            field=field_name,
            value=value,
            source=source,
            observed_at=observed_at,
            note=note,
            unknown_keys=unknown_keys,
        )

    problems = record_shape_problems(raw_record, effective)
    if problems:
        return _raised(problems[0][1])
    # record_shape_problems() found none, so these are strings (narrows for mypy).
    assert isinstance(op, str) and isinstance(field_name, str)
    assert isinstance(observed_at, str)

    fields_cfg = resolve_corrections_fields(config)
    field_problem = field_definition_problem(
        field_name, op, submitter, fields_cfg, check_writer=ratified_source is None
    )
    if field_problem is not None:
        return _raised(field_problem[1])
    if field_name == "name" and not (isinstance(value, str) and value.strip()):
        return _raised("a name must be text that is not blank; nothing was written")
    field_def = fields_cfg[field_name]
    shape = field_def.get("shape")
    monotone = bool(field_def.get("monotone", False))

    # athenaeum#3162: the destination comes from the one storage resolver,
    # ``route_for(page_type, field)``. The page type is only known once the
    # target is resolved (below), so ``surface_class`` is set there.
    surface_class = False
    route_error: StorageConfigError | None = None
    surface_target: str | None = None

    def _route_for_page(page_type: Any) -> None:
        nonlocal surface_class, route_error, surface_target, discard_rule, page_type_known
        route_error, surface_target = None, None
        page_type_known = True
        if isinstance(page_type, str) and page_type.strip():
            # An unknown adapter name surfaces as a StorageConfigError at the
            # point the surface root is resolved (below), not here, so the
            # order of side effects is unchanged.
            try:
                decision = route_for(page_type, field_name, config=config)
                if len(decision.targets) > 1:
                    # A1 refuses this at load; a route that still names several
                    # fails here, it never writes the first.
                    raise StorageConfigError(
                        f"{decision.rule or 'a storage rule'} places {field_name!r} in "
                        f"{len(decision.targets)} locations; a route names one destination"
                    )
                surface_target = decision.targets[0] if decision.targets else None
                if decision.discarded:
                    discard_rule = decision.rule
            except StorageConfigError as exc:
                route_error = exc
        surface_class = route_error is not None or surface_target is not None

    def _usage_class_routing_error() -> str | None:
        if usage_class is None:
            return None
        from athenaeum import pii

        if surface_class and op == "add" and field_name in pii.CONTACT_IDENTIFIER_FIELDS:
            return None
        return (
            "usage_class is only valid for an add correction on a "
            "contact-identifier field routed to an excluded surface "
            f"(field={field_name!r}, op={op!r})"
        )

    # athenaeum#872: a contact-value correction may declare the usage class the
    # value it writes should carry (`athenaeum.pii.USAGE_CLASSES`) — never
    # defaulted, so an undeclared value stays `unclassified` (see the
    # sensitivity-routing write path below, which only ever calls
    # `pii.classify_contact_value` when this is set). Declaring one is only
    # meaningful for an ADD onto a contact-identifier field
    # (`athenaeum.pii.CONTACT_IDENTIFIER_FIELDS`) routed to an excluded
    # surface — `classify_contact_value` classifies a VALUE already listed on
    # a contact record, which is exactly what such an add is about to make
    # true. Validated here, before target resolution/creation, so a
    # malformed declaration is rejected before any side effect (including an
    # athenaeum#865 tier-0 create) happens.
    usage_class = effective.get("usage_class")
    if usage_class is not None:
        from athenaeum import pii

        if not isinstance(usage_class, str) or usage_class not in pii.USAGE_CLASSES:
            return _raised(
                f"invalid usage_class {usage_class!r}; expected one of "
                f"{list(pii.USAGE_CLASSES)}"
            )
        # Whether the field is routed to an excluded surface depends on the
        # target's page type; checked right after the target resolves, before
        # any create.

    # Issue athenaeum#904 (AC2): optional decay annotations, same "validate before
    # any side effect" discipline as usage_class above. Unlike usage_class,
    # these are not restricted to a specific op/field — a rule may tag the
    # TARGET entity's page as a decay bucket regardless of which attribute
    # the correction itself is fixing.
    raw_bucket = effective.get("bucket")
    try:
        correction_bucket = coerce_bucket(raw_bucket)
    except ValueError as exc:
        return _raised(f"invalid bucket: {exc}")
    # `valid_until` is a SUGGESTION (design brief) — fail-open normalize
    # here, matching every other valid_until write path in this codebase
    # (`models._coerce_iso_date`), rather than reject-at-boundary like
    # `bucket`. A malformed value normalizes to "" (no suggestion), never
    # raises a tier.
    correction_valid_until = validity_bound_str(
        {"valid_until": effective.get("valid_until")}, "valid_until"
    )

    resolution = resolve_target_for_apply(
        target,
        index=index,
        registry_entities=registry_entities,
        store=store,
        config=config,
        excluded_index=(
            surface_indexes.contacts(store, config)
            if surface_indexes is not None and _is_email_handle_target(target)
            else None
        ),
        dry_run_pages=dry_run_pages,
    )
    if resolution.kind == "unresolvable":
        if resolution.reason == "email-handle-no-match" and ratified_source is None:
            # athenaeum#1988 §8.2: "not yet known" (no contact record exists
            # for this address YET) is parked for a retry window rather than
            # hand off immediately -- the common case for a mechanical
            # writer that observes a correspondent before any page exists.
            # A ratified correction (athenaeum#1850) never reaches this
            # branch in practice (ratified mode rejects `creatable`
            # resolutions before this point and otherwise targets an
            # existing page), but the guard is explicit so a future caller
            # of ratified mode cannot silently park an operator-ratified
            # correction instead of acting on their decision.
            return _parked(resolution.reason)
        # athenaeum#1884: an email-handle target carries the specific
        # `EmailHandleResolution.reason` (e.g. "email-handle-orphan-uid") on
        # `resolution.reason` -- surface it so the handoff note names the
        # actual cause instead of the generic zero-or-several wording, which
        # stays exactly as-is for every non-email-handle unresolvable case
        # (resolution.reason is None there).
        if resolution.reason:
            return _raised(f"target unresolvable: {resolution.reason}")
        return _raised("target resolves to zero or several entities")

    if resolution.kind == "creatable" and ratified_source is not None:
        # athenaeum#1850: a ratified correction never creates an entity
        # (design doc §6.4) — the operator ratified a correction to an
        # EXISTING page's field, not a mandate to mint a new one from a
        # handle the target no longer resolves against.
        return _raised("ratified correction target no longer resolves to an existing page")

    just_created = False
    read_version: str | None = None

    def _replan() -> CorrectionRecordResult:
        """The page changed between its read and its write: decide the record again
        against what is there now, or hand it off once the page will not settle."""
        if replans <= 1:
            return _raised("target page kept changing; nothing was written")
        return _process_correction_record(
            raw_record,
            envelope,
            index=index,
            store=store,
            registry_entities=registry_entities,
            config=config,
            dry_run=dry_run,
            dry_run_pages=dry_run_pages,
            ratified_source=ratified_source,
            attribution_context=attribution_context,
            replans=replans - 1,
            batch_touches=batch_touches,
            surface_indexes=surface_indexes,
            trust_run=trust_run,
            reference=reference,
        )

    if resolution.kind == "existing":
        entity_path = resolution.path
        assert entity_path is not None
        # issue athenaeum#873: consult the dry-run overlay FIRST. A dry-run
        # create earlier in this same run (see the "creatable" branch below)
        # mints its page only in-memory — there is nothing on disk to read,
        # and there never will be for a dry run. Serving the overlay content
        # here instead of touching the filesystem is what lets a later
        # record in the same dry-run batch resolve to the SAME notionally-
        # created entity instead of falling through to "target page
        # unreadable" and raising a tier.
        overlaid = dry_run_pages.get(entity_path) if dry_run_pages is not None else None
        if overlaid is not None:
            existing_meta, existing_body = overlaid
        else:
            try:
                existing_text, read_version = _read_versioned(entity_path)
            except _READ_ERRORS:
                return _raised("target page unreadable")
            existing_meta, existing_body = parse_frontmatter(existing_text)
            if not existing_meta:
                return _raised("target page has no frontmatter")
            if _dead_meta(existing_meta) is not None:
                # Folded, retired or superseded since it was resolved.
                return _replan()
        _route_for_page(existing_meta.get("type"))
        if discard_rule is not None:
            return _discarded(discard_rule)
        usage_error = _usage_class_routing_error()
        if usage_error is not None:
            return _raised(usage_error)
    else:  # "creatable" — athenaeum#865
        # Mint the page now so the ordinary apply path below (schema-slot
        # routing, sensitivity routing, the §5.1 delta gate) runs for a
        # create exactly as it does for an update — one path, which is
        # what makes re-submission idempotent and lets a later batch
        # update what this one created (AC 2/AC 3).
        assert resolution.entity_type is not None
        assert resolution.handle_key is not None
        assert resolution.handle_value is not None

        # Issue athenaeum#971: gate the create branch's declared ``type`` the
        # same way the two other deterministic (non-LLM) create/upsert paths
        # already do — ``intake.py``'s tier0_passthrough eligibility check
        # and ``librarian.py``'s tier0_handle_upsert (both: unrecognized type
        # -> reject, i.e. this record is not eligible here and must fall
        # through to a higher tier). This is the closer precedent than
        # ``tiers.py``'s post-LLM tier-2 classify path, which COERCES an
        # unrecognized ``entity_type`` to ``"reference"`` -- that coercion is
        # safe there because tier-2 is the last stop for an already
        # LLM-judged entity. Here ``resolution.entity_type`` is an externally
        # declared string with zero LLM judgment in between (the same shape
        # as a raw frontmatter ``type:``), AND coercing would misfile a athenaeum#970
        # fold (e.g. a stale writer still declaring ``type: user``) into the
        # wrong bucket ("reference") instead of preserving it for correct
        # reclassification. Reject-and-escalate (this module's own idiom for
        # "not eligible here", per the module docstring's "every failure to
        # conform is a fallthrough to a higher tier, never a rejection") is
        # the matching semantics, not a fourth variant.
        schema_path = index.wiki_directory() / "_schema"
        valid_types = load_schema_list(
            store.content_reader(), schema_path, "types.md"
        ) or sorted(KNOWN_TYPES)
        if resolution.entity_type not in valid_types:
            return _raised(
                f"unrecognized entity type on create: {resolution.entity_type!r}"
            )

        _route_for_page(resolution.entity_type)
        if discard_rule is not None:
            return _discarded(discard_rule)
        usage_error = _usage_class_routing_error()
        if usage_error is not None:
            return _raised(usage_error)

        today = date.today().isoformat()
        created_meta = _build_created_entity_meta(
            entity_type=resolution.entity_type,
            handle_key=resolution.handle_key,
            handle_value=resolution.handle_value,
            source=stored_source,
            today=today,
        )
        try:
            validate_wiki_meta(created_meta, declared_types=valid_types, config=config)
        except PydanticValidationError as exc:
            return _raised(
                f"create violates schema for type {resolution.entity_type!r}: {exc}"
            )

        uid = str(created_meta["uid"])
        entity_name0 = str(created_meta["name"])
        entity_path = index.wiki_directory() / f"{uid}-{slugify(entity_name0)}.md"
        if _exists(entity_path) or index.get_by_uid(uid) is not None:
            # A freshly-minted uid colliding with something already on
            # disk/in the index — vanishingly unlikely (uuid4), but never
            # overwrite an existing page under a uid this run just minted.
            return _raised("uid collision constructing new entity")

        if dry_run:
            # issue athenaeum#873: never write to disk (dry run's core
            # invariant) — but the page still needs to be READABLE by a
            # later record in this same batch, without touching disk. Stash
            # it in the per-run overlay instead of writing it.
            existing_meta, existing_body = created_meta, ""
            if dry_run_pages is not None:
                dry_run_pages[entity_path] = (existing_meta, existing_body)
        else:
            _write_text(entity_path, render_frontmatter(created_meta) + "\n")
            # Re-parse the just-written bytes, same discipline every other
            # create path in this repo follows (batch.py/librarian.py):
            # downstream code sees exactly the on-disk bytes, not the
            # in-memory dict that produced them.
            created_text, read_version = _read_versioned(entity_path)
            existing_meta, existing_body = parse_frontmatter(created_text)

        # Keep the in-run registry AND index views current for BOTH the
        # real write and a dry-run preview (issues athenaeum#865 / athenaeum#873): the
        # snapshot loaded once at the top of a run must reflect a page
        # created earlier in that SAME run — real or notional — or a later
        # record keyed on the same handle would not see it and would create
        # a second page/uid from the one batch. registry.json on disk is a
        # separately-compiled artifact (`athenaeum registry`) and is
        # deliberately NOT rewritten here regardless of dry_run — see the
        # athenaeum#865 completion report for why.
        index.register(
            WikiEntity(
                uid=uid,
                type=resolution.entity_type,
                name=entity_name0,
                created=today,
                updated=today,
                source=source,
            )
        )
        _note_written(registry_entities, created_meta)
        just_created = True

    entity_name = str(existing_meta.get("name", "") or entity_path.stem)

    def _result(
        disposition: str, reason: str, *, monotone_apply: bool = False
    ) -> CorrectionRecordResult:
        return CorrectionRecordResult(
            correction_id=correction_id,
            disposition=disposition,
            reason=f"{reason}; {resolution.followed}" if resolution.followed else reason,
            target=target,
            op=op,
            field=field_name,
            value=value,
            source=source,
            observed_at=observed_at,
            note=note,
            entity_path=entity_path,
            entity_name=entity_name,
            monotone=monotone_apply,
            entity_uid=str(existing_meta.get("uid", "") or entity_path.stem),
        )

    # §7.2 schema evolution -- decided before the conflict/write step since
    # it may redirect the write to an alias field or short-circuit entirely.
    schema_slots = resolve_corrections_schema_slots(config)
    slot = schema_slots.get(field_name)
    write_field = field_name
    if isinstance(slot, dict):
        alias = slot.get("alias_of")
        if isinstance(alias, str) and alias.strip():
            write_field = alias.strip()
        elif slot.get("propose_amendment"):
            return _result(
                "held-schema-proposal",
                f"no schema slot for {field_name!r}; schema-amendment proposal recorded",
            )
        elif slot.get("prose"):
            if not dry_run:
                try:
                    _record_as_prose(
                        entity_path,
                        existing_meta,
                        existing_body,
                        field_name=field_name,
                        value=value,
                        source=source,
                        note=note,
                        version=read_version,
                    )
                except ConflictError:
                    return _replan()
            return _result(
                "recorded-as-prose", f"no schema slot for {field_name!r}; recorded as prose"
            )

    # Trust-graph override layer (issue athenaeum#2331, TG3) -- resolved once
    # per record, after `write_field` is final, and consulted by BOTH the
    # scalar `decide_verdict` call below and the `op == "remove"` branch
    # further down. "Either one off gives byte-identical behaviour" (AC1):
    # `trust_edges` collapses to `()` whenever the flag is off OR no edges
    # are configured, in which case `_trust_edge_verdict` always returns
    # `None` and every caller below falls through to the untouched
    # `source_rank` comparison.
    trust_edges: Sequence[SourceTrustEdge] = (
        resolve_source_trust_edges(config) if resolve_source_trust_enabled(config) else ()
    )
    # Domain (docs/design/trust-graph.md §2.3/§2.3.1): entity type is the
    # target page's own `type:` (`existing_meta`, populated above for both
    # the "existing" and newly-"creatable" resolution kinds -- see
    # `resolve_target_for_apply`'s `TargetResolution.entity_type`, which is
    # only ever set on the CREATE branch, so `existing_meta.get("type")` is
    # the one value that is always populated here). `evidence_kind` is
    # `UNKNOWN_EVIDENCE_KIND`: neither this module nor `rules.py` threads an
    # evidence-kind-shaped value through a correction record today -- see
    # §2.3.1 ("Evidence-kind at seam 1/seam 2 is `unknown` today") -- so an
    # edge naming a specific evidence kind can never match here (the
    # unknown-kind matching rule, same section); only an edge with
    # `evidence_kind` absent ("any") can fire.
    trust_domain: dict[str, Any] = {
        "entity_type": existing_meta.get("type"),
        "field": write_field,
        "evidence_kind": UNKNOWN_EVIDENCE_KIND,
    }
    # Failure class F5: whether THIS record was compiled by a shape rule,
    # read off the structured `rule_origin` marker (never the free-text
    # `note`) -- see `rules.build_correction_record` and the F5 guard in
    # `_trust_edge_verdict`.
    incoming_is_rule_compiled = bool(effective.get("rule_origin"))

    # §7.1 sensitivity routing -- redirects BOTH the read of "existing
    # attribution" and the eventual write to the mapped surface, regardless
    # of the destination the correction named. ``surface_class`` was already
    # resolved above (needed there to validate ``usage_class``); reused here
    # rather than re-resolved.
    surface_path: Path | None = None
    surface_body = ""
    surface_root: Path | None = None
    if surface_class:
        uid = str(existing_meta.get("uid", "") or entity_path.stem)
        if route_error is not None:
            raise route_error
        assert surface_target is not None
        surface_root = _routed_surface_root(
            store, config, uid=uid, field=field_name, location=surface_target
        )
        surface_path, surface_meta, surface_body = _read_surface_record(
            surface_root, uid, surface_indexes=surface_indexes
        )
        read_meta = dict(surface_meta)
        read_meta.setdefault("uid", uid)
    else:
        read_meta = existing_meta

    def _asked(
        engine: tuple[str, str], existing_source: Any, on_equal: Callable[[], str]
    ) -> tuple[str, str]:
        """athenaeum's decision after the trust policy, when one is to be asked."""
        if (
            trust_run is None
            # A person has ruled on this correction.
            or ratified_source is not None
            or _rule_meets_a_person(existing_source, incoming_is_rule_compiled)
        ):
            return engine
        page_type = existing_meta.get("type")
        question = SourceQuestion(
            incoming=stored_source,
            existing=existing_source,
            entity_type=page_type if isinstance(page_type, str) else None,
            field=write_field,
            evidence_kind=trust_domain["evidence_kind"],
            operation=op,
            page_uid=str(existing_meta.get("uid", "") or entity_path.stem),
            reference=reference,
            engine_outcome=engine[0],
            dry_run=dry_run,
        )
        return _policy_verdict(trust_run, question, engine=engine, on_equal=on_equal)

    if shape == "scalar":
        existing_value = read_meta.get(write_field)
        existing_source = _existing_scalar_source(read_meta, write_field)
        if existing_value is None:
            # §6.2 decides between an incoming claim and an INCUMBENT one; its
            # every row compares two competing values. An absent field has no
            # incumbent, so there is nothing to conflict with and the policy
            # does not apply — the same reading §4 already gives the list path,
            # where `op: add` of a value not yet present applies outright
            # ("new value, not a conflict") without consulting rank at all.
            #
            # The bug this fixes: §6.2's incumbent-attribution fallback chain
            # (`field_sources.<field>` -> page-level `source:` -> unsourced) is
            # the attribution OF THE INCUMBENT VALUE, but the scalar branch
            # consulted it unconditionally. With no incumbent value the chain
            # still yielded the page-level `source:`, manufacturing a phantom
            # incumbent out of the page's own provenance.
            #
            # athenaeum#865 is what surfaced it. A page created by the tier-0
            # create path carries `source: <the submitter>` and
            # `updated: <today>`, so a second record filling any other field
            # tied on rank against its own batch's source and then lost the
            # observed_at tie-break to a today-stamp that every real-world
            # `observed_at` predates — a batch losing to a page it had itself
            # created moments earlier, which is what made AC 3 (create and
            # update are one path) unreachable.
            #
            # This narrows when precedence is consulted; it does not reorder
            # it. A genuine value conflict still takes exactly the §6.2 path it
            # always did, including "incumbent is `user:` -> defer, always" —
            # filling a field no one has ever set is not overwriting a
            # human-stated value, and §6.3's `writers` allowlist still bounds
            # which attributes a given submitter may touch at all.
            verdict, reason = "apply", "no incumbent value for this field; not a conflict (§4)"
        elif write_field == "name" and existing_value != value and _is_placeholder_name(read_meta):
            verdict, reason = "apply", "the name was the page's own handle, not a name (§4)"
        elif (
            ratified_source is not None
            and write_field == "name"
            and existing_value == value
            and not _a_persons((read_meta.get("field_sources") or {}).get("name"))
        ):
            # Unrecorded, the name would be open to any later guess.
            verdict, reason = "apply", "ratified as it stands; the name's source is recorded"
        elif ratified_source is not None:
            # athenaeum#1850 (c): the operator has already settled the §6.2
            # precedence question that decide_verdict exists to answer — the
            # only thing left to decide is the delta gate.
            verdict, reason = (
                ("noop", "identical value (delta gate)")
                if existing_value == value
                # athenaeum#4044: not said to be the operator's when nobody knows.
                else (
                    "apply",
                    "ratified correction, answerer unknown"
                    if str(ratified_source).endswith(":answerer-unknown")
                    else "operator-ratified correction",
                )
            )
        else:
            existing_fs = read_meta.get("field_sources")
            incumbent_attributed = (
                isinstance(existing_fs, dict) and write_field in existing_fs
            )
            existing_updated = _tiebreak_updated(
                batch_touches, entity_path, existing_meta.get("updated")
            )
            verdict, reason = decide_verdict(
                existing_source=existing_source,
                incoming_source=stored_source,
                existing_value=existing_value,
                incoming_value=value,
                observed_at=observed_at,
                monotone=monotone,
                op=op,
                existing_updated=existing_updated,
                incumbent_attributed=incumbent_attributed,
                trust_domain=trust_domain,
                trust_edges=trust_edges,
                incoming_is_rule_compiled=incoming_is_rule_compiled,
            )
            # A one-way flag and an unchanged value (a YAML date against its
            # text is one) compare no sources.
            if not monotone and _normalize_for_key(existing_value) != _normalize_for_key(value):
                verdict, reason = _asked(
                    (verdict, reason),
                    existing_source,
                    lambda: _break_equal_rank(
                        observed_at=observed_at,
                        existing_updated=existing_updated,
                        incumbent_attributed=incumbent_attributed,
                        existing_source=existing_source,
                        incoming_source=stored_source,
                    )[0],
                )
    elif op == "add":
        existing_list = read_meta.get(write_field)
        already_present = isinstance(existing_list, list) and any(
            _value_key(v) == _value_key(value) for v in existing_list
        )
        verdict, reason = (
            ("noop", "value already present (delta gate)")
            if already_present
            else ("apply", "new value, not a conflict (§4)")
        )

        # Issue athenaeum#2210: the attribution seam, after the delta gate
        # above decided this is genuinely a NEW value (not already present)
        # for a contact-identifier field routed to an excluded surface —
        # only that combination is a contact-value write this seam cares
        # about. `uid` is in scope here because it is only ever unset when
        # `surface_class` is falsy, which the guard below also requires.
        from athenaeum import pii as _pii
        from athenaeum import pii_attribution

        if (
            attribution_context is not None
            and not dry_run
            and verdict == "apply"
            and surface_class
            and write_field in _pii.CONTACT_IDENTIFIER_FIELDS
        ):
            av_verdict = pii_attribution.check_contact_attribution(
                str(value),
                target_uid=uid,
                target_name=entity_name,
                target_type=existing_meta.get("type"),
                source_ref=source,
                writer=pii_attribution.WRITER_CORRECTION_ADD,
                context=attribution_context,
            )
            withheld = pii_attribution.should_enforce_verdict(av_verdict, attribution_context)
            if av_verdict.disposition != pii_attribution.DISPOSITION_PASS:
                pii_attribution.park_suspect(
                    attribution_context,
                    str(value),
                    av_verdict,
                    target_uid=uid,
                    target_name=entity_name,
                    writer=pii_attribution.WRITER_CORRECTION_ADD,
                    source_ref=source,
                    shadow=not withheld,
                )
            if pii_attribution.is_d1_narrow(av_verdict):
                # D1-narrow is enforced in every mode (design §9.1): the
                # value is never filed on this target. A DISTINCT verdict
                # token (not "noop") so the `just_created` shortcut just
                # below — which only special-cases an ordinary "noop" as
                # "the create write already covered this field" — cannot
                # mistake an enforced non-personal value for that case and
                # report "applied".
                verdict, reason = "attribution-non-personal", "attribution-non-personal"
            elif withheld:
                # Issue athenaeum#2220: a non-D1-narrow suspect withheld
                # under `enforce`/an `auto`-enforced class. Escalated
                # rather than filed — design's acceptance criterion for
                # this writer names the exact (disposition, reason) pair.
                # Same DISTINCT-token reasoning as the branch above: this
                # must also be decided before the `just_created` shortcut.
                verdict, reason = "attribution-suspect", "attribution-suspect"
    else:  # op == "remove"
        existing_list = read_meta.get(write_field)
        present = isinstance(existing_list, list) and any(
            _value_key(v) == _value_key(value) for v in existing_list
        )
        if not present:
            verdict, reason = "noop", "value already absent (idempotent)"
        else:
            existing_source = _existing_list_source_for_value(read_meta, write_field, value)
            effective_incoming = _effective_incoming_source(source, envelope, config)
            incoming_rank = source_rank(effective_incoming)
            existing_rank = source_rank(existing_source)
            if monotone:
                # F9: edges are NEVER consulted for a monotone op -- same
                # guard as `decide_verdict`'s own monotone branch, returned
                # before `trust_domain`/`trust_edges` are ever read.
                if incoming_rank == 1:
                    verdict, reason = "apply", "monotone unset at user: tier"
                else:
                    verdict, reason = "defer", "monotone unset requires user: tier"
            else:
                edge_verdict = _trust_edge_verdict(
                    incoming_source=effective_incoming,
                    existing_source=existing_source,
                    trust_domain=trust_domain,
                    trust_edges=trust_edges,
                    incoming_is_rule_compiled=incoming_is_rule_compiled,
                )
                if edge_verdict is not None:
                    verdict, reason = edge_verdict
                elif incoming_rank <= existing_rank:
                    verdict, reason = "apply", "incoming authority permits removal"
                else:
                    verdict, reason = (
                        "defer",
                        f"incoming rank {incoming_rank} outranked by existing rank {existing_rank}",
                    )
                # Two sources of equal rank remove, as above.
                verdict, reason = _asked((verdict, reason), existing_source, lambda: "apply")

    if verdict == "attribution-non-personal":
        # Issue athenaeum#2210: a D1-narrow value never gets filed, whether
        # or not this correction also just created the entity — reported
        # before the `just_created` shortcut below so an enforced
        # non-personal value is never mistaken for "the create write
        # already covered this field".
        return _result("noop", reason)
    if verdict == "attribution-suspect":
        # Issue athenaeum#2220: a suspect value withheld under the
        # resolved attribution mode. Escalated, not applied — also
        # reported before the `just_created` shortcut below, for the same
        # reason as the branch above.
        return _result("escalated", reason)

    def _merge_into(base: dict[str, Any]) -> dict[str, Any]:
        """The record *base* with this correction applied; idempotent (athenaeum#3169)."""
        if shape == "scalar":
            merged_read = dict(base)
            merged_read[write_field] = value
            fs = dict(merged_read.get("field_sources") or {})
            fs[write_field] = stored_source
            merged_read["field_sources"] = fs
        elif op == "add":
            merged_list = list(base.get(write_field) or [])
            merged_list.append(value)
            merged_read = dict(base)
            merged_read[write_field] = merged_list
            fs = dict(merged_read.get("field_sources") or {})
            fs_list = [e for e in (fs.get(write_field) or []) if isinstance(e, dict)]
            fs_list.append({"value": value, "source": stored_source})
            fs[write_field] = fs_list
            merged_read["field_sources"] = fs
        else:  # remove
            existing_list = list(base.get(write_field) or [])
            merged_list = [v for v in existing_list if _value_key(v) != _value_key(value)]
            merged_read = dict(base)
            merged_read[write_field] = merged_list
            fs = dict(merged_read.get("field_sources") or {})
            fs_list = [
                e
                for e in (fs.get(write_field) or [])
                if isinstance(e, dict) and _value_key(e.get("value")) != _value_key(value)
            ]
            if fs_list:
                fs[write_field] = fs_list
            else:
                fs.pop(write_field, None)
            merged_read["field_sources"] = fs

            # Issue athenaeum#2196 (AC2): removing an address must not leave its
            # per-address `contact_classification` / `identifier_validity`
            # entries behind — the orphan these lines exist to prevent. Only for
            # an address-identifier field (`pii.CONTACT_IDENTIFIER_FIELDS`:
            # emails/former_emails/alt_emails), and only when no OTHER address
            # field on this same record still lists the value — a shared
            # address moved from `emails` to `alt_emails`, say, still deserves
            # its classification. `merged_read` (not `base`) is checked and
            # mutated here because it is what actually gets written below, on
            # both the surface-record path (`surface_class`) and the wiki path.
            from athenaeum import contact_patterns, pii

            if write_field in pii.CONTACT_IDENTIFIER_FIELDS and not pii.record_lists_identifier(
                merged_read, str(value)
            ):
                removed_key = contact_patterns.normalize_identifier(str(value))
                for fact_field in (pii.CONTACT_CLASSIFICATION_FIELD, pii.IDENTIFIER_VALIDITY_FIELD):
                    fact_entries = merged_read.get(fact_field)
                    if not isinstance(fact_entries, list):
                        continue
                    kept = [
                        entry
                        for entry in fact_entries
                        if not (
                            isinstance(entry, dict)
                            and contact_patterns.normalize_identifier(
                                str(entry.get("identifier", "") or "")
                            )
                            == removed_key
                        )
                    ]
                    if len(kept) != len(fact_entries):
                        if kept:
                            merged_read[fact_field] = kept
                        else:
                            merged_read.pop(fact_field, None)
        return merged_read

    if just_created and verdict == "noop":
        # The record's own field/value happens to equal what the create
        # step already wrote (the common case: the handle key IS the
        # field being asserted, e.g. field="domains" op="add"
        # value=<the same domain the target keyed on>). The per-field
        # delta is genuinely zero, but the ENTITY was just created — that
        # is not "nothing happened" (§5.1's delta gate is about an
        # UNCHANGED page, and this page did not exist a moment ago), so
        # reporting "noop" here would be factually wrong. The base create
        # write above already carries this field's correct value, so
        # return directly rather than falling into the "apply" write
        # branch below — that branch assumes "apply" means "not already
        # present" (list ops append unconditionally) and would duplicate
        # the value/field_sources entry the create step just wrote. This
        # is the only place athenaeum#865 touches decide_verdict's
        # verdict — a create-vs-update bookkeeping correction, not a
        # §6.2 precedence change.
        return _result("applied", "entity created; field already matches the handle-derived value")

    if verdict == "noop":
        if usage_class is not None and not dry_run:
            # athenaeum#872: the field-value delta gate above found *value*
            # already present, so nothing about the field itself changes —
            # but a declared usage_class may still upgrade (or attempt to
            # downgrade) the classification already recorded for it. The
            # address is, by construction of "already present", already
            # listed on the surface record, so `classify_contact_value`
            # resolves it without this correction writing anything first.
            # `_apply_usage_classification` is the only place that rule
            # runs — a downgrade attempt is refused there, at the store
            # level (issue athenaeum#866), never here.
            assert surface_root is not None
            _apply_usage_classification(
                surface_root,
                value,
                usage_class=usage_class,
                source=source,
                observed_at=observed_at,
            )
        return _result("noop", reason)
    if verdict == "defer":
        return _result("deferred-lower-precedence", reason)
    if verdict == "escalate":
        return _result("escalated", reason)

    # verdict == "apply"
    monotone_apply = monotone and verdict == "apply"
    merged_read = _merge_into(read_meta)

    if dry_run:
        disposition = "routed-elsewhere" if surface_class else "applied"
        return _result(disposition, reason, monotone_apply=monotone_apply)

    if surface_class:
        assert surface_path is not None
        _write_surface_record(surface_path, merged_read, body=surface_body)
        if surface_indexes is not None:
            assert surface_root is not None
            surface_indexes.note_write(surface_root, surface_path)
        if usage_class is not None:
            # athenaeum#872: the value is now listed on the surface record (the
            # write just above), so `classify_contact_value` can resolve it —
            # calling this any earlier would find no record to classify yet.
            assert surface_root is not None
            _apply_usage_classification(
                surface_root,
                value,
                usage_class=usage_class,
                source=source,
                observed_at=observed_at,
            )
        if monotone_apply:
            log.info(
                "corrections: monotone apply (routed) — field=%s target=%s source=%s",
                field_name,
                entity_name,
                source,
            )
        return _result("routed-elsewhere", reason, monotone_apply=monotone_apply)

    # Issue athenaeum#904 (AC2): stamp the target ENTITY page's decay bucket /
    # suggested valid_until, ordinary (non-excluded-surface) wiki pages only
    # — bucket/valid_until are wiki decay concepts, not contact-surface ones,
    # so the `surface_class` branch above never reaches here.
    #
    # `bucket` is a direct SET: an explicit correction naming a bucket is a
    # definitive classification decision, not a competing claim to be
    # weighed under §6.2 precedence (the field/value payload already went
    # through that ladder above; bucket rides alongside it).
    #
    # `valid_until` is a SUGGESTION (design brief) — only fills an ABSENT
    # bound, never overrides a `valid_until` the page already carries
    # (mirroring `_stamp_member_validity`'s "only-fill-never-override" rule
    # in `merge.py` for the analogous per-source case).
    if correction_bucket:
        merged_read["bucket"] = correction_bucket
    if correction_valid_until and not merged_read.get("valid_until"):
        merged_read["valid_until"] = correction_valid_until

    merged_read["updated"] = date.today().isoformat()
    validate_wiki_meta(
        merged_read,
        declared_types=load_schema_list(
            store.content_reader(),
            index.wiki_directory() / "_schema",
            "types.md",
        )
        or sorted(KNOWN_TYPES),
        config=config,
    )
    try:
        _write_if_unchanged(
            entity_path, render_frontmatter(merged_read) + "\n" + existing_body, read_version
        )
    except ConflictError:
        return _replan()
    _note_written(registry_entities, merged_read)
    # Only after the write landed: a conflicted write left no stamp of ours.
    _note_batch_write(
        batch_touches, entity_path, existing_meta.get("updated"), merged_read["updated"]
    )
    if monotone_apply:
        log.info(
            "corrections: monotone apply — field=%s target=%s source=%s",
            field_name,
            entity_name,
            source,
        )
    return _result("applied", reason, monotone_apply=monotone_apply)


# ---------------------------------------------------------------------------
# §5.3/§5.4/§10.2 batch-level orchestration
# ---------------------------------------------------------------------------

#: Sources skipped by the batch-candidate walk below, mirroring
#: ``intake.discover_raw_files``'s ``answers`` exclusion (issue athenaeum#414) —
#: resolution OUTPUT, never a place a correction batch would legitimately
#: land.
_SKIPPED_SOURCES: frozenset[str] = frozenset({"answers"})


@dataclass
class BatchOutcome:
    """Outcome of processing one correction-batch file."""

    path: Path
    source: str
    envelope: dict[str, Any]
    records_total: int
    results: list[CorrectionRecordResult]
    carried_over: bool = False
    carry_over_reason: str = ""

    @property
    def batch_id(self) -> str:
        return str(self.envelope.get("batch_id", ""))

    @property
    def submitter(self) -> str:
        return str(self.envelope.get("submitter", ""))

    def all_terminal(self, *, escalations_recorded: bool = True) -> bool:
        """§5.4: a batch is retired once EVERY record reaches a terminal
        disposition. ``escalated`` counts as terminal only once the
        question is actually RECORDED in `_pending_questions.md` (§5.4's
        own distinction) — the caller passes ``escalations_recorded=False``
        when the §10.2 rate cap (or a dedup hit that still needs a NEXT-run
        retry, which does not apply here since dedup means it's already
        open) prevented that this pass, so the batch correctly carries over
        instead of being retired with an un-filed question."""
        if not escalations_recorded:
            return False
        return all(r.disposition in _FIRST_PASS_TERMINAL for r in self.results)


def find_correction_batches(
    store: StorageFacade,
    *,
    location: str | None = None,
    raw_folder: str | None = None,
    leave_held: dict[str, Any] | None = None,
) -> list[tuple[Path, str, dict[str, Any]]]:
    """Walk ``raw/<source>/`` for `.jsonl` files whose first line is a valid
    batch envelope (§3.1) — the mirror image of `intake.discover_raw_files`'s
    skip: what that function excludes, this collects.

    This is NOT a second discovery walk in the sense §3.1 forbids (a
    reserved subtree invisible to ordinary discovery) — it walks the SAME
    ordinary `raw/<source>/` tree discovery already covers, filtering for
    the complementary shape. Returns ``(path, source, envelope)`` tuples in
    :func:`order_batches_by_source` order: oldest first within each source,
    round-robin across sources (§10.2, athenaeum#3995).

    *store* is the store whose raw intake is walked, at *location* (a surface of
    it; the store's default raw intake when omitted). A caller holding a raw folder
    names it first with ``storage.location_of(store, folder, "raw")`` (athenaeum#3919).

    With *leave_held*, the run's config, a dropped batch no principal is named for is
    not returned (athenaeum#3293): the caller would apply it and then fail to write it.
    """
    candidates: list[tuple[Path, str, dict[str, Any]]] = []
    held: set[str] = set()
    if leave_held is not None and location in (None, storage.DEFAULT_ADAPTER_NAME):
        held = set(store.raw.held(leave_held))
    raw_dir = store.directory("raw", location=location)
    files = dir_view(raw_dir).files
    for source in sorted(files.dirs()):
        if source in _SKIPPED_SOURCES or not within_folder(raw_dir / source, raw_dir, raw_folder):
            continue
        for name in sorted(
            meta.key.name for meta in files.list(f"{source}/", recursive=False, pattern="*.jsonl")
        ):
            if name in held:
                continue
            try:
                data = files.read(name)
                if data is None:
                    continue
                # Only the first line is decoded, as the line read this replaced did.
                first_line = re.split(rb"\r\n|\r|\n", data, maxsplit=1)[0].decode("utf-8") + "\n"
            except (*_READ_ERRORS, UnicodeDecodeError):
                continue
            envelope = parse_batch_envelope(first_line)
            if envelope is not None:
                candidates.append((raw_dir / name, source, envelope))
    return order_batches_by_source(candidates)


_Batch = TypeVar("_Batch", bound=tuple[Any, ...])


def order_batches_by_source(candidates: Iterable[_Batch]) -> list[_Batch]:
    """Order batches so one source's backlog cannot starve another (athenaeum#3995).

    Each item is ``(path, source, ...)``. Within a source, batches keep filename
    order (oldest first), so one submitter's corrections still apply in the order
    it wrote them. Across sources, the order is round-robin: every source's oldest
    batch, then every source's second, and so on; within a round, the source whose
    batch is older goes first. A source with one batch is therefore reached within
    the first round, however many batches another source has queued.
    """
    queues: dict[str, list[_Batch]] = {}
    for item in sorted(candidates, key=lambda c: (c[0].name, str(c[1]))):
        queues.setdefault(str(item[1]), []).append(item)
    ordered: list[_Batch] = []
    depth = 0
    while True:
        round_ = [queue[depth] for queue in queues.values() if depth < len(queue)]
        if not round_:
            return ordered
        ordered.extend(sorted(round_, key=lambda c: (c[0].name, str(c[1]))))
        depth += 1


def _line_correction_id(line: str) -> str:
    """Fallback id for a batch line that is not even parseable JSON —
    hashed on raw text so the same malformed line always gets the same id
    (still useful for the audit ledger's per-record id list)."""
    return hashlib.sha256(line.encode("utf-8")).hexdigest()[:16]


def process_batch_file(
    path: Path,
    envelope: dict[str, Any],
    source: str,
    *,
    index: EntityIndex,
    store: StorageFacade,
    config: dict[str, Any] | None,
    dry_run: bool = False,
    registry_entities: dict[str, Any] | None = None,
    dry_run_pages: DryRunPageOverlay | None = None,
    attribution_context: "AttributionContext | None" = None,
    surface_indexes: SurfaceRecordIndexes | None = None,
    trust_run: TrustPolicyRun | None = None,
) -> BatchOutcome:
    """Process every correction record in one batch file.

    A line that is not even parseable JSON, or parses to something other
    than a ``dict``, is NOT dropped — it gets a synthetic ``raised-tier``
    result (its raw text carried as the ``note``) so it reaches the §8.1
    handoff exactly like any other non-conformant record. This is the
    "nothing is rejected" rule applied one level below individual field
    validation.

    ``dry_run_pages`` (issue athenaeum#873) follows the same "caller may share
    one across several calls, or let this function default one" convention
    ``registry_entities`` already uses — a caller processing several batch
    files in one run (`run_correction_phase`) passes ONE overlay shared
    across all of them; a caller processing a single file on its own (most
    tests) gets a fresh, file-scoped one built here.

    ``attribution_context`` (issue athenaeum#2210): threaded to every
    :func:`process_correction_record` call in this file. Built once HERE
    when omitted, reusing the already-loaded ``index``; the child-C indexes
    (athenaeum#2215) are memoized against that SAME ``index`` object's
    identity (``pii_attribution._cached_child_c_indexes``), so passing it
    here still costs no second entity scan — a caller processing several
    batch files in one run may build and share ONE context across all of
    them instead (same convention as ``registry_entities``/
    ``dry_run_pages`` above), which additionally avoids re-reading the
    per-deployment HMAC key file once per batch file.

    ``surface_indexes`` (issue athenaeum#3995) follows the same convention: built
    here when omitted, so every record in the file shares one scan of each
    excluded surface; :func:`run_correction_phase` shares one across the run.

    ``trust_run`` is the run's trust policy (athenaeum#4177); ``None`` asks none.

    ``attribution_context`` is never built under ``dry_run`` (even when the caller passed ``None``):
    building it mints the per-deployment HMAC key file on first use, and
    calling the seam at all appends a log row as its own side effect
    (:func:`athenaeum.pii_attribution.check_contact_attribution`'s own "pure
    apart from the log") — both are disk writes a dry run must not make.
    ``process_correction_record``'s own ``attribution_context is not None``
    guard then skips the seam entirely for this run, the same tradeoff
    ``storage_migrate.plan_pii_migration``'s dry-run path already makes: a
    dry-run preview shows the ordinary (non-attribution) result, never a
    predicted enforcement it cannot act on without writing.
    """
    if registry_entities is None:
        registry_entities = load_target_registry(store)
    if dry_run_pages is None:
        dry_run_pages = {}
    if surface_indexes is None:
        surface_indexes = SurfaceRecordIndexes()
    if attribution_context is None and not dry_run:
        from athenaeum import pii_attribution

        attribution_context = pii_attribution.build_attribution_context(
            store, config, entity_index=index
        )

    lines = _universal_lines(_read_text(path))

    record_lines = [ln for ln in lines[1:] if ln.strip()]
    results: list[CorrectionRecordResult] = []
    # athenaeum#3621: per-batch (never shared across batches) record of each
    # page's `updated:` before THIS batch first wrote it.
    batch_touches: dict[Path, list[Any]] = {}
    batch_id = str(envelope.get("batch_id", ""))
    for ordinal, raw_line in enumerate(record_lines):
        n_before = len(results)
        try:
            raw_record = json.loads(raw_line)
        except (json.JSONDecodeError, ValueError):
            results.append(
                CorrectionRecordResult(
                    correction_id=_line_correction_id(raw_line),
                    disposition="raised-tier",
                    reason="line is not valid JSON",
                    note=raw_line.strip()[:500],
                    ordinal=ordinal,
                )
            )
            continue
        if not isinstance(raw_record, dict):
            results.append(
                CorrectionRecordResult(
                    correction_id=_line_correction_id(raw_line),
                    disposition="raised-tier",
                    reason="line is not a JSON object",
                    note=raw_line.strip()[:500],
                    ordinal=ordinal,
                )
            )
            continue
        # Calls the private applier directly: `batch_touches` is batch-internal
        # state, so it is kept off `process_correction_record`'s signature.
        results.append(
            _process_correction_record(
                raw_record,
                envelope,
                index=index,
                store=store,
                registry_entities=registry_entities,
                config=config,
                dry_run=dry_run,
                dry_run_pages=dry_run_pages,
                ratified_source=None,
                replans=_REPLAN_ATTEMPTS,
                # Never under dry_run, even when a caller shared a
                # pre-built context across several batch files (Seer
                # finding, athenaeum#2210 PR review): calling the seam at
                # all appends a log row, and dry_run must write nothing.
                attribution_context=attribution_context if not dry_run else None,
                batch_touches=batch_touches,
                surface_indexes=surface_indexes,
                trust_run=trust_run,
                reference=correction_ref(batch_id, ordinal) if batch_id else None,
            )
        )
        for placed in results[n_before:]:
            placed.ordinal = ordinal

    return BatchOutcome(
        path=path,
        source=source,
        envelope=envelope,
        records_total=len(record_lines),
        results=results,
    )


# ---------------------------------------------------------------------------
# Trust-graph dry-run flip report (issue athenaeum#2331, TG3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrustDryRunFlip:
    """One correction record whose verdict would change if
    ``librarian.source_trust_enabled`` were turned on, from
    :func:`run_trust_dryrun`. Read-only by construction: everything this
    is built from comes from two ``dry_run=True`` passes over the SAME
    on-disk batches, neither of which ever writes (see
    :func:`process_correction_record`'s own ``if dry_run:`` early return)."""

    batch_path: Path
    correction_id: str
    target: Any
    op: str | None
    field: str | None
    baseline_disposition: str
    baseline_reason: str
    candidate_disposition: str
    candidate_reason: str


@dataclass(frozen=True)
class TrustDryRunReport:
    """:func:`run_trust_dryrun`'s full result: every would-flip verdict,
    the edges that produced them, and whether any CONFIGURED edge names an
    evidence kind -- which, at seams 1/2 today, can never actually fire
    (`docs/design/trust-graph.md` §2.3.1's unknown-kind matching rule: an
    edge naming a kind never matches a claim whose evidence kind is
    :data:`athenaeum.trust_graph.UNKNOWN_EVIDENCE_KIND`, and neither seam
    threads anything else through yet). That flag exists so a caller can
    render an explicit warning -- "zero flips" must never be read as "this
    edge has no effect on your data" when the real reason is "this edge
    cannot match at this seam today".
    """

    flips: tuple[TrustDryRunFlip, ...]
    edges: tuple[SourceTrustEdge, ...]
    has_evidence_kind_scoped_edge: bool


def _dry_pass(
    *,
    store: StorageFacade,
    config: dict[str, Any] | None,
    trust_run: TrustPolicyRun | None = None,
) -> list[BatchOutcome]:
    """Run every correction batch in *store*'s raw intake once, ``dry_run=True``,
    against a FRESH :class:`EntityIndex`/registry/overlay -- never shared
    with another pass, so two hypothetical passes over the same on-disk
    batches (e.g. :func:`run_trust_dryrun`'s baseline vs. candidate) cannot
    see each other's in-memory-only creates."""
    knowledge = store
    index = load_entity_index(
        store,
        reader=content_reader_for(knowledge.directory(), config),
    )
    registry_entities = load_target_registry(knowledge)
    dry_run_pages: DryRunPageOverlay = {}
    outcomes: list[BatchOutcome] = []
    for path, source, envelope in find_correction_batches(store):
        outcomes.append(
            process_batch_file(
                path,
                envelope,
                source,
                index=index,
                store=knowledge,
                config=config,
                dry_run=True,
                registry_entities=registry_entities,
                dry_run_pages=dry_run_pages,
                trust_run=trust_run,
            )
        )
    return outcomes


def run_trust_dryrun(
    *,
    store: StorageFacade,
    config: dict[str, Any] | None,
) -> TrustDryRunReport:
    """The read-only trust-graph flip report (issue athenaeum#2331, TG3): every
    correction whose verdict would change if the trust edges ALREADY
    declared in *config* (``librarian.source_trust_edges``) were consulted,
    regardless of whether ``librarian.source_trust_enabled`` is currently
    on or off. Never mutates the store (AC: "must work with the flag off"
    and "does not mutate the store") -- both passes below call
    :func:`process_batch_file` with ``dry_run=True``, which never writes.

    Runs TWO read-only passes over the identical on-disk batches:

    - **baseline**: *config* exactly as given -- today's live behaviour,
      whatever ``source_trust_enabled`` currently is.
    - **candidate**: *config* with ``librarian.source_trust_enabled``
      forced ``True`` -- "what if an operator flipped the flag right now,
      with the edges already on file". Edges themselves are never
      invented or altered; only the flag is overridden, in an in-memory
      copy (the on-disk config is never touched).

    A flip is any record whose ``(disposition, reason)`` differs between
    the two passes. Matched positionally (same batch file, same line
    index) rather than by ``correction_id``, because two distinct records
    can legitimately share one (same target/op/field/value computed by
    :func:`compute_correction_id`), and the two passes always iterate the
    identical set of batch files in the identical order.
    """
    edges = resolve_source_trust_edges(config)
    has_evidence_kind_scoped_edge = any(
        edge.domain.evidence_kind is not None for edge in edges
    )

    # athenaeum#3162: same refusal as `run_correction_phase`, before any batch is read.
    refuse_removed_sensitive_fields(config)
    trust_run = load_trust_policy_run(config)
    baseline_outcomes = _dry_pass(
        store=store,
        config=config,
        trust_run=trust_run,
    )

    candidate_config: dict[str, Any] = dict(config) if isinstance(config, dict) else {}
    candidate_librarian = dict(candidate_config.get("librarian") or {})
    candidate_librarian["source_trust_enabled"] = True
    candidate_config["librarian"] = candidate_librarian
    candidate_outcomes = _dry_pass(
        store=store,
        config=candidate_config,
        trust_run=trust_run,
    )

    flips: list[TrustDryRunFlip] = []
    for baseline_batch, candidate_batch in zip(baseline_outcomes, candidate_outcomes):
        for baseline_result, candidate_result in zip(
            baseline_batch.results, candidate_batch.results
        ):
            if (
                baseline_result.disposition == candidate_result.disposition
                and baseline_result.reason == candidate_result.reason
            ):
                continue
            flips.append(
                TrustDryRunFlip(
                    batch_path=baseline_batch.path,
                    correction_id=baseline_result.correction_id,
                    target=baseline_result.target,
                    op=baseline_result.op,
                    field=baseline_result.field,
                    baseline_disposition=baseline_result.disposition,
                    baseline_reason=baseline_result.reason,
                    candidate_disposition=candidate_result.disposition,
                    candidate_reason=candidate_result.reason,
                )
            )

    return TrustDryRunReport(
        flips=tuple(flips),
        edges=edges,
        has_evidence_kind_scoped_edge=has_evidence_kind_scoped_edge,
    )


# ---------------------------------------------------------------------------
# §8.1 per-record fallthrough handoff
# ---------------------------------------------------------------------------


#: Placeholder substituted for ``value`` in the handoff note when a record
#: was raised for :data:`ALLOWLIST_REJECTION_REASON` (issue athenaeum#1419). The
#: note must still say WHAT failed (reference, field, op, reason) so a human
#: scanning `raw/` understands the shape of the failure — it must never again
#: say what the value WAS, because that value is precisely what the allowlist
#: exists to keep off the wiki. Nor does the audit ledger hold it: a withheld
#: value goes to the deployment's vault, or nowhere when no vault is
#: configured (:func:`store_withheld_corrections`).
REDACTED_VALUE_PLACEHOLDER = "<redacted: not on the allowlist>"

#: What the handoff note says of a withheld value, per where it went.
WITHHELD_NOTE_VAULT = "value withheld; stored in the vault under reference {ref}"
WITHHELD_NOTE_NOWHERE = "value withheld; not recorded: no vault is configured"
TARGET_WITHHELD = "target withheld"


def correction_ref(batch_id: str, ordinal: int | None) -> str:
    """The reference ``<batch_id>#<ordinal>`` for one record of a batch.

    The ledger and the handoff note name a record this way rather than by
    ``correction_id``: that id is an unkeyed digest over the target, field and
    value, so printing it in a tracked file would let anyone confirm a guessed
    value of a withheld correction."""
    known = ordinal is not None and ordinal >= 0
    return f"{batch_id}#{ordinal if known else '?'}"


def _handoff_target_desc(r: CorrectionRecordResult) -> str:
    """The target as the git-tracked handoff note may show it.

    An entity uid when the target resolved (or was given as a uid); a ``name``
    target as given; anything else, in particular an email handle or any other
    handle value, is withheld."""
    if r.entity_uid:
        return json.dumps({"uid": r.entity_uid})
    target = r.target
    if isinstance(target, dict) and target:
        uid = target.get("uid")
        if isinstance(uid, str) and uid.strip():
            return json.dumps({"uid": uid.strip()})
        if "handle" not in target and isinstance(target.get("name"), str):
            return json.dumps(
                {k: target[k] for k in ("type", "name") if k in target}, sort_keys=True
            )
    return TARGET_WITHHELD


def write_correction_handoff(
    outcome: BatchOutcome,
    raised: list[CorrectionRecordResult],
    *,
    raw_store: storage.StorageFacade,
    knowledge_store: storage.StorageFacade,
    raw_location: str | None = None,
) -> Path:
    """§8.1: for a batch with at least one raised record, write ONE `.md`
    file in the same `raw/<source>/` directory stating each raised record as
    a plain claim, carrying its ``note`` and the reason it was raised, and —
    critically — its ORIGINAL ``source`` in ``field_sources``
    (provenance-preserving: the handoff is a transport step, never a new
    assertion under the handoff's own name).

    Two changes from the pre-athenaeum#1419 behaviour, both required together to
    close the leak described in that issue (redacting alone still let an
    unbounded "this failed" bullet accumulate per §12; exempting alone
    depends on a fail-open manifest for a privacy property that should not
    be allowed to fail open):

    - **Redaction (AC1, AC2).** A record raised for
      :data:`ALLOWLIST_REJECTION_REASON` never has its ``value`` in the note.
      The allowlist exists specifically to keep some attributes' values off
      the wiki (`docs/design/field-corrections.md` §6.3); a note that quotes
      the rejected value verbatim and then itself becomes raw intake defeats
      that guarantee through the escalation path instead of the front door.
      The audit ledger does not hold the value either: it goes to the vault
      or nowhere (:func:`store_withheld_corrections`), and the note says
      which, naming the record by ``<batch_id>#<ordinal>``. The target is
      shown only as an entity uid or a ``name``; a handle (an email address,
      say) is withheld.
    - **Compiled-exempt (AC1, AC3).** This file is marked compiled-exempt
      (:func:`athenaeum.compiled_exempt.mark_exempt`) the moment it is
      written, for every handoff note regardless of reason. A handoff note
      is machinery output describing a failure, never a claim about the
      entity (`docs/design/field-corrections.md` §12: "event streams do not
      belong in the entity record") — so, unlike the pre-athenaeum#1419 design,
      discovery must never offer it to the reasoning tiers at all. This is
      what actually bounds the "N failed batches -> N accumulating bullets
      on the entity page" shape (`wiki/34320a40-apollo.md`'s 26 bullets):
      redaction alone would still add one non-PII bullet per rejected batch,
      forever.

    Idempotency (keyed on batch_id + the record ordinals) is the CALLER's
    responsibility via the audit ledger (§5.3) — this function always
    writes; callers check the ledger before calling it.
    """
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    uuid8 = uuid.uuid4().hex[:8]
    raw_dir = raw_store.directory("raw", location=raw_location)
    out_path = raw_dir / outcome.source / f"{timestamp}-{uuid8}.md"

    lines = [
        f"Field corrections raised from batch `{outcome.batch_id}` "
        f"(submitter: `{outcome.submitter}`) that could not be applied at "
        "tier 0 and need reasoning:",
        "",
    ]
    field_sources: dict[str, Any] = {}
    for r in raised:
        target_desc = _handoff_target_desc(r)
        ref = correction_ref(outcome.batch_id, r.ordinal)
        if r.reason == ALLOWLIST_REJECTION_REASON:
            rendered_value = (
                WITHHELD_NOTE_VAULT.format(ref=ref)
                if r.withheld_stored == WITHHELD_VAULT
                else WITHHELD_NOTE_NOWHERE
            )
        else:
            rendered_value = repr(r.value)
        claim = (
            f"- ref={ref} target={target_desc} "
            f"field={r.field!r} op={r.op!r} value={rendered_value} — "
            f"reason: {r.reason}"
        )
        if r.note:
            claim += f" (note: {r.note})"
        lines.append(claim)
        if r.field and r.source is not None:
            field_sources[str(r.field)] = r.source

    body = "\n".join(lines) + "\n"
    meta_lines = ["---", f"handoff_batch_id: {outcome.batch_id}", "field_sources:"]
    for k, v in field_sources.items():
        meta_lines.append(f"  {k}: {v!r}")
    meta_lines.append("---")
    content = "\n".join(meta_lines) + "\n\n" + body
    dir_view(raw_dir).files.put(f"{outcome.source}/{out_path.name}", content.encode("utf-8"))
    # Issue athenaeum#1419 (AC1/AC3): never offer this file to the reasoning
    # tiers. See the docstring above for why this must be unconditional
    # (every handoff note, not just allowlist-redacted ones) — mirrors the
    # `retain` disposition's own idiom (docs/design/shape-rules.md §5): not
    # deleted, not compiled, permanently exempt.
    mark_exempt(knowledge_store, [f"{outcome.source}/{out_path.name}"])
    return out_path


# ---------------------------------------------------------------------------
# §5.3 audit ledger
# ---------------------------------------------------------------------------

CORRECTIONS_LEDGER_FILENAME = "_corrections_applied.jsonl"


def default_corrections_ledger_path(
    store: storage.StorageFacade, *, location: str | None = None
) -> Path:
    """The batch ledger's path in *store*'s wiki (its surface *location* when given)."""
    return store.directory("wiki", location=location) / CORRECTIONS_LEDGER_FILENAME


def _append_jsonl_line(path: Path, line: str) -> None:
    """Append one line to *path* durably (``O_APPEND`` + fsync), via
    :func:`athenaeum.storage.append_file` — the single shared implementation
    issue athenaeum#980 (S5) collapsed this module's copy onto (design note
    §2.4 / §6.2)."""
    append_file(path, line.encode("utf-8"), whole_lines=True)


def build_ledger_record(outcome: BatchOutcome) -> dict[str, Any]:
    """Build one `_corrections_applied.jsonl` line (§5.3).

    Records ``records_total`` and asserts (raises ``AssertionError`` —
    caller's job to fail the run loudly, per §5.3: "failing loudly on a
    mismatch") that the dispositions counted actually sum to it. Also
    records per-record references for everything that was NOT
    ``applied``/``noop``.

    A record is referred to by its ordinal in the batch, never by
    ``correction_id`` (see :func:`correction_ref`). The line never carries a
    rejected value.
    """
    counts: dict[str, int] = {}
    non_trivial_refs: list[int] = []
    raised_tier_refs: list[int] = []
    withheld: list[dict[str, Any]] = []
    for position, r in enumerate(outcome.results):
        counts[r.disposition] = counts.get(r.disposition, 0) + 1
        ref = r.ordinal if r.ordinal is not None else position
        if r.disposition not in ("applied", "noop", "discarded"):
            non_trivial_refs.append(ref)
        if r.disposition == "raised-tier":
            raised_tier_refs.append(ref)
            if r.reason == ALLOWLIST_REJECTION_REASON:
                # The value is NOT recorded here: only that one was
                # withheld, and whether a vault holds it.
                withheld.append(
                    {
                        "ref": ref,
                        "stored": (
                            WITHHELD_VAULT
                            if r.withheld_stored == WITHHELD_VAULT
                            else WITHHELD_NOWHERE
                        ),
                    }
                )
    total_counted = sum(counts.values())
    if total_counted != outcome.records_total:
        raise AssertionError(
            f"corrections ledger denominator mismatch for batch "
            f"{outcome.batch_id!r}: records_total={outcome.records_total} but "
            f"dispositions summed to {total_counted} — a record was seen but "
            f"never dispositioned (§5.3)"
        )
    return {
        "batch_id": outcome.batch_id,
        "submitter": outcome.submitter,
        "source": outcome.source,
        "recorded_at": datetime.now().isoformat(timespec="seconds"),
        "records_total": outcome.records_total,
        "dispositions": counts,
        "non_trivial_refs": non_trivial_refs,
        # §8.1 idempotency key: which raised-tier records (by ordinal in the
        # batch) from THIS pass got (or will get, once the caller writes it)
        # a handoff file. A later pass over the same batch_id (carried over
        # for an unrelated reason, e.g. the §10.2 escalation cap) scans prior
        # lines for this batch_id and skips re-emitting a handoff for
        # ordinals already listed here.
        "raised_tier_refs": raised_tier_refs,
        # One ``{ref, stored}`` per raised-tier record whose value the
        # handoff note withheld; ``stored`` is ``vault`` or ``nowhere``.
        # Never a value. Empty list (not omitted) when none, so a reader can
        # rely on the key's presence.
        "withheld": withheld,
    }


#: Section of the target entity's vault record that holds a withheld correction
#: value, keyed by ``correction_id``.
WITHHELD_CORRECTIONS_SECTION = "withheld_corrections"

WITHHELD_VAULT = "vault"
WITHHELD_NOWHERE = "nowhere"


def _withheld_target_uid(
    target: Any,
    *,
    index: EntityIndex,
    registry_entities: dict[str, Any],
    store: StorageFacade | None = None,
    config: dict[str, Any] | None,
) -> str | None:
    """The uid of the ONE existing entity *target* names, else ``None``. Read-only.

    A ``uid`` target is handed to the placement helper as it is (it resolves a
    vault-only page too); every other shape goes through :func:`resolve_target`.
    A folded page is followed to its survivor (athenaeum#4196). A superseded or
    retired page, or a fold that cannot be followed, keeps the uid named.
    """
    if not isinstance(target, dict) or not target:
        return None
    uid = target.get("uid")
    if uid is not None:
        if not isinstance(uid, str) or not uid.strip():
            return None
        named = index.get_by_uid(uid.strip())
        if named is None:
            return uid.strip()
        landed = _follow_dead_page(named, index=index, dry_run_pages=None)
        if landed.followed is None:
            return uid.strip()
    try:
        path = resolve_target(
            target,
            index=index,
            registry_entities=registry_entities,
            store=store,
            config=config,
        )
        if path is None:
            # A dead page that was not followed still has a uid to keep it under.
            path = _resolve_live_page(
                target,
                index=index,
                registry_entities=registry_entities,
                store=store,
                config=config,
            ).named
        if path is None:
            return None
        meta, _ = parse_frontmatter(_read_text(path))
    except (*_READ_ERRORS, ValueError):
        return None
    found = str(meta.get("uid") or "").strip()
    return found or None


def _withheld_redirect(
    target: Any,
    *,
    index: EntityIndex,
    registry_entities: dict[str, Any],
    store: StorageFacade | None = None,
    config: dict[str, Any] | None,
) -> dict[str, str] | None:
    """The folded page a withheld value was moved off, or ``None`` if it was not."""
    try:
        found = _resolve_live_page(
            target,
            index=index,
            registry_entities=registry_entities,
            store=store,
            config=config,
        )
        if found.followed is None or found.named is None:
            return None
        meta, _ = parse_frontmatter(_read_text(found.named))
    except (*_READ_ERRORS, ValueError):
        return None
    return {"uid": str(meta.get("uid") or ""), "page": found.named.name}


def store_withheld_corrections(
    outcome: BatchOutcome,
    *,
    store: StorageFacade,
    config: dict[str, Any] | None,
    index: EntityIndex,
    registry_entities: dict[str, Any],
) -> dict[str, str]:
    """Keep each value withheld by an allowlist rejection in a vault, or nowhere.

    For every result raised for :data:`ALLOWLIST_REJECTION_REASON`, the home is
    ``pii.record_placement(target, field=<field>, sensitive=True)``. On ``vault``
    the value is written with ``pii.write_record_section`` to the section
    ``withheld_corrections`` under ``correction_id``, with the field, op,
    reason and batch reference. Any other placement (``nowhere``,
    ``unplaceable``), or a refused write, stores nothing: there is no fallback.

    The target is resolved read-only here because the allowlist check runs
    before target resolution in :func:`process_correction_record`; the raised
    disposition and reason are untouched. Never creates an entity or changes a
    page; idempotent per ``correction_id``. Returns ``{correction_id: "vault" |
    "nowhere"}``. No log line carries a value.
    """
    from athenaeum import pii

    placed: dict[str, str] = {}
    for r in outcome.results:
        if r.disposition != "raised-tier" or r.reason != ALLOWLIST_REJECTION_REASON:
            continue
        if r.withheld_stored:
            placed[r.correction_id] = r.withheld_stored
            continue
        uid = _withheld_target_uid(
            r.target,
            index=index,
            registry_entities=registry_entities,
            store=store,
            config=config,
        )
        kind = WITHHELD_NOWHERE
        redirect = _withheld_redirect(
            r.target,
            index=index,
            registry_entities=registry_entities,
            store=store,
            config=config,
        )
        if uid is not None and not r.entity_uid:
            r.entity_uid = uid
        if uid is not None:
            try:
                placement = pii.record_placement(
                    store,
                    config,
                    uid,
                    field=r.field,
                    sensitive=True,
                    reader=store.content_reader(),
                )
            except UndeclaredVaultDataError:
                # A sensitive read refuses while vault data is undeclared, so
                # no declared home exists; store nowhere.
                placement = pii.RecordPlacement("nowhere", (), "undeclared-vault-data")
            if placement.kind == "vault" and placement.targets:
                try:
                    pii.write_record_section(
                        store,
                        config,
                        uid,
                        WITHHELD_CORRECTIONS_SECTION,
                        r.correction_id,
                        {
                            "field": r.field,
                            "op": r.op,
                            "value": r.value,
                            "reason": r.reason,
                            "batch_id": outcome.batch_id,
                            "ref": correction_ref(outcome.batch_id, r.ordinal),
                            **({"redirected_from": redirect} if redirect else {}),
                        },
                        targets=placement.targets,
                        reader=store.content_reader(),
                    )
                    kind = WITHHELD_VAULT
                except Exception as exc:  # noqa: BLE001 — a refused write stores nothing
                    log.warning(
                        "withheld correction not stored: correction_id=%s error=%s",
                        r.correction_id,
                        type(exc).__name__,
                    )
        r.withheld_stored = kind
        placed[r.correction_id] = kind
    return placed


def append_corrections_ledger(
    store: storage.StorageFacade,
    outcome: BatchOutcome,
    *,
    knowledge_store: storage.StorageFacade | None = None,
    config: dict[str, Any] | None = None,
    index: EntityIndex | None = None,
    registry_entities: dict[str, Any] | None = None,
    location: str | None = None,
) -> None:
    """Append the batch's ledger line, placing any withheld value first.

    When the context arguments are omitted, nothing is stored anywhere and the
    line records each withheld value as ``nowhere``."""
    if knowledge_store is not None and index is not None and registry_entities is not None:
        store_withheld_corrections(
            outcome,
            store=knowledge_store,
            config=config,
            index=index,
            registry_entities=registry_entities,
        )
    record = build_ledger_record(outcome)
    path = default_corrections_ledger_path(store, location=location)
    _append_jsonl_line(path, json.dumps(record, sort_keys=True) + "\n")


def previously_handed_off_refs(
    store: storage.StorageFacade,
    batch_id: str,
    results: Iterable[CorrectionRecordResult] = (),
    *,
    location: str | None = None,
) -> set[int]:
    """§8.1 idempotency: ordinals from *batch_id* that already got a handoff
    file written on an earlier pass, recovered from prior
    ``_corrections_applied.jsonl`` lines for this batch (their
    ``raised_tier_refs``).

    A line written by an earlier version lists ``raised_tier_correction_ids``
    instead. Those ids are mapped to ordinals in memory from *results* (the
    batch file's records as processed this pass); nothing is written back.

    A batch can be carried over (§5.4) for a reason unrelated to its
    raised-tier records — e.g. the §10.2 escalation rate cap holding an
    ``escalated`` record open — in which case the SAME raised-tier records
    are recomputed on the next pass. Without this check the caller would
    call :func:`write_correction_handoff` again for records it already handed
    off, writing a duplicate `.md` file every carried-over run.
    """
    refs: set[int] = set()
    try:
        data = dir_view(store.directory("wiki", location=location)).files.read(
            CORRECTIONS_LEDGER_FILENAME
        )
    except _READ_ERRORS:
        return refs
    if data is None:
        return refs
    by_id: dict[str, list[int]] = {}
    for r in results:
        if r.ordinal is not None:
            by_id.setdefault(r.correction_id, []).append(r.ordinal)
    for line in _universal_lines(data.decode("utf-8")):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict) or rec.get("batch_id") != batch_id:
            continue
        refs.update(n for n in (rec.get("raised_tier_refs") or []) if isinstance(n, int))
        for old_id in rec.get("raised_tier_correction_ids") or []:
            refs.update(by_id.get(old_id, ()))
    return refs


# ---------------------------------------------------------------------------
# §8.2 parked corrections -- email-handle-no-match retry window (athenaeum#1988)
# ---------------------------------------------------------------------------

#: Beside the batch ledger (:data:`CORRECTIONS_LEDGER_FILENAME`), same
#: directory discipline. A JSON object keyed by ``correction_id``
#: (mirroring ``stuck_ledger.py``'s mutable-ledger shape, not an
#: append-only JSONL -- entries here are added, aged, and removed, never
#: merely appended) so idempotent re-parking (AC4) is a dict-membership
#: check, not a scan. Carries no contacts-surface data -- just the handle
#: already present in the raw batch (AC6) plus the record's own fields.
PARKED_CORRECTIONS_FILENAME = "_corrections_parked.json"



def load_parked_corrections(
    store: storage.StorageFacade, *, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """Load the parked-corrections store. Missing/corrupt -> empty, the same
    fail-open discipline as :func:`athenaeum.stuck_ledger.load_stuck_ledger`
    -- a parse error must never wedge a run; at worst a parked correction is
    re-parked (not lost) the next time its batch is (re)submitted."""
    try:
        data = dir_view(store.directory("wiki", location=location)).files.read(
            PARKED_CORRECTIONS_FILENAME
        )
        if data is None:
            return {}
        raw = json.loads(data.decode("utf-8"))
    except (*_READ_ERRORS, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}



def _update_parked_corrections(
    store: storage.StorageFacade,
    edit: Callable[[dict[str, dict[str, Any]]], None],
    *,
    skip_if_unchanged: bool = False,
    location: str | None = None,
) -> None:
    """Apply *edit* to the parked-corrections store and write it back only while the
    file is still the version that was read. A store that changed meanwhile is read
    again and *edit* applied to what is there now (5 attempts); the edit must be a
    change to rows, not a copy of the store. An empty result removes the file.
    :class:`~athenaeum.storage.ConflictError` when the store never settles."""
    files = dir_view(store.directory("wiki", location=location)).files
    for _ in range(_REPLAN_ATTEMPTS):
        head = files.meta(PARKED_CORRECTIONS_FILENAME)
        version = head.version if head is not None else None
        try:
            data = files.read(PARKED_CORRECTIONS_FILENAME) if head is not None else None
            raw = json.loads(data.decode("utf-8")) if data is not None else {}
        except (*_READ_ERRORS, ValueError):
            raw = {}
        parked: dict[str, dict[str, Any]] = raw if isinstance(raw, dict) else {}
        before = json.dumps(parked, sort_keys=True) if skip_if_unchanged else ""
        edit(parked)
        if skip_if_unchanged and json.dumps(parked, sort_keys=True) == before:
            return
        try:
            if not parked:
                if version is not None:
                    files.delete(PARKED_CORRECTIONS_FILENAME, expect=version)
            else:
                files.put(
                    PARKED_CORRECTIONS_FILENAME,
                    (json.dumps(parked, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                    expect=version,
                )
        except ConflictError:
            continue
        return
    raise ConflictError("the parked-corrections store kept changing; nothing more was written")


def _park_new_results(
    store: storage.StorageFacade,
    parked_results: list[CorrectionRecordResult],
    *,
    envelope: dict[str, Any],
    outcome: BatchOutcome,
    today: date,
    location: str | None = None,
) -> None:
    """§8.2 AC1/AC4: add each newly-parked record to the store, keyed on
    ``correction_id`` so a batch re-submitting the SAME correction while it
    is already parked (AC4) does not create a second row -- an existing
    row's ``first_seen``/``attempts`` are left untouched."""
    if not parked_results:
        return
    def _add(store: dict[str, dict[str, Any]]) -> None:
        _add_parked_rows(store, parked_results, envelope=envelope, outcome=outcome, today=today)

    _update_parked_corrections(store, _add, skip_if_unchanged=True, location=location)


def _add_parked_rows(
    store: dict[str, dict[str, Any]],
    parked_results: list[CorrectionRecordResult],
    *,
    envelope: dict[str, Any],
    outcome: BatchOutcome,
    today: date,
) -> None:
    for r in parked_results:
        if r.correction_id in store:
            continue
        store[r.correction_id] = {
            "correction_id": r.correction_id,
            "target": r.target,
            "op": r.op,
            "field": r.field,
            "value": r.value,
            "source": r.source,
            "observed_at": r.observed_at,
            "note": r.note,
            "schema_version": envelope.get("schema_version"),
            "submitter": outcome.submitter,
            "batch_id": outcome.batch_id,
            "ordinal": r.ordinal,
            "source_dir": outcome.source,
            "first_seen": today.isoformat(),
            "attempts": 0,
        }


def _row_as_raw_record(row: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct a self-contained correction record from a parked row --
    every field the row carries is already fully hoisted (§3.2), so the
    synthetic envelope's ``defaults`` is deliberately empty and
    :func:`hoist_record` is a no-op on replay."""
    raw_record: dict[str, Any] = {
        "record": "correction",
        "target": row.get("target"),
        "op": row.get("op"),
        "field": row.get("field"),
        "value": row.get("value"),
        "source": row.get("source"),
        "observed_at": row.get("observed_at"),
    }
    if row.get("note"):
        raw_record["note"] = row["note"]
    return raw_record


def _row_envelope(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "record": "batch",
        "schema_version": row.get("schema_version", 1),
        "submitter": row.get("submitter"),
        "batch_id": row.get("batch_id", ""),
        "defaults": {},
    }


def _row_outcome(
    row: dict[str, Any], envelope: dict[str, Any], result: CorrectionRecordResult
) -> BatchOutcome:
    """A single-record synthetic :class:`BatchOutcome` so the retry path can
    reuse :func:`write_correction_handoff` and
    :func:`append_corrections_ledger` byte-for-byte instead of a parallel
    implementation."""
    source_dir = str(row.get("source_dir") or "unknown")
    return BatchOutcome(
        path=Path(source_dir) / PARKED_CORRECTIONS_FILENAME,
        source=source_dir,
        envelope=envelope,
        records_total=1,
        results=[result],
    )


def _note_with_attempts(note: str, *, first_seen: str, attempts: int) -> str:
    suffix = f"(parked since {first_seen}, {attempts} attempt(s))"
    return f"{note} {suffix}".strip() if note else suffix


def retry_parked_corrections(
    *,
    raw_store: storage.StorageFacade,
    wiki_store: storage.StorageFacade,
    knowledge_store: storage.StorageFacade,
    raw_location: str | None = None,
    wiki_location: str | None = None,
    index: EntityIndex,
    config: dict[str, Any] | None,
    registry_entities: dict[str, Any],
    dry_run_pages: DryRunPageOverlay | None,
    escalate_one: Callable[[CorrectionRecordResult, BatchOutcome], bool],
    retry_days: int,
    today: date,
    max_records_per_run: int,
    applied_so_far: int,
    deadline_check: Callable[[], bool] | None = None,
    only_ids: set[str] | None = None,
    surface_indexes: SurfaceRecordIndexes | None = None,
    trust_run: TrustPolicyRun | None = None,
) -> tuple[dict[str, int], int]:
    """§8.2: re-resolve every parked record AFTER this run's ordinary batch
    loop. Returns ``(disposition_counts, newly_applied)`` for the caller to
    fold into its own run summary / ``max_records_per_run`` accounting.

    Resolution outcomes:

    - ``applied`` / ``noop`` / ``routed-elsewhere`` / ``deferred-lower-
      precedence`` / ``recorded-as-prose``: the row is resolved -- the
      correction is DONE and the row is removed. AC2's "original
      provenance" holds because the row carries the original ``source`` /
      ``observed_at`` verbatim and :func:`process_correction_record` runs
      again on exactly that payload -- the SAME tier-0 applier a fresh
      batch would hit, not a bespoke apply path.
    - ``raised-tier``: the handle now resolves to something OTHER than a
      clean match (ambiguous, orphan-uid, ...) -- handed off immediately,
      same as an ordinary first-pass raise, and the row is removed.
    - ``parked`` (still ``email-handle-no-match``): younger than
      ``retry_days`` -> ``attempts`` increments and the row stays;
      ``retry_days`` or older -> handed off (AC3, with ``attempts`` and
      ``first_seen`` in the note) and the row is removed.
    - ``escalated`` / ``held-schema-proposal``: routed through
      ``escalate_one`` exactly like a fresh batch; the row is removed only
      once the caller confirms the question was actually RECORDED (mirrors
      §5.4's ``escalations_recorded`` distinction) -- a rate-cap miss
      leaves the row parked for the next run rather than dropping it.

    ``surface_indexes`` (athenaeum#3995): the run's shared surface indexes, so a
    retry re-resolves its handle without a scan of the surface per row.
    """
    counts: dict[str, int] = {}
    parked_rows = load_parked_corrections(wiki_store, location=wiki_location)
    if not parked_rows:
        return counts, 0

    # Issue athenaeum#2210: one attribution context for the whole retry pass,
    # built only once there is actually something parked to retry.
    from athenaeum import pii_attribution

    knowledge = knowledge_store
    attribution_context = pii_attribution.build_attribution_context(
        knowledge, config, entity_index=index
    )

    # What this pass did to the store, as changes to rows: the write re-applies them to
    # the store as it is then, so a row another writer parked meanwhile survives.
    removed: set[str] = set()
    attempts_after: dict[str, int] = {}
    applied_delta = 0
    for correction_id, row in list(parked_rows.items()):
        if only_ids is not None and correction_id not in only_ids:
            continue
        if deadline_check is not None and deadline_check():
            break
        if applied_so_far + applied_delta >= max_records_per_run:
            break

        raw_record = _row_as_raw_record(row)
        envelope = _row_envelope(row)
        result = process_correction_record(
            raw_record,
            envelope,
            index=index,
            store=knowledge,
            registry_entities=registry_entities,
            config=config,
            dry_run=False,
            dry_run_pages=dry_run_pages,
            attribution_context=attribution_context,
            surface_indexes=surface_indexes,
            trust_run=trust_run,
        )
        # The parked row keeps the record's ORIGINAL ordinal in its batch, so
        # the ledger line and the note refer to it as the batch pass did. A row
        # parked before the ordinal was stored gets -1, which never collides
        # with a real ordinal (so it can never suppress a handoff).
        row_ordinal = row.get("ordinal")
        result.ordinal = row_ordinal if isinstance(row_ordinal, int) else -1

        if result.disposition == "parked":
            first_seen = str(row.get("first_seen") or today.isoformat())
            try:
                age_days = (today - date.fromisoformat(first_seen)).days
            except ValueError:
                age_days = retry_days  # malformed first_seen -> fail safe to handoff
            attempts = int(row.get("attempts", 0)) + 1
            if age_days >= retry_days:
                result.note = _note_with_attempts(
                    result.note, first_seen=first_seen, attempts=attempts
                )
                # athenaeum#1988 bot finding (Sentry, PR#1989): the handed-off
                # record's disposition must flip to "raised-tier" BEFORE it
                # reaches the ledger -- `build_ledger_record` only adds a
                # ordinal to `raised_tier_refs` when
                # `r.disposition == "raised-tier"`, and
                # `previously_handed_off_refs` keys its §8.1
                # idempotency check on exactly that list. Leaving the
                # disposition as "parked" here made this expiry handoff
                # invisible to that dedup, so a crash between this handoff
                # write and the end-of-loop `_update_parked_corrections` (the
                # row's deletion is batched, not persisted per-record) would
                # re-emit a second, differently-named handoff file for the
                # same correction on the next run.
                result.disposition = "raised-tier"
                outcome = _row_outcome(row, envelope, result)
                store_withheld_corrections(
                    outcome,
                    store=knowledge,
                    config=config,
                    index=index,
                    registry_entities=registry_entities,
                )
                write_correction_handoff(
                    outcome,
                    [result],
                    raw_store=raw_store,
                    knowledge_store=knowledge_store,
                    raw_location=raw_location,
                )
                append_corrections_ledger(wiki_store, outcome, location=wiki_location)
                counts["raised-tier"] = counts.get("raised-tier", 0) + 1
                removed.add(correction_id)
            else:
                attempts_after[correction_id] = attempts
                counts["parked"] = counts.get("parked", 0) + 1
            continue

        if result.disposition in ("escalated", "held-schema-proposal"):
            outcome = _row_outcome(row, envelope, result)
            if escalate_one(result, outcome):
                append_corrections_ledger(wiki_store, outcome, location=wiki_location)
                counts[result.disposition] = counts.get(result.disposition, 0) + 1
                removed.add(correction_id)
            # Rate-cap miss: leave the row parked untouched for next run.
            continue

        outcome = _row_outcome(row, envelope, result)
        if result.disposition == "raised-tier":
            store_withheld_corrections(
                outcome,
                store=knowledge,
                config=config,
                index=index,
                registry_entities=registry_entities,
            )
            write_correction_handoff(
                outcome,
                [result],
                raw_store=raw_store,
                knowledge_store=knowledge_store,
                raw_location=raw_location,
            )
        append_corrections_ledger(wiki_store, outcome, location=wiki_location)
        counts[result.disposition] = counts.get(result.disposition, 0) + 1
        if result.disposition in ("applied", "routed-elsewhere"):
            applied_delta += 1
        removed.add(correction_id)

    if removed or attempts_after:

        def _apply_delta(current: dict[str, dict[str, Any]]) -> None:
            for done in removed:
                current.pop(done, None)
            for kept, attempts in attempts_after.items():
                if kept in current:
                    current[kept]["attempts"] = attempts

        _update_parked_corrections(wiki_store, _apply_delta, location=wiki_location)
    return counts, applied_delta


# ---------------------------------------------------------------------------
# §5.4 batch retirement
# ---------------------------------------------------------------------------


def _adopt_held_batch(
    knowledge_store: StorageFacade,
    rel: str,
    config: dict[str, Any] | None,
) -> bool:
    """Adopt (screen) the raw batch *rel* through the storage facade when the raw hold
    keeps it out of history; ``True`` when nothing is held or the batch is now adopted,
    ``False`` when screening refused or left it held. The hold is never bypassed, and a
    batch that cannot be screened without being processed stays held (it is never marked
    processed here). The hold is read from the run's *config*, not from disk."""
    from athenaeum import raw_screening

    if not rel.startswith("raw/") or not (
        raw_screening.hold_active(config)
        or has_raw_hold(knowledge_store.directory())
    ):
        return True
    name = rel[len("raw/") :]
    try:
        raw = knowledge_store.raw
        if name not in raw.unadopted():
            return True
        raw.adopt(name)
        return name not in raw.unadopted()
    except (OSError, local.LocalRefusal, BackendKeyError, PermissionError) as exc:
        log.warning("corrections: adopting held batch %s failed (%s)", rel, type(exc).__name__)
        return False


def retire_batch(
    knowledge_store: StorageFacade,
    batch_path: Path,
    *,
    store: Store | None = None,
    cache_dir: Path | None = None,
) -> bool:
    """§5.4 batch retirement with no run config: see :func:`_retire_batch`. The
    signature takes no run config, so the run's config travels through the private
    helper, which :func:`run_correction_phase` calls directly."""
    return _retire_batch(
        knowledge_store,
        batch_path,
        store=store,
        config=None,
        cache_dir=cache_dir,
    )


def _put_batch_undo_copy(
    knowledge_store: StorageFacade,
    batch_path: Path,
    store: Store,
    config: dict[str, Any] | None,
    cache_dir: Path | None,
) -> None:
    """Copy *batch_path* into the shared undo area before it is removed (athenaeum#3618).

    The same on every storage medium, and for a batch the raw hold keeps out of history
    too: the copy is read through the facade and written under the cache directory, never
    into the store. Raises when the copy cannot be written."""
    if isinstance(store, StorageFacade):
        facade = store
    else:
        facade = knowledge_store
    put_undo_for_path(facade, batch_path, cache_dir=cache_dir, refuse_outside=True)


# One undo copy per object this operation replaces: the explicit copy filed below is
# the operation's copy, so the storage layer does not file a second (athenaeum#3790).
@undo_operation()
def _retire_batch(
    knowledge_store: StorageFacade,
    batch_path: Path,
    *,
    store: Store | None = None,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
) -> bool:
    """§5.4: once every record in a batch is terminal, retire it.

    The batch is first copied into the shared undo area (:func:`athenaeum.storage.put_undo`,
    athenaeum#3618) and only then removed, on every storage medium: recovery is within
    the undo window, or through the storage medium after it. If the copy cannot be
    written the batch stays in place and this returns ``False``. Nothing here refuses
    because the store has no history.

    On a versioned store the removal is still the two-commit pattern of
    ``adapter-contract.md`` §4.5 / ``retire.py`` (a provenance-snapshot commit, then
    ``git rm``): the medium's own backup, no longer the gate. A batch the raw hold keeps
    out of history (athenaeum#3178) that screening cannot adopt is never committed: it
    is removed after its undo copy. A ``git`` step that fails falls back to the plain
    removal, the undo copy being in place.

    *store* is injectable for tests. Defaults to the store opened over *knowledge_store*'s root.
    *cache_dir* holds the undo area; defaults to the configured cache directory.
    Returns ``True`` on success.
    """
    if not _exists(batch_path):
        return True
    kpath = knowledge_store.directory()
    if store is None:
        store = open_history_store(config if config is not None else load_config(kpath), kpath)
    knowledge = knowledge_store
    try:
        _put_batch_undo_copy(knowledge, batch_path, store, config, cache_dir)
    except Exception as exc:  # noqa: BLE001 - fail closed: no undo copy, no removal
        log.warning(
            "corrections: could not write the undo copy of batch %s (%s: %s) — "
            "leaving it in place (not retired)",
            batch_path,
            type(exc).__name__,
            exc,
        )
        return False
    if store.capabilities.versioned and not store.capabilities.declares_no_history:
        try:
            rel = str(
                local.probe(batch_path).resolved.relative_to(local.probe(kpath).resolved)
            )
        except ValueError:
            rel = str(batch_path)
        repo = repository(kpath)
        if repo is not None and _adopt_held_batch(knowledge, rel, config):
            try:
                repo.commit_paths(
                    [batch_path], f"librarian: field-correction batch provenance snapshot ({rel})"
                )
                repo.remove_paths(
                    [batch_path], f"librarian: field-correction batch retired ({rel})"
                )
                return True
            except HistoryError as exc:
                log.warning(
                    "corrections: git rm failed for %s (%s) — removing it with its undo copy "
                    "in place",
                    batch_path,
                    exc,
                )
        elif repo is not None:
            log.info(
                "corrections: batch %s is held by the raw screen and could not be adopted — "
                "removing it with its undo copy, never committing it",
                batch_path,
            )
    try:
        remove_file(batch_path)
    except OSError as exc:
        log.warning("corrections: could not remove batch %s: %s", batch_path, exc)
        return False
    return True


# ---------------------------------------------------------------------------
# §8/§10.2 escalation dedup helper
# ---------------------------------------------------------------------------

_CORRECTION_ID_MARKER = "Correction ID:"


def render_correction_id_marker(correction_id: str) -> str:
    """Embed a correction_id inside an escalation description in a shape
    :func:`open_correction_ids` can recover — deliberately NOT a
    ``**Key**:``-style tag (those are reserved by ``answers._parse_block``
    for ``Conflict type``/``Description``/``Also affects``/``Fingerprint``;
    inventing a new one risks the parser mis-classifying it)."""
    return f"{_CORRECTION_ID_MARKER} {correction_id}"


def open_correction_ids(pending_questions: Iterable[Any]) -> set[str]:
    """§8/§10.2: correction_ids already escalated and still OPEN (unanswered)
    among ``pending_questions``, so a carried-over batch (or a later run)
    cannot double-file the same question.

    Issue athenaeum#1850: takes already-parsed
    :class:`athenaeum.answers.PendingQuestion`-shaped objects (each exposing
    ``.answered``/``.description``) rather than a ``pending_path`` it parses
    itself. This module must not import :mod:`athenaeum.answers` at module
    OR function scope — :func:`athenaeum.answers._apply_field_correction`
    now imports THIS module (deferred, per the ratified-apply wiring), and
    the reverse edge this function used to carry would reopen the very
    {answers, corrections} import cycle athenaeum#545/#640 dissolved
    (`tests/test_import_graph_acyclic.py` tracks function-local edges too,
    so a deferred import here would have been caught exactly the same way).
    The caller (`librarian._run_correction_phase`) parses
    ``_pending_questions.md`` itself and passes the result in.
    """
    ids: set[str] = set()
    for pq in pending_questions:
        if pq.answered:
            continue
        for line in pq.description.splitlines():
            stripped = line.strip()
            if stripped.startswith(_CORRECTION_ID_MARKER):
                ids.add(stripped.removeprefix(_CORRECTION_ID_MARKER).strip())
    return ids


# ---------------------------------------------------------------------------
# Issue athenaeum#1850 — parsing an escalated block back into a correction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EscalatedCorrection:
    """A field-correction escalation block's description, decoded back into
    the fields ``_run_correction_phase._escalate_one`` rendered it from.

    ``source_text`` is the escalation's original ``Source:`` line, kept
    verbatim as PROVENANCE TEXT ONLY (for the archive stamp) — the ratified
    apply never reuses it as the write's actual ``source``; see
    :func:`athenaeum.answers._apply_field_correction`, which mints its own
    ``user:pending-question:<id>`` source instead. ``schema_version`` is
    the :data:`KNOWN_SCHEMA_VERSIONS` member that reproduced the block's own
    ``Correction ID:`` — passed back to :func:`process_correction_record`'s
    ``envelope`` so its OWN recomputed correction_id agrees with the one
    this parse just verified.
    """

    target: dict[str, Any]
    op: str
    field: str
    value: Any
    source_text: str
    correction_id: str
    schema_version: int
    #: For a block that holds a reference in place of the value (athenaeum#3180):
    #: the reference. ``value`` is then ``None`` until
    #: :func:`resolve_pending_value` fetches it.
    value_ref: str | None = None


def parse_escalated_correction(description: str) -> "EscalatedCorrection | str":
    """Decode a field-correction escalation block's description.

    Reads the line-anchored ``Target:``/``Field:``/``Op:``/``Value:``/
    ``Source:``/``Correction ID:`` prefixes `_escalate_one` renders (see its
    ``description_lines`` list) — the same lines :func:`open_correction_ids`
    already reads ``Correction ID:`` from. ``Target:`` decodes with
    ``json.loads`` (mirrors the renderer's ``json.dumps(..., sort_keys=True)``);
    ``Value:`` decodes with ``ast.literal_eval`` (mirrors the renderer's
    ``!r`` / ``repr()``) — never ``json.loads``, which would reject a value
    JSON cannot represent unchanged (e.g. a tuple) even though ``repr``
    round-trips it.

    Returns the parsed :class:`EscalatedCorrection`, or a short
    human-readable failure reason (``str``) when the block cannot be
    trusted to be the correction it claims to be — a missing line, an
    unparseable ``Value:``, or (the integrity check over the whole parse)
    no :data:`KNOWN_SCHEMA_VERSIONS` member whose recomputed
    :func:`compute_correction_id` matches the block's own ``Correction
    ID:``. The caller (:func:`athenaeum.answers._apply_field_correction`)
    treats a ``str`` return as "hold — cannot act on this", never as a
    reason to guess.
    """
    lines = description.splitlines()

    def _line(prefix: str) -> str | None:
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(prefix):
                return stripped[len(prefix) :].strip()
        return None

    target_text = _line("Target:")
    field_text = _line("Field:")
    op_text = _line("Op:")
    value_text = _line("Value:")
    cid_text = _line(_CORRECTION_ID_MARKER)

    missing = [
        label
        for label, text in (
            ("Target:", target_text),
            ("Field:", field_text),
            ("Op:", op_text),
            ("Value:", value_text),
            (_CORRECTION_ID_MARKER, cid_text),
        )
        if text is None
    ]
    if missing:
        return f"block missing required line(s): {', '.join(missing)}"
    assert target_text is not None
    assert field_text is not None
    assert op_text is not None
    assert value_text is not None
    assert cid_text is not None

    try:
        target = json.loads(target_text)
    except (ValueError, TypeError):
        return "Target: line is not valid JSON"
    if not isinstance(target, dict) or not target:
        return "Target: line must decode to a non-empty object"

    ref_match = _VALUE_REF_RE.fullmatch(value_text)
    if ref_match is not None:
        # athenaeum#3180: the value is on the target's vault record, not in the
        # block. Fetched at apply time, never here. The block's own
        # `Correction ID:` must be the same reference, and its target must name
        # the entity by uid (where the reference is looked up).
        ref = ref_match.group(1)
        if cid_text != ref:
            return "block fields do not match its Correction ID"
        if not str(target.get("uid", "") or "").strip():
            return "Target: line must name the entity by uid"
        return EscalatedCorrection(
            target=target,
            op=op_text,
            field=field_text,
            value=None,
            source_text=_line("Source:") or "",
            correction_id=ref,
            schema_version=max(KNOWN_SCHEMA_VERSIONS),
            value_ref=ref,
        )

    try:
        value = ast.literal_eval(value_text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return "Value: line could not be parsed"

    for schema_version in sorted(KNOWN_SCHEMA_VERSIONS):
        candidate_id = compute_correction_id(
            schema_version=schema_version,
            target=target,
            op=op_text,
            field_name=field_text,
            value=value,
        )
        if candidate_id == cid_text:
            return EscalatedCorrection(
                target=target,
                op=op_text,
                field=field_text,
                value=value,
                source_text=_line("Source:") or "",
                correction_id=cid_text,
                schema_version=schema_version,
            )
    return "block fields do not match its Correction ID"


# ---------------------------------------------------------------------------
# Issue athenaeum#3180 — the value of a vault field kept out of the question block
# ---------------------------------------------------------------------------

#: The record section holding a pending correction's proposed value.
PENDING_CORRECTIONS_SECTION = "pending_corrections"

#: ``Value:`` line of a block holding a reference: ``vault:<32 hex>``.
_VALUE_REF_RE = re.compile(r"vault:([0-9a-f]{32})")
_VALUE_REF_LINE_RE = re.compile(r"^([ \t]*Value:[ \t]*)vault:([0-9a-f]{32})[ \t]*$", re.MULTILINE)


def new_pending_ref() -> str:
    """A random reference; derived from nothing about the correction."""
    return uuid.uuid4().hex


def pending_vault_targets(
    store: StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    field_name: str,
    page_type: str,
) -> tuple[str, ...] | None:
    """The vault targets a correction to *field_name* of *uid* is kept in, or ``None``.

    ``None`` means the question block carries the value as it always has: no rule
    sends the field (or the page type) to a vault. Raises :class:`ValueError`
    (no value in the message) when a rule discards it or the placement is
    ``nowhere`` / ``unplaceable``, so the caller writes nothing.
    """
    from athenaeum import pii

    by_field = route_for(page_type, field_name, config=config)
    whole = route_for(page_type, config=config)
    if by_field.discarded:
        raise ValueError(f"no home for a pending value (discarded by {by_field.rule})")
    vaulted = (by_field.targets and by_field.sensitive) or (whole.targets and whole.sensitive)
    if not vaulted and not whole.discarded:
        return None
    placement = pii.record_placement(
        store,
        config,
        uid,
        field=field_name,
        reader=store.content_reader(),
    )
    if placement.kind == "vault":
        if len(placement.targets) != 1:
            # A route names one destination; several is a config A1 refuses at load.
            raise ValueError("no home for a pending value (the route names several locations)")
        return placement.targets
    raise ValueError(f"no home for a pending value ({placement.kind}: {placement.reason})")


def _pending_entries(
    store: StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    *,
    vault_read_allowed: Callable[[str], bool] | None = None,
) -> dict[str, Any] | None:
    """The ``pending_corrections`` entries of *uid*'s vault record, read through the entity read.

    ``None`` when the entity cannot be read, or when *vault_read_allowed*
    refuses the vault the read would open (athenaeum#3220).
    """
    from athenaeum import pii

    read = pii.entity_read_by_uid(
        store,
        config,
        uid,
        reader=store.content_reader(),
        include_excluded=True,
        vault_read_allowed=vault_read_allowed,
    )
    if read is None:
        return None
    entries = read.sections.get(PENDING_CORRECTIONS_SECTION, {})
    return entries if isinstance(entries, dict) else {}


def find_open_pending_ref(
    store: StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    *,
    field_name: str,
    op: str,
    value: Any,
    open_refs: Iterable[str],
) -> str | None:
    """The open reference already holding this correction, else ``None``.

    How a second pass over the same batch recognises a vault correction as open
    without any identifier computed from its value.
    """
    entries = _pending_entries(store, config, uid)
    if not entries:
        return None
    open_set = set(open_refs)
    for ref, entry in entries.items():
        if (
            ref in open_set
            and isinstance(entry, dict)
            and entry.get("field") == field_name
            and entry.get("op") == op
            and entry.get("value") == value
        ):
            return str(ref)
    return None


def store_pending_value(
    store: StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    ref: str,
    *,
    targets: Sequence[str],
    field_name: str,
    op: str,
    value: Any,
    source: Any,
    observed_at: Any,
    schema_version: Any,
) -> None:
    """Put the proposed value on the target's vault record, before the block is written."""
    from athenaeum import pii

    pii.write_record_section(
        store,
        config,
        uid,
        PENDING_CORRECTIONS_SECTION,
        ref,
        {
            "field": field_name,
            "op": op,
            "value": value,
            "source": "" if source is None else str(source),
            "observed_at": "" if observed_at is None else str(observed_at),
            "schema_version": schema_version,
        },
        targets=targets,
        reader=store.content_reader(),
    )


def resolve_pending_value(
    parsed: EscalatedCorrection,
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    vault_read_allowed: Callable[[str], bool] | None = None,
) -> "EscalatedCorrection | str":
    """Fetch the value a reference block stands for, through the entity read.

    Returns the correction with its value filled in, or a reason (never a value)
    when the pending value cannot be read or is not the one this block names: the
    entry must exist on the block's own target and carry the block's field and op.

    *vault_read_allowed* is a served request's per-vault read check
    (athenaeum#3220); a refused vault reads as an unreadable target.
    """
    ref = parsed.value_ref
    if ref is None:
        return parsed
    uid = str(parsed.target.get("uid", "") or "").strip()
    entries = _pending_entries(
        store,
        config,
        uid,
        vault_read_allowed=vault_read_allowed,
    )
    if entries is None:
        return "pending value could not be read: target unreadable"
    entry = entries.get(ref)
    if not isinstance(entry, dict) or "value" not in entry:
        return "pending value could not be read: no entry for the block's reference"
    if entry.get("field") != parsed.field or entry.get("op") != parsed.op:
        return "pending value does not belong to this block"
    version = entry.get("schema_version")
    return dataclasses.replace(
        parsed,
        value=entry["value"],
        schema_version=version if version in KNOWN_SCHEMA_VERSIONS else parsed.schema_version,
    )


def discard_pending_value(
    store: StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    ref: str,
    *,
    targets: Sequence[str],
) -> None:
    """Undo :func:`store_pending_value` for a block that was never written."""
    from athenaeum import pii

    pii.delete_record_section(
        store,
        config,
        uid,
        PENDING_CORRECTIONS_SECTION,
        ref,
        targets=targets,
    )


def drop_pending_value(
    parsed: EscalatedCorrection,
    store: StorageFacade,
    config: dict[str, Any] | None,
) -> None:
    """Remove the pending entry of a reference block from the vault that holds it.

    The store decides where the entry may be (:func:`athenaeum.storage.remove_record_entry`):
    the one location the field's route names, or, when the rules have moved since the
    block was written, each location a rule names.
    """
    ref = parsed.value_ref
    if ref is None:
        return
    uid = str(parsed.target.get("uid", "") or "").strip()
    storage.remove_record_entry(
        store,
        config,
        uid=uid,
        field=parsed.field,
        section=PENDING_CORRECTIONS_SECTION,
        key=ref,
    )


def description_value_views(
    description: str,
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    include_sensitive: bool,
    vault_read_allowed: Callable[[str], bool] | None = None,
) -> dict[str, str]:
    """``{reference: text}`` for each reference block in a description, as a listing shows it.

    With *include_sensitive* the text is the stored value in the form a block
    used to carry (``repr``); without it, or when the value cannot be read, a
    redaction marker naming the field. Empty for a description with no reference.

    *vault_read_allowed* (athenaeum#3220) is a served request's per-vault read
    check. When it refuses the vault the value is kept in, the text is the same
    redaction marker a listing without *include_sensitive* shows. ``None`` (a
    stdio server, the command line) leaves *include_sensitive* alone to decide.
    """
    if "vault:" not in description or _VALUE_REF_LINE_RE.search(description) is None:
        return {}
    parsed = parse_escalated_correction(description)
    field_name = ""
    for line in description.splitlines():
        if line.strip().startswith("Field:"):
            field_name = line.strip().removeprefix("Field:").strip()
    shown = f"<redacted: {field_name or 'field'} value withheld>"
    if include_sensitive and not isinstance(parsed, str):
        resolved = resolve_pending_value(
            parsed,
            store,
            config,
            vault_read_allowed=vault_read_allowed,
        )
        if not isinstance(resolved, str):
            shown = repr(resolved.value)
    return {m.group(2): shown for m in _VALUE_REF_LINE_RE.finditer(description)}



# ---------------------------------------------------------------------------
# §10.1 phase orchestration — called from ``librarian._run_correction_phase``
# ---------------------------------------------------------------------------


def run_correction_phase(
    *,
    raw_store: storage.StorageFacade,
    wiki_store: storage.StorageFacade,
    knowledge_store: storage.StorageFacade,
    raw_location: str | None = None,
    raw_folder: str | None = None,
    wiki_location: str | None = None,
    index: EntityIndex | Callable[[], EntityIndex],
    config: dict[str, Any] | None,
    escalate_one: Callable[[CorrectionRecordResult, BatchOutcome], bool],
    deadline_check: Callable[[], bool] | None = None,
    dry_run: bool = False,
    now: date | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """§10.1 orchestration: find candidate batches, process each respecting
    the §10.2 volume bounds and a BATCH-BOUNDARY-ONLY deadline check, then
    ledger/handoff/retire. Deliberately makes zero LLM calls and touches no
    ``TokenUsage`` — every write here is mechanical (frontmatter merge,
    JSONL append, git). The caller supplies ``escalate_one`` because the
    actual `_pending_questions.md` write goes through
    ``tiers.tier4_escalate``, which this module must not import (layering,
    see the module docstring) — the caller (which DOES sit above `tiers`)
    owns the §10.2 rate cap and the correction_id dedup
    (:func:`open_correction_ids`) and returns whether the escalation was
    actually RECORDED this pass.

    Returns a summary dict: ``batches_processed``, ``batches_carried_over``,
    ``dispositions`` (disposition -> count, across every processed batch),
    ``records_total``; ``trust_policy`` (``asked``, ``failed``, ``late``) when a
    named trust policy loaded; plus ``skipped_reason`` (the removed config key's name)
    only when the phase was skipped for a removed key.
    """
    # athenaeum#3162 / athenaeum#3460: a configuration still setting the removed
    # `librarian.corrections.sensitive_fields` key SKIPS this phase (no batch is
    # discovered, read or written -- exactly as safe as the refusal it
    # replaces, since no correction is applied either way) rather than raising
    # and failing the whole unattended compile. Batches stay queued for a later
    # run. Interactive surfaces (`run_trust_dryrun`, the ratified-answer apply
    # path) still refuse.
    removed_message = removed_sensitive_fields_message(config)
    if removed_message is not None:
        log.warning(
            "corrections: phase skipped this run; %s is set in the configuration. "
            "Correction batches stay queued until it is removed. %s",
            REMOVED_SENSITIVE_FIELDS_KEY,
            removed_message,
        )
        return {
            "batches_processed": 0,
            "batches_carried_over": 0,
            "dispositions": {},
            "records_total": 0,
            "skipped_reason": REMOVED_SENSITIVE_FIELDS_KEY,
        }

    max_batch_bytes = resolve_corrections_max_batch_bytes(config)
    max_records_per_batch = resolve_corrections_max_records_per_batch(config)
    max_records_per_run = resolve_corrections_max_records_per_run(config)

    # Issue athenaeum#2331 (TG3), Seer finding on athenaeum#2405: resolve and
    # validate `librarian.source_trust_edges` ONCE, here, before this phase
    # performs any write -- including `retry_parked_corrections` just below,
    # which writes -- rather than lazily inside the per-record loop
    # (`process_correction_record` -> `_trust_edge_verdict` ->
    # `resolve_source_trust_edges`). Lazily, a malformed edges list raises
    # `trust_graph.TrustGraphConfigError` only once the per-record loop
    # reaches the first record that actually consults it, by which point
    # earlier records in this same run may already have written pages --
    # orphaned files and duplicate entities on retry. The two conditions
    # for that failure (the flag on, and a bad edge) coincide exactly at
    # the moment an operator first flips `source_trust_enabled` on after a
    # config edit -- the single most likely way this code is first
    # exercised for real, so "fails fast, writes nothing" matters more
    # here than an ordinary deferred validation would.
    #
    # This is a fail-fast REORDERING only, not a new error-handling policy:
    # the exception type and its message (naming the malformed edge) are
    # unchanged, propagated to this function's caller exactly as an
    # unhandled `TrustGraphConfigError` from deeper in the call stack
    # already would have been -- no catch, no retry, no partial-rollback
    # or cleanup logic added here. config is the same already-loaded dict
    # for the whole call, so resolving it again per-record below still
    # re-validates deterministically; this discards its result and exists
    # solely to force that validation BEFORE any write, not to cache it.
    #
    # Gated on the flag (AC1): with `librarian.source_trust_enabled` off,
    # `source_trust_edges` is never parsed here, or anywhere else in this
    # phase -- byte-identical to before this fix. Mirrors the identical
    # gate `process_correction_record` already applies per record.
    if resolve_source_trust_enabled(config):
        resolve_source_trust_edges(config)
    # athenaeum#4177: the trust policy is loaded once, here, for the same reason: a
    # refusal that must stop the run stops it before any write.
    trust_run = load_trust_policy_run(config)

    summary: dict[str, Any] = {
        "batches_processed": 0,
        "batches_carried_over": 0,
        "dispositions": {},
        "records_total": 0,
    }
    if trust_run is not None:
        # The live counts, so that every return below carries them.
        summary["trust_policy"] = trust_run.counts
    knowledge = knowledge_store
    registry_entities = load_target_registry(knowledge)
    # issue athenaeum#873: shared across every batch file this run processes,
    # same lifetime as `registry_entities` above — a dry-run create in one
    # batch file must be readable by a later record even if that record
    # lands in a DIFFERENT batch file processed later in this same run.
    dry_run_pages: DryRunPageOverlay = {}
    # athenaeum#3995: one index per excluded surface for the whole run, so a
    # record that resolves an email handle or reads a routed field's record pays
    # no scan of the surface; built lazily, on the first such record.
    surface_indexes = SurfaceRecordIndexes()
    applied_this_run = 0

    retry_days = resolve_corrections_retry_days(config)
    today = now if now is not None else date.today()
    # Rows parked BEFORE this run: the retry below runs after the batch loop, and a
    # record this run's batches just parked has not waited a pass to be retried.
    parked_before_run = (
        set() if dry_run else set(load_parked_corrections(wiki_store, location=wiki_location))
    )

    batches = find_correction_batches(
        raw_store, location=raw_location, raw_folder=raw_folder, leave_held=config or {}
    )
    if callable(index):
        # athenaeum#4190: building it reads every page, so not for nothing.
        if not batches and not parked_before_run:
            return summary
        index = index()

    for path, source, envelope in batches:
        if deadline_check is not None and deadline_check():
            # §10.1: deadline checked at BATCH boundaries only -- never
            # mid-batch. Every remaining candidate (including this one) is
            # untouched and naturally retried next run.
            summary["batches_carried_over"] += 1
            continue

        if applied_this_run >= max_records_per_run:
            summary["batches_carried_over"] += 1
            continue

        try:
            data = read_file(path)
            if data is None:
                raise FileNotFoundError(f"no such file: {path}")
            size = len(data)
            batch_lines = _universal_lines(data.decode("utf-8"))
            n_records = sum(1 for i, ln in enumerate(batch_lines) if i > 0 and ln.strip())
        except _READ_ERRORS:
            summary["batches_carried_over"] += 1
            continue

        if size > max_batch_bytes or n_records > max_records_per_batch:
            # §10.2: an over-bound batch is deferred WHOLE, never refused --
            # untouched, retried next run.
            summary["batches_carried_over"] += 1
            continue

        outcome = process_batch_file(
            path,
            envelope,
            source,
            index=index,
            store=knowledge,
            config=config,
            dry_run=dry_run,
            registry_entities=registry_entities,
            dry_run_pages=dry_run_pages,
            surface_indexes=surface_indexes,
            trust_run=trust_run,
        )
        applied_this_run += sum(
            1 for r in outcome.results if r.disposition in ("applied", "routed-elsewhere")
        )

        # athenaeum#1988 §8.2: a fresh "email-handle-no-match" raise parks
        # instead of handing off immediately -- the store, not this batch,
        # owns the record from here (`_FIRST_PASS_TERMINAL` already treats
        # "parked" as terminal for the batch, mirroring "raised-tier").
        parked_now = [r for r in outcome.results if r.disposition == "parked"]
        if parked_now and not dry_run:
            _park_new_results(
                wiki_store,
                parked_now,
                envelope=envelope,
                outcome=outcome,
                today=today,
                location=wiki_location,
            )

        # §7.2/§5.4: ``held-schema-proposal`` is terminal only once the
        # proposal is actually RECORDED on the human-decision surface, same
        # as ``escalated`` (§8's own text: "the question or proposal is
        # recorded... the pending-questions surface owns it from that
        # point"). Both go through the same ``escalate_one`` callback and
        # the same §10.2 rate cap / correction_id dedup.
        escalations_recorded = True
        if not dry_run:
            for r in outcome.results:
                if r.disposition in ("escalated", "held-schema-proposal"):
                    if not escalate_one(r, outcome):
                        escalations_recorded = False

        for k, v in build_ledger_record(outcome)["dispositions"].items():
            summary["dispositions"][k] = summary["dispositions"].get(k, 0) + v
        summary["records_total"] += outcome.records_total
        summary["batches_processed"] += 1

        if dry_run:
            continue

        raised = [r for r in outcome.results if r.disposition == "raised-tier"]
        if raised:
            # §8.1 idempotency: only hand off ids not already recorded as
            # handed-off in a prior pass over this same batch_id (a batch
            # carried over for an unrelated reason -- e.g. the escalation
            # cap above -- must not re-emit a duplicate handoff file).
            already_handed_off = previously_handed_off_refs(
                wiki_store, outcome.batch_id, outcome.results, location=wiki_location
            )
            new_raised = [r for r in raised if r.ordinal not in already_handed_off]
            if new_raised:
                # Place the withheld values BEFORE the note is written, so the
                # note can say whether a vault holds each one.
                store_withheld_corrections(
                    outcome,
                    store=knowledge,
                    config=config,
                    index=index,
                    registry_entities=registry_entities,
                )
                write_correction_handoff(
                    outcome,
                    new_raised,
                    raw_store=raw_store,
                    knowledge_store=knowledge_store,
                    raw_location=raw_location,
                )

        append_corrections_ledger(
            wiki_store,
            outcome,
            knowledge_store=knowledge_store,
            config=config,
            index=index,
            registry_entities=registry_entities,
            location=wiki_location,
        )

        if outcome.all_terminal(escalations_recorded=escalations_recorded):
            _retire_batch(
                storage.facade_for(knowledge.directory(), config),
                path,
                config=config,
                cache_dir=cache_dir,
            )
        else:
            summary["batches_carried_over"] += 1

    # athenaeum#1988 §8.2: re-resolve every parked record AFTER this run's
    # fresh batches (athenaeum#3897). A parked retry can cost O(corpus) per
    # record (an email-handle re-resolve scans every contact record), and the
    # phase's runtime share is spent at batch boundaries: run first, a few
    # slow retries used the whole share on every run and every fresh batch was
    # carried over. A parked row is not lost by waiting a pass -- its
    # `retry_days` expiry is age-based, not attempt-based.
    if not dry_run:
        retry_counts, retry_applied = retry_parked_corrections(
            raw_store=raw_store,
            wiki_store=wiki_store,
            knowledge_store=knowledge_store,
            raw_location=raw_location,
            wiki_location=wiki_location,
            index=index,
            config=config,
            registry_entities=registry_entities,
            dry_run_pages=dry_run_pages,
            escalate_one=escalate_one,
            retry_days=retry_days,
            today=today,
            max_records_per_run=max_records_per_run,
            applied_so_far=applied_this_run,
            deadline_check=deadline_check,
            only_ids=parked_before_run,
            surface_indexes=surface_indexes,
            trust_run=trust_run,
        )
        applied_this_run += retry_applied
        for k, v in retry_counts.items():
            summary["dispositions"][k] = summary["dispositions"].get(k, 0) + v

    return summary
