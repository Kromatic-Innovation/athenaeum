# SPDX-License-Identifier: Apache-2.0
"""Sensitive-value routing/redaction mechanism (issues athenaeum#1023, athenaeum#1024).

Slices 2/4 and 3/4 of athenaeum#949's design note
(`docs/design/sensitivity-value-routing.md`). :func:`route_sensitive_values` (slice
2, athenaeum#1023) scans text for :func:`athenaeum.sensitivity.classify`
matches, routes each configured-on match's value to the secret vault (the
existing ``excluded`` storage surface, athenaeum#429), and returns the text
with every routed span replaced by a resolvable pointer.
The pointer's read path (slice 3, athenaeum#1024) is not in this module: it
is ``store.vault.resolve`` on the storage facade, the one place a pointer is
turned back into a value (athenaeum#3524). **This module is standalone in this
slice** — nothing in the rest of the repo calls
``route_sensitive_values`` yet. Wiring ``route_sensitive_values``
into the top of :func:`athenaeum.librarian.process_one`, before
``tier0_passthrough`` and both LLM exposures, remains athenaeum#1025 (slice
4) and is NOT implemented here.

**Dark by default (no half-wired state).** :func:`route_sensitive_values`
returns its input completely UNCHANGED whenever
``sensitivity.routing.enabled`` is unset/``False`` (the default,
:func:`athenaeum.config.resolve_sensitivity_routing`, athenaeum#1022) — a
deployment that has not opted in pays nothing and sees no behavior change.
This is deliberately a SEPARATE global switch from athenaeum#910's
``sensitivity.classes`` (which only says what a class IS) — defining a
class does not, by itself, turn on interception of raw intake.

**AC2/AC3 — the pointer contract and the uid problem, disposition (b).**
The pointer this module mints is keyed by a freshly-generated
``record_id`` (a ``uuid5`` derived from non-secret metadata: the caller's
``raw_ref``, the sensitivity class, and the match's character span — never
from the matched value itself, so the id cannot leak anything about the
value it names), NOT by an eventual wiki entity's ``uid``. This is a
deliberate, security-bearing choice the design note's §2 requires stated
explicitly rather than left implicit:

    The existing excluded-surface read path (``include_sensitive``/``read_entity``,
    ``mcp_server._excluded_block_for_hit``) and the settled contact-record
    routing story (``docs/design/field-corrections.md`` §7.1, issue athenaeum#872)
    are both uid-keyed BY CONSTRUCTION — they resolve through
    :class:`athenaeum.pii.ExcludedRecordIndex.by_uid`. This stage runs
    during the RAW sweep, before Tier 2/3 classification has decided
    whether the raw file even becomes a page, let alone minted that page's
    uid — so a uid-keyed join has nothing to key on for most of this
    stage's own input. Design note §2 evaluates and rejects the two
    alternatives (scoping to uid-bearing pages only; an advisory-only
    pointer with no read path) and proposes disposition (b): a NEW,
    record-keyed read path, independent of entity uid, resolved by
    ``store.vault.resolve`` (athenaeum#1024, athenaeum#3524).
    The issue's non-goal that must not change is the READ PATH'S ACCESS
    CONTROL, not its key — resolution will gate on the matched class's
    ``read_policy.access`` exactly as the uid-keyed path gates on an
    entity's ``access:``, so no access-control posture changes; only the
    JOIN KEY differs, for the structural reason above.

**Vault records do not deduplicate a value across raw files or mentions,
by design.** Because the record id is derived from ``(raw_ref, class,
span)`` and never from the matched value itself (see above — a
value-derived id, even hashed, risks becoming a brute-force oracle for a
low-entropy secret), the SAME real-world secret appearing in N different
raw files, or N times in one file, mints N separate vault records with no
way to recognise they are the same underlying value. **Vault record count
is therefore not a proxy for distinct-secret count.** This is the accepted
trade, not a bug — treat unexplained vault growth accordingly.

**AC1 — composition with ``docs/design/field-corrections.md`` §7.1.** §7.1 settled
(athenaeum#872) that CONTACT-value routing (email/phone tied to an existing
entity) reads and writes through the shared contact-record path
(``pii.resolve_contact_record_for_uid`` / ``classify_contact_value`` /
``iter_contact_records``) rather than a private ``{uid}.json`` format. This
module honors the same underlying principle — "write through the
CONFIGURED surface's own primitives, never a hardcoded parallel store" — by
resolving its vault root through the existing ``storage.mapping``/adapter
layer (athenaeum#429) and rendering records with
:func:`athenaeum.models.render_frontmatter` /
:func:`athenaeum.storage.filestore.atomic_write_text`, the same primitives §7.1's
settled path and ``storage_migrate._render_excluded_record`` are built
from. It does NOT reuse §7.1's *uid-keyed* contact-record shape itself, for
the AC3 reason above — §7.1's shape has no field to hold a value with no
owning entity yet. The two record shapes are siblings on the same surface,
not the same shape.

**AC7 — precedence.** A defined class whose resolved routing ``action`` is
``"off"`` (:func:`athenaeum.config.resolve_sensitivity_routing`) never
routes, even when the global switch is on — the operator's explicit
per-class opt-out, checked before any vault write. When more than one
class's recogniser matches the SAME character span (design note §7
Decision D6's stated escape hatch — two recogniser names wrapping the same
detector, each bound to a different class), or when two matches have
OVERLAPPING spans, precedence is deterministic: matches are sorted by
``(span start, sensitivity_class name)`` and the first-sorted match at each
position wins; a later match whose span overlaps an already-kept match is
dropped. This never means a value is left un-redacted — it only decides
which class's record/pointer names it when more than one would apply.

**AC9 — usage classification.** Routed values are NEVER auto-stamped with
a ``usage_class`` (issue athenaeum#866) by this module. Usage
classification is a contact-identifier-specific axis (outreach eligibility
for an email/phone tied to a person) — most sensitivity classes this
routes (an operator's ``secret``/``api_key`` class, for instance) are not
contact-shaped at all, and even for the built-in ``pii`` class's own
email/phone matches, this module has no entity/uid to classify usage
AGAINST at raw-sweep time (see AC3 above). Per ``docs/design/field-corrections.md``
§7.1's own rule ("a correction that omits ``usage_class`` ... reads back as
``unclassified`` (never outreach-eligible) ... the safe direction"), a
vault record this module writes carries no usage marker at all, which reads
back exactly as conservatively as an explicit `unclassified` would.

**AC10 — fail closed on any routing failure.** :func:`route_sensitive_values`
raises :class:`SensitivityRoutingError` — never partially redacts, never
falls through to returning the original text — for: a malformed
``sensitivity.*`` config (surfaced as this error rather than propagating
the lower-level config-error type, so every failure mode in this stage is
one exception family); a match with no character span (a hypothetical
future frontmatter-``field`` recogniser match — no built-in recognizer
produces one today, but the contract exists, see
:mod:`athenaeum.sensitivity`'s docstring, and this module refuses to guess
a substitution point rather than silently skip it); an unsafe resolved
vault surface (see below); or any exception raised while writing a vault
record (disk full, permission error, …). The intended caller (the
librarian raw-sweep hook, athenaeum#1025 — not wired in this slice) is
expected NOT to catch this locally, letting it propagate to the
entity-tier sweep loop's existing generic ``except Exception`` handler,
which is ALREADY the established fail-closed behavior for any other
mid-file processing error in this codebase: the raw file is left untouched
on disk (raw/ is append-only; nothing here ever writes to it), nothing is
written to the wiki for that file, the failure is logged and counted
toward the existing stuck-file ledger, and the file is retried on the next
sweep. The value is therefore never dropped and never lands in the wiki in
the clear — exactly AC10's two requirements. Every
:class:`SensitivityRoutingError` message is constructed from non-secret
metadata ONLY (ref, class name, span offsets, exception type name) — never
from a matched value or raw content — because the intended caller logs the
exception's string form verbatim.

**Unsafe vault surface, fail closed.** A sensitivity class's vault root is
resolved via ``storage.mapping`` exactly like any other storage-adapter
class (reusing athenaeum#429's existing layer) — but if an operator maps a
routed class to an adapter that PARTICIPATES in the corpus (a misconfigured
``storage.mapping`` entry pointing a `secret` class at the default wiki
surface, say), this module refuses to write there and raises
:class:`SensitivityRoutingError` instead: routing a value onto an in-corpus
surface is worse than not routing it at all — it is the exact failure this
whole issue exists to prevent, so an operator misconfiguration here must be
loud, not a silent leak. A class with no rule at all is refused (athenaeum#3168,
a BREAKING change): with routing switched on, every class that routes needs a
``storage.routes`` rule (or a ``storage.mapping`` entry) naming where its values
go, or ``to: []`` to discard them (:func:`refuse_unrouted_value_classes`). There
is no built-in fallback location any more, because "undeclared" must not mean
"stored somewhere the operator never chose". A discarded class
(``to: []``) replaces each recognised value with a fixed marker naming the class
and saying the value was not stored; no record is written. This governs what the
compile run writes. A value already in a raw file is handled by the write-time
screen and the screening phase.

**AC11 — idempotency / re-entrancy.** ``raw/`` is append-only and this
module never writes to it; each sweep reads the SAME on-disk raw content
and this module's classification always runs against that original,
never-mutated text (never against a previously-produced wiki page), so
re-running a sweep can never "double-redact" an already-pointered wiki
page — the source of truth for detection is always the untouched raw
content. Each routed match's ``record_id`` is derived deterministically
(``uuid5`` over ``raw_ref`` + class + span, no randomness), so
re-processing the same raw content mints the SAME record id and overwrites
the SAME vault record with byte-identical content — never a duplicate.

**AC12 — the correlation trade.** A distinguishable pointer per routed
value is a correlatable index into the vault, and the pointer *count* on a
page discloses how many distinct values of a class it holds — the same
trade :class:`athenaeum.pii.RedactionMarker.value_count` already makes
deliberately for contact redactions. Accepted here for the same reason:
without distinguishable pointers, AC2's "a reader can re-request the
specific value they need" is unsatisfiable (an agent that needs the SECOND
of three redacted values on a page has no way to ask for it from an
undifferentiated marker), and the alternative — a single generic marker
per page regardless of value count — is the exact "byte-identical for
every value on a page" failure the issue's Pointer Contract section cites
as the CURRENT migrator's dead end.

**AC8 — relationship to ``pii.RedactionMarker`` — left open.** Design note
§7.6 settles that ``RedactionMarker`` (the API-layer dataclass
``pii.assemble_excluded_read`` returns for a uid-keyed contact field a
reader asked to see) and this module's pointer are two INDEPENDENT
contracts, not one contract rendered two ways — the pointer this module
emits is a literal string substituted directly into a page's body text at
compile time, for a value that may have no owning uid at all. What the
note does NOT settle, and what this slice does not decide either, is
whether ``RedactionMarker`` should begin naming the read flag
(``include_sensitive=True``) the way this module's pointer names its own read
function — that sub-question is explicitly left with a follow-on issue,
not resolved here or by this module. See athenaeum#1023's issue thread for
the full disposition.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

from athenaeum import storage
from athenaeum.config import resolve_sensitivity_routing
from athenaeum.models import is_page_authorized, parse_frontmatter, render_frontmatter
from athenaeum.sensitivity import (
    ClassifiedMatch,
    SensitivityConfigError,
    available_classes,
    classify,
)
from athenaeum.storage import (
    RemovedRoutingKeysError,
    RouteDecision,
    StorageConfigError,
    StorageTargetError,
    apply_to_targets,
    available_adapters,
    dir_view,
    free_or_matching_record_id,
    note_discard,
    route_for,
    route_for_sensitivity_class,
)

# The vault record body parser lives in storage (athenaeum#3775); the old name stays,
# read by the writer-parity test in tests/storage/test_screening.py.
from athenaeum.storage import value_from_vault_body as _value_from_vault_body  # noqa: F401

#: Marker key on a vault record, mirroring :data:`athenaeum.pii.PII_FLAG`'s
#: belt-and-suspenders pattern — excluded even by the flag, not only by
#: surface placement.
SENSITIVITY_ROUTED_FLAG = "sensitivity_routed"

#: Fixed namespace for this module's deterministic ``uuid5`` record ids
#: (AC11). A constant, never regenerated — changing it would silently mint
#: a new id for every existing routed value on the next sweep.
_RECORD_ID_NAMESPACE = uuid.UUID("6f2b8b53-7c2e-4f1a-9b0e-6a2d6a9b6d1a")

#: The pointer's leading token — see :func:`_pointer_text`.
POINTER_PREFIX = "sensitive"


class SensitivityRoutingError(Exception):
    """Raised when a detected sensitive value cannot be safely routed (athenaeum#1023).

    Fail-closed by contract — see this module's docstring "AC10" section.
    The message MUST NEVER include a matched value or raw content; the
    intended caller (the librarian raw-sweep hook, athenaeum#1025) logs it
    verbatim.
    """


def _class_action(sensitivity_class: str, routing_cfg: dict[str, Any]) -> str:
    """Resolve one class's routing action: ``"route"`` (default) or ``"off"``."""
    per_class = routing_cfg.get("classes", {})
    block = per_class.get(sensitivity_class, {})
    return block.get("action", "route")


def _class_decision(sensitivity_class: str, config: dict[str, Any] | None) -> RouteDecision:
    """The ``storage.routes`` / ``storage.mapping`` decision for a class, or a refusal.

    A class with no rule is refused, naming the rule to write (athenaeum#3168):
    it no longer falls back to the built-in excluded location, and it is not
    discarded either.
    """
    try:
        # A storage.routes sensitivity_class rule decides first; a class no
        # rule names keeps the storage.mapping lookup.
        decision = route_for_sensitivity_class(sensitivity_class, config) or route_for(
            sensitivity_class, config=config
        )
    except StorageConfigError as exc:
        raise SensitivityRoutingError(
            f"sensitivity class {sensitivity_class!r} storage.mapping is invalid: {exc}"
        ) from exc
    if decision.rule is None:
        raise SensitivityRoutingError(_missing_rule_message(sensitivity_class))
    return decision


def _missing_rule_message(sensitivity_class: str) -> str:
    return (
        f"sensitivity class {sensitivity_class!r} has value routing switched on "
        "(sensitivity.routing.enabled) and no storage.routes rule. Write one: "
        f"`- sensitivity_class: {sensitivity_class}` with `to: [<location>]` to keep the "
        "value in a location outside the corpus, or `to: []` to discard it; or set "
        f"sensitivity.routing.classes.{sensitivity_class}.action to `off`"
    )


def refuse_unrouted_value_classes(config: dict[str, Any] | None) -> None:
    """Refuse a class that value routing would route but no rule places (athenaeum#3168).

    Called when routing is about to run. With ``sensitivity.routing.enabled`` on,
    every defined class that has a recogniser and is not switched ``off`` needs
    a ``storage.routes`` rule (or a ``storage.mapping`` entry). Raises
    :class:`SensitivityRoutingError` naming the rule to write. A class with no
    recogniser can match nothing and is not checked.
    """
    try:
        routing_cfg = resolve_sensitivity_routing(config)
        if not routing_cfg.get("enabled", False):
            return
        classes = available_classes(config)
    except (ValueError, SensitivityConfigError) as exc:
        raise SensitivityRoutingError(f"sensitivity configuration is invalid: {exc}") from exc
    for name in sorted(classes):
        if not classes[name].recognizers:
            continue
        if _class_action(name, routing_cfg) != "route":
            continue
        _class_decision(name, config)


def _vault_targets_for_class(
    sensitivity_class: str,
    config: dict[str, Any] | None,
    store: storage.StoreArg,
) -> list[tuple[str, Path]]:
    """Resolve ``(name, vault root)`` for every target of *sensitivity_class* — fail closed.

    See this module's docstring, "Unsafe vault surface, fail closed." A class
    whose rule discards (``to: []``) has no vault: this raises, and the callers
    that reach here never do for a discarded class (see :func:`_route_one`). The
    first entry is the primary (athenaeum#3169); a rule with one target yields one.
    """
    decision = _class_decision(sensitivity_class, config)
    if not decision.targets:
        raise SensitivityRoutingError(
            f"sensitivity class {sensitivity_class!r} is discarded ({decision.rule}); "
            "there is no vault root"
        )
    roots: list[tuple[str, Path]] = []
    for name in decision.targets:
        try:
            adapter = available_adapters(config)[name]
        except (StorageConfigError, KeyError) as exc:
            raise SensitivityRoutingError(
                f"sensitivity class {sensitivity_class!r} storage.mapping is invalid: {exc}"
            ) from exc
        # Outside the corpus, NOT ``decision.sensitive``: a custom location
        # that is outside the corpus but not marked sensitive keeps working
        # exactly as before (athenaeum#3161).
        if adapter.corpus_policy.in_corpus:
            raise SensitivityRoutingError(
                f"storage.mapping routes sensitivity class {sensitivity_class!r} "
                f"to adapter {adapter.name!r}, which participates in the "
                "corpus — refusing to write a routed sensitive value there "
                "(fail closed)"
            )
        vault = (
            adapter.resolve_root(storage.legacy_path(storage.merge_legacy(store), "knowledge_root"))
            / "sensitivity"
            / sensitivity_class
        )
        roots.append((name, vault))
    return roots


def _vault_root_for_class(
    sensitivity_class: str,
    config: dict[str, Any] | None,
    store: storage.StoreArg,
) -> Path:
    """The primary target's vault root."""
    return _vault_targets_for_class(sensitivity_class, config, store)[0][1]


def screen_raw_for_compile(
    raw: Any,
    *,
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> tuple[dict[str, Any], str]:
    """The compile run's first read of a raw: route free-text values, drop discarded fields.

    The ONE place both transports (``librarian.process_one`` and the batch
    transport) call before any tier reads ``raw.content`` (athenaeum#3168).
    Two steps, both mutating only the in-memory ``raw`` (never the file):

    1. :func:`route_sensitive_values` over the body (frontmatter untouched).
    2. A frontmatter field a ``storage.routes`` rule with ``to: []`` discards is
       removed, so no tier writes it. A page type discarded whole is left for
       the capture gate; a bad storage table surfaces where the page
       destination is resolved.

    Returns the re-parsed ``(frontmatter, body)``. Raises
    :class:`SensitivityRoutingError` on a routing failure (fail closed).
    """
    raw_meta, raw_body = parse_frontmatter(raw.content)
    preamble = raw.content[: len(raw.content) - len(raw_body)]
    redacted_body = route_sensitive_values(
        raw_ref=raw.ref,
        text=raw_body,
        frontmatter=raw_meta,
        config=config,
        store=store,
        knowledge_root=knowledge_root,
    )
    if redacted_body != raw_body:
        raw._content = preamble + redacted_body
    raw_type = str(raw_meta.get("type") or "").strip()
    discarded_keys: dict[str, str] = {}
    if raw_type:
        try:
            if not route_for(raw_type, config=config).discarded:
                for key in raw_meta:
                    decision = route_for(raw_type, str(key), config=config)
                    if decision.discarded and decision.rule is not None:
                        discarded_keys[str(key)] = decision.rule
        except StorageConfigError:
            discarded_keys = {}
    if discarded_keys:
        for rule in discarded_keys.values():
            note_discard(rule)
        _, body_now = parse_frontmatter(raw.content)
        raw._content = (
            render_frontmatter({k: v for k, v in raw_meta.items() if str(k) not in discarded_keys})
            + "\n"
            + body_now
        )
    return parse_frontmatter(raw.content)


# ---------------------------------------------------------------------------
# athenaeum#3175 — the intake call site. The same screen the compile run uses
# (:func:`route_sensitive_values`, the ``storage.routes`` resolver), applied at
# the moment athenaeum writes a raw note rather than at the next compile.
# ---------------------------------------------------------------------------

_MAX_ID_PROBES = 64


def atomic_write_text(path: str | os.PathLike[str], text: str) -> None:
    """Write one vault record atomically through the storage seam (parents are created).

    The name and the ``(path, text)`` call shape are a cross-lane test seam
    (tests/test_storage_multi_target.py replaces this function on this module to
    inject a failing target); change that test with this function.
    """
    target = Path(path)
    dir_view(target.parent).pages.put(target.name, text.encode("utf-8"))


def _collision_free_record_id(record_id: str, *, value: str, vault: Path) -> str:
    """The first deterministic id from *record_id* whose record is absent or holds *value*.

    The probe itself runs in the storage package
    (:func:`athenaeum.storage.free_or_matching_record_id`), so no code outside it reads
    a vault record (athenaeum#3775).
    """
    candidate = free_or_matching_record_id(vault, record_id, value)
    if candidate is None:
        raise SensitivityRoutingError(
            f"{vault.name}: no free vault record id after {_MAX_ID_PROBES} probes — failing closed"
        )
    return candidate


def _field_class_name(page_type: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", page_type)
    return f"field_{cleaned}"


def _field_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    import json

    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)


def _route_one_field(
    *,
    raw_ref: str,
    page_type: str,
    key: str,
    value: Any,
    targets: tuple[str, ...],
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> str:
    """Write one routed frontmatter field's value to its vault(s); return the pointer."""
    res = storage.merge_legacy(store, knowledge_root=knowledge_root)
    root_path = storage.legacy_path(res, "knowledge_root")
    sensitivity_class = _field_class_name(page_type)
    text = _field_text(value)
    record_id = _record_id_for(raw_ref, sensitivity_class, 0, 0)
    record_id = uuid.uuid5(_RECORD_ID_NAMESPACE, f"{record_id}|field|{key}").hex
    vaults: dict[str, Path] = {}
    try:
        adapters = available_adapters(config)
        for name in targets:
            adapter = adapters[name]
            if adapter.corpus_policy.in_corpus:
                raise SensitivityRoutingError(
                    f"storage rule routes field {key!r} of page type {page_type!r} to "
                    f"adapter {adapter.name!r}, which participates in the corpus — "
                    "refusing to write a routed value there (fail closed)"
                )
            vaults[name] = adapter.resolve_root(root_path) / "sensitivity" / sensitivity_class
    except (StorageConfigError, KeyError) as exc:
        raise SensitivityRoutingError(
            f"field {key!r} of page type {page_type!r}: storage configuration is invalid"
        ) from exc
    primary = vaults[targets[0]]
    record_id = _collision_free_record_id(record_id, value=text, vault=primary)
    rendered = _render_vault_record(
        record_id=record_id,
        sensitivity_class=sensitivity_class,
        source_ref=raw_ref,
        value=text,
    )

    def _write(name: str) -> None:
        atomic_write_text(vaults[name] / f"{record_id}.md", rendered)

    try:
        apply_to_targets(tuple(vaults), _write)
    except StorageTargetError as exc:
        raise SensitivityRoutingError(f"{raw_ref}: {exc}") from exc
    return _pointer_text(sensitivity_class, record_id)


def _derived_intake_ref(
    meta: dict[str, object],
    body: str,
    screened_keys: set[str],
    config: dict[str, Any] | None,
) -> str:
    """A stable ref for a note with none supplied: the text, screened values blanked.

    Hashing the whole note would put a guessable digest of a low-entropy value
    (a national id, say) into a pointer; blanking each value the screen acts on
    first keeps the ref a function of the surrounding text only. Two notes that
    differ only in the value share a ref, which ``probe_collisions`` handles.
    """
    import hashlib

    try:
        spans = sorted(
            m.match.span
            for m in classify(text=body, frontmatter=meta, config=config)
            if m.match.span is not None
        )
    except SensitivityConfigError:
        spans = []
    blanked, pos = [], 0
    for start, end in spans:
        if start < pos:
            continue
        blanked.append(body[pos:start])
        pos = end
    blanked.append(body[pos:])
    kept = {str(k): v for k, v in meta.items() if str(k) not in screened_keys}
    digest = hashlib.sha256(
        ("\x00".join(blanked) + "\x01" + repr(sorted(kept.items()))).encode("utf-8")
    ).hexdigest()
    return f"intake:{digest}"


def screen_intake_content(
    content: str,
    *,
    raw_ref: str | None = None,
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> str:
    """Screen one raw note's text at write time: route or discard, return what to write.

    The intake call site of the same screen the compile run applies
    (:func:`route_sensitive_values` plus the ``storage.routes`` field rules of
    :func:`screen_raw_for_compile`), run before the raw note exists (athenaeum#3175):

    1. Free-text values in the body are routed to their vault or replaced by the
       fixed discard marker.
    2. A frontmatter field a rule routes for the note's declared ``type`` has its
       value written to the vault and replaced by a pointer; a field a rule
       discards is removed.

    Every vault write happens here, before the caller writes the raw note: a
    failure raises :class:`SensitivityRoutingError` and nothing has been
    written for the note. *raw_ref* must be stable for the same note (the record
    ids derive from it), so a retry after a crash converges on the same records.
    Left out, it is derived from the text with every screened value blanked.

    With no rule that applies, *content* is returned unchanged, byte for byte.
    """
    meta, body = parse_frontmatter(content)
    preamble = content[: len(content) - len(body)]
    raw_type = str(meta.get("type") or "").strip()
    discarded: dict[str, str] = {}
    routed: dict[str, tuple[str, ...]] = {}
    if raw_type:
        try:
            if not route_for(raw_type, config=config).discarded:
                for key in meta:
                    decision = route_for(raw_type, str(key), config=config)
                    if decision.discarded and decision.rule is not None:
                        discarded[str(key)] = decision.rule
                    elif decision.targets:
                        routed[str(key)] = decision.targets
        except RemovedRoutingKeysError:
            # A removed routing key used to route these fields; writing the note
            # unscreened would put values on disk the previous release kept off
            # it. Refuse instead (athenaeum#3173).
            raise
        except StorageConfigError:
            discarded, routed = {}, {}

    if not discarded and not routed:
        try:
            routing_on = bool(resolve_sensitivity_routing(config).get("enabled", False))
        except ValueError:
            routing_on = True  # route_sensitive_values below raises the named error
        if not routing_on:
            return content

    if raw_ref is None:
        try:
            raw_ref = _derived_intake_ref(meta, body, set(discarded) | set(routed), config)
        except Exception:  # noqa: BLE001 - screen below fails closed on a bad config
            raw_ref = "intake:unkeyed"
    redacted_body = route_sensitive_values(
        raw_ref=raw_ref,
        text=body,
        frontmatter=meta,
        config=config,
        store=store,
        knowledge_root=knowledge_root,
        probe_collisions=True,
    )

    if not discarded and not routed:
        return content if redacted_body == body else preamble + redacted_body

    new_meta: dict[str, object] = {}
    for key, value in meta.items():
        k = str(key)
        if k in discarded:
            note_discard(discarded[k])
            continue
        if k in routed:
            if isinstance(value, str) and _POINTER_RE.fullmatch(value.strip()):
                # Already a pointer: screened before. Screening is idempotent.
                new_meta[key] = value
                continue
            new_meta[key] = _route_one_field(
                raw_ref=raw_ref,
                page_type=raw_type,
                key=k,
                value=value,
                targets=routed[k],
                config=config,
                store=store,
                knowledge_root=knowledge_root,
            )
            continue
        new_meta[key] = value
    return render_frontmatter(new_meta) + "\n" + redacted_body


class Span(NamedTuple):
    """One classified stretch of text; the shape :class:`athenaeum.storage.Span` has.

    Defined here rather than imported: the storage seam owns the facade's own
    ``Span``, and this module must not import it (the import graph is pinned).
    """

    cls: str
    start: int
    end: int


class SensitivityClassifier:
    """The facade's :class:`~athenaeum.storage.Classifier` over this module's recognisers.

    Finds the free-text spans :func:`route_sensitive_values` would act on
    (athenaeum#3239): pure, no file I/O. What happens to a span -- vault record,
    pointer, discard marker -- is the storage seam's decision
    (:mod:`athenaeum.storage.screen`). Returns ``[]`` while
    ``sensitivity.routing.enabled`` is off. Fails closed with
    :class:`SensitivityRoutingError` on an invalid configuration or a match it
    cannot place in the text.
    """

    def __init__(self, config: dict[str, Any] | None) -> None:
        self._config = config

    def classify(
        self,
        text: str,
        *,
        page_type: str | None,
        source: str | None,
        frontmatter: Mapping[str, Any] | None = None,
    ) -> list[Span]:
        try:
            routing_cfg = resolve_sensitivity_routing(self._config)
        except ValueError as exc:
            raise SensitivityRoutingError(
                f"sensitivity.routing config is invalid: {exc}"
            ) from exc
        if not routing_cfg.get("enabled", False):
            return []
        # As :func:`route_sensitive_values` does, before any scan: a class value routing
        # would route but no rule places is refused whether or not this text matches it.
        refuse_unrouted_value_classes(self._config)
        # The frontmatter the legacy screen hands every recogniser: the note's own
        # metadata. The declared page type is added when the caller knows one the
        # metadata does not carry.
        meta: dict[str, Any] | None = dict(frontmatter) if frontmatter else None
        if page_type and (meta is None or not meta.get("type")):
            meta = {**(meta or {}), "type": page_type}
        try:
            matches = classify(text=text, frontmatter=meta, config=self._config)
        except SensitivityConfigError as exc:
            raise SensitivityRoutingError(
                f"sensitivity classification config is invalid: {exc}"
            ) from exc
        spans: list[Span] = []
        for m in matches:
            if _class_action(m.sensitivity_class, routing_cfg) != "route":
                continue
            if m.match.span is None:
                raise SensitivityRoutingError(
                    f"a sensitivity match in class {m.sensitivity_class!r} has no text span "
                    "(frontmatter-field match); failing closed rather than leaving the "
                    "value unredacted"
                )
            spans.append(Span(m.sensitivity_class, m.match.span[0], m.match.span[1]))
        return spans


def routed_classes_in(
    content: str, *, config: dict[str, Any] | None
) -> list[str]:
    """Names of the classes a screen would act on in *content*, never a value (athenaeum#3178).

    The free-text classes value routing would route or discard, and one
    ``field_<type>`` name per declared field a ``storage.routes`` rule routes or
    discards for the note's ``type``. Sorted, de-duplicated; ``[]`` when nothing
    applies. For a reader that must say what a file holds without quoting it.
    """
    meta, body = parse_frontmatter(content)
    found: set[str] = set()
    raw_type = str(meta.get("type") or "").strip()
    if raw_type:
        try:
            if not route_for(raw_type, config=config).discarded:
                for key, value in meta.items():
                    if isinstance(value, str) and _POINTER_RE.fullmatch(value.strip()):
                        continue  # already a pointer
                    decision = route_for(raw_type, str(key), config=config)
                    if decision.rule is not None and (decision.discarded or decision.targets):
                        found.add(_field_class_name(raw_type))
        except StorageConfigError:
            pass
    try:
        routing_cfg = resolve_sensitivity_routing(config)
        if routing_cfg.get("enabled", False):
            for m in classify(text=body, frontmatter=meta, config=config):
                if _class_action(m.sensitivity_class, routing_cfg) == "route":
                    found.add(m.sensitivity_class)
    except (ValueError, SensitivityConfigError):
        pass
    return sorted(found)


def _record_id_for(raw_ref: str, sensitivity_class: str, start: int, end: int) -> str:
    """Deterministic record id — derived from metadata only, never the value (AC11)."""
    name = f"{raw_ref}|{sensitivity_class}|{start}|{end}"
    return uuid.uuid5(_RECORD_ID_NAMESPACE, name).hex


def _pointer_text(sensitivity_class: str, record_id: str) -> str:
    """The resolvable, non-leaking pointer substituted for a routed span (AC2).

    Names the read a tool caller can actually make: ``read_entity`` with
    ``include_sensitive=true`` (athenaeum#3163), which resolves the pointer
    through ``store.vault.resolve``. Pointers minted before that change named
    the record reader instead; both shapes match :data:`_POINTER_RE`.
    """
    return (
        f"[{POINTER_PREFIX}:{sensitivity_class}:{record_id} — value withheld; "
        "read this page with include_sensitive=true to resolve]"
    )


def _discard_marker(sensitivity_class: str) -> str:
    """The fixed text that replaces a discarded value: the class, and that it was not stored.

    Carries nothing derived from the value, the source or the span.
    """
    return f"[{POINTER_PREFIX}:{sensitivity_class} — value not stored (discarded)]"


def _render_vault_record(
    *, record_id: str, sensitivity_class: str, source_ref: str, value: str
) -> str:
    meta: dict[str, Any] = {
        "record_id": record_id,
        "sensitivity_class": sensitivity_class,
        SENSITIVITY_ROUTED_FLAG: True,
        "source_ref": source_ref,
        "created": date.today().isoformat(),
    }
    body = (
        f"Sensitive value routed off raw intake {source_ref!r} to the secret "
        "vault (issue athenaeum#1023). This record is outside the corpus: "
        "not embedded, recalled, or merge-eligible.\n\n"
        f"{value}\n"
    )
    return render_frontmatter(meta) + "\n" + body


def _route_one(
    *,
    raw_ref: str,
    sensitivity_class: str,
    start: int,
    end: int,
    value: str,
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    probe_collisions: bool = False,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> str:
    decision = _class_decision(sensitivity_class, config)
    if decision.discarded:
        # One branch, at the point the resolver is asked where to write: a
        # discarded class writes no record. Only the rule's counter moves.
        note_discard(decision.rule)
        return _discard_marker(sensitivity_class)
    res = storage.merge_legacy(store, knowledge_root=knowledge_root)
    record_id = _record_id_for(raw_ref, sensitivity_class, start, end)
    if probe_collisions:
        record_id = _collision_free_record_id(
            record_id,
            value=value,
            vault=_vault_root_for_class(sensitivity_class, config, res.store),
        )
    # Every target in order, each write idempotent (the record id is derived from
    # the span, the file is replaced whole); a failure names the target and
    # raises (athenaeum#3169).
    rendered = _render_vault_record(
        record_id=record_id,
        sensitivity_class=sensitivity_class,
        source_ref=raw_ref,
        value=value,
    )
    vaults = dict(_vault_targets_for_class(sensitivity_class, config, res.store))

    def _write(name: str) -> None:
        atomic_write_text(vaults[name] / f"{record_id}.md", rendered)

    try:
        apply_to_targets(tuple(vaults), _write)
    except StorageTargetError as exc:
        raise SensitivityRoutingError(f"{raw_ref}: {exc}") from exc
    return _pointer_text(sensitivity_class, record_id)


def route_sensitive_values(
    *,
    raw_ref: str,
    text: str,
    frontmatter: dict[str, Any] | None,
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    probe_collisions: bool = False,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> str:
    """Scan *text*, route every matching, routable value, return redacted text.

    Standalone in this slice — not yet called from anywhere in this repo
    (athenaeum#1025 wires it into the top of
    :func:`athenaeum.librarian.process_one`). *raw_ref* is a stable,
    non-secret reference to the raw file being screened (its path relative
    to the knowledge root, for example) — used only to derive each match's
    deterministic ``record_id`` (AC11) and to name the file in any raised
    error message.

    *probe_collisions* (the intake call site, athenaeum#3175) lets a caller whose
    *raw_ref* is derived from the text rather than a unique file path stay safe
    when two different values share a ref and a span: an existing record that
    holds a different value moves the id to the next free one, deterministically,
    so a retry of the same text still converges on the same record.

    Returns *text* completely unchanged when ``sensitivity.routing.enabled``
    is off (the default) or nothing routable matched — see this module's
    docstring for the full design.

    Raises :class:`SensitivityRoutingError` — never returns a partially
    redacted or silently-unredacted string — on any failure. See "AC10" in
    this module's docstring for the fail-closed contract callers rely on.
    """
    try:
        routing_cfg = resolve_sensitivity_routing(config)
    except ValueError as exc:
        raise SensitivityRoutingError(
            f"{raw_ref}: sensitivity.routing config is invalid: {exc}"
        ) from exc

    if not routing_cfg.get("enabled", False):
        return text

    refuse_unrouted_value_classes(config)

    try:
        matches = classify(text=text, frontmatter=frontmatter, config=config)
    except SensitivityConfigError as exc:
        raise SensitivityRoutingError(
            f"{raw_ref}: sensitivity classification config is invalid: {exc}"
        ) from exc

    routable: list[ClassifiedMatch] = [
        m for m in matches if _class_action(m.sensitivity_class, routing_cfg) == "route"
    ]
    if not routable:
        return text

    # AC10: fail closed on any match this stage cannot safely substitute
    # in-place — never let it fall through un-redacted.
    unresolvable = [m for m in routable if m.match.span is None]
    if unresolvable:
        classes = sorted({m.sensitivity_class for m in unresolvable})
        raise SensitivityRoutingError(
            f"{raw_ref}: {len(unresolvable)} sensitivity match(es) in class(es) "
            f"{classes} have no text span (frontmatter-field match) — "
            "field-based routing is not implemented in this slice; failing "
            "closed rather than leaving the value unredacted"
        )

    # The unresolvable check above raised on any None span, so every
    # remaining match's span is guaranteed non-None here — but that's a
    # runtime invariant across a list, which mypy cannot infer from the
    # aggregate `if unresolvable: raise`. Narrow explicitly, once, so the
    # rest of the function works with plain (start, end) tuples instead of
    # re-reading the Optional `m.match.span` at each use site.
    resolved: list[tuple[int, int, ClassifiedMatch]] = []
    for m in routable:
        span = m.match.span
        assert span is not None, (
            "unresolvable (None-span) matches were raised above"
        )
        resolved.append((span[0], span[1], m))

    # AC7: deterministic precedence for overlapping / multiply-classified spans.
    ordered = sorted(resolved, key=lambda t: (t[0], t[2].sensitivity_class))
    kept: list[tuple[int, int, ClassifiedMatch]] = []
    last_end = -1
    for start, end, m in ordered:
        if start < last_end:
            continue
        kept.append((start, end, m))
        last_end = end

    # Write every vault record BEFORE mutating any text, so a failure partway
    # through never leaves some values pointered and others still embedded
    # in a half-redacted string (AC10/AC11).
    pointers: dict[tuple[int, int], str] = {}
    res: storage.Resolved | None = None
    for start, end, m in kept:
        value = text[start:end]
        if res is None:
            res = storage.merge_legacy(store, knowledge_root=knowledge_root)
        try:
            pointer = _route_one(
                raw_ref=raw_ref,
                sensitivity_class=m.sensitivity_class,
                start=start,
                end=end,
                value=value,
                config=config,
                store=res.store,
                probe_collisions=probe_collisions,
            )
        except SensitivityRoutingError:
            raise
        except Exception as exc:
            # Deliberate broad catch: ANY vault-write failure (disk full,
            # permission error, an adapter-specific exception type this
            # module has no reason to enumerate) must become a
            # SensitivityRoutingError so the caller's fail-closed contract
            # (AC10) holds regardless of the underlying cause.
            raise SensitivityRoutingError(
                f"{raw_ref}: failed to write sensitivity class "
                f"{m.sensitivity_class!r} value to the secret vault "
                f"({type(exc).__name__}) — failing closed"
            ) from exc
        pointers[(start, end)] = pointer

    redacted = text
    for start, end, _m in sorted(kept, key=lambda t: t[0], reverse=True):
        redacted = redacted[:start] + pointers[(start, end)] + redacted[end:]
    return redacted


def class_read_authorized(
    sensitivity_class: str,
    config: dict[str, Any] | None,
    caller_audience: set[str] | None,
) -> bool:
    """Whether a caller pinned to *caller_audience* may read values of *sensitivity_class*.

    The class-level gate of the storage facade's vault join (``store.vault.resolve``): the class's
    resolved ``read_policy`` through :func:`athenaeum.models.is_page_authorized`
    (``None`` is the owner). A class the configuration does not define, or a
    configuration that cannot be resolved, is refused. A built-in class with no
    read policy (athenaeum#3304) is allowed here; the vault location's grant is
    the gate that remains.
    """
    try:
        sensitivity_class_obj = available_classes(config).get(sensitivity_class)
    except SensitivityConfigError:
        return False
    if sensitivity_class_obj is None:
        return False
    policy = sensitivity_class_obj.read_policy
    if policy is None:
        # A built-in class has no read policy (athenaeum#3304): nothing at the
        # class level limits the read; the location's own gate still decides.
        return True
    policy_meta: dict[str, Any] = {"access": policy.access, "audience": list(policy.audience)}
    return is_page_authorized(policy_meta, caller_audience)


#: Matches a pointer of either wording (see :func:`_pointer_text`): the class
#: and record id are captured; everything after the id up to ``]`` is prose.
_POINTER_RE = re.compile(
    rf"\[{POINTER_PREFIX}:([A-Za-z0-9_-]+):([0-9a-f]{{32}}) [^\]]*\]"
)
