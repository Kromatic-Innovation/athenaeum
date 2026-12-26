"""Raw discovery honours the exemptions recorded in its store (athenaeum#3919).

``compiled-exempt.json`` lives at the knowledge root, which is where the store that holds
the raw intake is open, whichever way the caller names the raw location.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.compiled_exempt import COMPILED_EXEMPT_FILENAME
from athenaeum.intake import discover_raw_files
from athenaeum.request_context import RequestContext
from tests.store_support import root_store

REF = "sessions/2024-01-01T00-00-00Z-abcd1234.md"


@pytest.fixture
def knowledge(tmp_path: Path) -> Path:
    k = tmp_path / "k"
    (k / "raw" / "sessions").mkdir(parents=True)
    (k / "wiki").mkdir()
    (k / "raw" / REF).write_text("hello fact\n")
    (k / COMPILED_EXEMPT_FILENAME).write_text(json.dumps({"exempt": [REF]}))
    return k


def test_a_compiled_exempt_file_is_not_discovered(knowledge: Path) -> None:
    store = root_store(knowledge)
    with storage.acting_as(RequestContext.system("cli")):
        by_default = discover_raw_files(store, {}, reader=store.content_reader())
        by_name = discover_raw_files(
            store, {}, reader=store.content_reader(), location=storage.DEFAULT_ADAPTER_NAME
        )
    assert [f.ref for f in by_default] == []
    assert [f.ref for f in by_name] == []


def test_negative_control_the_file_is_discovered_without_the_exemption(knowledge: Path) -> None:
    (knowledge / COMPILED_EXEMPT_FILENAME).unlink()
    store = root_store(knowledge)
    with storage.acting_as(RequestContext.system("cli")):
        found = discover_raw_files(store, {}, reader=store.content_reader())
    assert [f.ref for f in found] == [REF]
