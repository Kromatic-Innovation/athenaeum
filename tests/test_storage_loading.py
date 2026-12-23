# SPDX-License-Identifier: Apache-2.0
"""Config loading and entity-index loading live in ``athenaeum.storage`` (athenaeum#3233).

``config`` and ``models`` stay pure: they read nothing for these entry points and
import nothing from ``athenaeum.storage``. ``storage.load_config`` reads the file
and calls the pure ``config.parse_config``; ``storage.load_entity_index`` walks
the pages and ends in ``EntityIndex.from_page_records``.
"""

from __future__ import annotations

import ast
import copy
from pathlib import Path

import pytest

from athenaeum import config as config_module
from athenaeum import storage
from athenaeum.models import EntityIndex, PageIndexRecord, parse_frontmatter, resolve_page_type

SRC = Path(__file__).resolve().parent.parent / "src" / "athenaeum"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    root = tmp_path / "wiki"
    _write(
        root / "alex.md",
        "---\nuid: person-alex\nname: Alex Doe\ntype: person\n"
        "aliases:\n  - Al\n  - ''\n  - A. Doe\n---\n\n# Alex\n",
    )
    _write(
        root / "acme.md",
        "---\nuid: company-acme\nname: Acme\nmetadata:\n  type: company\n---\n\n# Acme\n",
    )
    _write(root / "loose.md", "---\nname: Loose Note\n---\n\nno uid here\n")
    _write(root / "nameless.md", "---\nuid: x-1\n---\n\nno name\n")
    _write(root / "no-frontmatter.md", "just text\n")
    _write(root / "_hidden.md", "---\nuid: hidden-1\nname: Hidden\n---\n")
    return root


def _reference_entries(wiki: Path) -> dict[str, tuple[str, Path, str | None]]:
    """Name/alias key -> (uid-or-name, path, type), computed without ``EntityIndex``.

    The rules the removed ``EntityIndex(wiki_root)`` constructor applied: sorted
    ``*.md`` files, ``_``-prefixed names skipped, a page needs a ``name``,
    ``type`` resolved through ``resolve_page_type``, last write wins per key.
    """
    entries: dict[str, tuple[str, Path, str | None]] = {}
    for fpath in sorted(wiki.glob("*.md")):
        if fpath.name.startswith("_"):
            continue
        meta, _ = parse_frontmatter(fpath.read_text(encoding="utf-8"))
        if not meta or not meta.get("name"):
            continue
        uid, name = str(meta.get("uid", "")), str(meta["name"])
        page_type = resolve_page_type(meta) or None
        entry = (uid or name, fpath, page_type)
        entries[name.lower()] = entry
        for alias in meta.get("aliases", []):  # type: ignore[attr-defined]
            if alias:
                entries[str(alias).lower()] = entry
    return entries


class TestLoadEntityIndex:
    def test_returns_the_same_entries_as_the_old_constructor(
        self, wiki: Path, content_reader
    ) -> None:
        index = storage.load_entity_index(wiki, reader=content_reader)

        expected = _reference_entries(wiki)
        assert {k: tuple(v) for k, v in index.items()} == expected
        assert len(index) == len(expected)
        assert index.get_by_uid("person-alex") == wiki / "alex.md"
        assert index.get_by_uid("company-acme") == wiki / "acme.md"
        assert index.get_by_uid("hidden-1") is None
        assert index.has_entity_format(wiki / "alex.md")
        assert not index.has_entity_format(wiki / "loose.md")
        assert sorted(index.pages_of_type("company")) == [
            ("company-acme", "Acme", wiki / "acme.md")
        ]
        assert sorted(index.pages_of_type("person")) == [
            ("person-alex", "Alex Doe", wiki / "alex.md")
        ]

    def test_missing_wiki_is_an_empty_index(self, tmp_path: Path, content_reader) -> None:
        index = storage.load_entity_index(tmp_path / "absent", reader=content_reader)
        assert len(index) == 0

    def test_same_result_as_from_page_records(
        self, wiki: Path, content_reader, open_test_store
    ) -> None:
        loaded = storage.load_entity_index(wiki, reader=content_reader)
        records = []
        for fpath in sorted(wiki.glob("*.md")):
            parsed = EntityIndex.read_page_record(fpath, reader=content_reader)
            if parsed is not None and not fpath.name.startswith("_"):
                records.append((fpath, parsed[0]))
        wiki_store = open_test_store.for_directory(wiki).store
        built = EntityIndex.from_page_records(
            wiki_store, records, storage.PageLocator(wiki, reader=content_reader)
        )
        assert dict(loaded.items()) == dict(built.items())
        assert built.store is wiki_store
        assert built.location is None
        assert not hasattr(built, "wiki_root")

    def test_index_carries_its_locator(self, wiki: Path, content_reader) -> None:
        index = storage.load_entity_index(wiki, reader=content_reader)
        assert isinstance(index.locator, storage.PageLocator)
        assert index.locator.wiki_root == wiki

    def test_locator_index_loads_through_storage(self, wiki: Path, content_reader) -> None:
        locator = storage.PageLocator(wiki, reader=content_reader)
        assert locator.locate_uid("person-alex") == wiki / "alex.md"
        assert locator.locate_name("al") == wiki / "alex.md"

    def test_empty_index_is_constructible_from_a_locator_and_registers(
        self, wiki: Path, content_reader, open_test_store
    ) -> None:
        wiki_store = open_test_store.for_directory(wiki).store
        index = EntityIndex(wiki_store, storage.PageLocator(wiki, reader=content_reader))
        assert len(index) == 0
        record = PageIndexRecord("u-1", "One", "", ())
        built = EntityIndex.from_page_records(
            wiki_store,
            [(wiki / "one.md", record)],
            storage.PageLocator(wiki, reader=content_reader),
        )
        assert built.get_by_uid("u-1") == wiki / "one.md"


class TestLoadConfig:
    def test_reads_the_file_and_merges_over_defaults(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "athenaeum.yaml", "librarian:\n  oversize_page_action: review\nextra: 1\n"
        )
        loaded = storage.load_config(tmp_path)
        assert loaded["extra"] == 1
        assert loaded["librarian"]["oversize_page_action"] == "review"
        assert loaded == config_module.parse_config(
            (tmp_path / "athenaeum.yaml").read_text(encoding="utf-8"), tmp_path
        )

    def test_missing_file_is_the_defaults(self, tmp_path: Path) -> None:
        assert storage.load_config(tmp_path) == config_module.parse_config(None, tmp_path)

    def test_invalid_yaml_and_non_mapping_are_the_defaults(self, tmp_path: Path) -> None:
        defaults = config_module.parse_config(None, tmp_path)
        assert config_module.parse_config("a: [unclosed", tmp_path) == defaults
        assert config_module.parse_config("- just\n- a list\n", tmp_path) == defaults

    def test_non_utf8_file_still_raises(self, tmp_path: Path) -> None:
        (tmp_path / "athenaeum.yaml").write_bytes(b"\xff\xfe\x00bad")
        # Non-UTF-8 bytes raise UnicodeDecodeError (a ValueError), which the
        # old body did not catch either: the behaviour is unchanged, not widened.
        with pytest.raises(UnicodeDecodeError):
            storage.load_config(tmp_path)

    def test_parse_config_does_not_mutate_defaults(self, tmp_path: Path) -> None:
        before = copy.deepcopy(config_module._DEFAULTS)
        parsed = config_module.parse_config("recall:\n  extra_intake_roots: [a]\n", tmp_path)
        parsed["recall"]["extra_intake_roots"].append("b")
        assert config_module._DEFAULTS == before

    def test_parse_config_warns_on_a_removed_key(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        removed = next(iter(config_module._REMOVED_CONFIG_KEYS))
        section, _, rest = removed.partition(".")
        if "." in rest:
            sub, _, key = rest.partition(".")
            text = f"{section}:\n  {sub}:\n    {key}: true\n"
        else:
            text = f"{section}:\n  {rest}: true\n"
        with caplog.at_level("WARNING", logger=config_module.logger.name):
            config_module.parse_config(text, tmp_path)
        assert removed in caplog.text
        assert str(tmp_path / "athenaeum.yaml") in caplog.text


def _in_storage_package(name: str) -> bool:
    """True for ``athenaeum.storage`` and its submodules, not for a sibling such as
    ``athenaeum.storage_settings`` (athenaeum#3342)."""
    return name == "athenaeum.storage" or name.startswith("athenaeum.storage.")


def _storage_import_offenders(source: str, *, allow_local_module_import: bool) -> list[int]:
    """Line numbers of ``athenaeum.storage*`` imports other than the tier-0 ``local``.

    Allowed: ``from athenaeum.storage import local`` always (tier 0, importable
    from any tier); ``import athenaeum.storage.local`` only when
    ``allow_local_module_import``. Everything else under ``athenaeum.storage``
    (facade, loading, routing, ``from athenaeum.storage.local import x``) is refused.
    """
    offenders: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and _in_storage_package(node.module or ""):
            if not (
                node.module == "athenaeum.storage" and [a.name for a in node.names] == ["local"]
            ):
                offenders.append(node.lineno)
        elif isinstance(node, ast.Import):
            offenders += [
                node.lineno
                for a in node.names
                if _in_storage_package(a.name)
                and not (allow_local_module_import and a.name == "athenaeum.storage.local")
            ]
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module == "athenaeum"
            and any(a.name == "storage" for a in node.names)
        ):
            offenders.append(node.lineno)
    return offenders


class TestConfigAndModelsStayPure:
    @pytest.mark.parametrize("module", ["config", "models"])
    def test_imports_nothing_from_storage(self, module: str) -> None:
        # ``athenaeum.storage.local`` is tier 0 and may be imported by a module
        # of any tier; ``config`` may spell it either way (athenaeum#3469).
        source = (SRC / f"{module}.py").read_text(encoding="utf-8")
        assert _storage_import_offenders(source, allow_local_module_import=module == "config") == []

    @pytest.mark.parametrize(
        "line",
        [
            "from athenaeum.storage import facade",
            "from athenaeum.storage import open_facade",
            "from athenaeum.storage import local, facade",
            "from athenaeum.storage.facade import open_facade",
            "from athenaeum.storage.local import read_page",
            "import athenaeum.storage.facade",
            "import athenaeum.storage",
            "from athenaeum import storage",
        ],
    )
    def test_config_refuses_every_non_local_storage_import(self, line: str) -> None:
        assert _storage_import_offenders(line, allow_local_module_import=True) == [1]

    @pytest.mark.parametrize(
        "line", ["import athenaeum.storage.local", "from athenaeum.storage import local"]
    )
    def test_config_allows_exactly_the_local_imports(self, line: str) -> None:
        assert _storage_import_offenders(line, allow_local_module_import=True) == []

    @pytest.mark.parametrize(
        "line",
        [
            "from athenaeum.storage_settings import resolve_storage_routes",
            "import athenaeum.storage_settings",
        ],
    )
    def test_a_sibling_module_is_not_the_storage_package(self, line: str) -> None:
        assert _storage_import_offenders(line, allow_local_module_import=True) == []

    def test_moved_names_are_gone_from_config_and_models(self) -> None:
        from athenaeum import models

        assert not hasattr(config_module, "load_config")
        assert not hasattr(models, "PageLocator")
        assert not hasattr(EntityIndex, "_load")

    def test_storage_package_stays_lazy(self) -> None:
        import subprocess
        import sys

        code = (
            "import sys, athenaeum.storage; "
            "assert 'athenaeum.config' not in sys.modules; "
            "assert 'athenaeum.storage.loading' not in sys.modules; "
            "from athenaeum.storage import load_config; "
            "assert 'athenaeum.storage.loading' in sys.modules; "
            "assert 'athenaeum.storage.routing' not in sys.modules"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


class TestLoadConfigParity:
    """``config._load_config_from_disk`` is the in-module copy of ``storage.load_config``."""

    def test_fixture_yaml(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "athenaeum.yaml", "recall:\n  extra_intake_roots: [x]\nauto_recall: false\n"
        )
        assert config_module._load_config_from_disk(tmp_path) == storage.load_config(tmp_path)

    def test_missing_file(self, tmp_path: Path) -> None:
        assert config_module._load_config_from_disk(tmp_path) == storage.load_config(tmp_path)

    def test_no_root_falls_back_to_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(tmp_path / "knowledge" / "athenaeum.yaml", "auto_recall: false\n")
        monkeypatch.setenv("HOME", str(tmp_path))
        from_disk = config_module._load_config_from_disk(None)
        assert from_disk == storage.load_config(None)
        assert from_disk["auto_recall"] is False


class TestEntityIndexRejectsNonLocator:
    @pytest.mark.parametrize("bad", [(), [], None, "wiki"])
    def test_positional_non_locator_raises(
        self, wiki: Path, bad: object, open_test_store
    ) -> None:
        with pytest.raises(TypeError, match="load_entity_index"):
            EntityIndex(open_test_store.for_directory(wiki).store, bad)  # type: ignore[arg-type]
