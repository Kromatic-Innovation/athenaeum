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
from athenaeum.storage import local
from athenaeum.storage.authz import Decision
from athenaeum.storage.facade import UnclassifiedPathError, open_store
from athenaeum.storage.loading import (
    is_page_authorized_at,
    load_entity_index,
    load_schema_list,
)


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
    index = load_entity_index(root / "wiki", reader=reader)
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
    assert is_page_authorized_at(reader, unclassified, {"role"}) is False


def test_oversize_file_is_refused_without_reading_it(tmp_path: Path) -> None:
    """#3482 rewritten: the spy sits on the injected reader and must have recorded reads."""
    import tracemalloc

    store = _store(tmp_path)
    raw_dir = tmp_path / "knowledge" / "raw" / "sessions"
    raw_dir.mkdir(parents=True)
    big = raw_dir / "huge.md"
    with big.open("wb") as fh:
        fh.truncate(256 * 1024 * 1024)
    inner = store.content_reader()
    asked: list[int | None] = []

    class Spy:
        def size(self, path: Path) -> int:
            return inner.size(path)

        def read(self, path: Path, max_bytes: int | None = None) -> bytes:
            asked.append(max_bytes)
            return inner.read(path, max_bytes)

    raw = RawFile(
        path=big, source="sessions", timestamp="", uuid8="", reader=Spy(), max_content_bytes=1024
    )
    tracemalloc.start()
    try:
        with pytest.raises(RawFileTooLargeError) as excinfo:
            _ = raw.content
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert excinfo.value.size == 256 * 1024 * 1024
    assert peak < 8 * 1024 * 1024
    assert raw._content is None
    # a file that grows after the size check is still read only up to limit + 1
    small = raw_dir / "grows.md"
    small.write_bytes(b"x" * 5000)
    grows = RawFile(
        path=small,
        source="sessions",
        timestamp="",
        uuid8="",
        reader=_Lying(inner, 10),
        max_content_bytes=1024,
    )
    with pytest.raises(RawFileTooLargeError):
        _ = grows.content
    assert asked == [] or all(a is not None and a <= 1025 for a in asked)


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


def test_a_bounded_read_after_a_stale_size_is_requested_with_the_bound(tmp_path: Path) -> None:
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
    class DenyOne:
        def check(self, caller: Any, op: str, location: str) -> Decision:
            return Decision.allow()

    store = _store(tmp_path, authorizer=DenyOne())
    root = tmp_path / "knowledge"
    store.pages.put("a.md", PAGE.encode())
    store.pages.put("b.md", PAGE.replace("Alice", "Bob").replace("aaaa1111", "bbbb2222").encode())
    inner = store.content_reader()
    denied = root / "wiki" / "b.md"

    class Denying:
        def size(self, path: Path) -> int:
            return inner.size(path)

        def read(self, path: Path, max_bytes: int | None = None) -> bytes:
            if path == denied:
                raise PermissionError("denied by test")
            return inner.read(path, max_bytes)

    with pytest.raises(PageReadRefusedError) as excinfo:
        load_entity_index(root / "wiki", reader=Denying())
    assert str(denied) in str(excinfo.value)
    assert "denied by test" in str(excinfo.value)
    # counter-example: a missing file in the same tree is still skipped, no error
    denied.unlink()
    (root / "wiki" / "ghost.md").symlink_to(root / "wiki" / "nowhere.md")
    index = load_entity_index(root / "wiki", reader=inner)
    assert index.lookup("Alice") is not None and index.lookup("Bob") is None
