"""An unquoted frontmatter date must not stop a verdict being ledgered."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.recompare import recompare_pending_merges
from athenaeum.storage.runlock import RunLock
from athenaeum.verdicts import iter_live_entries
from tests.test_recompare import (
    _block,
    _content_payload,
    _fake_client,
    _wiki_store,
    _write_queue,
)


@pytest.mark.parametrize("quote", ['"', ""], ids=["quoted", "unquoted"])
def test_apply_ledgers_a_pair_with_valid_dates(tmp_path: Path, quote: str) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    pages = []
    for name in ("a", "b"):
        path = wiki / f"{name}.md"
        path.write_text(
            f"---\nname: {name}\nsubject: sample-process\nclaimed_scope: engineering\n"
            f"valid_from: {quote}2026-01-01{quote}\nvalid_until: {quote}2026-12-31{quote}\n"
            f"---\n\nsome claim text {name}\n",
            encoding="utf-8",
        )
        pages.append(path)
    _write_queue(wiki, [_block("pair", pages)])
    store = _wiki_store(wiki)
    with RunLock(tmp_path) as lock:
        result = recompare_pending_merges(
            store, client=_fake_client(_content_payload("equivalent")), apply=True, lock=lock
        )

    assert result.compared == 1
    assert [e.basis.coords[0]["valid-time"] for _, e in iter_live_entries(store)] == [
        {"valid_from": "2026-01-01", "valid_until": "2026-12-31"}
    ]
