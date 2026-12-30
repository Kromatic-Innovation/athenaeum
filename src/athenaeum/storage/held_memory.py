# SPDX-License-Identifier: Apache-2.0
"""What was held for privacy before, so that it is not tried in vain (athenaeum#4002).

A note or a memory whose page was held is worth another try only when something that
decides about the page has changed: its own text, the privacy rules and the other
settings, what is recorded about the page's values, the allowlist, a "not PII" verdict,
the version of athenaeum, or who can be asked. Those are hashed together with the store's
key into one *state*. While it is the same, the caller leaves the note alone and nobody is
asked, or paid, again.

One row per hold in the machine-local ledger ``privacy_held``: hashes, the page as a report
shows it, and the rules with counts. Never a value. A machine without the ledger tries once
more.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import athenaeum
from athenaeum.clock import now_iso
from athenaeum.config_core import ConfigFileError
from athenaeum.privacy_rules import active_rules
from athenaeum.storage import local
from athenaeum.storage.allowed import allowed_values
from athenaeum.storage.clears import ANY_PAGE, ClearsUnreadable, read_clears, rule_revision
from athenaeum.storage.hold_net import READ_ERRORS, UNNAMED_PAGE, Held, stored_key
from athenaeum.storage.value_key import ValueKey

__all__ = ["HeldBefore", "HeldMemory"]

HELD_KIND = "privacy_held"
#: How often a question whose reply could not be read is asked before the hold is kept.
_UNREADABLE_TRIES = 3

#: What was held: each page as a report shows it, with what on it nobody cleared.
HeldBefore = tuple[tuple[str, tuple[Held, ...]], ...]


def _usable(row: dict[str, Any]) -> bool:
    """Whether *row* has everything :meth:`HeldMemory.remember` writes, in its form."""
    try:
        texts = [row["subject"], row["asker"], row["state"]]
        for page, held in row["pages"]:
            texts.append(page)
            for rule, detector, count in held:
                texts += [rule, detector]
                if type(count) is not int:
                    return False
        return (
            all(isinstance(text, str) for text in texts)
            and type(row["tries"]) is int
            and isinstance(row["answered"], bool)
        )
    except (KeyError, TypeError, ValueError):
        return False


class HeldMemory:
    """The holds of *store*. *asker* names who can be asked now (the model; empty: nobody)."""

    def __init__(self, store: Any, config: dict[str, Any] | None, asker: str) -> None:
        self._store, self._config, self._asker = store, config, asker
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}
        #: ``None`` when the cache folder may not hold it, as when it lies inside a store.
        self._ledger: local.Ledger | None = None
        try:
            self._ledger = local.ledger(HELD_KIND, cache_dir=store._cache_dir)
            for row in self._ledger.read(tolerant=True):
                if _usable(row):  # a damaged one only costs another try
                    self._rows[row["subject"], row["asker"]] = row
        except (OSError, local.LocalRefusal):
            pass  # as if nothing was held before
        self._key = self._stored_key() if self._rows else None
        self._decided: dict[tuple[str, ...], str] = {}

    def __bool__(self) -> bool:
        return bool(self._rows) and self._key is not None

    def _stored_key(self) -> ValueKey | None:
        try:
            return stored_key(self._store, self._config)
        except ConfigFileError:
            raise
        except READ_ERRORS:
            return None  # nothing can be compared, so everything is tried

    def held(
        self, subject: str, content: Callable[[], bytes | None], *, whoever: bool = False
    ) -> HeldBefore | None:
        """What was held for *subject*, when it was and nothing has changed.

        *whoever*: also when it was held under another *asker*.
        """
        if not self or self._key is None:
            return None
        hashed = self._subject(self._key, subject)
        if whoever:
            rows = [row for (one, _), row in self._rows.items() if one == hashed]
        else:
            rows = [row for row in (self._rows.get((hashed, self._asker)),) if row is not None]
        for row in rows:
            if row["tries"] < _UNREADABLE_TRIES and not row["answered"]:
                continue
            before = tuple(
                (page, tuple(Held(rule, detector, count) for rule, detector, count in held))
                for page, held in row["pages"]
            )
            pages = tuple(page for page, _ in before)
            if pages not in self._decided:
                self._decided[pages] = self._about(self._key, pages)
            data = content()
            if data is not None and row["state"] == self._state(
                self._key, self._decided[pages], data
            ):
                return before
        return None

    def remember(
        self, subject: str, content: bytes, held: HeldBefore, *, answered: bool
    ) -> None:
        """Write down that *subject* was held. *answered*: whether whoever was asked gave an
        answer that could be read. One that did not is asked again, a few times."""
        key = self._stored_key()  # read again: the run may have made it since
        if key is None:
            return
        hashed = self._subject(key, subject)
        about = self._about(key, tuple(page for page, _ in held))
        state = self._state(key, about, content)
        before = self._rows.get((hashed, self._asker))
        tries = before["tries"] if before is not None and before["state"] == state else 0
        row = {
            "at": now_iso(),
            "subject": hashed,
            "asker": self._asker,
            "pages": [[page, [[h.rule, h.detector, h.count] for h in on]] for page, on in held],
            "state": state,
            "answered": answered,
            "tries": tries + 1,
        }
        self._rows[hashed, self._asker] = row
        if self._ledger is None:
            return
        try:
            self._ledger.append(row)
        except (OSError, local.LocalRefusal):
            pass  # tried again next time

    @staticmethod
    def _subject(key: ValueKey, subject: str) -> str:
        return key.exact(f"held\0{subject}")

    @staticmethod
    def _state(key: ValueKey, decided: str, content: bytes) -> str:
        return key.exact(decided + "\0" + content.decode("utf-8", "backslashreplace"))

    def _about(self, key: ValueKey, named: tuple[str, ...]) -> str:
        """What decides about the pages *named*, but for the text, hashed.

        Of the records only those about these pages or every page, so that a run that
        decides about other pages does not count as a change. When a name is not known, all
        of them.
        """
        pages = None if UNNAMED_PAGE in named else {*named, ANY_PAGE}
        try:
            clears: Any = sorted(
                (c.page, c.rule, c.rev, c.key, c.outcome, c.by)
                for c in read_clears(self._store)
                if pages is None or c.page in pages
            )
        except ClearsUnreadable as exc:
            clears = str(exc)
        try:
            allowed = allowed_values(self._store)
            said: Any = [
                sorted(p for p in allowed.pairs if pages is None or p[0] in pages),
                sorted(str(entry.pattern) for entry in allowed.patterns),
            ]
        except ConfigFileError:
            raise
        except READ_ERRORS as exc:
            said = type(exc).__name__
        rules = [[r.name, rule_revision(r)] for r in active_rules(self._config)]
        everything = [athenaeum.__version__, self._config, rules, clears, said]
        return key.exact(json.dumps(everything, sort_keys=True, default=str))
