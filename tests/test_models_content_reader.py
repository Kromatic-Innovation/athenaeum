# SPDX-License-Identifier: Apache-2.0
"""models reads store content through a caller-supplied reader (athenaeum#3486)."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from athenaeum import models
from athenaeum.models import (
    AutoMemoryFile,
    EntityIndex,
    PageReadRefusedError,
    RawFile,
    RawFileTooLargeError,
)
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import (
    load_entity_index,
    load_schema_list,
    local,
)
from athenaeum.storage.authz import Decision
from athenaeum.storage.facade import UnclassifiedPathError, open_store
from tests.store_support import wiki_index


@pytest.fixture(autouse=True)
def _locations_and_owner() -> Any:
    local._reset_store_locations()
    with acting_as(Caller.system("cli")):
        yield
    local._reset_store_locations()


PAGE = "---\nuid: aaaa1111\nname: Alice\ntype: person\n---\nbody\n"


def _store(tmp_path: Path, **kw: Any) -> Any:
    root = tmp_path / "knowledge"
    return open_store(
        {"storage": {"history": "none"}}, root, create=True, cache_dir=tmp_path / "cache", **kw
    )


def test_models_imports_nothing_from_storage() -> None:
    tree = ast.parse(Path(models.__file__).read_text(encoding="utf-8"))
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bad += [a.name for a in node.names if a.name.startswith("athenaeum.storage")]
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            names = [a.name for a in node.names]
            if mod.startswith("athenaeum.storage") or (node.level and mod.startswith("storage")):
                bad.append(mod)
            if mod in ("athenaeum", "") and "storage" in names:
                bad.append("storage")
    assert bad == []


def test_export_read_and_size_refuse_a_store_path(tmp_path: Path) -> None:
    store = _store(tmp_path)
    page = tmp_path / "knowledge" / "wiki" / "a.md"
    store.pages.put("a.md", PAGE.encode())
    with pytest.raises(local.LocalRefusal):
        local.export(page).read()
    with pytest.raises(local.LocalRefusal):
        local.export(page).size()


def test_export_read_outside_every_store_still_works(tmp_path: Path) -> None:
    _store(tmp_path)
    outside = tmp_path / "elsewhere.txt"
    outside.write_bytes(b"0123456789")
    assert local.export(outside).read() == b"0123456789"
    assert local.export(outside).read(max_bytes=4) == b"0123"
    assert local.export(outside).size() == 10


def test_open_store_then_index_and_raw_reads_never_touch_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    root = tmp_path / "knowledge"
    store.pages.put("a.md", PAGE.encode())
    (root / "raw" / "src").mkdir(parents=True)
    raw_path = root / "raw" / "src" / "20240101T000000Z-aabbccdd.md"
    raw_path.write_text("raw body", encoding="utf-8")
    (root / "raw" / "auto-memory" / "scope").mkdir(parents=True)
    am_path = root / "raw" / "auto-memory" / "scope" / "feedback_x.md"
    am_path.write_text("memory body", encoding="utf-8")
    calls: list[str] = []
    for name in ("read", "size"):
        real = getattr(local.Export, name)

        def spy(self: Any, *a: Any, _n: str = name, _real: Any = real, **k: Any) -> Any:
            calls.append(_n)
            return _real(self, *a, **k)

        monkeypatch.setattr(local.Export, name, spy)
    reader = store.content_reader()
    index = wiki_index(root / "wiki", reader=reader)
    assert index.lookup("Alice") is not None
    raw = RawFile(
        path=raw_path, source="src", timestamp="", uuid8="", reader=reader, max_content_bytes=1000
    )
    assert raw.content == "raw body"
    am = AutoMemoryFile(path=am_path, origin_scope="scope", memory_type="feedback", reader=reader)
    assert am.content == "memory body"
    assert calls == []


def test_models_store_reads_are_gated_and_audited(tmp_path: Path) -> None:
    asked: list[tuple[str, str]] = []

    class Recording:
        def __init__(self) -> None:
            self.deny = False

        def check(self, caller: Any, op: str, location: str) -> Decision:
            asked.append((op, location))
            return Decision.deny("no") if self.deny else Decision.allow()

    authz = Recording()
    config = {
        # athenaeum#4171: this asserts a row per read, so ask for rows, not per-run counts.
        "access_ledgers": {"own_reads": "rows"},
        "storage": {
            "history": "none",
            "adapters": {
                "vault": {
                    "backend": "files",
                    "surface_root": "vault",
                    "sensitive": True,
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": False,
                        "merge_eligible": False,
                    },
                }
            },
        }
    }
    root = tmp_path / "knowledge"
    store = open_store(config, root, create=True, cache_dir=tmp_path / "cache", authorizer=authz)
    store.pages.put("v.md", PAGE.encode(), location="vault")
    reader = store.content_reader()
    page = root / "vault" / "v.md"
    assert EntityIndex.read_page_record(page, reader=reader) is not None
    assert ("read", "vault") in asked
    audit = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    reads = [r["outcome"] for r in audit if r["location"] == "vault" and r["op"] == "read"]
    assert reads == ["granted"]
    authz.deny = True
    with pytest.raises(PermissionError):
        reader.read(page)
    audit = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert audit[-1]["outcome"] == "denied"


def test_missing_reader_raises(tmp_path: Path) -> None:
    p = tmp_path / "x.md"
    p.write_text("x")
    with pytest.raises(TypeError):
        RawFile(path=p, source="s", timestamp="", uuid8="")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        AutoMemoryFile(path=p, origin_scope="s", memory_type="user")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        EntityIndex.read_page_record(p)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        load_entity_index(tmp_path)  # type: ignore[call-arg]


def test_reader_refuses_a_path_in_no_namespace(tmp_path: Path) -> None:
    store = _store(tmp_path)
    root = tmp_path / "knowledge"
    unclassified = root / "foo.md"
    unclassified.write_text("local bytes", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("local bytes", encoding="utf-8")
    reader = store.content_reader()
    for path in (unclassified, outside):
        with pytest.raises(UnclassifiedPathError):
            reader.read(path)
        with pytest.raises(UnclassifiedPathError):
            reader.size(path)
        raw = RawFile(path=path, source="s", timestamp="", uuid8="", reader=reader)
        with pytest.raises(UnclassifiedPathError):
            _ = raw.content


class _Lying:
    """Reports a small size, as a file that grew after the check would."""

    def __init__(self, inner: Any, size: int) -> None:
        self.inner = inner
        self.fake = size
        self.asked: list[int | None] = []

    def size(self, path: Path) -> int:
        return self.fake

    def read(self, path: Path, max_bytes: int | None = None) -> bytes:
        self.asked.append(max_bytes)
        return self.inner.read(path, max_bytes)


def test_a_stale_size_still_reads_only_up_to_the_bound(tmp_path: Path) -> None:
    store = _store(tmp_path)
    raw_dir = tmp_path / "knowledge" / "raw" / "s"
    raw_dir.mkdir(parents=True)
    p = raw_dir / "g.md"
    p.write_bytes(b"x" * 5000)
    lying = _Lying(store.content_reader(), 10)
    raw = RawFile(path=p, source="s", timestamp="", uuid8="", reader=lying, max_content_bytes=1024)
    with pytest.raises(RawFileTooLargeError):
        _ = raw.content
    assert lying.asked  # non-empty: the check below is not vacuous
    assert all(a is not None and a <= 1025 for a in lying.asked)


def test_load_schema_list_returns_empty_when_schema_path_is_a_file(tmp_path: Path) -> None:
    store = _store(tmp_path)
    not_a_dir = tmp_path / "knowledge" / "wiki" / "_schema"
    not_a_dir.parent.mkdir(parents=True, exist_ok=True)
    not_a_dir.write_text("a file, not a directory")
    assert load_schema_list(store.content_reader(), not_a_dir, "types.md") == []


def test_load_schema_list_reads_a_table_through_the_reader(tmp_path: Path) -> None:
    store = _store(tmp_path)
    schema = tmp_path / "knowledge" / "wiki" / "_schema"
    schema.mkdir(parents=True)
    (schema / "types.md").write_text("| Type |\n|---|\n| person |\n| project |\n")
    assert load_schema_list(store.content_reader(), schema, "types.md") == ["person", "project"]


def test_denied_page_read_during_index_build_raises_and_names_the_page(tmp_path: Path) -> None:
    """A recording authorizer denies one indexed surface; the real ``_gate`` refuses it."""
    from athenaeum.storage import resolve_locator_surfaces

    asked: list[tuple[str, str]] = []

    class DenyRecipes:
        def check(self, caller: Any, op: str, location: str) -> Decision:
            asked.append((op, location))
            if location == "recipes":
                return Decision.deny("recipes are not readable here")
            return Decision.allow()

    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "recipes": {
                    "backing_store": "markdown",
                    "surface_root": "recipes",
                    "corpus_policy": {"embedded": True},
                }
            },
        }
    }
    root = tmp_path / "knowledge"
    store = open_store(
        config, root, create=True, cache_dir=tmp_path / "cache", authorizer=DenyRecipes()
    )
    store.pages.put("a.md", PAGE.encode())
    page = root / "recipes" / "loaf.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("---\nuid: rrrr3333\nname: Loaf\ntype: recipe\n---\nbody\n", encoding="utf-8")
    surfaces = resolve_locator_surfaces(root, config)
    reader = store.content_reader()

    with pytest.raises(PageReadRefusedError) as excinfo:
        wiki_index(root / "wiki", surfaces, reader=reader)
    assert str(page) in str(excinfo.value)
    assert "recipes are not readable here" in str(excinfo.value)
    assert ("read", "recipes") in asked

    # Counter-example: a missing file in the same tree is still skipped, no error.
    page.unlink()
    (root / "wiki" / "ghost.md").symlink_to(root / "wiki" / "nowhere.md")
    index = wiki_index(root / "wiki", surfaces, reader=reader)
    assert index.lookup("Alice") is not None


def test_a_dot_prefixed_file_at_the_top_of_wiki_is_not_a_page(tmp_path: Path) -> None:
    """An AppleDouble ``._x.md`` or an editor lock is in no namespace of the store; the
    index build skips it instead of stopping on a refusal."""
    store = _store(tmp_path)
    root = tmp_path / "knowledge"
    store.pages.put("a.md", PAGE.encode())
    (root / "wiki" / "._a.md").write_bytes(b"\x00\x05\x16\x07 not utf-8, not a page")
    (root / "wiki" / ".#a.md").symlink_to(root / "wiki" / "nowhere")
    index = wiki_index(root / "wiki", reader=store.content_reader())
    assert index.lookup("Alice") is not None


# -- D2: a symlinked auto-memory scope (athenaeum#3486, settled by athenaeum#3543) -------------


def _linked_scope(tmp_path: Path) -> tuple[Path, Path]:
    """``raw/auto-memory/proj`` linked to a folder outside the knowledge directory."""
    root = tmp_path / "knowledge"
    (root / "raw" / "auto-memory").mkdir(parents=True)
    (root / "wiki").mkdir()
    outside = tmp_path / "outside" / "memory"
    outside.mkdir(parents=True)
    (outside / "feedback_note.md").write_bytes(b"remembered")
    (root / "raw" / "auto-memory" / "proj").symlink_to(outside, target_is_directory=True)
    return root, outside


def _intake_config(*declared: tuple[str, Path]) -> dict[str, Any]:
    return {
        "recall": {"extra_intake_roots": ["raw/auto-memory"]},
        "storage": {
            "history": "none",
            "intake_roots": [{"link": link, "target": str(t)} for link, t in declared],
        },
    }


def test_a_declared_symlinked_scope_is_read_through_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery finds the linked scope's memories and the store reads them; no local read."""
    from athenaeum.intake import discover_auto_memory_files

    root, outside = _linked_scope(tmp_path)
    config = _intake_config(("raw/auto-memory/proj", outside))
    store = open_store(config, root, cache_dir=tmp_path / "cache")
    calls: list[str] = []
    real_read = local.Export.read

    def spy(self: Any, *a: Any, **k: Any) -> Any:
        calls.append("read")
        return real_read(self, *a, **k)

    monkeypatch.setattr(local.Export, "read", spy)
    reader = store.content_reader()
    # The listing follows a scope link only into the projects directory it is given.
    found = discover_auto_memory_files(
        store,
        config,
        projects_root=outside.parent,
        reader=reader,
    )
    assert [(f.origin_scope, f.path.name) for f in found] == [("proj", "feedback_note.md")]
    assert found[0].content == "remembered"
    # Both spellings of the file (through the link, and the outside folder) are the
    # same store record, read through the store.
    for path in (
        root / "raw" / "auto-memory" / "proj" / "feedback_note.md",
        outside / "feedback_note.md",
    ):
        am = AutoMemoryFile(path=path, origin_scope="proj", memory_type="feedback", reader=reader)
        assert am.content == "remembered"
    assert calls == []


def test_an_undeclared_symlinked_scope_is_refused_and_never_read_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no declaration the store refuses both spellings; nothing falls back to a local read."""
    from athenaeum.storage import BackendKeyError

    root, outside = _linked_scope(tmp_path)
    store = open_store(_intake_config(), root, cache_dir=tmp_path / "cache")
    calls: list[str] = []
    monkeypatch.setattr(local.Export, "read", lambda *a, **k: calls.append("read"))
    reader = store.content_reader()
    through_link = root / "raw" / "auto-memory" / "proj" / "feedback_note.md"
    am = AutoMemoryFile(
        path=through_link, origin_scope="proj", memory_type="feedback", reader=reader
    )
    with pytest.raises(BackendKeyError, match="not a declared intake root"):
        _ = am.content
    am = AutoMemoryFile(
        path=outside / "feedback_note.md",
        origin_scope="proj",
        memory_type="feedback",
        reader=reader,
    )
    with pytest.raises(UnclassifiedPathError):
        _ = am.content
    assert calls == []
