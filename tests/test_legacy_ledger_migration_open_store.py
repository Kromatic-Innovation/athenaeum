# SPDX-License-Identifier: Apache-2.0
"""The legacy ledger migration runs under an open store (athenaeum#3865).

Drives ``spend.reservation_ledger_path`` and ``batch_state.reconcile_ledger_path``
over a knowledge root holding a legacy-format ledger in its wiki directory, and
asserts the move and delete in ``spend._migrate_legacy_ledger`` never take the
unbound branch of ``DirView._access``, while the migration itself still happens.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from athenaeum import batch_state, spend, storage
from tests.store_support import scratch_store
from tests.unbound_writes import record_unbound_writes

RECORDS = (
    '{"v":1,"state":"reserved","batch_id":"a"}\n'
    '{"v":1,"state":"reserved","batch_id":"b"}\n'
)

def _reservation_over_wiki(wiki_root: Path, *, cache_dir: Path) -> Path:
    """The reservation resolver takes a store: the one whose wiki is *wiki_root*."""
    with scratch_store(wiki_root.parent) as store:
        return spend.reservation_ledger_path(store, cache_dir=cache_dir)


def _detached_reservation_over_wiki(wiki_root: Path, *, cache_dir: Path) -> Path:
    """As above, over a detached store: no store is live when the migration runs."""
    store = storage.as_store(wiki_root.parent)
    return spend.reservation_ledger_path(store, cache_dir=cache_dir)


def _reconcile_over_wiki(wiki_root: Path, *, cache_dir: Path) -> Path:
    """The reconcile resolver takes a store: the one whose wiki is *wiki_root*."""
    with scratch_store(wiki_root.parent) as store:
        return batch_state.reconcile_ledger_path(store, cache_dir=cache_dir)


def _detached_reconcile_over_wiki(wiki_root: Path, *, cache_dir: Path) -> Path:
    """As above, over a detached store: no store is live when the migration runs."""
    store = storage.as_store(wiki_root.parent)
    return batch_state.reconcile_ledger_path(store, cache_dir=cache_dir)


_RESERVATION = pytest.param(
    _reservation_over_wiki, spend.RESERVATION_LEDGER_FILENAME, id="reservation"
)
CASES = [
    _RESERVATION,
    pytest.param(_reconcile_over_wiki, batch_state.RECONCILE_LEDGER_FILENAME, id="reconcile"),
]
# The tests below pin what the migration does when NO store is live (it opens the root
# itself, or has no caller or a cache inside the root to open one with). A store opened
# over the root stays a declared location until the test ends, so they keep a detached one.
DETACHED_CASES = [
    pytest.param(
        _detached_reservation_over_wiki, spend.RESERVATION_LEDGER_FILENAME, id="reservation"
    ),
    pytest.param(
        _detached_reconcile_over_wiki, batch_state.RECONCILE_LEDGER_FILENAME, id="reconcile"
    ),
]


def _roots(tmp_path: Path) -> tuple[Path, Path]:
    wiki_root = tmp_path / "kr" / "wiki"
    wiki_root.mkdir(parents=True)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    return wiki_root, cache_dir


@pytest.mark.parametrize(("resolve", "filename"), CASES)
def test_legacy_migration_writes_are_bound_to_an_open_store(
    tmp_path: Path, resolve: Callable[..., Path], filename: str
) -> None:
    wiki_root, cache_dir = _roots(tmp_path)
    legacy = wiki_root / filename
    legacy.write_text(RECORDS, encoding="utf-8")

    with record_unbound_writes() as writes:
        resolved = resolve(wiki_root, cache_dir=cache_dir)

    # The migration really happened: content moved, legacy gone, no claim left.
    assert resolved == cache_dir / filename
    assert resolved.read_text(encoding="utf-8") == RECORDS
    assert not legacy.exists()
    assert not (wiki_root / (filename + ".migrating")).exists()
    # ... and none of its move/delete went through an unbound view.
    assert not writes.from_modules("spend.py"), writes.describe()


@pytest.mark.parametrize(("resolve", "filename"), DETACHED_CASES)
def test_negative_control_unbound_without_the_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolve: Callable[..., Path],
    filename: str,
) -> None:
    """With the store open removed, the recorder does see spend.py's writes."""
    monkeypatch.setattr(storage, "facade_for", lambda *_a, **_k: None)
    wiki_root, cache_dir = _roots(tmp_path)
    (wiki_root / filename).write_text(RECORDS, encoding="utf-8")

    with record_unbound_writes() as writes:
        resolve(wiki_root, cache_dir=cache_dir)

    ops = {w.op for w in writes.from_modules("spend.py")}
    assert {"put", "delete"} <= ops, writes.describe()


def _assert_migrated(wiki_root: Path, resolved: Path, filename: str) -> None:
    assert resolved.read_text(encoding="utf-8") == RECORDS
    assert not (wiki_root / filename).exists()
    assert not (wiki_root / (filename + ".migrating")).exists()


@pytest.mark.parametrize(("resolve", "filename"), DETACHED_CASES)
def test_cache_dir_inside_the_knowledge_root_still_migrates(
    tmp_path: Path, resolve: Callable[..., Path], filename: str
) -> None:
    """A cache dir inside the knowledge root cannot share it with an open store, so the
    migration opens none and completes as it always did."""
    wiki_root = tmp_path / "kr" / "wiki"
    cache_dir = tmp_path / "kr" / "cache"
    wiki_root.mkdir(parents=True)
    cache_dir.mkdir()
    (wiki_root / filename).write_text(RECORDS, encoding="utf-8")

    resolved = resolve(wiki_root, cache_dir=cache_dir)

    assert resolved == cache_dir / filename
    _assert_migrated(wiki_root, resolved, filename)


@pytest.mark.parametrize(("resolve", "filename"), DETACHED_CASES)
def test_a_thread_with_no_ambient_caller_still_migrates(
    tmp_path: Path, resolve: Callable[..., Path], filename: str
) -> None:
    """The store refuses every call with no caller, so the migration opens none and
    completes as it always did."""
    wiki_root, cache_dir = _roots(tmp_path)
    (wiki_root / filename).write_text(RECORDS, encoding="utf-8")
    out: list[Path] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            out.append(resolve(wiki_root, cache_dir=cache_dir))
        except BaseException as exc:  # noqa: BLE001 - re-asserted below
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()

    assert errors == []
    _assert_migrated(wiki_root, out[0], filename)
