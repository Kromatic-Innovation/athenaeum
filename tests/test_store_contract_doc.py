# SPDX-License-Identifier: Apache-2.0
"""The worked backend in ``docs/extending/store-contract.md`` passes the suite (athenaeum#3226).

The doc's example is not a sketch: this module pulls the fenced block that follows
the ``worked-backend`` marker out of the page, runs it, and subclasses
:class:`~athenaeum.storage.conformance.BackendConformanceTests` over it, once with
its five methods as written and once through ``RequiredOnly`` (which is the same
thing for a backend that declares nothing, and proves the facade's helpers need no
more). If the page and the code drift apart, the page fails here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import athenaeum
from athenaeum.storage.conformance import BackendConformanceTests, RequiredOnly

_DOC = Path(__file__).resolve().parent.parent / "docs" / "extending" / "store-contract.md"
_MARKER = "<!-- worked-backend -->"


def _worked_backend_source() -> str:
    text = _DOC.read_text(encoding="utf-8")
    assert text.count(_MARKER) == 1, "the page must mark exactly one worked backend"
    after = text.split(_MARKER, 1)[1]
    match = re.search(r"```python\n(.*?)```", after, re.DOTALL)
    assert match, "no python block follows the worked-backend marker"
    return match.group(1)


def _load() -> Any:
    namespace: dict[str, Any] = {"__name__": "worked_backend"}
    exec(compile(_worked_backend_source(), str(_DOC), "exec"), namespace)
    return namespace["ShelfBackend"]


ShelfBackend = _load()


class TestWorkedBackend(BackendConformanceTests):
    def make_backend(self) -> Any:
        return ShelfBackend()


class TestWorkedBackendRequiredOnly(BackendConformanceTests):
    def make_backend(self) -> Any:
        return RequiredOnly(ShelfBackend())


def test_the_example_implements_only_the_five_required_methods() -> None:
    backend = ShelfBackend()
    assert isinstance(backend, athenaeum.Backend)
    assert backend.capabilities == athenaeum.Capabilities()
    for optional in ("read_many", "read_stream", "append", "move", "lease", "changes"):
        assert not hasattr(backend, optional)


def test_the_names_the_page_imports_are_on_the_package_root() -> None:
    source = _worked_backend_source()
    for line in re.findall(r"^from athenaeum import \(?([^)]*?)\)?$", source, re.M):
        for name in re.split(r"[,\s]+", line):
            if name:
                assert name in athenaeum.__all__, name
