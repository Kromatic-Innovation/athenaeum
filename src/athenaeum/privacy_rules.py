# SPDX-License-Identifier: Apache-2.0
"""Privacy rules: what a kind of information is, and the one place it goes (athenaeum#3998).

A rule has a name, a description for the librarian, optional detectors and exactly
one destination (``to``). A rule with ``select`` is a **page rule** (athenaeum#4486): it
picks whole pages by label or type and sends them to one store. This module parses and
validates the rules, returns the ones in effect (:func:`active_rules`) and says which of
their detectors match a text (:func:`detect`). A detector only flags: nothing here moves
or removes a value.

It is pure apart from reading the shipped rule's description from the package. The
checks that need storage locations take them as arguments
(:func:`check_destinations`), so this module never imports the routing layer.
"""

from __future__ import annotations

import functools
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import yaml

from athenaeum.config_core import StorageConfigError
from athenaeum.contact_patterns import is_joined_address, is_service_address
from athenaeum.page_labels import STRICTER_NOTE, parse_labels
from athenaeum.schemas import WikiBase
from athenaeum.sensitivity import (
    SensitivityConfigError,
    available_classes,
    available_recognizers,
)
from athenaeum.storage import local
from athenaeum.storage_settings import (
    CONTACT_DETAILS_CLASS,
    DEFAULT_CONTACT_RULE_FIELDS,
    resolve_contact_details,
    resolve_privacy_rules,
    resolve_sensitivity_routing,
    resolve_storage_mapping,
)

__all__ = [
    "CLEAR",
    "DEFAULT_RULE_NAME",
    "Hit",
    "MATCH",
    "PageRule",
    "PageRules",
    "PrivacyRule",
    "PrivacyRuleError",
    "UNSURE",
    "active_rules",
    "awake_rules",
    "default_place",
    "detect",
    "holds_adapter_ids",
    "is_adapter_id",
    "may_be_private",
    "page_rules",
    "parse_rules",
    "sleeping_detectors",
]

#: What a flagged value turns out to be: this kind of information, not this kind, or
#: undecided. An undecided value is treated as private.
MATCH = "match"
CLEAR = "clear"
UNSURE = "unsure"

log = logging.getLogger(__name__)

#: The shipped rule. A rule of this name in the configuration replaces it whole.
DEFAULT_RULE_NAME = "contact-details"
DEFAULT_RULE_DETECTORS: tuple[str, ...] = ("email", "phone", "street-address")

#: A destination field that stands for several fields, all kept in one location.
_CONTACT_GROUP = "contact_details"
_FIELD_GROUPS: dict[str, tuple[str, ...]] = {_CONTACT_GROUP: DEFAULT_CONTACT_RULE_FIELDS}
#: Which field of the group a detector's match belongs in. A detector with no entry
#: (a street address) has no field of its own.
_GROUP_FIELD_OF_DETECTOR: dict[str, str] = {"email": "emails", "phone": "phones"}

#: Detectors whose values :func:`~athenaeum.pii_attribution.scrub_compiled_contact_tokens`
#: takes off the page when they stay undecided.
SCRUBBED_DETECTORS = frozenset(_GROUP_FIELD_OF_DETECTOR)

#: Fields that stay on the page: a rule for one would take it off every page.
#: A test holds this equal to the list ``athenaeum.vault_declaration`` uses.
_PAGE_ONLY_FIELDS = frozenset(WikiBase.model_fields) | {
    "access",
    "google_contact",
    "google_contact_kromatic",
    "handles_verified",
    "linkedin",
    "linkedin_url",
    "preferred_name",
}
#: Ids, times, sources and marks athenaeum itself reads. A pointer in one would break that,
#: and an id or a time can look like a number to call. No field with text of its own is here.
_ENGINE_FIELDS = frozenset(
    {
        "asserter",
        "audience",
        "audit_findings",
        "audit_version",
        "basis",
        "bucket",
        "claim_kind",
        "cluster_id",
        "data_class",
        "deprecated",
        "disposition",
        "do_not_email",
        "ephemeral",
        "folded_into",
        "last_audited",
        "memory_type",
        "merge_rejected_with",
        "merged_from",
        "needs_split",
        "on_behalf_of",
        "originSessionId",
        "originTurn",
        "origin_session_id",
        "origin_turn",
        "parent",
        "refines",
        "related",
        "retired",
        "retired_prior",
        "source_ref",
        "source_type",
        "sources",
        "status",
        "superseded_at",
        "superseded_by",
        "superseded_claim",
        "supersedes",
        "valid_from",
        "valid_until",
    }
)
#: Ids an adapter writes and athenaeum joins pages on: numbers and names of other systems. A
#: note can use these names too, so only what looks like an id is left alone in them.
_ADAPTER_IDS = frozenset(
    {
        "apollo_id",
        "apollo_organization_id",
        "drive_folder_ids",
        "external_id",
        "external_ids",
        "google_contact_id",
        "google_resource_name",
        "hubspot_id",
        "mural_board_ids",
        "raised_from",
        "slack_channels",
        "slack_user_ids",
        "source_object_id",
    }
)
#: Digits only, or one word with a letter in it: 415-555-0134 is neither.
_ID_RE = re.compile(r"[0-9]+|(?=.*[^\W\d_])[^\s@+()\[\]{}<>]+")
_RESERVED_NAMES = frozenset({STRICTER_NOTE})
_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
_RULE_KEYS = ("name", "description", "detectors", "select", "to")
_DESTINATION_KEYS = ("field", "page_type", "store")
_BLOCK_KEYS = ("rules", "labels", "rule_files", "removed_rules")
_SELECT_KEYS = ("label", "page_type")

#: The frontmatter key a page's label is read from, unless ``privacy.labels.key`` names one.
DEFAULT_LABEL_KEY = "access"
#: Compiled auto-memory: a page type with no uid that is built again from its notes.
_REBUILT_PAGE_TYPE = "auto-memory"

#: The release that refuses a sensitivity-class route (two minor releases after
#: privacy rules arrive).
CLASS_ROUTE_REMOVED_IN = "0.42.0"


def may_be_private(field: str) -> bool:
    """Whether the frontmatter *field* is one a rule could take off the page.

    Not one that belongs on every page or that athenaeum itself reads, nor a field for
    contact details, which has settings of its own.
    """
    return field not in _PAGE_ONLY_FIELDS | _ENGINE_FIELDS and field not in (
        _CONTACT_GROUP,
        *DEFAULT_CONTACT_RULE_FIELDS,
    )


def is_adapter_id(field: str, value: str) -> bool:
    """Whether *value* in the frontmatter *field* is an id of another system: digits only, or
    one word with a letter in it and without anything an email address has."""
    return holds_adapter_ids(field) and _ID_RE.fullmatch(value) is not None


def holds_adapter_ids(field: str) -> bool:
    return field in _ADAPTER_IDS


class PrivacyRuleError(StorageConfigError):
    """A privacy rule cannot be accepted. Raised at load; nothing is written."""


@dataclass(frozen=True)
class PrivacyRule:
    """One value rule. Exactly one of ``field`` and ``page_type`` is set.

    ``location`` is ``to.in``: where the field is kept. ``source`` is how messages
    name the rule. ``shipped`` marks the rule athenaeum ships, as opposed to one the
    configuration writes.
    """

    name: str
    description: str
    detectors: tuple[str, ...]
    field: str | None = None
    page_type: str | None = None
    location: str | None = None
    source: str = ""
    shipped: bool = False

    @property
    def fields(self) -> tuple[str, ...]:
        """The frontmatter fields the destination stands for."""
        if self.field is None:
            return ()
        return _FIELD_GROUPS.get(self.field, (self.field,))

    def field_of(self, detector: str) -> str | None:
        """The one field a match of *detector* belongs in, ``None`` when it has none."""
        if self.field in _FIELD_GROUPS:
            return _GROUP_FIELD_OF_DETECTOR.get(detector)
        return self.field

    @property
    def uses_default_place(self) -> bool:
        """The shipped rule, or a redefinition that keeps its destination."""
        return (
            self.name == DEFAULT_RULE_NAME
            and self.field == _CONTACT_GROUP
            and self.location is None
        )


def label_key(value: Any) -> str:
    """How two labels, or two page types, are compared: as text, without surrounding space
    or case."""
    return "" if value is None else str(value).strip().casefold()


def labels_under(key: str, meta: Mapping[str, Any] | None) -> list[Any]:
    """The labels the fields *meta* have under *key*: one, or each of a list. The one reading,
    for a page and for the note it is made of."""
    # Text or a list between two lines of dashes is no frontmatter.
    raw = meta.get(key) if isinstance(meta, Mapping) else None
    return list(raw) if isinstance(raw, list) else [raw]


#: YAML reads some plain words as true or false, so what the page says is not known any more.
_YES, _NO = frozenset({"yes", "true", "on"}), frozenset({"no", "false", "off"})


def _label_matches(rule: str, found: Any) -> bool:
    """Whether the frontmatter value *found* is the label *rule* names."""
    if isinstance(found, bool):
        return label_key(rule) in (_YES if found else _NO)
    return label_key(rule) == label_key(found)


@dataclass(frozen=True)
class PageRule:
    """One page rule: exactly one of ``label`` and ``page_type`` is set.

    A page it selects is kept whole in the location ``store``.
    """

    name: str
    store: str
    label: str | None = None
    page_type: str | None = None
    source: str = ""


@dataclass(frozen=True)
class PageRules:
    """The page rules of a configuration, and the frontmatter key that holds a label.

    The label only selects a rule. It says nothing about who may read a page, and
    nothing here writes it.
    """

    rules: tuple[PageRule, ...] = ()
    key: str = DEFAULT_LABEL_KEY

    def __bool__(self) -> bool:
        return bool(self.rules)

    def rule_for(self, meta: Mapping[str, Any] | None) -> PageRule | None:
        """The one rule that places the page with the frontmatter *meta*, or ``None``.

        A label rule comes before a type rule: the label is on that page, the type is
        general. Two rules for one label or one type name the same store, so which of them
        answers makes no difference.
        """
        return next(iter(self.rules_for(meta)), None)

    def label_may_select(self, meta: Mapping[str, Any]) -> bool:
        """Whether a label rule selects a page made of the note *meta*, or may: a note
        without a label gets that of what is read in it."""
        if all(rule.label is None for rule in self.rules):
            return False
        labelled = any(label_key(v) for v in self.labels_in(meta))
        return not labelled or any(r.label is not None for r in self.rules_for(meta))

    def labels_in(self, meta: Mapping[str, Any] | None) -> list[Any]:
        """What *meta* has under the key of the label, as :func:`labels_under` reads it."""
        return labels_under(self.key, meta)

    def rules_for(self, meta: Mapping[str, Any] | None) -> tuple[PageRule, ...]:
        """Every rule that selects the page, the one that places it first."""
        if not self.rules or not isinstance(meta, Mapping):
            return ()
        labels = [v for v in self.labels_in(meta) if label_key(v)]
        kind = label_key(meta.get("type"))
        by_label = (
            r
            for r in self.rules
            if r.label is not None and any(_label_matches(r.label, v) for v in labels)
        )
        by_type = (r for r in self.rules if kind and label_key(r.page_type) == kind)
        return (*by_label, *by_type)


@dataclass(frozen=True)
class Hit:
    """A detector of a rule matched. ``span`` is ``None`` when the detector failed.

    A failed detector is reported as a hit so that a later step treats the text as
    flagged and undecided, never as clean.
    """

    rule: str
    detector: str
    span: tuple[int, int] | None


# ---------------------------------------------------------------------------
# Parsing (no storage knowledge)
# ---------------------------------------------------------------------------


def _block(config: dict[str, Any] | None) -> dict[str, Any]:
    block = resolve_privacy_rules(config)
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise PrivacyRuleError(f"privacy must be a mapping, got {type(block).__name__}.")
    unknown = sorted(str(k) for k in block if k not in _BLOCK_KEYS)
    if unknown:
        raise PrivacyRuleError(f"privacy has unknown key(s) {unknown}. It takes rules.")
    removed = block.get("removed_rules")
    if removed is not None and not (
        isinstance(removed, list) and all(isinstance(name, str) for name in removed)
    ):
        raise PrivacyRuleError("privacy.removed_rules must be a list of rule names.")
    return block


def _label_key_of(block: dict[str, Any]) -> str:
    """``privacy.labels.key``: the frontmatter key a page's label is read from."""
    labels = block.get("labels")
    if labels is None:
        return DEFAULT_LABEL_KEY
    if not isinstance(labels, dict):
        raise PrivacyRuleError(f"privacy.labels must be a mapping, got {type(labels).__name__}.")
    ordering = {"order", "unlabelled", "private_part"}  # athenaeum#4490
    unknown = sorted(str(k) for k in labels if k != "key" and k not in ordering)
    if unknown:
        raise PrivacyRuleError(
            f"privacy.labels has {unknown}. It takes key, order, unlabelled and private_part. "
            "Remove the rest; nothing was moved."
        )
    if "key" not in labels and ordering & set(labels):
        return DEFAULT_LABEL_KEY
    key = _text(labels.get("key"))
    if key is None:
        raise PrivacyRuleError(
            "privacy.labels needs a key: the frontmatter key that holds a page's label, for "
            "example 'key: access'."
        )
    return key


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _destination(where: str, raw: Any) -> tuple[str | None, str | None, str | None]:
    """``(field, page_type, in)`` of a rule's ``to``."""
    none = PrivacyRuleError(
        f"{where} has no destination. Add one: 'to: {{field: <name>}}' or "
        "'to: {page_type: <type>}'."
    )
    if isinstance(raw, list):
        if len(raw) < 2:
            raise none
        raise PrivacyRuleError(
            f"{where} names {len(raw)} destinations. One piece of information has one place. "
            "Keep one."
        )
    if raw is None or raw == {} or raw == "":
        raise none
    if not isinstance(raw, dict):
        raise PrivacyRuleError(
            f"{where} has destination {raw!r}. A destination is one of: field, page_type."
        )
    named = [k for k in _DESTINATION_KEYS if k in raw]
    if named == ["store"]:
        raise PrivacyRuleError(
            f"{where} sends matches to a store. Only a rule that selects whole pages does: add "
            "'select: {label: <label>}' or 'select: {page_type: <type>}'."
        )
    if len(named) > 1:
        raise PrivacyRuleError(
            f"{where} names {len(named)} destinations ({', '.join(named)}). One piece of "
            "information has one place. Keep one."
        )
    allowed = {"field", "page_type"} | ({"in"} if "field" in raw else set())
    unknown = sorted(str(k) for k in raw if k not in allowed)
    if unknown:
        raise PrivacyRuleError(
            f"{where} has destination {unknown[0]!r}. A destination is one of: field, "
            "page_type." + (" 'in' goes with field only." if unknown[0] == "in" else "")
        )
    field = _text(raw.get("field"))
    page_type = _text(raw.get("page_type"))
    if (field is None and page_type is None) or page_type == "*":
        raise none
    location = None
    if "in" in raw:
        location = _text(raw["in"])
        if location is None:
            raise PrivacyRuleError(f"{where} has 'in: {raw['in']!r}'. Name one location.")
    return field, page_type, location


def _parse_page_rule(where: str, name: str, raw: dict[str, Any]) -> PageRule:
    """A rule with ``select``: which whole pages, and the one store that keeps them."""
    if name == DEFAULT_RULE_NAME:
        raise PrivacyRuleError(
            f"{where}: '{name}' is the name of the shipped rule for values. Choose another name."
        )
    select = raw["select"]
    named = [k for k in _SELECT_KEYS if isinstance(select, dict) and _text(select.get(k))]
    if len(named) != 1 or len(select) != 1:
        raise PrivacyRuleError(
            f"{where} must select by exactly one of label or page_type, written as text: "
            "'select: {label: personal}'."
        )
    to = raw.get("to")
    store = _text(to.get("store")) if isinstance(to, dict) and set(to) == {"store"} else None
    if store is None or raw.get("detectors"):
        raise PrivacyRuleError(
            f"{where} selects whole pages, so it takes 'to: {{store: <location>}}' and no "
            "detectors."
        )
    chosen = _text(select[named[0]])
    if named == ["page_type"] and label_key(chosen) in ("*", _REBUILT_PAGE_TYPE):
        raise PrivacyRuleError(
            f"{where} selects page type '{chosen}'. "
            + (
                "Name one type."
                if chosen == "*"
                else "Those pages are built again from their notes, so they cannot be moved."
            )
        )
    return PageRule(name=name, store=store, source=where, **{named[0]: chosen})


def _parse_rule(index: int, raw: Any, filename: str | None) -> PrivacyRule | PageRule:
    where = filename or f"privacy.rules[{index}]"
    if not isinstance(raw, dict):
        raise PrivacyRuleError(f"{where} must be a mapping, got {type(raw).__name__}.")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise PrivacyRuleError(
            f"{where} needs a name: lower-case letters, digits and hyphens, at most 64, "
            "starting with a letter. Add for example 'name: health'."
        )
    if filename is None:
        where = f"privacy.rules[{index}] ('{name}')"
    if name in _RESERVED_NAMES:
        raise PrivacyRuleError(f"{where}: '{name}' is reserved. Choose another name.")
    unknown = sorted(str(k) for k in raw if k not in _RULE_KEYS)
    if unknown:
        raise PrivacyRuleError(
            f"{where} has unknown key(s) {unknown}. A rule takes name, description, "
            "detectors, select and to."
        )
    if "select" in raw:
        return _parse_page_rule(where, name, raw)
    field, page_type, location = _destination(where, raw.get("to"))
    if field in _PAGE_ONLY_FIELDS:
        raise PrivacyRuleError(
            f"{where} sends matches to field '{field}', which belongs on the page. Name a "
            "field that holds only this information, for example 'to: {field: health_notes}'."
        )
    description = _text(raw.get("description"))
    if description is None:
        raise PrivacyRuleError(
            f"{where} has no description. The librarian reads it to decide what counts, so "
            "write one or two sentences saying what is and is not this kind of information."
        )
    detectors = raw.get("detectors")
    if detectors is None:
        detectors = []
    if not isinstance(detectors, list) or not all(_text(d) for d in detectors):
        raise PrivacyRuleError(
            f"{where} has detectors {detectors!r}. Write a list of names, for example "
            "'detectors: [email]'."
        )
    names = tuple(dict.fromkeys(d.strip() for d in detectors))
    known = available_recognizers(None)
    for detector in names:
        if detector not in known:
            raise PrivacyRuleError(
                f"{where} names detector {detector!r}, which is not registered. Known "
                f"detectors: {', '.join(sorted(known))}."
            )
    return PrivacyRule(
        name=name,
        description=description,
        detectors=names,
        field=field,
        page_type=page_type,
        location=location,
        source=where,
    )


def parse_rules(config: dict[str, Any] | None) -> tuple[PrivacyRule, ...]:
    """The rules for values the configuration writes, validated; empty when it writes none.

    The rules that select whole pages are checked too, and given by :func:`page_rules`.

    Raises:
        PrivacyRuleError: a rule is malformed, two rules share a name, or the block
            uses a part this version does not support.
    """
    return tuple(rule for rule in _parse_all(_block(config)) if isinstance(rule, PrivacyRule))


def page_rules(config: dict[str, Any] | None) -> PageRules:
    """The rules that select whole pages (athenaeum#4486). Raises as :func:`parse_rules`."""
    block = _block(config)
    found = tuple(rule for rule in _parse_all(block) if isinstance(rule, PageRule))
    first: dict[tuple[str | None, ...], PageRule] = {}
    for rule in found:
        chosen = tuple(None if x is None else label_key(x) for x in (rule.label, rule.page_type))
        earlier = first.setdefault(chosen, rule)
        if earlier.store != rule.store:
            what = f"label '{rule.label}'" if rule.label else f"page type '{rule.page_type}'"
            raise PrivacyRuleError(
                f"{earlier.source} sends pages with {what} to '{earlier.store}', but "
                f"{rule.source} sends them to '{rule.store}'. A page has one place. Remove one "
                "of the two, or point both at one location."
            )
    return PageRules(found, _label_key_of(block))


def _parse_all(block: dict[str, Any]) -> tuple[PrivacyRule | PageRule, ...]:
    _label_key_of(block)
    parse_labels(block)  # athenaeum#4490: a bad label rule is refused by both readers
    raw = block.get("rules")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise PrivacyRuleError(f"privacy.rules must be a list, got {type(raw).__name__}.")
    files = block.get("rule_files")
    files = files if isinstance(files, dict) else {}
    rules: dict[str, PrivacyRule | PageRule] = {}
    seen_at: dict[str, str] = {}
    for index, item in enumerate(raw):
        filename = files.get(str(index))
        rule = _parse_rule(index, item, filename)
        at = filename or f"privacy.rules[{index}]"
        if rule.name in rules:
            raise PrivacyRuleError(
                f"Two privacy rules are named '{rule.name}' ({seen_at[rule.name]} and {at}). "
                "Rename one."
            )
        rules[rule.name] = rule
        seen_at[rule.name] = at
    return tuple(rules.values())


def default_rule() -> PrivacyRule:
    """The rule athenaeum ships: today's contact recognisers as its detectors."""
    return PrivacyRule(
        name=DEFAULT_RULE_NAME,
        description=_default_description(),
        detectors=DEFAULT_RULE_DETECTORS,
        field=_CONTACT_GROUP,
        source=f"the shipped rule '{DEFAULT_RULE_NAME}'",
        shipped=True,
    )


def default_place(rule: PrivacyRule, config: dict[str, Any] | None) -> str | None:
    """Where a value of *rule* goes that has no field of its own, such as a street address.

    For the shipped rule, or one that keeps its destination, it is where the store keeps
    its contact details, the ``storage.mapping.pii`` location. ``None``: no setting says.
    """
    if not rule.uses_default_place:
        return None
    return resolve_storage_mapping(config).get(CONTACT_DETAILS_CLASS)


@functools.lru_cache(maxsize=None)
def _default_description() -> str:
    data = local.resource("athenaeum.prompts", "privacy_rule_contact_details.md")
    return data.decode("utf-8").strip()


def own_rules(config: dict[str, Any] | None) -> bool:
    """Whether the configuration writes privacy rules of its own; one that cannot be read
    counts as if it did, so that values stay out of commits (athenaeum#4561)."""
    try:
        return bool(_block(config).get("rules"))
    except StorageConfigError:
        return True


def active_rules(config: dict[str, Any] | None) -> tuple[PrivacyRule, ...]:
    """The rules in effect: the shipped rule (unless replaced), then the written ones.

    ``access.contact_details: readable`` does not remove the shipped rule: it turns
    pattern routing off, nothing else.
    """
    written = parse_rules(config)
    if any(rule.name == DEFAULT_RULE_NAME for rule in written):
        return written
    return (default_rule(), *written)


def sleeping_detectors(config: dict[str, Any] | None) -> dict[str, str]:
    """The detectors a sensitivity class routes values by now, with the class.

    While a class routes a detector's matches, every page write replaces them, whatever
    was decided about a value. So rules do not act on such a detector.
    """
    try:
        routed = _routed_classes(config)
    except (SensitivityConfigError, ValueError):
        return {}
    return {detector: name for name, cls in routed.items() for detector in cls.recognizers}


def awake_rules(config: dict[str, Any] | None) -> tuple[PrivacyRule, ...]:
    """:func:`active_rules` without the detectors that sleep; a rule left with none is out."""
    asleep = sleeping_detectors(config)
    rules = (
        replace(rule, detectors=tuple(d for d in rule.detectors if d not in asleep))
        for rule in active_rules(config)
    )
    return tuple(rule for rule in rules if rule.detectors)


#: What stands after a name of this account is a place on a host: ``git@host:team/code``.
_HOST_PATH = re.compile(r":[\w.~/-]")
_SSH = re.compile(r"(?:^|[^\w-])ssh[ \t]+\Z")
#: A street can end in one of these with its full stop.
_STREET_SHORT = frozenset(
    "apt av ave blvd cir ct dr e hwy ln n ne nw pkwy pl rd s se sq st sw ter w".split()
)


def _meant(detector: str, text: str, span: tuple[int, int]) -> tuple[int, int] | None:
    """The span of a match as it is meant; ``None`` when it is no value at all."""
    start, end = span
    if detector == "email":
        value = text[start:end]
        if is_joined_address(value):
            return span  # a remote or an ssh form in front says nothing about the second
        if is_service_address(value) or _SSH.search(text, max(0, start - 8), start):
            return None
        if value.startswith("git@") and _HOST_PATH.match(text, end):
            return None
    elif detector == "street-address" and text[start:end].endswith("."):
        words = text[start : end - 1].split()
        if words and words[-1].lower() not in _STREET_SHORT:
            return start, end - 1  # the full stop of the sentence
    return span


def detect(rules: Sequence[PrivacyRule], text: str) -> list[Hit]:
    """Where the detectors of *rules* match *text*. Flags only; *text* is not changed.

    Two rules may flag one span. A detector that raises, or is not registered, gives
    one hit with ``span=None``. No matched value is returned or logged.
    """
    recognizers = available_recognizers(None)
    hits: list[Hit] = []
    for rule in rules:
        for detector in rule.detectors:
            try:
                matches = recognizers[detector].detect(text=text, frontmatter=None)
            except Exception as exc:  # noqa: BLE001 -- a detector is third-party code
                log.warning("privacy detector %r failed: %s", detector, type(exc).__name__)
                hits.append(Hit(rule.name, detector, None))
                continue
            for match in matches:
                span = match.span
                if span is not None and (span := _meant(detector, text, span)) is None:
                    continue
                hits.append(Hit(rule.name, detector, span))
    return hits


@functools.lru_cache(maxsize=None)
def _warn_once(message: str) -> None:
    log.warning("%s", message)


def warn_rules_without_detectors(config: dict[str, Any] | None) -> None:
    """Say once per process which written rules have nothing to flag text with."""
    for rule in parse_rules(config):
        if not rule.detectors:
            _warn_once(
                f"{rule.source} has no detectors, so nothing is flagged for it automatically"
            )


# ---------------------------------------------------------------------------
# Checks that need the storage locations and the compiled placement table
# ---------------------------------------------------------------------------


def _private_locations(adapters: Mapping[str, Any]) -> str:
    return ", ".join(sorted(n for n, a in adapters.items() if _is_private(a)))


def _is_private(adapter: Any) -> bool:
    return bool(adapter.sensitive) and not adapter.corpus_policy.in_corpus


def _not_private(
    rule: PrivacyRule | PageRule, location: str, adapters: Mapping[str, Any]
) -> PrivacyRuleError:
    problem = (
        "which is searchable"
        if adapters[location].corpus_policy.in_corpus
        else "which is not marked sensitive: true"
    )
    return PrivacyRuleError(
        f"{rule.source} sends {_what(rule)} to location '{location}', {problem}. Choose a location "
        f"marked sensitive: true. Private locations: {_private_locations(adapters)}."
    )


def _what(rule: PrivacyRule | PageRule) -> str:
    return "pages" if isinstance(rule, PageRule) else "matches"


def _unknown_location(
    rule: PrivacyRule | PageRule, location: str, adapters: Mapping[str, Any]
) -> PrivacyRuleError:
    verb = "sends pages to" if isinstance(rule, PageRule) else "names"
    return PrivacyRuleError(
        f"{rule.source} {verb} unknown location '{location}'. Known locations: "
        f"{', '.join(sorted(adapters))}."
    )


def _check_private(
    rule: PrivacyRule | PageRule, location: str, adapters: Mapping[str, Any]
) -> None:
    if location not in adapters:
        raise _unknown_location(rule, location, adapters)
    if not _is_private(adapters[location]):
        raise _not_private(rule, location, adapters)


def check_locations(rules: Sequence[PrivacyRule], adapters: Mapping[str, Any]) -> None:
    """Every ``in:`` names a known, private location."""
    for rule in rules:
        if rule.location is not None:
            _check_private(rule, rule.location, adapters)


def check_page_stores(rules: PageRules, adapters: Mapping[str, Any]) -> None:
    """Every store a page rule names is a known, private location."""
    for rule in rules.rules:
        _check_private(rule, rule.store, adapters)


def _check_has_place(rule: PrivacyRule, table: Any, adapters: Mapping[str, Any]) -> None:
    if rule.uses_default_place:
        if rule.shipped or not rule.detectors:
            return
        # A rewritten rule may leave contact fields on the page, as the shipped one
        # does, but not send them somewhere anyone can search.
        for name in rule.fields:
            location = table.placement_for(field=name).location
            if location is not None:
                _check_private(rule, location, adapters)
        return
    if rule.page_type is not None:
        placed = table.placement_for(page_type=rule.page_type)
        if placed.stays_on_page:
            raise PrivacyRuleError(
                f"{rule.source} sends matches to page type '{rule.page_type}', but no setting "
                "keeps that page type in a private location, so a match would stay public. Add "
                "a storage.routes rule for the page type. Private locations: "
                f"{_private_locations(adapters)}."
            )
        places = [placed.location]
    else:
        places = []
        for name in rule.fields:
            placed = table.placement_for(field=name)
            if placed.stays_on_page:
                raise PrivacyRuleError(
                    f"{rule.source} sends matches to field '{rule.field}', but no setting keeps "
                    "that field off the page, so a match would stay public. Add 'in: <location>' "
                    "or a storage.routes rule for the field. Private locations: "
                    f"{_private_locations(adapters)}."
                )
            places.append(placed.location)
    for location in places:
        # ``None`` is a discard rule: the value is stored nowhere, so nothing is public.
        if location is not None:
            _check_private(rule, location, adapters)


def _rule_location(rule: PrivacyRule, detector: str, table: Any) -> str | None:
    """Where the settings put what *detector* finds for *rule*; ``None`` when nothing says."""
    if rule.location is not None:
        return rule.location
    if rule.page_type is not None:
        return table.placement_for(page_type=rule.page_type).location
    name = rule.field
    if name in _FIELD_GROUPS:
        name = _GROUP_FIELD_OF_DETECTOR.get(detector, _FIELD_GROUPS[name][0])
    return table.placement_for(field=name).location


def _routed_classes(config: dict[str, Any] | None) -> dict[str, Any]:
    """The sensitivity classes value routing acts on now, by name."""
    routing = resolve_sensitivity_routing(config)
    if not routing["enabled"]:
        return {}
    return {
        name: cls
        for name, cls in available_classes(config).items()
        if routing["classes"].get(name, {}).get("action", "route") == "route"
    }


def check_destinations(
    rules: Sequence[PrivacyRule],
    *,
    config: dict[str, Any] | None,
    table: Any,
    adapters: Mapping[str, Any],
) -> None:
    """The checks that need *table*: a private place, and one place per detector and name."""
    for rule in rules:
        _check_has_place(rule, table, adapters)
    try:
        classes = available_classes(config)
        routed = _routed_classes(config)
    except (SensitivityConfigError, ValueError) as exc:
        raise PrivacyRuleError(
            f"privacy rules cannot be checked against the sensitivity settings: {exc}"
        ) from exc
    bound = {d: name for name, cls in routed.items() for d in cls.recognizers}
    for rule in rules:
        if rule.uses_default_place:
            continue
        if rule.name in classes:
            stored = table.placement_for(value_class=rule.name).location
            mine = _rule_location(rule, "", table)
            if stored is not None and mine is not None and stored != mine:
                raise PrivacyRuleError(
                    f"Privacy rule '{rule.name}' has the name of a sensitivity class stored in "
                    f"'{stored}', but sends matches to '{mine}'. Rename the rule or use one "
                    "location."
                )
        for detector in rule.detectors:
            name = bound.get(detector)
            if name is None:
                continue
            placed = table.placement_for(value_class=name)
            mine = _rule_location(rule, detector, table)
            if placed.stays_on_page or mine is None or placed.location == mine:
                continue
            theirs = "nowhere" if placed.location is None else f"'{placed.location}'"
            raise PrivacyRuleError(
                f"Detector '{detector}' is routed by sensitivity class '{name}' to {theirs} "
                f"and by {rule.source} to '{mine}'. One piece of information has one place. "
                "Remove the class route, or point both at one location."
            )


# ---------------------------------------------------------------------------
# Deprecation of routing by sensitivity class
# ---------------------------------------------------------------------------


def _equivalent_rule(
    name: str, recognizers: Sequence[str], location: str, *, keep_mapping: bool
) -> str:
    if name == CONTACT_DETAILS_CLASS:
        rule: dict[str, Any] = {
            "name": DEFAULT_RULE_NAME,
            "description": "An email address, phone number or street address of someone.",
            "detectors": list(recognizers),
            "to": {"field": _CONTACT_GROUP, "in": location},
        }
    else:
        slug = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")
        slug = slug if _NAME_RE.match(slug) else f"class-{slug}"[:64]
        rule = {
            "name": slug,
            # Empty on purpose: a rule without a description is refused until one is written.
            "description": "",
            "to": {"field": slug.replace("-", "_"), "in": location},
        }
        if recognizers:
            rule["detectors"] = list(recognizers)
    printed: dict[str, Any] = {"privacy": {"rules": [rule]}}
    if keep_mapping:
        printed["storage"] = {"mapping": {name: location}}
    return yaml.safe_dump(printed, sort_keys=False).strip()


def _covers(keep: str) -> str:
    """Said with every printed rule: what it covers, and what to do first (athenaeum#4561)."""
    return (
        "A rule covers what routing by pattern does: the text and frontmatter fields of "
        "pages, raw notes, and the lists of questions and merges. Raw notes are kept out of "
        f"commits instead of being rewritten. Add the rule first, and keep {keep} until you did."
    )


def deprecation_notices(
    config: dict[str, Any] | None,
    placement_of: Callable[[str], Any],
    has_route: Callable[[str], bool],
) -> list[str]:
    """One message for each sensitivity class that routes values on a pattern match.

    *placement_of* answers where a class goes (a ``Placement``), *has_route* whether a
    class route (rather than ``storage.mapping`` alone) sends it there. Empty when value
    routing is off. Settings that cannot be read give no message here: they are
    refused where they are used.
    """
    try:
        routed = _routed_classes(config)
        protect = (resolve_contact_details(config) or ("",))[0] == "protect"
        refused = f"routing on a pattern match will be refused in {CLASS_ROUTE_REMOVED_IN}"
        out: list[str] = []
        for name, cls in routed.items():
            placed = placement_of(name)
            if placed.stays_on_page:
                continue
            lead = (
                f"sensitivity class '{name}' routes values found in text on a pattern match "
                "alone. This is deprecated"
            )
            if placed.location is None:
                out.append(
                    f"{lead}: {refused}. A privacy rule cannot discard a value, so there is "
                    "no equivalent rule."
                )
                continue
            as_protect = protect and name == CONTACT_DETAILS_CLASS
            # Records already stored are found through the mapping once the route is gone.
            rule = _equivalent_rule(
                name,
                cls.recognizers,
                placed.location,
                keep_mapping=name == CONTACT_DETAILS_CLASS and not as_protect,
            )
            off = f'sensitivity.routing.classes.{name}.action: "off"'
            # A class placed by storage.mapping alone has no route to keep or remove.
            routed_by_rule = has_route(name)
            keep = "the class route" if routed_by_rule else f"storage.mapping.{name}"
            if as_protect:
                keep = "access.contact_details"
                head = (
                    f"{lead}. From {CLASS_ROUTE_REMOVED_IN}, access.contact_details: protect "
                    "will mean this privacy rule instead"
                )
                tail = "Keep the setting."
            else:
                head = f"{lead}: {refused}. Use a privacy rule instead"
                if name == CONTACT_DETAILS_CLASS:
                    remove = " and remove the class route" if routed_by_rule else ""
                    tail = (
                        "When you switch, merge all of the above into your existing privacy and "
                        f"storage sections and set {off}{remove}. Values already stored are "
                        "found through storage.mapping."
                    )
                elif routed_by_rule:
                    tail = (
                        f"Write the description before using it. When you switch, set {off} and "
                        "keep the class route: switched off, it only says where values already "
                        "stored are."
                    )
                else:
                    tail = (
                        f"Write the description before using it. When you switch, set {off} and "
                        f"keep storage.mapping.{name}: values already stored are found through it."
                    )
            out.append(f"{head}: \n{rule}\n{_covers(keep)} {tail}")
        return out
    except (SensitivityConfigError, ValueError, StorageConfigError):
        return []


def warn_deprecated(messages: Sequence[str]) -> None:
    """Log each of *messages* once per process."""
    for message in messages:
        _warn_once(message)
