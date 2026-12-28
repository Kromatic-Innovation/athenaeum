# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wb10-merge-dedupe (athenaeum#3242).

Part of the storage epic, athenaeum#3221. The lane's modules reach files, git and
processes only through ``athenaeum.storage``. Helpers:
``tests/storage_wave/support.py``.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.storage_wave.support import assert_lane_clean


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


LANE = "wb10-merge-dedupe"


def test_modules_use_only_the_storage_seam() -> None:
    assert_lane_clean(LANE)


# ---------------------------------------------------------------------------
# Conflict injection
#
# Every read-modify-write of the lane: a second writer changes the file between the
# lane's read and its versioned write. The lane must plan again from the fresh content
# (never write the stale plan back, never drop the other writer's change), give up
# after a bounded number of attempts with a ConflictError, and write nothing then.
# All values are synthetic.
# ---------------------------------------------------------------------------


def _inject(
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    target: Path,
    mutate: Callable[[], None],
    *,
    always: bool = False,
) -> list[int]:
    """Run *mutate* before the first (or every) ``pages.<door>`` call on *target*."""
    from athenaeum.storage import wiki_dir

    attempts: list[int] = []
    real = getattr(wiki_dir._Pages, door)

    def wrapped(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        if (Path(self._view.root) / name) == target:
            attempts.append(1)
            if always or len(attempts) == 1:
                mutate()
        return real(self, name, *args, **kwargs)

    monkeypatch.setattr(wiki_dir._Pages, door, wrapped)
    return attempts


def _append(path: Path, text: str) -> Callable[[], None]:
    def mutate() -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)

    return mutate


def _page(wiki: Path, filename: str, frontmatter: str, body: str = "\nBody text.\n") -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    path = wiki / filename
    path.write_text(f"---\n{frontmatter}---\n{body}", encoding="utf-8")
    return path


def test_apply_rename_replans_on_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum.entity_rename import apply_rename, build_rename_preview

    wiki = tmp_path / "wiki"
    page = _page(wiki, "company-x-acme.md", "uid: company-x\ntype: company\nname: acme\n")
    preview = build_rename_preview(_wiki_store(wiki), "company-x", "Acme Project")
    attempts = _inject(monkeypatch, "put", page, _append(page, "concurrent line\n"))

    result = apply_rename(_wiki_store(wiki), preview, by="tester")

    assert len(attempts) == 2
    final = page.read_text(encoding="utf-8")
    assert "name: Acme Project" in final and "concurrent line" in final
    assert "acme" in final.split("---")[1]  # the old name stays as an alias
    assert result.provenance_written is True


def test_apply_rename_that_never_settles_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.entity_rename import apply_rename, build_rename_preview
    from athenaeum.storage import ConflictError

    wiki = tmp_path / "wiki"
    page = _page(wiki, "company-x-acme.md", "uid: company-x\ntype: company\nname: acme\n")
    preview = build_rename_preview(_wiki_store(wiki), "company-x", "Acme Project")
    attempts = _inject(monkeypatch, "put", page, _append(page, "x\n"), always=True)

    with pytest.raises(ConflictError):
        apply_rename(_wiki_store(wiki), preview, by="tester")

    assert len(attempts) == 5
    final = page.read_text(encoding="utf-8")
    assert "Acme Project" not in final  # the stale plan never landed
    assert final.endswith("Body text.\n" + "x\n" * 5)  # only the other writer's lines
    assert not (wiki / "_rename_provenance.jsonl").exists()  # and no record of a rename


def test_apply_rename_reslug_replans_when_the_source_changes_before_its_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.entity_rename import apply_rename, build_rename_preview

    wiki = tmp_path / "wiki"
    page = _page(wiki, "company-x-acme.md", "uid: company-x\ntype: company\nname: acme\n")
    preview = build_rename_preview(_wiki_store(wiki), "company-x", "Acme Project", reslug=True)
    assert preview.new_page_path is not None
    attempts = _inject(monkeypatch, "delete", page, _append(page, "concurrent line\n"))

    apply_rename(_wiki_store(wiki), preview, by="tester")

    assert len(attempts) == 2
    assert not page.exists()  # the old path went only after the fresh content was carried over
    final = preview.new_page_path.read_text(encoding="utf-8")
    assert "name: Acme Project" in final and "concurrent line" in final


def test_apply_rename_reslug_refuses_a_target_that_appeared_since_the_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.entity_rename import apply_rename, build_rename_preview
    from athenaeum.storage import ConflictError

    wiki = tmp_path / "wiki"
    page = _page(wiki, "company-x-acme.md", "uid: company-x\ntype: company\nname: acme\n")
    preview = build_rename_preview(_wiki_store(wiki), "company-x", "Acme Project", reslug=True)
    target = preview.new_page_path
    assert target is not None

    def appear() -> None:
        target.write_text("someone else's page\n", encoding="utf-8")

    _inject(monkeypatch, "put", target, appear)

    with pytest.raises(ConflictError):
        apply_rename(_wiki_store(wiki), preview, by="tester")

    assert target.read_text(encoding="utf-8") == "someone else's page\n"
    assert page.exists()


def test_apply_rename_reslug_that_never_settles_leaves_no_second_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.entity_rename import apply_rename, build_rename_preview
    from athenaeum.storage import ConflictError

    wiki = tmp_path / "wiki"
    page = _page(wiki, "company-x-acme.md", "uid: company-x\ntype: company\nname: acme\n")
    preview = build_rename_preview(_wiki_store(wiki), "company-x", "Acme Project", reslug=True)
    assert preview.new_page_path is not None
    attempts = _inject(monkeypatch, "delete", page, _append(page, "x\n"), always=True)

    with pytest.raises(ConflictError):
        apply_rename(_wiki_store(wiki), preview, by="tester")

    assert len(attempts) == 5
    assert not preview.new_page_path.exists()  # no second page with the same uid
    assert "Acme Project" not in page.read_text(encoding="utf-8")
    assert not (wiki / "_rename_provenance.jsonl").exists()


def _person(wiki: Path, uid: str, name: str, extra: str = "", body: str = "Body.") -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    path = wiki / f"{uid}-{name.lower()}.md"
    path.write_text(
        f"---\nuid: {uid}\ntype: person\nname: {name}\napollo_id: apo-1\n{extra}---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def _pair(canonical: Path, absorbed: Path) -> Any:
    from athenaeum.dedupe import DuplicatePair

    return DuplicatePair(
        canonical_uid=canonical.name.split("-")[0],
        absorbed_uid=absorbed.name.split("-")[0],
        match_signal="apollo_id",
        canonical_path=str(canonical),
        absorbed_path=str(absorbed),
    )


def test_person_merge_replans_on_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum.dedupe import merge_duplicate_persons

    wiki = tmp_path / "wiki"
    canonical = _person(wiki, "aaaa1111", "Alice")
    absorbed = _person(wiki, "bbbb2222", "Alice", "emails:\n  - a@example.org\n")
    attempts = _inject(monkeypatch, "put", canonical, _append(canonical, "concurrent line\n"))

    report = merge_duplicate_persons([_pair(canonical, absorbed)], apply=True)

    assert len(attempts) == 2
    assert report.merged == 1 and not report.errors
    assert not absorbed.exists()
    final = canonical.read_text(encoding="utf-8")
    assert "concurrent line" in final and "a@example.org" in final


def test_person_merge_that_never_settles_reports_it_and_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.dedupe import merge_duplicate_persons

    wiki = tmp_path / "wiki"
    canonical = _person(wiki, "aaaa1111", "Alice")
    absorbed = _person(wiki, "bbbb2222", "Alice", "emails:\n  - a@example.org\n")
    other_canonical = _person(wiki, "cccc3333", "Carol")
    other_absorbed = _person(wiki, "dddd4444", "Carol")
    before = absorbed.read_text(encoding="utf-8")
    attempts = _inject(monkeypatch, "put", canonical, _append(canonical, "x\n"), always=True)

    report = merge_duplicate_persons(
        [_pair(canonical, absorbed), _pair(other_canonical, other_absorbed)], apply=True
    )

    assert len(attempts) == 5
    assert report.merged == 1  # the other pair still went through
    assert len(report.errors) == 1 and report.errors[0].startswith("bbbb2222:")
    assert absorbed.read_text(encoding="utf-8") == before
    assert "a@example.org" not in canonical.read_text(encoding="utf-8")
    assert not other_absorbed.exists()


def test_person_merge_replans_when_the_absorbed_page_changes_before_its_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.dedupe import merge_duplicate_persons

    wiki = tmp_path / "wiki"
    canonical = _person(wiki, "aaaa1111", "Alice", body="Canonical body.")
    absorbed = _person(wiki, "bbbb2222", "Alice", body="Absorbed body.")
    attempts = _inject(monkeypatch, "delete", absorbed, _append(absorbed, "late absorbed line\n"))

    report = merge_duplicate_persons([_pair(canonical, absorbed)], apply=True)

    assert len(attempts) == 2
    assert report.merged == 1 and not report.errors
    assert not absorbed.exists()
    final = canonical.read_text(encoding="utf-8")
    assert final.count("## Merged from bbbb2222") == 1  # not merged twice
    assert final.count("Absorbed body.") == 1
    assert "late absorbed line" in final  # the fresh absorbed content was carried over


def test_person_merge_whose_absorbed_page_never_settles_leaves_the_canonical_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.dedupe import merge_duplicate_persons

    wiki = tmp_path / "wiki"
    canonical = _person(wiki, "aaaa1111", "Alice", body="Canonical body.")
    absorbed = _person(wiki, "bbbb2222", "Alice", body="Absorbed body.")
    original = canonical.read_bytes()
    attempts = _inject(monkeypatch, "delete", absorbed, _append(absorbed, "x\n"), always=True)

    report = merge_duplicate_persons([_pair(canonical, absorbed)], apply=True)

    assert len(attempts) == 5
    assert report.merged == 0 and len(report.errors) == 1
    assert absorbed.exists()
    assert canonical.read_bytes() == original  # the merge that landed was taken back


def _reference_scenario(wiki: Path) -> tuple[Path, Path]:
    canonical = _person(wiki, "aaaa1111", "Alice")
    sibling = wiki / "cccc3333-charlie.md"
    sibling.write_text(
        "---\nuid: cccc3333\ntype: person\nname: Charlie\n---\n\nMet [[bbbb2222]].\n",
        encoding="utf-8",
    )
    return canonical, sibling


def test_rewrite_references_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.dedupe import rewrite_references
    from athenaeum.storage import dir_view

    wiki = tmp_path / "wiki"
    canonical, sibling = _reference_scenario(wiki)
    attempts = _inject(monkeypatch, "put", sibling, _append(sibling, "also [[bbbb2222]]\n"))

    count = rewrite_references("bbbb2222", "aaaa1111", canonical, dir_view(wiki))

    assert count == 1 and len(attempts) == 2
    final = sibling.read_text(encoding="utf-8")
    assert "bbbb2222" not in final  # the substitution reached the other writer's line too
    assert final.count("[[aaaa1111]]") == 2


def test_rewrite_references_that_never_settles_raises_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.dedupe import rewrite_references
    from athenaeum.storage import ConflictError, dir_view

    wiki = tmp_path / "wiki"
    canonical, sibling = _reference_scenario(wiki)
    attempts = _inject(monkeypatch, "put", sibling, _append(sibling, "[[bbbb2222]]\n"), always=True)

    with pytest.raises(ConflictError):
        rewrite_references("bbbb2222", "aaaa1111", canonical, dir_view(wiki))

    assert len(attempts) == 5
    assert "aaaa1111" not in sibling.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Refusals and file modes
# ---------------------------------------------------------------------------


def test_a_storage_refusal_on_a_ledger_append_is_not_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store
) -> None:
    """``AccessDenied`` is a ``PermissionError``: the ledger writers' "never raises on an
    I/O failure" contract must not turn it into a ``False`` return."""
    from athenaeum.entity_rename import record_rename_provenance
    from athenaeum.merge_provenance import record_merge_provenance
    from athenaeum.storage import AccessDenied, wiki_dir

    def refuse(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        raise AccessDenied("put", "wiki", "refused for the test")

    monkeypatch.setattr(wiki_dir._Files, "append", refuse)

    with pytest.raises(AccessDenied):
        record_merge_provenance(
            tmp_path, merge_id="m1", write_kind="fold", canonical_slug="a", source_paths=["b"]
        )
    with pytest.raises(AccessDenied):
        record_rename_provenance(
            open_test_store(tmp_path), uid="u", old_name="a", new_name="b", by="tester", reason=""
        )


def test_a_storage_refusal_on_a_person_merge_write_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.dedupe import merge_duplicate_persons
    from athenaeum.storage import AccessDenied, wiki_dir

    wiki = tmp_path / "wiki"
    canonical = _person(wiki, "aaaa1111", "Alice")
    absorbed = _person(wiki, "bbbb2222", "Alice")

    def refuse(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        raise AccessDenied("put", "wiki", "refused for the test")

    monkeypatch.setattr(wiki_dir._Pages, "put", refuse)

    with pytest.raises(AccessDenied):
        merge_duplicate_persons([_pair(canonical, absorbed)], apply=True)
    assert absorbed.exists()


def test_ledger_and_report_files_keep_the_modes_of_the_writers_they_replace(
    tmp_path: Path,
) -> None:
    from athenaeum.clusters import write_cluster_report
    from athenaeum.merge_provenance import default_merge_provenance_path, record_merge_provenance

    assert record_merge_provenance(
        tmp_path, merge_id="m1", write_kind="fold", canonical_slug="a", source_paths=["b"]
    )
    ledger = default_merge_provenance_path(tmp_path)
    assert stat.S_IMODE(ledger.stat().st_mode) == 0o644 & ~_umask()

    canonical, _ = write_cluster_report([], tmp_path / "raw" / "_clusters.jsonl", rotate=False)
    assert stat.S_IMODE(canonical.stat().st_mode) == 0o600


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current
