# SPDX-License-Identifier: Apache-2.0
"""The storage, schema and fold migration and backfill CLI writers run under an open
store (athenaeum#3853, parent athenaeum#3646).

Each test drives one entry point through ``athenaeum.cli.main`` on a fresh knowledge root,
with no store opened by the test itself, and asserts that none of the write sites named
for it in the unbound-view inventory took the unbound branch of ``DirView._access`` (a
write no open store owns goes straight to disk, ungated). The write must also have
happened, so a test cannot pass by driving a path that wrote nothing. Every test has a
negative control: with the entry point's ``facade_for`` replaced by a no-op, the recorder
sees those same writes, so the assertion can fail.
"""

from __future__ import annotations

import contextlib

import json
from pathlib import Path

import pytest

import athenaeum._cmd_fold_migrate
import athenaeum._cmd_merges
import athenaeum._cmd_storage
import athenaeum.storage
from athenaeum import fold_bodies, fold_migrate
from athenaeum.cli import main
from athenaeum.config import resolve_cache_dir
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import facade, local, put_undo_file
from tests.test_fold_stub_3619 import _legacy
from tests.test_pending_merges_pii import EMAIL, _queue_proposal, _seed_root, _write_page
from tests.test_storage_migrate_pii import (
    _DECLARED_YAML,
    _seed_knowledge_root,
    _write_name_email_page,
)
from tests.unbound_writes import UnboundWrites, record_unbound_writes


def _schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "a.md"
    page.write_text("---\nuid: '1'\ntype: concept\nname: A\n---\nBody text.\n", encoding="utf-8")
    before = page.read_text(encoding="utf-8")
    assert main(["schema", "migrate", "--path", str(wiki.parent), "--apply"]) == 0
    assert page.read_text(encoding="utf-8") != before
    return ("schema_migrate.py:apply_migrations",)


def _memory_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "a.md"
    page.write_text("---\nuid: '1'\ntype: person\nname: A\n---\nBody text.\n", encoding="utf-8")
    assert main(["memory-class", "backfill", "--path", str(wiki.parent), "--apply"]) == 0
    assert "memory_class: entity" in page.read_text(encoding="utf-8")
    return ("memory_class_backfill.py:apply_backfill",)


def _description(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    page = wiki / "a.md"
    page.write_text("---\nuid: a\nname: A\n---\n# A\n\nA is a page.\n", encoding="utf-8")
    argv = ["description", "backfill", "--path", str(wiki.parent), "--mechanical", "--apply"]
    assert main(argv) == 0
    assert "description:" in page.read_text(encoding="utf-8")
    return ("page_description.py:apply_description_backfill",)


def _fold_apply_and_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    """``fold-migrate --apply`` then ``--restore`` after a repair re-pointed the stub."""
    root, wiki = _legacy(tmp_path)
    page = wiki / "old-fold.md"
    fingerprint = fold_migrate.plan_migration(wiki).fingerprint
    base = ["fold-migrate", "--path", str(root), "--json"]
    assert main([*base, "--apply", "--fingerprint", fingerprint]) == 0
    assert "LEGACY-TOMBSTONE-BODY" not in page.read_text(encoding="utf-8")
    # A repair after the migration: the restore keeps it, which is a page write of its own.
    page.write_text(
        page.read_text(encoding="utf-8").replace("folded_into: canonical", "folded_into: other"),
        encoding="utf-8",
    )
    assert main([*base, "--restore"]) == 0
    restored = page.read_text(encoding="utf-8")
    assert "LEGACY-TOMBSTONE-BODY" in restored and "folded_into: other" in restored
    return (
        "fold_migrate.py:apply_migration",
        "fold_migrate.py:_merge_restored_archive",
        "fold_migrate.py:restore_migration",
    )


def _fold_restore_interrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    """A ``--restore`` that fails while rebuilding the archive puts the archive back."""
    root, wiki = _legacy(tmp_path)
    fingerprint = fold_migrate.plan_migration(wiki).fingerprint
    base = ["fold-migrate", "--path", str(root), "--json"]
    assert main([*base, "--apply", "--fingerprint", fingerprint]) == 0
    stripped = (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("interrupted")

    monkeypatch.setattr(fold_migrate, "_merge_restored_archive", boom)
    with pytest.raises(RuntimeError, match="interrupted"):
        main([*base, "--restore"])
    assert (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8") == stripped
    return ("fold_migrate.py:_restore_archive",)


def _fold_restore_path_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, ...]:
    """``fold-migrate --restore`` of an undo entry recorded by path, not by reference."""
    root, wiki = _legacy(tmp_path)
    page = wiki / "old-fold.md"
    full = page.read_text(encoding="utf-8")
    undo_id = put_undo_file(page, cache_dir=resolve_cache_dir(None))
    meta, _body = parse_frontmatter(full)
    assert isinstance(meta, dict)
    stub = {**fold_bodies.stub_meta(meta, undo_id), fold_migrate.FOLD_BODY_MIGRATED_FIELD: True}
    page.write_text(render_frontmatter(stub), encoding="utf-8")
    assert main(["fold-migrate", "--path", str(root), "--json", "--restore"]) == 0
    assert "LEGACY-TOMBSTONE-BODY" in page.read_text(encoding="utf-8")
    return ("storage/undo.py:restore_undo",)


def _migrate_pii_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    root = _seed_knowledge_root(tmp_path)
    page = root / "wiki" / "jane.md"
    argv = ["storage", "migrate-pii", "--path", str(root), "--page", str(page), "--apply"]
    assert main(argv) == 0
    assert "jane@example.com" not in page.read_text(encoding="utf-8")
    return ("_cmd_storage.py:_apply_plan",)


def _migrate_pii_all_scrubs_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, ...]:
    root = _seed_root(tmp_path)
    _write_page(root)
    queue = _queue_proposal(root)
    assert main(["storage", "migrate-pii", "--path", str(root), "--all", "--apply"]) == 0
    assert EMAIL not in queue.read_text(encoding="utf-8")
    return ("_cmd_storage.py:_apply_plan", "pending_merges_pii.py:_write_text")


def _migrate_pii_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    root = tmp_path / "knowledge"
    root.mkdir()
    (root / "athenaeum.yaml").write_text(
        "storage:\n  mapping:\n    pii: excluded\n" + _DECLARED_YAML, encoding="utf-8"
    )
    wiki = root / "wiki"
    _write_name_email_page(wiki, "jane.doe-at-acme.md", uid="s1", email="jane.doe@acme.example")
    linker = wiki / "linker.md"
    linker.write_text(
        "---\nuid: s9\nname: Linker\ntype: concept\n---\nSee [[jane.doe-at-acme]].\n",
        encoding="utf-8",
    )
    argv = ["storage", "migrate-pii", "--path", str(root), "--all", "--rename-only", "--apply"]
    assert main(argv) == 0
    assert "[[jane-doe]]" in linker.read_text(encoding="utf-8")
    assert not (wiki / "jane.doe-at-acme.md").exists()
    return ("storage_migrate.py:apply_name_email_rename", "pending_merges.py:_cas_rewrite")


def _decisions_scrub_pii(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    root = _seed_root(tmp_path)
    _write_page(root)
    queue = _queue_proposal(root)
    assert main(["decisions", "scrub-pii", "--path", str(root), "--apply"]) == 0
    assert EMAIL not in queue.read_text(encoding="utf-8")
    return ("pending_merges_pii.py:_write_text",)


#: id -> (scenario, where the entry point's ``facade_for`` lives)
CASES = {
    "schema-migrate": (_schema, athenaeum.storage),
    "memory-class-backfill": (_memory_class, athenaeum.storage),
    "description-backfill": (_description, athenaeum.storage),
    "fold-migrate-apply-restore": (_fold_apply_and_restore, athenaeum._cmd_fold_migrate),
    "fold-migrate-restore-interrupted": (_fold_restore_interrupted, athenaeum._cmd_fold_migrate),
    "fold-migrate-restore-path-recorded": (
        _fold_restore_path_recorded,
        athenaeum._cmd_fold_migrate,
    ),
    "migrate-pii-page": (_migrate_pii_page, athenaeum._cmd_storage),
    "migrate-pii-all-scrubs-the-queue": (
        _migrate_pii_all_scrubs_the_queue,
        athenaeum._cmd_storage,
    ),
    "migrate-pii-rename": (_migrate_pii_rename, athenaeum._cmd_storage),
    "decisions-scrub-pii": (_decisions_scrub_pii, athenaeum._cmd_merges),
}


def _hit(writes: UnboundWrites, sites: tuple[str, ...]) -> set[str]:
    """The *sites* (``"module.py:function"``) some unbound write was made from."""
    seen = {f"{w.site[0]}:{w.site[1]}" for w in writes.writes if w.site is not None}
    return seen & set(sites)


def _spy_on_facade_for(monkeypatch: pytest.MonkeyPatch, where: object) -> list[Path]:
    """Wrap the entry point's ``facade_for``; the roots it was called with are recorded."""
    real = where.facade_for  # type: ignore[attr-defined]
    roots: list[Path] = []

    def spy(root: object, *args: object, **kwargs: object) -> object:
        roots.append(Path(str(root)))
        return real(root, *args, **kwargs)

    monkeypatch.setattr(where, "facade_for", spy)
    return roots


@pytest.mark.parametrize("case", CASES)
def test_writers_are_bound_to_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    scenario, where = CASES[case]
    roots = _spy_on_facade_for(monkeypatch, where)
    with record_unbound_writes() as writes:
        sites = scenario(tmp_path, monkeypatch)
    assert not _hit(writes, sites), writes.describe()
    # Other code in the same run may open a store on its own (a pii attribution reader, the
    # undo area), so the entry point's own call is checked directly too.
    assert tmp_path / "knowledge" in roots


@pytest.mark.parametrize("case", CASES)
def test_negative_control_unbound_without_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """With the entry point's store open removed, the recorder does see its rows' writes.

    Other code in these runs opens a store of its own on the same root, which would bind
    the rows by accident, so the control also hides every store that is open or
    described from the view layer.
    """
    scenario, where = CASES[case]
    monkeypatch.setattr(where, "facade_for", lambda *_a, **_k: None)
    monkeypatch.setattr(facade, "_described", lambda: [])
    monkeypatch.setattr(facade, "_view_roots", lambda: [])
    monkeypatch.setattr(local, "store_locations", lambda: [])
    # The refusal is live (athenaeum#3646): with no store owning the views, the run is
    # refused at its first store write and stops there. Every row being bound is now
    # enforced by the positive tests (an unbound row raises); the control shows the
    # scenario reaches store writes and that the refusal stops it.
    sites: tuple[str, ...] | None = None
    with record_unbound_writes() as writes, contextlib.suppress(Exception):
        sites = scenario(tmp_path, monkeypatch)
    if sites is not None:
        # No marker and no store under this root: not store content, so nothing refused
        # the run, and every row of the entry point is seen unbound.
        assert _hit(writes, sites) == set(sites), writes.describe()
    else:
        assert writes.refused, writes.describe()


def test_json_output_still_parses_for_fold_migrate(tmp_path: Path, capsys) -> None:
    """Opening the store prints nothing: the ``--json`` payload is still the only output."""
    root, wiki = _legacy(tmp_path)
    capsys.readouterr()
    fingerprint = fold_migrate.plan_migration(wiki).fingerprint
    argv = ["fold-migrate", "--path", str(root), "--json", "--apply", "--fingerprint", fingerprint]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["tombstones_stripped"] == 1
