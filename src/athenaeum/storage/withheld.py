# SPDX-License-Identifier: Apache-2.0
"""Cards: where a value a privacy rule takes off a page is found again (athenaeum#3999).

A withheld value leaves a pointer on the page (:func:`athenaeum.storage.markers.pointer_text`,
with the rule's name as its class). The pointer names a card,
``sensitivity/<rule>/<record id>.md`` in the rule's private location. The card holds the
value in its body, or its ``held_in`` names the contact record that holds it, never both.

This module has the format of a card and how one is read. :mod:`athenaeum.storage.cards`
writes them. :func:`card_location` is the one answer to where a rule's cards are, for
that writer and for the reader (:meth:`athenaeum.storage.facade.VaultSpace.read`).

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from athenaeum.config_core import StorageConfigError
from athenaeum.contact_patterns import normalize_identifier
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.privacy_rules import PrivacyRule, active_rules
from athenaeum.sensitivity import SensitivityConfigError, available_classes
from athenaeum.storage.markers import SENSITIVITY_ROUTED_FLAG, pointer_text
from athenaeum.storage.routing import EXCLUDED, available_adapters, placement_for
from athenaeum.storage.screen import vault_read_targets
from athenaeum.storage.value_key import check_of
from athenaeum.storage.vault_records import value_from_vault_body

__all__ = [
    "Card",
    "HeldIn",
    "STATE_MATCHED",
    "STATE_UNSURE",
    "card_from",
    "card_location",
    "held_value",
    "is_rule_only",
    "read_locations",
    "rule_named",
]

STATE_MATCHED = "matched"
STATE_UNSURE = "unsure"
_BODY_LEAD = (
    "A value kept off the page it was found on, by a privacy rule. This record is "
    "outside the corpus: not embedded, recalled, or merge-eligible."
)


@dataclass(frozen=True)
class HeldIn:
    """The contact record that holds a card's value.

    ``record`` and ``location`` say where it was; ``check`` finds the value in it again
    (:func:`athenaeum.storage.value_key.check_of`). ``filed_here`` is set when this match
    put the value there.
    """

    uid: str
    field: str
    key: str
    location: str
    record: str
    filed_here: bool = False


@dataclass(frozen=True)
class Card:
    """One card. ``value`` is the body; ``None`` when ``held_in`` says who holds it.

    ``pages`` is a hint of which pages have carried the pointer, never a count.
    """

    record_id: str
    rule: str
    rule_field: str
    state: str
    pages: tuple[str, ...] = ()
    held_in: HeldIn | None = None
    value: str | None = None

    @property
    def pointer(self) -> str:
        return pointer_text(self.rule, self.record_id)

    def render(self) -> str:
        meta: dict[str, Any] = {
            "record_id": self.record_id,
            "sensitivity_class": self.rule,
            SENSITIVITY_ROUTED_FLAG: True,
            "rule_field": self.rule_field,
            "pages": list(self.pages),
            "state": self.state,
        }
        body = f"{_BODY_LEAD}\n"
        if self.held_in is not None:
            held = {k: v for k, v in vars(self.held_in).items() if v is not False}
            meta["held_in"] = {**held, "check": self._check}
        else:
            body += f"\n{self.value}\n"
        return render_frontmatter(meta) + "\n" + body

    @property
    def _check(self) -> str:
        # The writer hands the value in for this; it is not in the text of a ``held_in`` card.
        return check_of(self.record_id, self.value or "")


def rule_named(name: str, config: dict[str, Any] | None) -> PrivacyRule | None:
    """The rule in effect called *name*; ``None`` when there is none or none can be read."""
    try:
        return next((r for r in active_rules(config) if r.name == name), None)
    except StorageConfigError:
        return None


def is_rule_only(name: str, config: dict[str, Any] | None) -> bool:
    """Whether *name* is a privacy rule and no sensitivity class has the same name."""
    try:
        return name not in available_classes(config) and rule_named(name, config) is not None
    except (SensitivityConfigError, ValueError):
        return False


def card_location(rule: PrivacyRule, config: dict[str, Any] | None) -> str | None:
    """The private location the cards of *rule* are kept in; ``None``: stored nowhere.

    A sensitivity class of the same name keeps its own place. Otherwise it is where the
    rule's field or page type is placed, and the built-in ``excluded`` location when no
    setting takes that off the page.

    Raises:
        StorageConfigError: the location is unknown or is not private.
    """
    name: str | None
    try:
        is_class = rule.name in available_classes(config)
    except (SensitivityConfigError, ValueError) as exc:
        raise StorageConfigError(f"the sensitivity settings cannot be read: {exc}") from exc
    if is_class:
        name = next(iter(vault_read_targets(rule.name, config)), None)
    elif rule.location is not None:
        name = rule.location
    else:
        placed = (
            placement_for(config, page_type=rule.page_type)
            if rule.page_type is not None
            else placement_for(config, field=rule.fields[0])
        )
        name = EXCLUDED.name if placed.stays_on_page else placed.location
    if name is None:
        return None
    adapter = available_adapters(config).get(name)
    if adapter is None:
        raise StorageConfigError(f"privacy rule {rule.name!r}: unknown location {name!r}")
    if not adapter.sensitive or adapter.corpus_policy.in_corpus:
        raise StorageConfigError(f"privacy rule {rule.name!r}: location {name!r} is not private")
    return name


def read_locations(name: str, config: dict[str, Any] | None) -> tuple[str, ...]:
    """The locations the records a pointer names under *name* are read from, primary first.

    *name* is a sensitivity class or a privacy rule; a class comes first.
    """
    rule = rule_named(name, config)
    if rule is None or not is_rule_only(name, config):
        return vault_read_targets(name, config)
    try:
        location = card_location(rule, config)
    except StorageConfigError:
        return ()
    return () if location is None else (location,)


def card_from(text: str, rule: str) -> Card | None:
    meta, body = parse_frontmatter(text)
    if not isinstance(meta, dict) or str(meta.get("sensitivity_class") or "") != rule:
        return None
    pages = meta.get("pages")
    held = meta.get("held_in")
    if isinstance(held, dict):
        try:
            held_in = HeldIn(
                **{k: str(held[k]) for k in ("uid", "field", "key", "location", "record")},
                filed_here=held.get("filed_here") is True,
            )
        except KeyError:
            return None
        value = None
    else:
        held_in, value = None, value_from_vault_body(body)
        if value is None:
            return None
    return Card(
        record_id=str(meta.get("record_id") or ""),
        rule=rule,
        rule_field=str(meta.get("rule_field") or ""),
        state=str(meta.get("state") or STATE_MATCHED),
        pages=tuple(str(p) for p in pages) if isinstance(pages, list) else (),
        held_in=held_in,
        value=value,
    )


def held_value(
    meta: Mapping[str, Any],
    *,
    read: Callable[[str], bytes | None],
    names: Callable[[], list[str]],
) -> str | None:
    """The value a card's ``held_in`` leads to, or ``None``.

    *read* gives a record of the location ``held_in`` names and *names* lists its records.
    The record named is tried first, then the others, because contact records are merged
    and renamed. Only the very value the card was made for is an answer.
    """
    held = meta.get("held_in")
    record_id = str(meta.get("record_id") or "")
    if not isinstance(held, dict):
        return None
    field, check = held.get("field"), held.get("check")

    def value_in(name: str) -> str | None:
        raw = read(name)
        if raw is None:
            return None
        try:
            record, _ = parse_frontmatter(raw.decode("utf-8"))
        except ValueError:
            return None
        listed = record.get(field) if isinstance(record, dict) else None
        for item in listed if isinstance(listed, list) else []:
            if normalize_identifier(str(item)) and check_of(record_id, str(item)) == check:
                return str(item)
        return None

    first = str(held.get("record") or "")
    found = value_in(first) if first else None
    if found is not None:
        return found
    others = (n for n in names() if n != first and "/" not in n and n.endswith(".md"))
    return next((v for v in map(value_in, others) if v is not None), None)
