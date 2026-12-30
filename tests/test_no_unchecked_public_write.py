# SPDX-License-Identifier: Apache-2.0
"""No write inside the storage package reaches a public page unchecked (athenaeum#4002).

The check for values nobody cleared runs in the two places every page write goes through:
``StorageFacade._screen_apply`` and, for a directory view, ``_privacy_step``. This scans
the package (AST, no import) for the calls that hand bytes to a backend, and wants each
one either after such a check in the same function, or on the list below with the reason
why it needs none. A listed entry that matches no call fails, so the list only shrinks.

Modules outside the package cannot call a backend; ``tests/test_store_boundary.py`` and
``tests/test_wiki_write_guard.py`` hold that. The few that write through the older
``Store`` handle are listed here too.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "athenaeum"

WRITES = frozenset({"put", "append", "move", "fenced_put"})
CHECKS = frozenset({"_screen_apply", "_hold_uncleared", "_privacy_step"})

Key = tuple[str, str]  # (path under src/athenaeum, function)

#: Functions that check first. A write added to one of them before its check fails.
CHECKED: frozenset[Key] = frozenset(
    {
        ("storage/facade.py", "StorageFacade._write"),
        ("storage/facade.py", "StorageFacade._append_screened"),
        ("storage/facade.py", "StorageFacade.move"),
        ("storage/wiki_dir.py", "_view_write"),
    }
)

UNCHECKED: dict[Key, str] = {
    ("storage/facade.py", "StorageFacade.append"): (
        "a page's append returns through _append_screened above this call"
    ),
    ("storage/facade.py", "StorageFacade._append_raw_screened"): "raw files, never a page",
    ("storage/facade.py", "StorageFacade._adopt_raw"): "raw files, never a page",
    ("storage/facade.py", "StorageFacade._store_vault_record"): "a record in a private vault",
    ("storage/txn.py", "_apply"): (
        "writes the bytes a transaction staged, which _screen_staged checked; so does the "
        "replay of a journal"
    ),
    ("storage/txn.py", "bump_erase_epoch"): "the journal",
    ("storage/txn.py", "Transaction._commit_under"): "the journal",
    ("storage/txn.py", "_note_deferral"): "the journal",
    ("storage/txn.py", "_quarantine"): "the journal",
    ("storage/txn.py", "requeue_journal"): "the journal",
    ("storage/txn.py", "scrub_journals"): "the journal",
    ("storage/off_corpus_route.py", "route_erasure_class_write"): "an off-corpus record",
    ("storage/off_corpus_route.py", "append_erasure_class_ledger"): "an off-corpus ledger",
    ("storage/off_corpus_route.py", "append_erasure_class_verdict"): "an off-corpus ledger",
    ("storage/lease.py", "LeaseHandle.fenced_put"): "hands on its caller's bytes (txn.py)",
    ("storage/lease.py", "_claim"): "a lease",
    # The engines under the two checked entry points.
    ("storage/wiki_dir.py", "_Disk.put"): "called by _view_write only",
    ("storage/wiki_dir.py", "_Disk.append"): "called by _view_write only",
    ("storage/wiki_dir.py", "_Disk.move"): "called by _view_write only",
    ("storage/wiki_dir.py", "_Memory.put"): "called by _view_write only",
    ("storage/wiki_dir.py", "_Memory.append"): "called by _view_write only",
    ("storage/wiki_dir.py", "_Memory.move"): "called by _view_write only",
    ("storage/backend.py", "append"): "the backend protocol's own helper",
    ("storage/backend.py", "move"): "the backend protocol's own helper",
    ("storage/backend.py", "emulate_fenced_put"): "the backend protocol's own helper",
    ("storage/backend.py", "emulate_acquire_lease"): "a lease",
    ("storage/backend.py", "emulate_renew_lease"): "a lease",
    ("storage/backend.py", "emulate_release_lease"): "a lease",
}

#: Writes through the older ``Store`` handle, which has no check of its own.
OLD_HANDLE: dict[Key, str] = {
    ("access/migrate.py", "apply_migration"): (
        "moves pages out of the wiki to other locations, and back when that fails"
    ),
    ("rules.py", "preserve_raw_file_via_store"): (
        "its caller asks would_hold first when the location is one others may read"
    ),
    ("quarantine.py", "_StoreOps.append_ledger"): "a ledger",
    ("quarantine.py", "_StoreOps.hold"): "a raw file to the quarantine folder",
    ("quarantine.py", "_StoreOps.release"): "a raw file back to raw/",
}


def _writes(path: Path) -> dict[str, list[tuple[int, str]]]:
    """Per function: the backend writes and the checks, by line."""
    found: dict[str, list[tuple[int, str]]] = {}

    def visit(node: ast.AST, inside: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            named = isinstance(child, ast.FunctionDef | ast.ClassDef | ast.AsyncFunctionDef)
            if isinstance(child, ast.Call):
                called = child.func
                name = getattr(called, "attr", None) or getattr(called, "id", None)
                at = found.setdefault(".".join(inside), [])
                if name in CHECKS:
                    at.append((child.lineno, "check"))
                elif isinstance(called, ast.Attribute) and name in WRITES:
                    receiver = ast.unparse(called.value).lower()
                    last = receiver.rsplit(".", 1)[-1]
                    if (
                        "backend" in receiver
                        or last in ("engine", "lease", "_b", "store", "_store", "live_store")
                    ) and "[" not in last.replace("[location]", "").replace("[name]", ""):
                        at.append((child.lineno, "write"))
            visit(child, (*inside, child.name) if named else inside)  # type: ignore[attr-defined]

    visit(ast.parse(path.read_text(encoding="utf-8")), ())
    return {k: sorted(v) for k, v in found.items() if any(kind == "write" for _, kind in v)}


def test_every_backend_write_is_checked_or_listed() -> None:
    seen: set[Key] = set()
    for path in sorted((SRC / "storage").rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith("storage/backends/") or rel == "storage/conformance.py":
            continue  # the backends themselves, and their test suite
        for function, calls in _writes(path).items():
            key = (rel, function)
            if key == ("storage/undo.py", "restore_undo"):
                continue  # ``store`` there is the open store, which checks
            seen.add(key)
            if key in CHECKED:
                assert calls[0][1] == "check", f"{key} writes before it checks"
            else:
                assert key in UNCHECKED, (
                    f"{key} hands bytes to a backend. Send the write through "
                    "StorageFacade or a directory view, which check for values nobody "
                    "cleared, or say in UNCHECKED why it never writes a page"
                )
    assert seen == CHECKED | UNCHECKED.keys()


def test_writes_through_the_older_handle_are_listed() -> None:
    seen: set[Key] = set()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        text = path.read_text(encoding="utf-8")
        if rel.startswith("storage/") or "StoreKey(" not in text:
            continue
        seen |= {(rel, function) for function in _writes(path)}
    assert seen == OLD_HANDLE.keys()
