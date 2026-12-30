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

import hashlib
import json
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

import athenaeum
from athenaeum.clock import LONGEST_WAIT, now_iso
from athenaeum.config_core import ConfigFileError
from athenaeum.storage import local
from athenaeum.storage.allowed import allowed_values
from athenaeum.storage.clears import read_clears
from athenaeum.storage.hold_net import (
    NOT_RECORDED,
    READ_ERRORS,
    UNNAMED_PAGE,
    UNREADABLE,
    Checked,
    Held,
    decisions_state,
    record_hold,
    stored_key,
)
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


def _is_over(at: Any) -> bool:
    """Whether the wait that began *at* is over; also when that is no time.

    A note waits like this when a decision about it could not be written down. That can end
    without a change to anything that decides about it.
    """
    try:
        return datetime.now(timezone.utc) - datetime.fromisoformat(str(at)) >= LONGEST_WAIT
    except (TypeError, ValueError):
        return True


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
        self._decided: dict[tuple[str, ...], str | None] = {}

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
            if row.get("not_recorded") and _is_over(row.get("at")):
                continue
            before = tuple(
                (page, tuple(Held(rule, detector, count) for rule, detector, count in held))
                for page, held in row["pages"]
            )
            pages = tuple(page for page, _ in before)
            if pages not in self._decided:
                self._decided[pages] = self._now(self._key, pages)
            about, data = self._decided[pages], content()
            if about is None or data is None:
                continue
            if row["state"] == self._state(self._key, about, hashlib.sha256(data).hexdigest()):
                if row.get("not_recorded"):  # said again with the first page
                    (page, held), *rest = before
                    before = ((page, (*held, Held(UNREADABLE, NOT_RECORDED))), *rest)
                return before
        return None

    def report(
        self, subject: str, why: str, found: Sequence[Checked], *, counted: bool
    ) -> None:
        """List *subject*, the note itself, as held, for *why*: :data:`~.hold_net.UNREADABLE`
        or what else the detector of a row says. *counted*: no page of it was.

        A note is named by its folder and file. A subject without a folder is the page of a
        memory, whose name may have a flagged value in it: it is not shown when that of a page
        in *found* is not, which is so too when a detector failed.
        """
        if "/" not in subject and any(one.page == UNNAMED_PAGE for one in found):
            subject = UNNAMED_PAGE
        held = (Held(UNREADABLE, why),)
        cache_dir = self._store._cache_dir
        record_hold(subject, held, writer="librarian", cache_dir=cache_dir, counted=counted)

    def remember(
        self,
        subject: str,
        digest: str,
        found: Sequence[Checked],
        *,
        answered: bool,
        recorded: bool = True,
    ) -> bool:
        """Write down that *subject* was held. *answered*: whether whoever was asked gave an
        answer that could be read. One that did not is asked again, a few times. So is one
        whose answer could not be *recorded*, and after that once a night.

        *digest* is the SHA-256 of the bytes the pages were made from and *found* what the
        checks read, not what is there now: either may have changed in the meantime, and
        then the hold does not stand for the new one. ``False``, with nothing written, when
        a check could not read something: the next one may.
        """
        if not found or any(one.state is None for one in found):
            return False
        key = self._stored_key()  # read again: the run may have made it since
        if key is None:
            return False
        hashed = self._subject(key, subject)
        about = self._about(key, [(one.page, one.state or "") for one in found])
        state = self._state(key, about, digest)
        held = [(one.page, one.held) for one in found]
        before = self._rows.get((hashed, self._asker))
        tries = before["tries"] if before is not None and before["state"] == state else 0
        row = {
            "at": now_iso(),
            "subject": hashed,
            "asker": self._asker,
            "pages": [[page, [[h.rule, h.detector, h.count] for h in on]] for page, on in held],
            "state": state,
            "answered": answered and recorded,
            "tries": tries + 1,
            **({} if recorded else {"not_recorded": True}),
        }
        self._rows[hashed, self._asker] = row
        try:
            if self._ledger is not None:
                self._ledger.append(row)
        except (OSError, local.LocalRefusal):
            pass  # tried again next time
        return True

    @staticmethod
    def _subject(key: ValueKey, subject: str) -> str:
        return key.exact(f"held\0{subject}")

    @staticmethod
    def _state(key: ValueKey, about: str, digest: str) -> str:
        return key.exact(f"{about}\0{digest}")

    def _about(self, key: ValueKey, pages: Sequence[tuple[str, str]]) -> str:
        """What decides about *pages*, each with its :func:`~.hold_net.decisions_state`, but
        for the text, hashed."""
        everything = [athenaeum.__version__, self._config, [list(page) for page in pages]]
        return key.exact(json.dumps(everything, sort_keys=True, default=str))

    def _now(self, key: ValueKey, names: tuple[str, ...]) -> str | None:
        """:meth:`_about` the pages *names* as the records are now; ``None`` when one cannot
        be read. Then nothing can be compared, and the note is tried."""
        try:
            clears, allowed = read_clears(self._store), allowed_values(self._store)
            pages = [(n, decisions_state(self._config, clears, allowed, n)) for n in names]
        except ConfigFileError:
            raise
        except READ_ERRORS:
            return None
        return self._about(key, pages)
