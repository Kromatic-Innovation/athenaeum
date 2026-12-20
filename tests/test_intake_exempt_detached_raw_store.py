"""A raw store detached from a bare raw path still honours the knowledge root's exemptions.

``athenaeum ingest --evaluate-only`` hands discovery a store rooted at ``<k>/raw``.
``compiled-exempt.json`` lives at the knowledge root ``<k>``, so reading it through that
store finds nothing and re-discovers compiled-exempt raw files (athenaeum#3919).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.compiled_exempt import COMPILED_EXEMPT_FILENAME
from athenaeum.intake import discover_raw_files
from athenaeum.request_context import RequestContext

REF = "sessions/2024-01-01T00-00-00Z-abcd1234.md"


@pytest.fixture
def knowledge(tmp_path: Path) -> Path:
    k = tmp_path / "k"
    (k / "raw" / "sessions").mkdir(parents=True)
    (k / "wiki").mkdir()
    (k / "raw" / REF).write_text("hello fact\n")
    (k / COMPILED_EXEMPT_FILENAME).write_text(json.dumps({"exempt": [REF]}))
    return k


def test_bare_raw_path_store_excludes_a_compiled_exempt_file(knowledge: Path) -> None:
    with storage.acting_as(RequestContext.system("cli")):
        detached_res = storage.resolve_store_arg(knowledge / "raw", "raw_root")
        detached = detached_res.store
        try:
            reader = detached.content_reader()
            by_path = discover_raw_files(
                detached, {}, reader=reader, location=detached_res.location
            )
            by_store = discover_raw_files(storage.as_store(knowledge), {}, reader=reader)
        finally:
            close = getattr(detached, "close", None)
            if callable(close):
                close()
    assert [f.ref for f in by_path] == []
    assert [f.ref for f in by_store] == []
