# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wb09-retire-erasure (athenaeum#3242).

Part of the storage epic, athenaeum#3221. Red until the lane's modules reach
files, git and processes only through ``athenaeum.storage``. The lane removes
the ``storage_wave`` marker from the tests it makes pass. Helpers:
``tests/storage_wave/support.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.storage import facade_for
from tests.storage_wave.support import (
    Guard,
    assert_lane_clean,
    memory_config,
)


def _kstore(directory: Path) -> Any:
    """The store over the knowledge root that holds *directory* (``wiki`` or ``raw``)
    (athenaeum#3919)."""
    from athenaeum.storage import as_store

    return as_store(directory.parent)



LANE = "wb09-retire-erasure"


def test_modules_use_only_the_storage_seam() -> None:
    assert_lane_clean(LANE)


def test_retire_runs_on_memory_without_touching_disk(tmp_path: Path) -> None:
    from tests.storage_wave.e2e.pipeline import PHASES

    token = tmp_path / "knowledge-root-token"
    guard = Guard(lane=LANE)
    error = PHASES["retire"](token, memory_config(), guard)
    assert not token.exists(), f"{LANE}: {token.name} was created (raised: {error})"
    assert not guard.disk and not guard.processes, (
        f"{LANE}: {len(guard.disk)} disk, {len(guard.processes)} process call(s) outside "
        f"athenaeum.storage; first: {(guard.disk + guard.processes)[:3]} (raised: {error})"
    )


# -- conflict injection: no read-modify-write drops a concurrent writer (athenaeum#3255) --


def _retire_fixture(tmp_path: Path):  # type: ignore[no-untyped-def]
    from tests.test_retire_index_sweep_682 import _knowledge_root, _landed_entry

    kr, member, scope_name = _knowledge_root(tmp_path)
    return kr, member, scope_name, _landed_entry(scope_name)


def _retire_config() -> dict:  # type: ignore[type-arg]
    return {"recall": {"extra_intake_roots": ["raw/auto-memory"]}}


def test_index_sweep_replans_when_the_index_is_appended_to_mid_sweep(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from athenaeum import retire

    kr, _member, scope_name, entry = _retire_fixture(tmp_path)
    index = kr / "raw" / "auto-memory" / scope_name / "MEMORY.md"
    real = retire._plan_one_index
    calls: list[int] = []

    def racing(*args, **kwargs):  # type: ignore[no-untyped-def]
        planned = real(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:  # a concurrent append lands between our read and our write
            index.write_text(
                index.read_text(encoding="utf-8") + "- [Late](late_arrival.md) — hook\n",
                encoding="utf-8",
            )
        return planned

    monkeypatch.setattr(retire, "_plan_one_index", racing)
    report = retire.run_retire_pass(
        [entry], facade_for(kr, _retire_config()), config=_retire_config(), projects_root=None
    )

    text = index.read_text(encoding="utf-8")
    assert "late_arrival.md" in text, "the concurrent append was lost"
    assert "project_repo_owned_skills_contract.md" not in text
    assert len(calls) == 2, "the sweep did not re-plan after the conflict"
    assert report.index_pruned == [f"{scope_name}/project_repo_owned_skills_contract.md"]


def test_page_edited_mid_pass_is_held_not_overwritten(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from athenaeum import retire

    kr, member, scope_name, entry = _retire_fixture(tmp_path)
    page = kr / "wiki" / entry.filename
    real = retire._enrich_entry

    def racing(*args, **kwargs):  # type: ignore[no-untyped-def]
        real(*args, **kwargs)
        page.write_text("someone else's edit\n", encoding="utf-8")

    monkeypatch.setattr(retire, "_enrich_entry", racing)
    report = retire.run_retire_pass(
        [entry], facade_for(kr, _retire_config()), config=_retire_config(), projects_root=None
    )

    assert page.read_text(encoding="utf-8") == "someone else's edit\n"
    assert member.exists(), "raw member was deleted although its page was not written"
    assert str(member) in report.held
    assert report.moved == [] and report.wiki_updated == []


def _quarantine_tree(tmp_path: Path):  # type: ignore[no-untyped-def]
    from tests.test_quarantine import _make_tree

    return _make_tree(tmp_path)


def test_quarantine_fallback_move_recopies_a_source_changed_after_the_read(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from athenaeum import quarantine
    from athenaeum.quarantine import quarantine_file
    from athenaeum.storage.wiki_dir import _Files

    raw_root, wiki_root, raw = _quarantine_tree(tmp_path)
    monkeypatch.setattr(quarantine._ViewOps, "_common", lambda self: None)
    real = _Files.read
    hits: list[int] = []

    def racing(self, name, max_bytes=None):  # type: ignore[no-untyped-def]
        data = real(self, name, max_bytes)
        if name.endswith(raw.path.name) and not hits:
            hits.append(1)  # a concurrent write lands after our read, before our delete
            raw.path.write_text("Some content.\nAppended meanwhile.\n", encoding="utf-8")
        return data

    monkeypatch.setattr(_Files, "read", racing)
    record = quarantine_file(
        raw,
        wiki_store=_kstore(wiki_root),
        raw_store=_kstore(raw_root),
        bound="bytes",
        detail="d",
        violations=2,
    )

    held = wiki_root / record["quarantine_path"]
    assert held.read_text(encoding="utf-8") == "Some content.\nAppended meanwhile.\n"
    assert not raw.path.exists()


def test_quarantine_move_propagates_a_refusal_that_is_not_the_shared_view(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    import pytest

    from athenaeum.quarantine import _ViewOps
    from athenaeum.storage import dir_view, local
    from athenaeum.storage.wiki_dir import _Files

    raw_root, wiki_root, raw = _quarantine_tree(tmp_path)

    def refuse(self, src, dst, *, overwrite=False):  # type: ignore[no-untyped-def]
        raise local.LocalRefusal("a write was refused for another reason")

    monkeypatch.setattr(_Files, "move", refuse)
    with pytest.raises(local.LocalRefusal, match="another reason"):
        _ViewOps(dir_view(wiki_root), dir_view(raw_root)).hold("sessions/" + raw.path.name, "q.md")
    assert raw.path.exists()
