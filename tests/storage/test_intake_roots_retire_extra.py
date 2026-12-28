# SPDX-License-Identifier: Apache-2.0
"""Retire's delete in a declared intake root, and absolute extra intake roots (athenaeum#3544).

A declared root is read-only through the store. The retire pass is the one thing that may
delete there, and it deletes through the root's own directory at its real path, never
through the symlink under ``raw/``. Each absolute ``recall.extra_intake_roots`` entry is
declared like a link, with no step for the user, and one that cannot be declared stops
the configuration load.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import retire
from athenaeum.config_core import StorageConfigError
from athenaeum.merge import merge_clusters_to_wiki
from athenaeum.request_context import Caller, acting_as
from athenaeum.retire import run_retire_pass
from athenaeum.storage import facade_for, intake_roots, load_config, local
from athenaeum.storage.backend import BackendKeyError
from athenaeum.storage.facade import open_store
from tests.test_librarian_auto_memory import _write_am, _write_clusters

SCOPE = "proj"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "raw" / "auto-memory").mkdir(parents=True)
    (root / "wiki").mkdir()
    return root


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside" / "memory"
    outside.mkdir(parents=True)
    return outside


def _configured_store(root: Path, tmp_path: Path) -> Any:
    """A real store over *root* built from the ``athenaeum.yaml`` the test wrote there.

    The ``open_test_store`` fixture opens a store with a fixed config, which cannot declare
    the intake roots these tests set up in the root's own config (athenaeum#4117).
    """
    return open_store(load_config(root), root, cache_dir=tmp_path / "cache")


def _write_config(root: Path, **sections: Any) -> None:
    config: dict[str, Any] = {
        "recall": {"extra_intake_roots": ["raw/auto-memory"]},
        "storage": {"history": "none"},
    }
    for key, value in sections.items():
        config[key].update(value)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


def _cluster(root: Path, member: str) -> None:
    _write_clusters(
        root,
        [
            {
                "cluster_id": "proj-0001",
                "member_paths": [member],
                "centroid_score": 1.0,
                "rationale": "singleton",
            }
        ],
    )


@pytest.fixture
def declared(root: Path, outside: Path) -> Path:
    """One memory in a scope that is a symlink to *outside*, declared in the config."""
    (root / "raw" / "auto-memory" / SCOPE).symlink_to(outside, target_is_directory=True)
    _write_config(
        root,
        storage={
            "intake_roots": [{"link": f"raw/auto-memory/{SCOPE}", "target": str(outside)}]
        },
    )
    _write_am(
        outside,
        "fact.md",
        name="Berlin address",
        session="sess-berlin",
        turn=3,
        body="The owner lives in Berlin, Germany.",
    )
    _cluster(root, f"{SCOPE}/fact.md")
    return outside


class _Recorder:
    """Wraps ``retire.dir_view`` and records the directory each delete is addressed to."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.roots: list[Path] = []
        real = retire.dir_view

        def view(path: Any, **kw: Any) -> Any:
            self.roots.append(Path(path))
            return real(path, **kw)

        monkeypatch.setattr(retire, "dir_view", view)


def test_retire_deletes_in_a_declared_root_through_its_own_location_never_the_link(
    root: Path, declared: Path, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    entries = merge_clusters_to_wiki(_configured_store(root, tmp_path))
    seen = _Recorder(monkeypatch)
    report = run_retire_pass(entries, facade_for(root))
    link = root / "raw" / "auto-memory" / SCOPE
    assert len(report.moved) == 1
    assert not (declared / "fact.md").exists()
    assert os.path.islink(link) and link.resolve() == declared.resolve()  # the link is untouched
    real = local.probe(declared).resolved
    deletes = [r for r in seen.roots if real == r]
    assert deletes, f"no delete was addressed to the root's own directory: {seen.roots}"
    # The one delete went to the root's own directory, not to the link or the knowledge directory.
    assert link not in deletes and root not in deletes


def test_a_failed_delete_in_a_declared_root_keeps_the_member_and_finishes_the_pass(
    root: Path, declared: Path, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A delete in a declared root that fails (the folder swapped between the plan and the
    delete, a permission error) must not abort the pass after the wiki page is written:
    the member is kept and reported SKIP, and the pass runs to its end."""
    entries = merge_clusters_to_wiki(_configured_store(root, tmp_path))

    def refuse(*_a: Any, **_k: Any) -> None:
        raise retire.HistoryError("the folder is no longer the declared one")

    monkeypatch.setattr(retire, "_delete_in_intake_root", refuse)
    report = run_retire_pass(entries, facade_for(root))
    assert (declared / "fact.md").exists()
    assert report.moved == []
    assert [d.disposition for d in report.dispositions] == [retire.SKIP]
    assert "delete in its declared intake root failed" in report.dispositions[0].reason
    assert report.wiki_updated == ["auto-fact.md"]  # the pass reached its end


def test_retire_never_resolves_a_declared_member_through_the_raw_symlink(
    root: Path, declared: Path, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The delete names the file by the real path: it succeeds with the link's place gone dark."""
    entries = merge_clusters_to_wiki(_configured_store(root, tmp_path))
    names: list[tuple[Path, str]] = []
    real_delete = retire._delete_in_intake_root

    def spy(knowledge_root: Path, declared_root: Any, name: str) -> None:
        names.append((Path(declared_root.target), name))
        real_delete(knowledge_root, declared_root, name)

    monkeypatch.setattr(retire, "_delete_in_intake_root", spy)
    run_retire_pass(entries, facade_for(root))
    assert names == [(declared, "fact.md")]  # the name below the root, not raw/auto-memory/proj/...


def test_a_link_that_no_longer_leads_to_the_declared_folder_retires_nothing(
    root: Path, declared: Path, tmp_path: Path
) -> None:
    entries = merge_clusters_to_wiki(_configured_store(root, tmp_path))
    other = tmp_path / "elsewhere"
    other.mkdir()
    link = root / "raw" / "auto-memory" / SCOPE
    link.unlink()
    link.symlink_to(other, target_is_directory=True)
    report = run_retire_pass(entries, facade_for(root))
    assert report.moved == []
    assert (declared / "fact.md").exists()


def test_retire_leaves_the_index_beside_a_declared_member_alone(
    root: Path, declared: Path,
    tmp_path: Path,
) -> None:
    index = declared / "MEMORY.md"
    index.write_text("- [Berlin address](fact.md) - where the owner lives\n", encoding="utf-8")
    entries = merge_clusters_to_wiki(_configured_store(root, tmp_path))
    run_retire_pass(entries, facade_for(root))
    assert not (declared / "fact.md").exists()
    assert index.read_text(encoding="utf-8").startswith("- [Berlin address](fact.md)")


def test_a_dry_run_deletes_nothing_in_a_declared_root(
    root: Path, declared: Path, tmp_path: Path
) -> None:
    entries = merge_clusters_to_wiki(_configured_store(root, tmp_path))
    report = run_retire_pass(entries, facade_for(root), dry_run=True)
    assert len(report.moved) == 1
    assert (declared / "fact.md").exists()


@pytest.mark.usefixtures("declared")
def test_every_other_write_under_a_declared_root_is_still_refused(
    tmp_path: Path, root: Path, declared: Path
) -> None:
    store = open_store(load_config(root), root, cache_dir=tmp_path / "cache")
    name = f"auto-memory/{SCOPE}/fact.md"
    with acting_as(Caller.system("cli")):
        assert store.raw.read(name) is not None
        for write in (
            lambda: store.raw.put(f"auto-memory/{SCOPE}/new.md", b"x"),
            lambda: store.raw.put(name, b"x"),
            lambda: store.raw.delete(name),
        ):
            with pytest.raises(BackendKeyError, match="read-only intake root"):
                write()
    assert sorted(p.name for p in declared.iterdir()) == ["fact.md"]


# -- absolute extra intake roots ------------------------------------------------------------


@pytest.fixture
def extra(tmp_path: Path) -> Path:
    """An absolute extra intake root outside the knowledge directory, with one scope."""
    extra = tmp_path / "elsewhere" / "intake"
    (extra / SCOPE).mkdir(parents=True)
    (extra / SCOPE / "note.md").write_bytes(b"remembered")
    return extra


def _extra_config(root: Path, extra: Path) -> dict[str, Any]:
    _write_config(root, recall={"extra_intake_roots": ["raw/auto-memory", str(extra)]})
    return load_config(root)


def test_an_absolute_extra_root_is_declared_with_no_recording_step(
    tmp_path: Path, root: Path, extra: Path
) -> None:
    config = _extra_config(root, extra)
    assert "intake_roots" not in config["storage"]  # nothing was written for it
    (declared,) = intake_roots.usable(config, root, tmp_path / "cache")
    assert declared.extra and declared.target == os.fspath(extra) and declared.identity
    status = intake_roots.intake_roots_status(config, root, tmp_path / "cache")
    assert status.usable == (declared,) and not status.unusable and not status.unlinked


def test_an_absolute_extra_root_outside_the_knowledge_directory_is_read_through_the_store(
    tmp_path: Path, root: Path, extra: Path
) -> None:
    config = _extra_config(root, extra)
    store = open_store(config, root, cache_dir=tmp_path / "cache")
    path = extra / SCOPE / "note.md"
    with acting_as(Caller.system("cli")):
        ref = store.ref_for_path(path)
        assert ref.namespace == "raw" and ref.name.endswith(f"/{SCOPE}/note.md")
        assert store.content_reader().read(path) == b"remembered"
        assert store.content_reader().size(path) == len(b"remembered")
        with pytest.raises(BackendKeyError, match="read-only intake root"):
            store.raw.put(ref.name, b"x")
        with pytest.raises(BackendKeyError, match="read-only intake root"):
            store.raw.delete(ref.name)
    assert path.read_bytes() == b"remembered"


def test_an_absolute_extra_root_swapped_for_another_folder_is_not_read(
    tmp_path: Path, root: Path, extra: Path
) -> None:
    config = _extra_config(root, extra)
    store = open_store(config, root, cache_dir=tmp_path / "cache")
    moved = tmp_path / "moved"
    extra.rename(moved)
    (extra / SCOPE).mkdir(parents=True)
    (extra / SCOPE / "note.md").write_bytes(b"planted")
    with acting_as(Caller.system("cli")):
        with pytest.raises(ValueError):
            store.ref_for_path(extra / SCOPE / "note.md")


def test_an_extra_root_inside_the_knowledge_directory_is_not_declared(
    tmp_path: Path, root: Path
) -> None:
    inside = root / "raw" / "auto-memory"
    _write_config(root, recall={"extra_intake_roots": [str(inside)]})
    assert intake_roots.usable(load_config(root), root, tmp_path / "cache") == []


def test_an_absolute_extra_root_is_retired_in_through_its_own_directory(
    root: Path, extra: Path,
    tmp_path: Path,
) -> None:
    _extra_config(root, extra)
    (extra / SCOPE / "note.md").unlink()
    _write_am(
        extra / SCOPE,
        "fact.md",
        name="Berlin address",
        session="sess-berlin",
        turn=3,
        body="The owner lives in Berlin, Germany.",
    )
    _write_config(root, recall={"extra_intake_roots": [str(extra)]})
    _cluster(root, f"{SCOPE}/fact.md")
    entries = merge_clusters_to_wiki(_configured_store(root, tmp_path))
    report = run_retire_pass(entries, facade_for(root))
    assert len(report.moved) == 1
    assert not (extra / SCOPE / "fact.md").exists()


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_an_extra_root_that_cannot_be_declared_fails_the_config_load_naming_the_path(
    tmp_path: Path, root: Path, kind: str
) -> None:
    bad = tmp_path / "gone"
    if kind == "file":
        bad.write_text("not a directory", encoding="utf-8")
    _write_config(root, recall={"extra_intake_roots": ["raw/auto-memory", str(bad)]})
    with pytest.raises(StorageConfigError, match="cannot be declared") as raised:
        load_config(root)
    assert os.fspath(bad) in str(raised.value)


def test_a_relative_extra_root_that_is_missing_still_only_warns(root: Path) -> None:
    _write_config(root, recall={"extra_intake_roots": ["raw/not-created-yet"]})
    assert load_config(root)["recall"]["extra_intake_roots"] == ["raw/not-created-yet"]


def test_doctor_names_an_extra_root_that_is_not_used(
    tmp_path: Path, root: Path, open_test_store
) -> None:
    from athenaeum import doctor

    holder = root.parent  # an absolute entry that holds the knowledge directory is never used
    _write_config(root, recall={"extra_intake_roots": ["raw/auto-memory", str(holder)]})
    result = doctor.check_intake_roots(load_config(root), open_test_store(root), tmp_path / "cache")
    assert result.status == "warn"
    assert os.fspath(holder) in result.detail and "configured extra intake root" in result.detail


def test_doctor_counts_a_usable_extra_root_before_anything_is_recorded(
    tmp_path: Path, root: Path, extra: Path,
    open_test_store,
) -> None:
    from athenaeum import doctor

    config = _extra_config(root, extra)
    result = doctor.check_intake_roots(config, open_test_store(root), tmp_path / "cache")
    assert result.status == "ok" and "1 declared extra intake folder" in result.detail
