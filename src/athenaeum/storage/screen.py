# SPDX-License-Identifier: Apache-2.0
"""Screening, adoption of dropped raw files and vault locations (athenaeum#3239).

The one place a free-text value, a routed frontmatter field and an unscreened raw
file are dealt with before anything reaches a backend. The facade
(:mod:`athenaeum.storage.facade`) calls it from ``raw.put`` (and the other
screened namespaces) and from adoption; nothing here touches a backend itself:
every write goes through a callback the facade supplies, which authorizes and
audits each location first.

**The guarantee.** A classified span whose class has no vault (a rule with
``to: []``) is replaced by the fixed discard marker in memory. The value is never
handed to a callback, so it reaches no backend, no journal, no history commit,
no snapshot and no push -- not even transiently. A class with a vault has its
record written first (:meth:`ScreenJob.apply`), then the pointer text stands in
for the span, then the facade writes the screened text. A class no rule places is
refused (athenaeum#3168), never silently discarded and never stored.

**Classifier.** :class:`Classifier` finds the spans (``classify(text, *,
page_type, source) -> list[Span]``); :mod:`athenaeum.sensitivity_routing`
implements it and :func:`athenaeum.storage.facade.open_store` injects it from
config. This module owns what happens to a span, not how it was found.

**Adoption.** A file an outside program dropped in ``raw/`` is *unadopted* until
it is screened in place by compare-and-swap and recorded in the per-installation
screened ledger (``<cache>/raw-screened/<digest>.json``, the path and format it
has always had). :class:`RawScreening` answers "is this unadopted"; the facade
hides unadopted files from ``raw.list`` and leaves them out of ``history.commit``,
``snapshot`` and ``sync.push``.

**Vault layout.** A vault location holds its records in the ``pages`` namespace
of its backend at ``sensitivity/<class>/<record id>.md``, which is the path they
have always been written to (:func:`unowned_record_key`, alias :func:`vault_record_key`);
the off-corpus ledger shard is ``_verdicts/<month>.jsonl`` there too
(:func:`off_corpus_ledger_key`). A record owned by a page has a second form,
``records/<page type>/<uid>/<record id>.md`` (:func:`owner_record_key`, athenaeum#3664);
this module only builds and validates that key, and nothing writes it yet. Nothing moves
on disk (athenaeum#3227 relocates).

Layering: the storage seam (tier 3). It must not import an access module or
:mod:`athenaeum.sensitivity_routing`.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import yaml

from athenaeum.config_core import StorageConfigError
from athenaeum.intake_settings import (
    resolve_non_intake_sources,
    resolve_raw_file_max_bytes,
)
from athenaeum.models import has_unreadable_frontmatter, parse_frontmatter, render_frontmatter
from athenaeum.page_labels import held_back, labelled
from athenaeum.privacy_rules import PageRule, PageRules, label_key, page_rules
from athenaeum.storage import ledger_text, local
from athenaeum.storage.backend import Key
from athenaeum.storage.markers import (  # the facade reads these names from here
    POINTER_PREFIX as POINTER_PREFIX,
)
from athenaeum.storage.markers import (
    POINTER_RE,
    discard_marker,
    field_class_name,
    field_record_id_for,
    missing_rule_message,
    pointer_text,
)
from athenaeum.storage.markers import (
    SENSITIVITY_ROUTED_FLAG as SENSITIVITY_ROUTED_FLAG,
)
from athenaeum.storage.markers import field_text as _field_text
from athenaeum.storage.markers import record_id_for as _record_id_for
from athenaeum.storage.markers import (
    render_vault_record as render_vault_record,
)
from athenaeum.storage.raw_hold import STATE_HELD, STORE_RAW_DIRNAME, is_engine_file
from athenaeum.storage.routing import (
    EXCLUDED,
    RemovedRoutingKeysError,
    StorageAdapter,
    available_adapters,
    configured_routes,
    label_rules,
    note_discard,
    route_for,
    route_for_sensitivity_class,
)
from athenaeum.storage.vault_records import (
    MAX_ID_PROBES,
    candidate_record_id,
)
from athenaeum.storage.vault_records import (  # re-exported: facade reads it from here
    value_from_vault_body as value_from_vault_body,
)
from athenaeum.storage_settings import (
    resolve_hold_unscreened_raw,
    resolve_sensitivity_routing,
    resolve_storage_mapping,
)

__all__ = [
    "AdoptionReport",
    "Classifier",
    "OFF_CORPUS_LEDGER_DIR",
    "OWNED_RECORD_DIR",
    "PageOwner",
    "REVEALED_MARK",
    "RawScreening",
    "ScreenJob",
    "ScreeningError",
    "Span",
    "VAULT_RECORD_DIR",
    "build_job",
    "hold_active",
    "hold_requested",
    "ledger_filename",
    "needs_processing",
    "off_corpus_ledger_key",
    "owner_of",
    "owner_record_key",
    "out_of_scope_sources",
    "refuse_revealed",
    "routing_enabled",
    "rules_configured",
    "screen_ledger",
    "unowned_record_key",
    "vault_read_targets",
    "vault_record_key",
    "whole_page_types",
]

#: The directory under a vault location's root every record lives in.
VAULT_RECORD_DIR = "sensitivity"
#: The directory a page-owned record lives in, ``records/<page type>/<uid>/<id>.md``.
OWNED_RECORD_DIR = "records"
#: The off-corpus verdict-ledger shard's directory under the off-corpus root.
OFF_CORPUS_LEDGER_DIR = "_verdicts"

LEDGER_KIND = "raw_screened"
RAW_DIRNAME = "raw"
ANSWERS_SOURCE = "answers"
STATE_SCREENED = "screened"
STATE_PROCESSED = "processed"

#: The formats are defined once, in :mod:`athenaeum.storage.markers` (athenaeum#3523);
#: these names are the ones this module and the facade have always read.
_POINTER_RE = POINTER_RE
RECORD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
CLASS_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MAX_ID_PROBES = MAX_ID_PROBES


class ScreeningError(Exception):
    """A value could not be screened safely. Never carries a value or raw content."""


#: Prefixed to each value :meth:`~athenaeum.storage.facade.VaultSpace.resolve` reveals
#: (an invisible separator, so the delivered text reads the same). The write seam
#: refuses any text that carries it (:func:`refuse_revealed`): a revealed value that
#: was edited and written back would be routed to a new record by its offsets and
#: orphan the old one (athenaeum#3524).
REVEALED_MARK = "\u2063"


class HeldFileError(ScreeningError, OSError):
    """A write to a dropped file no principal is named for (athenaeum#3293).

    Also an ``OSError``: it is a file that cannot be written, and a pass that leaves one
    such file and goes on must do the same for this one.
    """


def refuse_revealed(text: str, what: str) -> None:
    """Raise :class:`ScreeningError` when *text* carries a revealed value's mark."""
    if REVEALED_MARK in text:
        raise ScreeningError(
            f"{what} carries a value revealed from a vault; revealed text is never "
            "written back (write the text as delivered, pointers in place)"
        )


@dataclass(frozen=True)
class Span:
    """A classified stretch of text: ``text[start:end]`` is a value of class *cls*."""

    cls: str
    start: int
    end: int


@runtime_checkable
class Classifier(Protocol):
    """Finds the spans of a text a rule may act on. Pure: no file or network I/O."""

    def classify(self, text: str, *, page_type: str | None, source: str | None) -> list[Span]:
        """The spans of *text*. A classifier that also accepts a ``frontmatter`` keyword
        is handed the note's own metadata, as the legacy screen hands it to a recogniser."""
        ...


def _takes_frontmatter(classifier: Classifier) -> bool:
    try:
        params = inspect.signature(classifier.classify).parameters
    except (TypeError, ValueError):
        return False
    return "frontmatter" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


# ---------------------------------------------------------------------------
# What is configured
# ---------------------------------------------------------------------------


def rules_configured(config: dict[str, Any] | None) -> bool:
    """True when at least one routing or discard rule is configured.

    A rule is ``sensitivity.routing.enabled`` (value routing), any ``storage.routes`` entry,
    or a privacy rule that picks whole pages. A configuration that cannot be read counts as
    configured, so the hold errs toward keeping values out of commits.
    """
    try:
        if resolve_sensitivity_routing(config).get("enabled", False):
            return True
    except ValueError:
        return True
    if labelled(config):  # athenaeum#4490: a stricter note is never committed in raw/
        return True
    try:
        return bool(configured_routes(config) or page_rules(config))
    except StorageConfigError:
        return True


def routing_enabled(config: dict[str, Any] | None) -> bool:
    """Whether free-text value routing is on; an unreadable setting reads as on (fail closed)."""
    try:
        return bool(resolve_sensitivity_routing(config).get("enabled", False))
    except ValueError:
        return True


def hold_requested(config: dict[str, Any] | None) -> bool:
    """``librarian.hold_unscreened_raw`` (default on); an unreadable value reads as on."""
    try:
        return resolve_hold_unscreened_raw(config)
    except StorageConfigError:
        return True


def hold_active(config: dict[str, Any] | None) -> bool:
    """The hold is on AND at least one rule exists; with no rule nothing is held."""
    return hold_requested(config) and rules_configured(config)


#: What :func:`whole_page_types` returns for rules that cannot be read: every raw file is held.
#: Not a possible page type (those start with a letter).
HOLD_ALL = "*"


def whole_page_types(config: dict[str, Any] | None) -> frozenset[str]:
    """Page types a rule routes or discards whole (so a raw of that type cannot be screened)."""
    types: set[str] = set()
    try:
        for route in configured_routes(config):
            if route.page_type is not None and route.fields is None:
                types.add(route.page_type)
        adapters = available_adapters(config)
        for page_type, adapter_name in resolve_storage_mapping(config).items():
            adapter = adapters.get(adapter_name)
            if adapter is not None and not adapter.corpus_policy.in_corpus:
                types.add(page_type)
    except StorageConfigError:
        # Rules that cannot be read: hold every raw file (``HOLD_ALL`` is no page type).
        return frozenset({HOLD_ALL})
    return frozenset(types)


def needs_processing(
    meta: Mapping[str, Any],
    whole: frozenset[str],
    labels: PageRules = PageRules(),
    *,
    stricter: bool = False,
) -> bool:
    """A raw that cannot be screened without being processed.

    On an installation that routes or discards a whole page type: a file with no
    declared page type and a file whose declared type is one of those page types. The same
    holds for the label where a privacy rule picks pages by label (athenaeum#4486).
    """
    if stricter:  # athenaeum#4490, :func:`athenaeum.page_labels.held_back`
        return True
    if labels.label_may_select(meta):
        return True
    if not whole:
        return False
    if HOLD_ALL in whole:
        return True
    declared = str(meta.get("type") or "").strip()
    return not declared or declared in whole


def _said(text: str, key: str) -> tuple[list[dict[str, Any]], bool]:
    """The frontmatter of *text*, and whether its label cannot be told.

    For frontmatter YAML cannot read, what its lines say of *key* and of ``type``, so that a
    mistake in another line hides no label. A line with *key* whose value is not on it, such
    as a list below it, is a label that cannot be told."""
    if not has_unreadable_frontmatter(text):
        return [parse_frontmatter(text)[0] or {}], False
    head = re.split(r"^---[ \t]*$", text.lstrip("\ufeff \t\r\n")[3:], maxsplit=1, flags=re.M)[0]
    found: list[dict[str, Any]] = []
    unknown = False
    for indent, name, value in re.findall(r"^([ \t]*)([^\s:#]+)[ \t]*:[ \t]*(.*)$", head, re.M):
        name = name.strip("\"'")
        is_label = name == key and not indent
        if not is_label and name != "type":
            continue
        try:
            said = yaml.safe_load(value)
        except yaml.YAMLError:
            said = None
        unknown = unknown or (is_label and not label_key(said))
        found.append({name: value.strip() if said is None else said})
    return found, unknown


def raw_file_rules(rules: PageRules, name: str, text: str) -> tuple[PageRule, ...]:
    """The page rules that pick the raw file *name* with *text*, by its label at the top level
    or by a type it says: its own, the one in ``metadata``, or for a memory file the kind its
    name starts with (athenaeum#4486). A label that cannot be told is every rule's."""
    if not rules:
        return ()
    metas, unknown = _said(text, rules.key)
    kinds: list[Any] = [name.partition("_")[0]] if "_" in name else []
    for meta in metas:
        nested = meta.get("metadata")
        kinds.append(nested.get("type") if isinstance(nested, Mapping) else nested)
    said = (*metas, *({"type": kind} for kind in kinds if isinstance(kind, str)))
    found = [rule for meta in said for rule in rules.rules_for(meta)]
    if unknown:
        found.extend(rule for rule in rules.rules if rule.label is not None)
    return tuple(dict.fromkeys(found))


#: File names auto-memory discovery never reads.
AUTO_MEMORY_SKIP_NAMES: frozenset[str] = frozenset({"MEMORY.md"})


def out_of_scope_sources(config: dict[str, Any] | None) -> frozenset[str]:
    """Raw source directories that are neither screened nor held: the ones raw
    discovery skips whole, and so the ones a queued question never acts in."""
    return frozenset({ANSWERS_SOURCE, STORE_RAW_DIRNAME, *resolve_non_intake_sources(config)})


# ---------------------------------------------------------------------------
# Vault layout
# ---------------------------------------------------------------------------


def unowned_record_key(sensitivity_class: str, record_id: str) -> Key:
    """The key of a record no page owns: ``pages:sensitivity/<class>/<id>.md`` in its location."""
    return Key("pages", f"{VAULT_RECORD_DIR}/{sensitivity_class}/{record_id}.md")


#: The long-standing name of :func:`unowned_record_key`.
vault_record_key = unowned_record_key

#: Canonical page-type grammar: lowercase, starts with a letter (so ``_schema`` is refused), at
#: most 64 characters; case can never make two spellings of one type on a case-sensitive disk.
_PAGE_TYPE_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_OWNER_UID_RE = re.compile(r"^(?:[0-9a-f]{8}|[0-9a-f]{16})$")
_RECORD_ID_RE = re.compile(r"^[0-9a-f]{32}$")


@dataclass(frozen=True)
class PageOwner:
    """The page a vault record belongs to: its page type and uid, both validated.

    Neither value is ever joined into a path unchecked, so ``..`` or a separator in a
    page's frontmatter cannot build a key outside ``records/`` (athenaeum#3664).
    """

    page_type: str
    uid: str

    def __post_init__(self) -> None:
        if not isinstance(self.page_type, str) or not _PAGE_TYPE_RE.fullmatch(self.page_type):
            raise ScreeningError(f"{self.page_type!r} is not a page type a record can be owned by")
        if not isinstance(self.uid, str) or not _OWNER_UID_RE.fullmatch(self.uid):
            raise ScreeningError(f"{self.uid!r} is not a page uid (8 or 16 lowercase hex)")


def owner_of(frontmatter: Mapping[str, Any] | None) -> PageOwner | None:
    """The page a record belongs to, read from that page's own frontmatter (athenaeum#3664).

    The page type and uid come from the page being read (``type:`` and ``uid:``), never
    from a pointer, which carries only a class and a record id. ``None`` when the page
    names no valid owner (no type, no uid, or one that is not a canonical page type or
    uid), so the caller falls back to the unowned location.
    """
    if not isinstance(frontmatter, Mapping):
        return None
    try:
        return PageOwner(
            str(frontmatter.get("type") or "").strip(),
            str(frontmatter.get("uid") or "").strip(),
        )
    except ScreeningError:
        return None


def owner_record_key(owner: PageOwner, record_id: str) -> Key:
    """The key of a record owned by a page: ``pages:records/<page type>/<uid>/<id>.md``."""
    if not isinstance(owner, PageOwner):
        raise ScreeningError("a record owner must be a PageOwner")
    if not isinstance(record_id, str) or not _RECORD_ID_RE.fullmatch(record_id):
        raise ScreeningError(f"{record_id!r} is not a record id (32 lowercase hex)")
    return Key("pages", f"{OWNED_RECORD_DIR}/{owner.page_type}/{owner.uid}/{record_id}.md")


def off_corpus_ledger_key(month: str) -> Key:
    """The key of the off-corpus verdict-ledger shard of *month* (``YYYY-MM``)."""
    return Key("pages", f"{OFF_CORPUS_LEDGER_DIR}/{month}.jsonl")


def next_record_id(base: str, probe: int) -> str:
    """The deterministic id after *base* for collision probe *probe* (0 is *base*)."""
    if probe >= _MAX_ID_PROBES:
        raise ScreeningError("no free vault record id after 64 probes -- failing closed")
    return candidate_record_id(base, probe)


def vault_read_targets(sensitivity_class: str, config: dict[str, Any] | None) -> tuple[str, ...]:
    """The locations a class's records are read from: its rule's targets, else ``excluded``.

    A class no rule places keeps reading from the built-in location its records
    were written to before athenaeum#3168.
    """
    try:
        decision = route_for_sensitivity_class(sensitivity_class, config) or route_for(
            sensitivity_class, config=config
        )
    except StorageConfigError:
        return ()
    if decision.rule is None:
        return (EXCLUDED.name,)
    return decision.targets


# ---------------------------------------------------------------------------
# The screen
# ---------------------------------------------------------------------------

#: ``store(targets, class, base record id, value, source ref) -> record id used``.
VaultStore = Callable[[tuple[str, ...], str, str, str, str], str]


def _vault_targets(
    decision_targets: tuple[str, ...],
    adapters: Mapping[str, StorageAdapter],
    locations: frozenset[str],
    what: str,
) -> tuple[str, ...]:
    for name in decision_targets:
        adapter = adapters.get(name)
        if adapter is None or name not in locations:
            raise ScreeningError(f"{what}: storage location {name!r} is not available")
        if adapter.corpus_policy.in_corpus:
            raise ScreeningError(
                f"{what}: location {name!r} participates in the corpus -- refusing to "
                "route a sensitive value there (fail closed)"
            )
    return decision_targets


@dataclass
class _SpanItem:
    cls: str
    start: int
    end: int
    targets: tuple[str, ...]  # empty: discarded
    rule: str | None


@dataclass
class _FieldItem:
    key: str
    value: Any
    targets: tuple[str, ...]  # empty with ``discard``: dropped
    discard: bool
    rule: str | None


@dataclass
class ScreenJob:
    """What screening one text will do. Built without touching any backend."""

    text: str
    preamble: str
    body: str
    meta: dict[str, Any]
    page_type: str | None
    raw_ref: str
    spans: list[_SpanItem] = field(default_factory=list)
    fields: list[_FieldItem] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.spans or self.fields)

    @property
    def vault_locations(self) -> tuple[str, ...]:
        """Every vault the job will write, in first-use order (to authorize before any write)."""
        seen: dict[str, None] = {}
        items: list[_SpanItem | _FieldItem] = [*self.spans, *self.fields]
        for item in items:
            for name in item.targets:
                seen.setdefault(name)
        return tuple(seen)

    def apply(self, store: VaultStore) -> str:
        """Write every vault record, then return the screened text. Fail closed.

        Records are written for every span and field BEFORE any text is
        replaced, so a failure part way leaves the caller with nothing to write.
        A discarded value is never passed to *store*.
        """
        if not self.changed:
            return self.text
        pointers: dict[tuple[int, int], str] = {}
        for item in self.spans:
            if not item.targets:
                note_discard(item.rule)
                pointers[(item.start, item.end)] = discard_marker(item.cls)
                continue
            base = _record_id_for(self.raw_ref, item.cls, item.start, item.end)
            value = self.body[item.start : item.end]
            rid = store(item.targets, item.cls, base, value, self.raw_ref)
            pointers[(item.start, item.end)] = pointer_text(item.cls, rid)
        new_meta: dict[str, Any] = {}
        field_by_key = {f.key: f for f in self.fields}
        for key, value in self.meta.items():
            item_f = field_by_key.get(str(key))
            if item_f is None:
                new_meta[key] = value
            elif item_f.discard:
                note_discard(item_f.rule)
            elif isinstance(value, str) and _POINTER_RE.fullmatch(value.strip()):
                new_meta[key] = value  # already a pointer: screening is idempotent
            else:
                cls = field_class_name(self.page_type or "")
                base = field_record_id_for(self.raw_ref, cls, str(key))
                rid = store(item_f.targets, cls, base, _field_text(value), self.raw_ref)
                new_meta[key] = pointer_text(cls, rid)
        redacted = self.body
        for start, end in sorted(pointers, reverse=True):
            redacted = redacted[:start] + pointers[(start, end)] + redacted[end:]
        if self.fields:
            return render_frontmatter(new_meta) + "\n" + redacted
        return self.preamble + redacted


def build_job(
    text: str,
    *,
    config: dict[str, Any] | None,
    classifier: Classifier | None,
    adapters: Mapping[str, StorageAdapter],
    locations: frozenset[str],
    raw_ref: str,
    page_type: str | None = None,
    source: str | None = None,
    fields: bool = False,
) -> ScreenJob | None:
    """Decide what screening *text* does; ``None`` when nothing applies.

    *fields* applies the ``storage.routes`` rules of the note's declared ``type``
    to its frontmatter (raw and quarantine; a page's own fields are routed when
    it is resolved). Classification is pure, so this reads no backend. Raises
    :class:`ScreeningError` on anything that cannot be screened safely.
    """
    meta, body = parse_frontmatter(text)
    preamble = text[: len(text) - len(body)]
    declared = str(meta.get("type") or "").strip() or None
    job = ScreenJob(text, preamble, body, dict(meta), declared if fields else page_type, raw_ref)

    if fields and declared:
        try:
            if not route_for(declared, config=config).discarded:
                for key in meta:
                    decision = route_for(declared, str(key), config=config)
                    if decision.discarded and decision.rule is not None:
                        job.fields.append(_FieldItem(str(key), meta[key], (), True, decision.rule))
                    elif decision.targets:
                        targets = _vault_targets(
                            decision.targets, adapters, locations, f"field {str(key)!r}"
                        )
                        job.fields.append(_FieldItem(str(key), meta[key], targets, False, None))
        except RemovedRoutingKeysError:
            raise  # writing the note unscreened would put values on disk (athenaeum#3173)
        except StorageConfigError as exc:
            # Not "no rule": the note would keep its routed values. Fail closed.
            raise ScreeningError(f"storage.routes is invalid: {exc}") from exc

    if classifier is not None:
        extra: dict[str, Any] = {}
        if _takes_frontmatter(classifier):
            extra["frontmatter"] = dict(meta)
        found = classifier.classify(body, page_type=job.page_type, source=source, **extra)
        kept_end = -1
        for span in sorted(found, key=lambda s: (s.start, s.cls)):
            if span.start < kept_end:
                continue  # an overlapping, later span: the first-sorted one names the value
            kept_end = span.end
            try:
                decision = route_for_sensitivity_class(span.cls, config) or route_for(
                    span.cls, config=config
                )
            except StorageConfigError as exc:
                raise ScreeningError(
                    f"sensitivity class {span.cls!r} storage rules are invalid"
                ) from exc
            if decision.rule is None:
                raise ScreeningError(missing_rule_message(span.cls))
            targets = (
                ()
                if decision.discarded
                else _vault_targets(
                    decision.targets, adapters, locations, f"sensitivity class {span.cls!r}"
                )
            )
            job.spans.append(_SpanItem(span.cls, span.start, span.end, targets, decision.rule))
    return job if job.changed else None


# ---------------------------------------------------------------------------
# Ledger rows
# ---------------------------------------------------------------------------


@dataclass
class _LedgerSlot:
    """One free-text string of a ledger row, and what screening it will do."""

    row: dict[str, Any]
    path: list[str | int]
    job: ScreenJob


def _string_leaves(value: Any, path: list[str | int]) -> list[tuple[list[str | int], str]]:
    if isinstance(value, str):
        return [(path, value)]
    if isinstance(value, list):
        return [leaf for i, item in enumerate(value) for leaf in _string_leaves(item, [*path, i])]
    if isinstance(value, dict):
        return [leaf for k, item in value.items() for leaf in _string_leaves(item, [*path, str(k)])]
    return []


def _dict_keys(value: Any) -> list[str]:
    """Every key of every dict nested in *value* (a key is text too, and is stored)."""
    if isinstance(value, list):
        return [k for item in value for k in _dict_keys(item)]
    if isinstance(value, dict):
        return [str(k) for k in value] + [k for item in value.values() for k in _dict_keys(item)]
    return []


def _replace_at(root: Any, path: list[str | int], new: str) -> None:
    for step in path[:-1]:
        root = root[step]
    root[path[-1]] = new


def screen_ledger(
    text: str,
    *,
    name: str,
    config: dict[str, Any] | None,
    classifier: Classifier | None,
    adapters: Mapping[str, StorageAdapter],
    locations: frozenset[str],
    authorize: Callable[[tuple[str, ...]], object],
    store: VaultStore,
) -> str:
    """Screen the JSON-lines *text* appended to (or written as) ledger *name*.

    The fields :func:`athenaeum.storage.ledger_text.free_text_fields` declares are
    screened as free text: a private value is routed to its vault or replaced by the
    discard marker. A value in any other field is **refused**
    (:class:`ScreeningError`, naming the class and the field, never the value): the
    ledger's writer declared no free text there. Every vault the row set will write is
    passed to *authorize* before the first record is stored. A row that needs no
    change is kept byte for byte; a changed one is re-serialised as
    :class:`athenaeum.storage.local.Ledger` does. A private value in a *key* (top level or
    nested, in a declared field or not) is refused too: a key cannot be swapped for a
    pointer without changing the row's shape. With no *classifier* the text is
    returned unchanged. A value split across two strings of one row is not detected.
    """
    if classifier is None:
        return text
    lines, rows, slots = _ledger_slots(
        text,
        name=name,
        config=config,
        classifier=classifier,
        adapters=adapters,
        locations=locations,
    )
    if not slots:
        return text
    vaults: dict[str, None] = {}
    for slot in slots:
        for vault in slot.job.vault_locations:
            vaults.setdefault(vault)
    if vaults:
        authorize(tuple(vaults))
    for slot in slots:
        screened = slot.job.apply(store)
        _replace_at(slot.row, slot.path, screened[1:])
    changed = {id(slot.row) for slot in slots}
    for number, row in rows.items():
        if id(row) in changed:
            lines[number] = json.dumps(row, ensure_ascii=False, sort_keys=True)
    return "\n".join(lines)


def _ledger_slots(
    text: str,
    *,
    name: str,
    config: dict[str, Any] | None,
    classifier: Classifier,
    adapters: Mapping[str, StorageAdapter],
    locations: frozenset[str],
) -> tuple[list[str], dict[int, dict[str, Any]], list[_LedgerSlot]]:
    """What :func:`screen_ledger` will do to *text*, decided without storing anything.

    Returns the lines, the parsed rows by line number and one slot per free-text string
    that screening changes; raises :class:`ScreeningError` where :func:`screen_ledger`
    refuses. Pure: classification only, so the view's privacy audit (athenaeum#3522) can
    ask what a write would do without doing it.
    """
    declared = ledger_text.free_text_fields(name)
    every = ledger_text.ALL in declared
    lines = text.split("\n")
    rows: dict[int, dict[str, Any]] = {}
    slots: list[_LedgerSlot] = []
    for number, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError as exc:
            raise ScreeningError(f"ledgers:{name} line {number + 1} is not JSON") from exc
        if not isinstance(row, dict):
            raise ScreeningError(f"ledgers:{name} line {number + 1} is not a JSON object")
        rows[number] = row
        # A key is stored as it is and cannot be replaced by a pointer without changing the
        # row's shape, so a private value in any key, declared field or not, refuses.
        for key_text in [*map(str, row), *(k for v in row.values() for k in _dict_keys(v))]:
            found = classifier.classify(key_text, page_type=None, source=None)
            if found:
                classes = sorted({span.cls for span in found})
                raise ScreeningError(
                    f"ledgers:{name} line {number + 1}: a key holds a value of class {classes}; "
                    "a key cannot be screened (athenaeum.storage.ledger_text)"
                )
        for key, value in row.items():
            free = every or key in declared
            for path, leaf in _string_leaves(value, [key]):
                if not free:
                    found = classifier.classify(leaf, page_type=None, source=None)
                    if found:
                        classes = sorted({span.cls for span in found})
                        raise ScreeningError(
                            f"ledgers:{name}: field {key!r} holds a value of class {classes} "
                            "but is not declared free text for this ledger "
                            "(athenaeum.storage.ledger_text)"
                        )
                    continue
                # A leading newline keeps a string that starts with ``---`` from being
                # read as frontmatter, which is never scanned.
                job = build_job(
                    "\n" + leaf,
                    config=config,
                    classifier=classifier,
                    adapters=adapters,
                    locations=locations,
                    raw_ref=f"ledgers:{name}#{number}.{'.'.join(map(str, path))}",
                )
                if job is not None:
                    slots.append(_LedgerSlot(row, path, job))
    return lines, rows, slots


# ---------------------------------------------------------------------------
# Adoption
# ---------------------------------------------------------------------------


@dataclass
class AdoptionReport:
    """The outcome of one adoption pass. Names only, never a value."""

    adopted: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    needs_processing: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    #: Dropped files the stamper holds back because no one can be named for them
    #: (athenaeum#3293). They stay where they are, unadopted.
    quarantined: list[str] = field(default_factory=list)

    @property
    def unadopted(self) -> list[str]:
        return sorted({*self.needs_processing, *self.failed, *self.quarantined})


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ledger_filename(knowledge_root: Path | str) -> str:
    """``<digest>.json``: one ledger per installation, named from its resolved root."""
    key = hashlib.sha256(str(Path(knowledge_root).resolve()).encode("utf-8")).hexdigest()[:16]
    return f"{key}.json"


class RawScreening:
    """The screened-state ledger and scope of one installation's raw intake.

    Ledger entries are ``raw/<name> -> {sha, state}``: the sha256 of the screened
    bytes. A file whose bytes no longer match is unadopted again. Losing the
    ledger loses nothing: adopting a screened file changes nothing.
    """

    def __init__(
        self,
        config: dict[str, Any] | None,
        knowledge_root: Path | str,
        *,
        cache_dir: Path | str | None = None,
    ) -> None:
        self.config = config
        self.knowledge_root = Path(knowledge_root)
        self._cache_dir = cache_dir
        self._excluded = out_of_scope_sources(config)
        self.active = hold_active(config)
        self.max_bytes = resolve_raw_file_max_bytes(config)
        self.whole = whole_page_types(config)
        self.labels = label_rules(config)
        self._filename = ledger_filename(self.knowledge_root)

    @staticmethod
    def sha(data: bytes) -> str:
        return _sha(data)

    def in_scope(self, name: str) -> bool:
        """Whether the raw object *name* (``<source>/<file>`` or ``<file>``) is intake."""
        head, sep, _rest = name.partition("/")
        return not sep or head not in self._excluded

    def load(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(
                local.area(LEDGER_KIND, cache_dir=self._cache_dir).read(self._filename).decode()
            )
        except (OSError, ValueError):
            return {}
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, dict):
            return {}
        return {
            rel: entry
            for rel, entry in files.items()
            if isinstance(entry, dict) and isinstance(entry.get("sha"), str)
        }

    def save(self, ledger: dict[str, dict[str, str]]) -> None:
        body = json.dumps({"version": 1, "files": ledger}, sort_keys=True, indent=0) + "\n"
        local.area(LEDGER_KIND, cache_dir=self._cache_dir).put(self._filename, body.encode())

    def mark(self, name: str, sha: str, state: str = STATE_SCREENED) -> None:
        ledger = self.load()
        ledger[f"{RAW_DIRNAME}/{name}"] = {"sha": sha, "state": state}
        self.save(ledger)

    def written_state(self, name: str, data: bytes) -> str:
        """The ledger state of *data*, which the store writes as *name*: held out of commits
        when a privacy rule for whole pages picks it, or may (athenaeum#4486). A file already
        released, which such a rule does not itself pick, stays released."""
        if not self.labels or is_engine_file(name):
            return STATE_SCREENED
        try:
            meta = parse_frontmatter(data.decode("utf-8"))[0]
        except UnicodeDecodeError:
            return STATE_HELD
        if not needs_processing(meta, self.whole, self.labels):
            return STATE_SCREENED
        before = self.load().get(f"{RAW_DIRNAME}/{name}", {}).get("state", STATE_HELD)
        return STATE_HELD if self.labels.rule_for(meta) is not None else before

    def is_unadopted(
        self, name: str, data: bytes | None, ledger: dict[str, dict[str, str]] | None = None
    ) -> bool:
        """Whether *name* with bytes *data* is neither screened nor processed.

        ``data`` of ``None`` (the bytes could not be read) cannot be proven
        screened, so it is unadopted. Always ``False`` with no active hold.
        """
        if not self.active or not self.in_scope(name):
            return False
        entry = (self.load() if ledger is None else ledger).get(f"{RAW_DIRNAME}/{name}")
        if entry is None or data is None:
            return True
        return entry.get("sha") != _sha(data)

    def hold(self) -> Callable[[Path, list[str]], list[str]]:
        """The whole-directory-commit hold the git backend consults (athenaeum#3178)."""

        switch = hold_requested(self.config)

        def held(repo: Path, rel_paths: list[str]) -> list[str]:
            ledger = self.load()
            out: list[str] = []
            for rel in rel_paths:
                if not rel.startswith(RAW_DIRNAME + "/"):
                    continue
                name = rel[len(RAW_DIRNAME) + 1 :]
                path = Path(repo) / rel
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    data: bytes | None = path.read_bytes()
                except OSError:
                    data = None
                # athenaeum#4490: a stricter note is held whatever the switch says.
                stricter = data is None or held_back(self.config, data.decode("utf-8", "replace"))
                state = ledger.get(rel, {}).get("state")
                if labelled(self.config) and stricter and self.in_scope(name):
                    out.append(rel)
                elif switch and (state == STATE_HELD or self.is_unadopted(name, data, ledger)):
                    out.append(rel)
                    out.append(rel)
            return out

        return held
