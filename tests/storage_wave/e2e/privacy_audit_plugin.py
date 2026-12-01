# SPDX-License-Identifier: Apache-2.0
"""Run the end-to-end suite with the view privacy audit observing (athenaeum#3522).

A pytest plugin, never loaded by default. The audit records a row only for a view
whose facade has a classifier, and the end-to-end configurations configure none, so
this plugin lends one to the audit, and to nothing else::

    ATHENAEUM_CACHE_DIR=<scratch> python -m pytest -o addopts="" -m storage_wave \\
        -p tests.storage_wave.e2e.privacy_audit_plugin tests/storage_wave/e2e
    athenaeum storage privacy-audit --cache-dir <scratch>

While :func:`athenaeum.storage.wiki_dir._privacy_audit` runs for a facade with no
classifier, that facade carries :class:`AuditClassifier` and a copy of its
configuration with one discarding route per audited class, so a ``route`` object
that receives a matching value reads ``would_rewrite`` and a ``verify`` one
``would_refuse``. Both are put back before the write happens: the facade's own
writes, and the bytes any view stores, are exactly what they are without the
plugin. The classes are deliberately broad (an e-mail address, a phone number, a
capitalised given name from the suite's fixtures): the audit asks which objects
receive free text, not how good a classifier is.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Iterator
from typing import Any

import pytest

from athenaeum.storage import wiki_dir
from athenaeum.storage.screen import Span

#: The classes :class:`AuditClassifier` finds, each with its pattern.
PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    "phone": re.compile(r"\+?\d[\d ()-]{7,}\d"),
    "given_name": re.compile(r"\b(?:Riley|Jordan|Avery|Morgan)\b"),
}


class AuditClassifier:
    """A broad, pure :class:`~athenaeum.storage.Classifier` for the audit run only."""

    def classify(self, text: str, *, page_type: str | None, source: str | None) -> list[Span]:
        return [
            Span(cls, match.start(), match.end())
            for cls, pattern in PATTERNS.items()
            for match in pattern.finditer(text)
        ]


def _with_routes(config: dict[str, Any] | None) -> dict[str, Any]:
    lent = copy.deepcopy(config) if config else {}
    storage = lent.setdefault("storage", {})
    routes = list(storage.get("routes") or [])
    routes += [{"sensitivity_class": cls, "to": []} for cls in PATTERNS]
    storage["routes"] = routes
    return lent


@pytest.fixture(autouse=True)
def _lend_the_audit_a_classifier(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    real = wiki_dir._privacy_audit
    classifier = AuditClassifier()

    def audit(access: Any, treatment: str, subject: str, data: bytes) -> None:
        store = access.facade
        if store is None or store._classifier is not None:
            real(access, treatment, subject, data)
            return
        held = (store._classifier, store._config)
        store._classifier, store._config = classifier, _with_routes(store._config)
        try:
            real(access, treatment, subject, data)
        finally:
            store._classifier, store._config = held

    monkeypatch.setattr(wiki_dir, "_privacy_audit", audit)
    yield
