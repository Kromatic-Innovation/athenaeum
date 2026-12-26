# SPDX-License-Identifier: Apache-2.0
"""``athenaeum schema migrate`` — issue athenaeum#1628 Plan item 4.

Covers: dry-run (the default) leaves a tmp wiki byte-identical; --apply
stamps pending eager rule-based migrations and is idempotent on a second
run; a page whose next pending migration is model-derivation is left
alone; frontmatter-less/empty/unparseable pages are skipped and counted,
never given synthetic frontmatter; and the CLI wiring (dry-run default,
--apply, --dry-run overrides --apply, --json). No test here touches a
live knowledge store.
"""

from __future__ import annotations

import json as json_module
from collections.abc import Iterator
from pathlib import Path

import pytest

from athenaeum.cli import main
from athenaeum.models import parse_frontmatter
from athenaeum.schema_migrate import (
    apply_migrations,
    build_migrate_report,
    discover_wiki_pages,
    insert_schema_fields,
)
from tests.ledger_opens import join_lease_threads, lease_threads


@pytest.fixture(autouse=True)
def _no_lease_thread_left_running() -> Iterator[None]:
    """A lease this module's commands take is released, and its thread ends, in the test."""
    before = lease_threads()
    yield
    assert join_lease_threads(before=before) == []


def _page(root: Path, name: str, frontmatter: str, body: str = "Body text.\n") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter}\n---\n{body}", encoding="utf-8")
    return path


_OPENER = None


@pytest.fixture(autouse=True)
def _store_opener(open_test_store):
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _kstore(root: Path):
    """The real store over *root*, closed at the end of the test (athenaeum#3919)."""
    return _OPENER(root)


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge" / "wiki"
    root.mkdir(parents=True)
    return root


# --- discover_wiki_pages -----------------------------------------------------


class TestDiscoverWikiPages:
    def test_skips_underscore_prefixed_infra_files(self, wiki: Path) -> None:
        _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        (wiki / "_pending_questions.md").write_text("infra\n", encoding="utf-8")
        found = discover_wiki_pages(_kstore(wiki.parent))
        assert [p.name for p in found] == ["a.md"]

    def test_pins_the_result_set_on_a_mixed_tree(self, wiki: Path) -> None:
        """Pin ``discover_wiki_pages`` on a tree with every awkward shape (athenaeum#3474).

        Since the reroute through ``storage.wiki_view`` a page is a ``.md`` file
        with no ``_``- or ``.``-prefixed path segment. Before it, this was a
        plain ``rglob("*.md")`` minus files whose own NAME starts with ``_``,
        and these three files WERE returned and are now dropped:
        ``.obsidian/x.md`` (editor config), ``_archive/x.md`` and
        ``_schema/types.md`` (the ``_schema/`` directory holds the operator's
        schema fragments, ``_*`` directories are engine state such as ledgers,
        rejected pages and evidence, none of which is an entity page).
        Everything else is unchanged: ``a.md``, nested pages, and the
        exclusion of ``_index.md`` / ``people/_note.md`` and non-``.md`` files.
        """
        for rel in (
            "a.md",
            "people/ada.md",
            "people/deep/grace.md",
            "_index.md",
            "people/_note.md",
            "_archive/x.md",
            "_schema/types.md",
            ".obsidian/x.md",
            "notes.txt",
            "people/data.json",
        ):
            target = wiki / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x\n", encoding="utf-8")

        pages = discover_wiki_pages(_kstore(wiki.parent))
        found = [p.relative_to(wiki).as_posix() for p in pages]
        assert found == [
            "a.md",
            "people/ada.md",
            "people/deep/grace.md",
        ]


    def test_apply_leaves_engine_directories_alone(self, wiki: Path) -> None:
        """Pages under ``_``/``.`` directories are not scanned or rewritten (athenaeum#3474)."""
        _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        hidden = _page(wiki, "_archive/old.md", "uid: '2'\ntype: concept\nname: Old")
        before = hidden.read_bytes()

        report = build_migrate_report(_kstore(wiki.parent))
        assert report.scanned == 1
        assert apply_migrations(report, _kstore(wiki.parent)) == 1
        assert hidden.read_bytes() == before


# --- build_migrate_report / apply_migrations ---------------------------------


class TestBuildAndApply:
    def test_dry_run_leaves_the_tree_byte_identical(self, wiki: Path) -> None:
        path = _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        before = path.read_text(encoding="utf-8")

        report = build_migrate_report(_kstore(wiki.parent))
        assert len(report.migrations) == 1

        after = path.read_text(encoding="utf-8")
        assert after == before

    def test_apply_stamps_schema_version_one(self, wiki: Path) -> None:
        path = _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        report = build_migrate_report(_kstore(wiki.parent))
        changed = apply_migrations(report, _kstore(wiki.parent))
        assert changed == 1

        meta, _body = parse_frontmatter(path.read_text(encoding="utf-8"))
        assert meta["schema_version"] == 1

    def test_a_page_symlinked_into_a_sibling_directory_migrates(self, wiki: Path) -> None:
        """A nested page that links into a sibling directory is read and written
        through the wiki's own view, not a view rooted at the page's parent,
        which would refuse the link target (athenaeum#3474 review)."""
        target = _page(wiki, "orgs/x.md", "uid: '2'\ntype: concept\nname: X")
        link = wiki / "people" / "ada.md"
        link.parent.mkdir(parents=True)
        link.symlink_to(Path("..") / "orgs" / "x.md")

        report = build_migrate_report(_kstore(wiki.parent))
        assert {o.path for o in report.migrations} == {target, link}
        assert apply_migrations(report, _kstore(wiki.parent)) >= 1

        meta, _body = parse_frontmatter(target.read_text(encoding="utf-8"))
        assert meta["schema_version"] == 1
        meta, _body = parse_frontmatter(link.read_text(encoding="utf-8"))
        assert meta["schema_version"] == 1

    def test_apply_touches_only_the_frontmatter_block(self, wiki: Path) -> None:
        path = _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A", body="Untouched body.\n")
        report = build_migrate_report(_kstore(wiki.parent))
        apply_migrations(report, _kstore(wiki.parent))

        text = path.read_text(encoding="utf-8")
        assert text.endswith("---\nUntouched body.\n")
        assert "schema_version: 1" in text

    def test_second_apply_is_idempotent_and_byte_identical(self, wiki: Path) -> None:
        path = _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        report1 = build_migrate_report(_kstore(wiki.parent))
        apply_migrations(report1, _kstore(wiki.parent))
        after_first = path.read_text(encoding="utf-8")

        report2 = build_migrate_report(_kstore(wiki.parent))
        # Nothing eager left to apply -- schema_version is now 1, and the
        # only pending migration (v1->v2) is model-derivation.
        assert report2.migrations == []
        changed = apply_migrations(report2, _kstore(wiki.parent))
        assert changed == 0

        after_second = path.read_text(encoding="utf-8")
        assert after_second == after_first

    def test_page_whose_next_pending_migration_is_model_is_left_alone(self, wiki: Path) -> None:
        path = _page(
            wiki, "b.md", "uid: '2'\ntype: concept\nname: B\nschema_version: 1\n"
        )
        before = path.read_text(encoding="utf-8")
        report = build_migrate_report(_kstore(wiki.parent))
        [outcome] = report.outcomes
        assert outcome.reason == "next-pending-is-model"
        assert outcome.migrated is False

        changed = apply_migrations(report, _kstore(wiki.parent))
        assert changed == 0
        assert path.read_text(encoding="utf-8") == before

    def test_fully_current_page_reports_already_current(self, wiki: Path) -> None:
        _page(wiki, "c.md", "uid: '3'\ntype: concept\nname: C\nschema_version: 2\n")
        report = build_migrate_report(_kstore(wiki.parent))
        [outcome] = report.outcomes
        assert outcome.reason == "already-current"

    def test_no_frontmatter_page_is_skipped_never_synthesized(self, wiki: Path) -> None:
        path = wiki / "plain.md"
        path.write_text("Just a plain markdown file, no frontmatter.\n", encoding="utf-8")
        report = build_migrate_report(_kstore(wiki.parent))
        [outcome] = report.outcomes
        assert outcome.reason == "no-frontmatter"

        changed = apply_migrations(report, _kstore(wiki.parent))
        assert changed == 0
        assert path.read_text(encoding="utf-8") == "Just a plain markdown file, no frontmatter.\n"

    def test_concurrent_advance_between_scan_and_apply_is_not_clobbered(self, wiki: Path) -> None:
        path = _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        report = build_migrate_report(_kstore(wiki.parent))
        # Simulate a concurrent writer landing schema_version: 1 first.
        path.write_text(
            "---\nuid: '1'\ntype: concept\nname: A\nschema_version: 1\n---\nBody text.\n",
            encoding="utf-8",
        )
        changed = apply_migrations(report, _kstore(wiki.parent))
        assert changed == 0


# --- insert_schema_fields -----------------------------------------------------


class TestInsertSchemaFields:
    def test_no_frontmatter_returns_none(self) -> None:
        assert insert_schema_fields("no frontmatter here\n", 1, {}) is None

    def test_inserts_schema_version_line(self) -> None:
        text = "---\nuid: '1'\n---\nBody.\n"
        updated = insert_schema_fields(text, 1, {})
        assert updated == "---\nuid: '1'\nschema_version: 1\n---\nBody.\n"

    def test_inserts_produced_fields_too(self) -> None:
        text = "---\nuid: '1'\n---\nBody.\n"
        updated = insert_schema_fields(text, 1, {"extra": "value"})
        assert updated is not None
        assert "schema_version: 1" in updated
        assert "extra: value" in updated


# --- CLI -----------------------------------------------------------------------


class TestCLI:
    def test_dry_run_default(self, wiki: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        before = (wiki / "a.md").read_text(encoding="utf-8")

        rc = main(["schema", "migrate", "--path", str(wiki.parent)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "dry run: nothing written" in out
        assert (wiki / "a.md").read_text(encoding="utf-8") == before

    def test_apply_writes(self, wiki: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        rc = main(["schema", "migrate", "--path", str(wiki.parent), "--apply"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "applied: 1 file(s) written" in out
        meta, _ = parse_frontmatter((wiki / "a.md").read_text(encoding="utf-8"))
        assert meta["schema_version"] == 1

    def test_apply_is_idempotent_through_the_cli_too(
        self, wiki: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        main(["schema", "migrate", "--path", str(wiki.parent), "--apply"])
        capsys.readouterr()
        after_first = (wiki / "a.md").read_text(encoding="utf-8")

        rc = main(["schema", "migrate", "--path", str(wiki.parent), "--apply"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "applied: 0 file(s) written" in out
        assert (wiki / "a.md").read_text(encoding="utf-8") == after_first

    def test_dry_run_overrides_apply(self, wiki: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        rc = main(["schema", "migrate", "--path", str(wiki.parent), "--apply", "--dry-run"])
        assert rc == 0
        meta, _ = parse_frontmatter((wiki / "a.md").read_text(encoding="utf-8"))
        assert "schema_version" not in meta

    def test_json_output(self, wiki: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        rc = main(["schema", "migrate", "--path", str(wiki.parent), "--json"])
        assert rc == 0
        payload = json_module.loads(capsys.readouterr().out)
        assert payload["scanned"] == 1
        assert payload["migrated"] == 1
        assert payload["applied"] is False

    def test_missing_wiki_dir_errors(self, tmp_path: Path) -> None:
        rc = main(["schema", "migrate", "--path", str(tmp_path / "nope")])
        assert rc == 1

    def test_apply_refuses_when_the_run_lock_is_held(
        self, wiki: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``migrate --apply`` WRITES, so it takes the run lock the way
        every other writing ``_cmd_*`` module does (issue athenaeum#2453)."""
        from athenaeum._cli_shared import EXIT_LOCK_HELD
        from athenaeum.storage.runlock import RunLock

        path = _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        before = path.read_text(encoding="utf-8")

        knowledge_root = wiki.parent
        lock = RunLock(knowledge_root, wait=0)
        lock.acquire()
        try:
            rc = main(["schema", "migrate", "--path", str(knowledge_root), "--apply"])
        finally:
            lock.release()

        assert rc == EXIT_LOCK_HELD
        assert "holds the lock" in capsys.readouterr().err
        assert path.read_text(encoding="utf-8") == before

    def test_apply_succeeds_when_the_run_lock_is_free(
        self, wiki: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Existing successful --apply behaviour is unchanged when the lock
        is free (issue athenaeum#2453)."""
        path = _page(wiki, "a.md", "uid: '1'\ntype: concept\nname: A")
        rc = main(["schema", "migrate", "--path", str(wiki.parent), "--apply"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "applied: 1 file(s) written" in out
        meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        assert meta["schema_version"] == 1
