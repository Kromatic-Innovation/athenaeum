"""When a page ends, with a memory whose file name has a flagged value (athenaeum#4541,
athenaeum#4000). The page shows such a memory under a heading without the file name."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.privacy_support import Model, compile_store, seed
from tests.test_librarian_auto_memory import _write_am

SHARED = "The kettle in the shed is blue and stays on the second shelf by the door."
FIRST = "feedback_kettle_shed_blue"
FLAGGED = (f"{FIRST}_4155550134.md", f"{FIRST}_4155550187.md")


_STEPS: dict[str, list[dict[str, bool]]] = {
    "live": [{}],
    "batch": [{"batch": True}],
    "merge-only": [{"cluster_only": True}, {"merge_only": True}],
}
_NAMES = {
    "plain-name": ((f"{FIRST}.md",), f"{FIRST}_extra.md"),
    "flagged-name": ((f"{FIRST}.md",), FLAGGED[0]),
    "second-flagged-name": ((f"{FIRST}.md", FLAGGED[0]), FLAGGED[1]),
}


#: Each name with each way to run, and a note that joins or is edited in turn, so that every
#: two of the three are together in a case. The date is worked out in one place for all of them.
@pytest.mark.parametrize(
    ("before", "joins", "edit", "steps"),
    [
        pytest.param(
            *names, bool((n + s) % 2), steps,
            id=f"{named}-{'edited' if (n + s) % 2 else 'joins'}-{run}",
        )
        for n, (named, names) in enumerate(_NAMES.items())
        for s, (run, steps) in enumerate(_STEPS.items())
    ],
)  # fmt: skip
def test_an_undated_memory_counts_from_the_day_it_joins_or_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: tuple[str, ...],
    joins: str,
    edit: bool,
    steps: list[dict[str, bool]],
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    config = {
        "recall": {"extra_intake_roots": ["raw/auto-memory"]},
        "storage": {"history": "none"},
    }
    root = seed(tmp_path / "k", config, pages={})
    folder = root / "raw" / "auto-memory" / "-home-code"

    def add(file: str, turn: int, more: str = "") -> None:
        body = f"{SHARED}\n\nPart {turn}{more}."
        extra = "bucket: weekly\n"
        _write_am(
            folder, file, name="Kettle", session="s-1", turn=turn, body=body, extra_fm=extra
        )

    def until() -> str:
        for _ in range(2):
            for step in steps:
                assert compile_store(root, Model({}), monkeypatch, retire=False, **step) == 0
        (page,) = (root / "wiki").glob("auto-*.md")
        found = re.search(r"^valid_until: '?([\d-]+)", page.read_text(encoding="utf-8"), re.M)
        assert found is not None
        return found[1]

    for turn, file in enumerate(before):  # the page is named after the first one
        add(file, turn)
        week = until()
    (page,) = (root / "wiki").glob("auto-*.md")
    text = page.read_text(encoding="utf-8")
    date = r"(?m)^(valid_until(?:_derived)?:) .*$"
    old = re.sub(date, r"\1 '2026-12-25'", text)
    page.write_text(old, encoding="utf-8")
    assert until() == "2026-12-25"  # nothing joined, so nothing moves
    if edit:  # the last one of the page changes, with another one after it
        add(joins, len(before))
        week = until()
        text = page.read_text(encoding="utf-8")
        page.write_text(re.sub(date, r"\1 '2026-12-25'", text), encoding="utf-8")
        add(before[-1], len(before) - 1, " again")
    else:
        add(joins, len(before))
    assert until() == week
