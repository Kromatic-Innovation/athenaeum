# SPDX-License-Identifier: Apache-2.0
"""The storage layer files the undo copy itself (athenaeum#3790).

Every replace, delete or overwriting move of store content through the facade, a
directory view or a transaction files the object's current bytes in the shared undo area
(:mod:`athenaeum.storage.undo`) before the backend acts, on every medium. The registry
declares which objects are exempt; no caller opts in or out.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum.clock import now_epoch
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import dir_view, erase_file, redact_file, registry, undo
from athenaeum.storage.backend import Key
from athenaeum.storage.facade import StorageFacade, open_store
from athenaeum.storage.registry import (
    ARTIFACT_REGISTRY,
    STORE_NAMESPACES,
    UNDO_BY_NAMESPACE,
    UNDO_COPY,
    UNDO_EXEMPT,
    UNDO_EXEMPT_NAMES,
    UNDO_TREATMENTS,
    undo_treatment,
)
from athenaeum.storage.routing import Ref
from tests.storage.facade_support import _store_locations  # noqa: F401
from tests.store_support import queue_store

OLD = b"old bytes that must be restorable\n"
NEW = b"new bytes\n"

#: The memory location of the ``memory`` medium: pages of page type ``memtype`` live there.
MEMORY_CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {"mem": {"backend": "memory", "surface_root": "mem"}},
        "mapping": {"memtype": "mem"},
    }
}

#: One non-exempt object of each copied namespace: ``(namespace, name, page type)``.
KINDS = [
    ("pages", "people/alice.md", None),
    ("raw", "src/note.md", None),
    ("quarantine", "held.md", None),
    ("queue", "_pending_questions.md", None),
]

MEDIA = ["git", "files", "memory"]


@pytest.fixture(autouse=True)
def _owner() -> Any:
    with acting_as(Caller.system("cli")):
        yield


def _open(tmp_path: Path, medium: str) -> tuple[StorageFacade, Path, Path]:
    root = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    if medium == "git":
        root.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "develop", str(root)], check=True)
        config: dict[str, Any] = {}
    elif medium == "files":
        config = {"storage": {"history": "none"}}
    else:
        config = MEMORY_CONFIG
    return open_store(config, root, create=True, cache_dir=cache), root, cache


def _entries(cache: Path) -> list[tuple[dict[str, Any], bytes]]:
    found = []
    for entry in sorted((cache / "undo").glob("*.undo")):
        head, _, body = entry.read_bytes().partition(b"\n")
        found.append((json.loads(head), body))
    return found


def _ref(store: StorageFacade, namespace: str, name: str, page_type: str | None) -> Ref:
    ref = Ref(namespace, name, page_type, None)
    targets = store._resolve(ref, None)
    assert not isinstance(targets, type(None))
    return ref


def _located(store: StorageFacade, ref: Ref) -> tuple[str, Key]:
    targets = store._resolve(ref, None)
    assert isinstance(targets, list)
    return targets[0]


def _kinds_for(medium: str) -> list[tuple[str, str, str | None]]:
    if medium == "memory":  # a memory location holds the pages its page type places there
        return [("pages", "people/alice.md", "memtype")]
    return KINDS


CASES = [(medium, kind) for medium in MEDIA for kind in _kinds_for(medium)]


# -- the declarations -------------------------------------------------------------------


def test_every_store_namespace_declares_an_undo_treatment_with_a_reason() -> None:
    assert STORE_NAMESPACES <= set(UNDO_BY_NAMESPACE)
    for namespace, decision in UNDO_BY_NAMESPACE.items():
        assert decision.treatment in UNDO_TREATMENTS, namespace
        assert decision.reason.strip(), namespace
    for _pattern, decision in UNDO_EXEMPT_NAMES:
        assert decision.treatment == UNDO_EXEMPT
        assert decision.reason.strip()


def test_every_registered_artifact_has_an_undo_treatment() -> None:
    assert ARTIFACT_REGISTRY
    for row in ARTIFACT_REGISTRY:
        assert row.undo_treatment in UNDO_TREATMENTS, row.name


def test_a_row_that_contradicts_the_tables_is_refused() -> None:
    row = next(r for r in ARTIFACT_REGISTRY if r.face == "store" and r.namespace == "ledgers")
    with pytest.raises(ValueError, match="declares undo"):
        type(row)(**{**row.__dict__, "undo_treatment": UNDO_COPY})


@pytest.mark.parametrize(
    ("namespace", "name", "treatment"),
    [
        ("pages", "people/alice.md", UNDO_COPY),
        ("raw", "src/note.md", UNDO_COPY),
        ("queue", "_pending_questions.md", UNDO_COPY),
        ("config", "_pii-allowlist.yml", UNDO_COPY),
        ("ledgers", "_drops.jsonl", UNDO_EXEMPT),
        ("pages", "_verdicts/2026-12.jsonl", UNDO_EXEMPT),
        ("state", "_storage_layout.json", UNDO_EXEMPT),
        ("pages", "_attribution/_key", UNDO_EXEMPT),
        ("pages", "sensitivity/private/" + "0" * 32 + ".md", UNDO_EXEMPT),
        ("", "vault/sensitivity/private/" + "0" * 32 + ".md", UNDO_EXEMPT),
        ("pages", "records/person/uid-1/" + "ab" * 32, UNDO_EXEMPT),
        ("pages", "records/person/0123456789abcdef/" + "ab" * 16 + ".md", UNDO_EXEMPT),
        ("", "vault/records/person/01234567/" + "ab" * 16 + ".md", UNDO_EXEMPT),
    ],
)
def test_the_treatment_is_decided_by_what_the_object_is(
    namespace: str, name: str, treatment: str
) -> None:
    assert undo_treatment(namespace, name) == treatment


def test_no_public_write_takes_an_undo_flag() -> None:
    import inspect

    for fn in (StorageFacade.put, StorageFacade.delete, StorageFacade.move):
        assert not any("undo" in p for p in inspect.signature(fn).parameters), fn


# -- every kind x every medium x every operation ----------------------------------------


def _put_over(store: StorageFacade, root: Path, ref: Ref) -> None:
    store.put(ref, NEW)


def _delete(store: StorageFacade, root: Path, ref: Ref) -> None:
    assert store.delete(ref)


def _txn_put(store: StorageFacade, root: Path, ref: Ref) -> None:
    location, key = _located(store, ref)
    meta = store._locations[location].backend.stat(key)
    assert meta is not None
    with store.transaction() as txn:
        txn.put(location, key, NEW, expect=meta.version)


def _txn_delete(store: StorageFacade, root: Path, ref: Ref) -> None:
    location, key = _located(store, ref)
    meta = store._locations[location].backend.stat(key)
    assert meta is not None
    with store.transaction() as txn:
        txn.delete(location, key, expect=meta.version)


def _view_path(store: StorageFacade, ref: Ref) -> Path:
    location, key = _located(store, ref)
    backend = store._locations[location].backend
    return Path(backend.root) / str(backend.rel_path(key))


def _view_put(store: StorageFacade, root: Path, ref: Ref) -> None:
    path = _view_path(store, ref)
    dir_view(path.parent).files.put(path.name, NEW)


def _view_delete(store: StorageFacade, root: Path, ref: Ref) -> None:
    path = _view_path(store, ref)
    assert dir_view(path.parent).files.delete(path.name)


def _view_move_over(store: StorageFacade, root: Path, ref: Ref) -> None:
    path = _view_path(store, ref)
    side = path.with_name("incoming-" + path.name.lstrip("_"))
    view = dir_view(path.parent).files
    view.put(side.name, NEW)
    view.move(side.name, path.name, overwrite=True)


OPS: dict[str, Callable[[StorageFacade, Path, Ref], None]] = {
    "facade-put": _put_over,
    "facade-delete": _delete,
    "txn-put": _txn_put,
    "txn-delete": _txn_delete,
    "view-put": _view_put,
    "view-delete": _view_delete,
    "view-move-overwrite": _view_move_over,
}

#: A memory location is not a directory on disk: no directory view reaches it.
_DISK_ONLY = {"view-put", "view-delete", "view-move-overwrite"}


@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.parametrize(("medium", "kind"), CASES, ids=[f"{m}-{k[0]}" for m, k in CASES])
def test_replace_or_delete_files_an_undo_copy_first(
    tmp_path: Path, medium: str, kind: tuple[str, str, str | None], op: str
) -> None:
    if medium == "memory" and op in _DISK_ONLY:
        pytest.skip("a memory location has no directory on disk")
    store, root, cache = _open(tmp_path, medium)
    namespace, name, page_type = kind
    ref = _ref(store, namespace, name, page_type)
    store.put(ref, OLD)
    assert _entries(cache) == []  # a create files nothing
    OPS[op](store, root, ref)
    entries = _entries(cache)
    assert [body for _h, body in entries] == [OLD], op
    header = entries[0][0]
    location, key = _located(store, ref)
    assert header["ref"] is not None
    assert (header["ref"]["namespace"], header["ref"]["name"]) == (key.namespace, key.name)
    # The copy restores byte for byte.
    undo_id = undo.find_undo(Ref(key.namespace, key.name, None, location), cache_dir=cache)[0]
    undo.restore_undo(store, undo_id, cache_dir=cache)
    assert store.read(ref) == OLD


@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.parametrize("medium", ["git", "files"])
def test_only_what_was_removed_is_listed_as_removed(tmp_path: Path, medium: str, op: str) -> None:
    store, root, cache = _open(tmp_path, medium)
    ref = Ref("raw", "src/note.md", None, None)
    store.put(ref, OLD)
    path = _view_path(store, ref)
    OPS[op](store, root, ref)
    assert len(_entries(cache)) == 1
    expected = set() if path.exists() else {str(path)}
    assert undo.removed_paths(0.0, cache_dir=cache) == expected
    assert undo.removed_paths(now_epoch() + 60, cache_dir=cache) == set()


def test_the_newest_copy_says_whether_a_path_was_removed(tmp_path: Path) -> None:
    cache = tmp_path / "cache"

    def copied(when: int, *, replaced: bool) -> None:
        header = undo._header(None, "/k/raw/a.md", None, when, 1, replaced=replaced)
        undo._put_entry(header, b"x", cache, when)

    copied(1, replaced=False)
    assert undo.removed_paths(0.0, cache_dir=cache) == {"/k/raw/a.md"}
    copied(2, replaced=True)  # it was there again, and written
    assert undo.removed_paths(0.0, cache_dir=cache) == set()
    copied(3, replaced=False)
    assert undo.removed_paths(0.0, cache_dir=cache) == {"/k/raw/a.md"}


def test_a_damaged_undo_entry_is_not_listed_as_removed(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    (cache / "undo").mkdir(parents=True, mode=0o700)
    (cache / "undo" / "000000000000001-deadbeef.undo").write_bytes(b"not a header\n")
    assert undo.removed_paths(0.0, cache_dir=cache) == set()


@pytest.mark.parametrize("medium", ["git", "files"])
def test_an_exempt_object_is_never_copied(tmp_path: Path, medium: str) -> None:
    store, _root, cache = _open(tmp_path, medium)
    ledger = Ref("ledgers", "_drops.jsonl", None, None)
    store.put(ledger, OLD)
    store.put(ledger, NEW)
    store.delete(ledger)
    assert _entries(cache) == []


# -- a create copies nothing ------------------------------------------------------------


@pytest.mark.parametrize("medium", MEDIA)
def test_a_create_files_no_undo_entry(tmp_path: Path, medium: str) -> None:
    store, _root, cache = _open(tmp_path, medium)
    namespace, name, page_type = _kinds_for(medium)[0]
    store.put(Ref(namespace, name, page_type, None), OLD)
    location, _key = _located(store, Ref(namespace, name, page_type, None))
    with store.transaction() as txn:
        txn.put(location, Key(namespace, "people/bob.md"), OLD, expect=None)
    if medium != "memory":
        path = _view_path(store, Ref(namespace, "people/carol.md", page_type, None))
        dir_view(path.parent).files.put(path.name, OLD)
    assert _entries(cache) == []


# -- a failed copy refuses the write ----------------------------------------------------


def _refuse_area(*_args: object, **_kwargs: object) -> str:
    raise OSError("the undo area is full")


@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.parametrize("medium", ["git", "files"])
def test_a_failed_copy_refuses_the_write_and_changes_nothing(
    tmp_path: Path, medium: str, op: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, root, cache = _open(tmp_path, medium)
    ref = Ref("pages", "people/alice.md", None, None)
    store.put(ref, OLD)
    path = _view_path(store, ref)
    before = path.read_bytes()
    monkeypatch.setattr(undo, "_put_entry", _refuse_area)
    with pytest.raises(undo.UndoCopyError, match="refused"):
        OPS[op](store, root, ref)
    assert path.read_bytes() == before == OLD
    assert _entries(cache) == []


# -- one copy per logical operation -----------------------------------------------------


def test_a_transaction_files_one_copy_per_replaced_object(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    a, b = Ref("pages", "people/a.md", None, None), Ref("pages", "people/b.md", None, None)
    store.put(a, b"a-old\n")
    store.put(b, b"b-old\n")
    (loc_a, key_a), (loc_b, key_b) = _located(store, a), _located(store, b)
    backend = store._locations[loc_a].backend
    meta_a, meta_b = backend.stat(key_a), backend.stat(key_b)
    assert meta_a is not None and meta_b is not None
    with store.transaction() as txn:
        txn.put(loc_a, key_a, b"a-new\n", expect=meta_a.version)
        txn.delete(loc_b, key_b, expect=meta_b.version)
        txn.put(loc_a, Key("pages", "people/c.md"), b"c\n", expect=None)  # a create
    assert sorted(body for _h, body in _entries(cache)) == [b"a-old\n", b"b-old\n"]


def test_a_retried_write_files_exactly_one_copy(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", None, None)
    store.put(ref, OLD)
    with undo.undo_operation():
        for attempt in range(3):  # a write retried, then rolled back, inside one operation
            store.put(ref, f"attempt {attempt}\n".encode())
        store.put(ref, NEW)
    assert [body for _h, body in _entries(cache)] == [OLD]


def test_an_explicit_copy_inside_an_operation_is_the_operations_copy(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", None, None)
    store.put(ref, OLD)
    location, key = _located(store, ref)
    with undo.undo_operation():
        explicit = undo.put_undo(
            store, Ref(key.namespace, key.name, None, location), cache_dir=cache
        )
        store.put(ref, NEW)
        store.delete(ref)
    entries = _entries(cache)
    assert [body for _h, body in entries] == [OLD]
    assert undo.find_undo(Ref(key.namespace, key.name, None, location), cache_dir=cache) == [
        explicit
    ]


def test_the_filed_id_is_returned_through_the_scoped_accessor(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", None, None)
    store.put(ref, OLD)
    path = _view_path(store, ref)
    with undo.undo_filed() as filed:
        store.put(ref, NEW)
    location, key = _located(store, ref)
    assert filed.for_ref(Ref(key.namespace, key.name, None, location)) == filed.ids[0]
    assert filed.for_path(path) == filed.ids[0]
    assert undo.read_undo(filed.ids[0], cache_dir=cache) == OLD


# -- erasure leaves nothing behind ------------------------------------------------------


def test_facade_erase_leaves_no_pre_erasure_bytes_in_the_undo_area(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", "person", None)
    store.put(ref, b"secret v1\n")
    store.put(ref, b"secret v2\n")  # files a copy of v1
    assert _entries(cache)
    store.erase(ref)
    assert _entries(cache) == []


def test_erase_file_takes_no_copy_and_forgets_earlier_ones(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", None, None)
    store.put(ref, b"secret v1\n")
    path = _view_path(store, ref)
    dir_view(path.parent).files.put(path.name, b"secret v2\n")  # files a copy of v1
    assert _entries(cache)
    assert erase_file(path)
    assert not path.exists()
    assert _entries(cache) == []


def test_redact_file_takes_no_copy_and_forgets_earlier_ones(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", None, None)
    store.put(ref, b"jane@example.com v1\n")
    path = _view_path(store, ref)
    dir_view(path.parent).files.put(path.name, b"jane@example.com v2\n")  # copies v1
    assert _entries(cache)
    redact_file(path, b"[redacted]\n")
    assert path.read_bytes() == b"[redacted]\n"
    assert _entries(cache) == []


def test_scrub_pii_leaves_no_pre_scrub_bytes_in_the_undo_area(tmp_path: Path) -> None:
    from athenaeum.pending_merges import write_pending_merge
    from athenaeum.pending_merges_pii import scrub_pending_merges

    store, root, cache = _open(tmp_path, "files")
    wiki = root / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    sources = []
    for stem in ("a", "b"):
        page = wiki / f"src-{stem}.md"
        page.write_text(f"---\nname: src {stem}\n---\nbody\n", encoding="utf-8")
        sources.append(str(page))
    merges = wiki / "_pending_merges.md"
    for target in ("first", "second"):  # the second write copies the first queue
        write_pending_merge(
            merges, store=queue_store(merges),
            merge_target_name=target,
            sources=sources,
            rationale="duplicates",
            draft_merged_body="Reach Jane at jane@example.com today.",
            confidence=0.9,
        )
    assert any(b"jane@example.com" in body for _head, body in _entries(cache))

    assert scrub_pending_merges(merges, apply=True).applied is True

    assert b"jane@example.com" not in merges.read_bytes()
    assert not any(b"jane@example.com" in body for _head, body in _entries(cache))


def test_erase_removes_an_entry_filed_by_path_alone(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", "person", None)
    store.put(ref, b"secret v1\n")
    undo.put_undo_file(_view_path(store, ref), cache_dir=cache)  # no reference recorded
    assert [head["ref"] for head, _body in _entries(cache)] == [None]
    store.erase(ref)
    assert _entries(cache) == []


def test_forget_undo_removes_an_entry_filed_by_path_alone(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", None, None)
    store.put(ref, b"secret v1\n")
    undo.put_undo_file(_view_path(store, ref), cache_dir=cache)
    assert store.forget_undo(ref)
    assert _entries(cache) == []


def test_an_unreadable_entry_fails_the_purge_loudly(tmp_path: Path) -> None:
    store, _root, cache = _open(tmp_path, "files")
    ref = Ref("pages", "people/alice.md", "person", None)
    store.put(ref, b"secret v1\n")
    store.put(ref, b"secret v2\n")  # files a copy of v1
    (cache / "undo" / "000000000000001-deadbeef.undo").write_bytes(b"not a header\n")
    with pytest.raises(undo.UndoError, match="could not be read"):
        undo.forget_undo(ref, cache_dir=cache)


def test_a_redacting_link_rewrite_keeps_no_copy_of_the_old_link(tmp_path: Path) -> None:
    from athenaeum.merge_resolution import rewrite_inbound_wikilinks

    store, root, cache = _open(tmp_path, "files")
    wiki = root / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    sibling = wiki / "sibling.md"
    view = dir_view(wiki).pages
    view.put("sibling.md", b"---\nname: sibling\n---\nSee [[jane-example-com]].\n")
    view.put("sibling.md", b"---\nname: sibling\n---\nSee [[jane-example-com]] again.\n")
    assert any(b"jane-example-com" in body for _head, body in _entries(cache))

    assert rewrite_inbound_wikilinks(store, ["jane-example-com"], "jane-doe", redact=True) == 1

    assert b"[[jane-doe]]" in sibling.read_bytes()
    assert not any(b"jane-example-com" in body for _head, body in _entries(cache))


@pytest.mark.parametrize("helper", ["erase_file", "redact_file"])
def test_a_caller_without_erase_cannot_purge_undo_history(tmp_path: Path, helper: str) -> None:
    from athenaeum.storage.authz import AccessDenied
    from tests.storage.facade_support import RecordingAuthorizer

    root = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    authorizer = RecordingAuthorizer(deny={("erase", "wiki-markdown-embedded")})
    store = open_store(
        {"storage": {"history": "none"}}, root, create=True, cache_dir=cache, authorizer=authorizer
    )
    ref = Ref("pages", "people/alice.md", None, None)
    store.put(ref, b"v1\n")
    path = _view_path(store, ref)
    dir_view(path.parent).files.put(path.name, b"v2\n")  # put is allowed: copies v1
    before = _entries(cache)
    assert before
    with pytest.raises(AccessDenied):
        if helper == "erase_file":
            erase_file(path)
        else:
            redact_file(path, b"[redacted]\n")
    assert path.read_bytes() == b"v2\n"
    assert _entries(cache) == before


def test_a_vault_record_is_never_copied(tmp_path: Path) -> None:
    store, root, cache = _open(tmp_path, "files")
    record = root / "wiki" / "sensitivity" / "private" / ("0" * 32 + ".md")
    view = dir_view(record.parent).files
    view.put(record.name, b"value one\n")
    view.put(record.name, b"value two\n")
    view.delete(record.name)
    assert _entries(cache) == []
    assert registry.undo_treatment("", str(record)) == UNDO_EXEMPT


# -- the lint: no new explicit undo call outside storage --------------------------------

#: Callers outside ``athenaeum/storage/`` that still file an explicit undo copy, each with
#: the reason the storage layer's own copy does not replace it (athenaeum#3790). Each one
#: runs inside :func:`athenaeum.storage.undo_operation`, so the storage layer does not
#: file a second copy of the same object. A new entry needs a reason; a new call outside
#: this list fails the test.
_CALLER_CACHE = (
    "names its own undo area (a caller-chosen cache directory, athenaeum#3618); the "
    "storage layer files its copy under the owning store's cache directory"
)
EXPLICIT_UNDO_CALLERS: dict[str, str] = {
    "coordinate_record.py": "the id is recorded in the claims ledger before the page is replaced",
    "corrections.py": "batch retire: " + _CALLER_CACHE + ", and a git-history store removes "
    "the batch with git rm, which no storage write path sees",
    "decay_sweep.py": "copies every swept page before the first removal, so one failed copy "
    "removes nothing (all or nothing); " + _CALLER_CACHE,
    "drops.py": "quarantine returns the id it filed for drops restore; " + _CALLER_CACHE,
    "fold_bodies.py": "the id is written into the redirect stub that replaces the page, so it "
    "must exist before that write",
    "librarian.py": "raw removal: " + _CALLER_CACHE,
    "page_recompile_apply.py": "the id is recorded in the apply ledger and journal before the "
    "page is replaced",
    "retire.py": "copies every member before the first removal; a git-history store removes "
    "with git rm, which no storage write path sees; " + _CALLER_CACHE,
    "rules.py": "a git-history store removes with git rm, which no storage write path sees; "
    + _CALLER_CACHE,
}

_UNDO_CALLS = frozenset({"put_undo", "put_undo_for_path", "put_undo_file"})


def _explicit_undo_calls() -> dict[str, int]:
    import ast

    src = Path(__file__).resolve().parents[2] / "src" / "athenaeum"
    found: dict[str, int] = {}
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src).as_posix()
        if rel.startswith("storage/"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            if name in _UNDO_CALLS:
                found[rel] = found.get(rel, 0) + 1
    return found


def test_no_explicit_undo_call_outside_storage_except_the_declared_ones() -> None:
    found = _explicit_undo_calls()
    undeclared = sorted(set(found) - set(EXPLICIT_UNDO_CALLERS))
    assert not undeclared, (
        f"{undeclared} call put_undo* outside athenaeum/storage/. The storage layer files the "
        "undo copy of every replace and delete itself (athenaeum#3790); remove the call, or "
        "declare it in EXPLICIT_UNDO_CALLERS with the reason the storage copy does not cover it"
    )
    stale = sorted(set(EXPLICIT_UNDO_CALLERS) - set(found))
    assert not stale, f"{stale} no longer call put_undo*: remove them from EXPLICIT_UNDO_CALLERS"
    for reason in EXPLICIT_UNDO_CALLERS.values():
        assert reason.strip()


@pytest.mark.parametrize("through_store", [True, False])
def test_off_corpus_erasure_leaves_no_copy(tmp_path: Path, through_store: bool) -> None:
    """An off-corpus record is erased, not archived: no undo copy outlives the erasure."""
    from athenaeum import off_corpus
    from athenaeum.search import build_fts5_index, build_vector_index

    off_dir = tmp_path / "off-corpus-store"
    off_dir.mkdir()
    secret = (
        b"---\nname: Claim\nuid: 1234abcd1234abcd\ntype: erasure-claim\n---\n"
        b"a fact that must be erasable\n"
    )
    (off_dir / "claim.md").write_bytes(secret)
    config: dict[str, Any] = {
        "off_corpus": {"enabled": True, "adapter": "off-corpus-test"},
        "storage": {
            "history": "none",
            "adapters": {
                "off-corpus-test": {
                    "backing_store": "markdown",
                    "surface_root": str(off_dir),
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": True,
                        "merge_eligible": False,
                    },
                }
            },
            "mapping": {"erasure-claim": "off-corpus-test"},
        },
    }
    root = tmp_path / "knowledge"
    cache = tmp_path / "cache"
    store = open_store(config, root, create=True, cache_dir=cache)
    ref = Ref("pages", "claim.md", None, "off-corpus-test")
    store.put(ref, secret + b"v2\n")  # an earlier replace filed a copy of the record
    # So did one from before the record was renamed; only its uid says so (athenaeum#4359).
    old_ref = Ref("pages", "earlier-name.md", None, "off-corpus-test")
    store.put(old_ref, secret)
    store.put(old_ref, secret + b"v2\n")
    (off_dir / "earlier-name.md").unlink()
    assert len(_entries(cache)) == 2
    assert off_corpus.erase_off_corpus_record(
        config,
        store,
        cache,
        "claim.md",
        build_fts5_index=build_fts5_index,
        build_vector_index=build_vector_index,
        store=store if through_store else None,
    )
    assert not (off_dir / "claim.md").exists()
    assert _entries(cache) == []
