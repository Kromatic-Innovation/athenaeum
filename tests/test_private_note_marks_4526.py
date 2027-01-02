# SPDX-License-Identifier: Apache-2.0
"""A waiting note stays hidden once it is known to belong to a private page, and a process
that has just started does not read every raw file again (athenaeum#4526).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from athenaeum import raw_access, run_bookkeeping, storage, stuck_ledger
from athenaeum.doctor import check_held_notes
from athenaeum.enumeration import enumerate_entities
from athenaeum.raw_access import raw_files_shown
from athenaeum.recall_service import recall_search
from athenaeum.request_context import RequestContext
from athenaeum.search import build_fts5_index, build_vector_index
from athenaeum.storage import facade, resolve_indexed_surfaces
from athenaeum.storage.loading import load_config
from athenaeum.stuck_ledger import start_private_list
from tests import test_page_rules as rules
from tests.privacy_support import compile_store, note, opened
from tests.test_batch_mode import (  # noqa: F401 - its stores end with the test
    _FakeClient,
    _open_stores,
)
from tests.test_page_rules import LABEL_RULE, MOVED, config, move
from tests.test_page_rules_notes import LATER, Creating

cache, root = rules.cache, rules.root

REMOTE = RequestContext(principal=("https://idp.example", "bob"), transport="mcp")
NAME = "sessions/20240410T120000Z-aabbccd0.md"


def _setup(root: Path, **over: Any) -> None:
    cfg = {
        **config(LABEL_RULE),
        "recall": {"extra_intake_roots": ["raw/sessions"]},
        **over,
    }
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    move(root)
    with opened(root) as at:
        start_private_list(at)


def _ask(root: Path, cache_dir: Path | None = None) -> Any:
    """What the remote caller, who may not read the private store, is shown."""
    cfg = load_config(root)
    store = facade.open_store(cfg, root, vault_read_allowed=lambda caller, vault: False)
    surfaces = resolve_indexed_surfaces(root, cfg)
    with storage.acting_as(REMOTE):
        ask = raw_files_shown(store, cfg, surfaces, cache_dir=cache_dir)
        assert ask is not None
    return ask


def _shown(root: Path, name: str = NAME, cache_dir: Path | None = None) -> bool:
    ask = _ask(root, cache_dir)
    with storage.acting_as(REMOTE):
        return ask(name)


def _raw(text: str = "Ada Quill said hello.\n") -> Any:
    return SimpleNamespace(ref=NAME, content=text)


def _record(ledger: dict[str, Any], raw: Any, error: str) -> None:
    run_bookkeeping.record_stuck_failure(ledger, raw, error=error, action=None, threshold=9)


def _write(root: Path, ledger: dict[str, Any]) -> None:
    with opened(root) as at:
        run_bookkeeping.write_stuck_ledger(at, ledger, config=load_config(root))


def _load(root: Path) -> dict[str, Any]:
    with opened(root) as at:
        return stuck_ledger.load_stuck_ledger(at)


# -- the lasting mark --------------------------------------------------------------------


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("away", [False, True], ids=["store-there", "store-away"])
def test_a_later_failure_for_another_reason_keeps_the_note_hidden(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, away: bool, batch: bool
) -> None:
    _setup(root, librarian={"stuck_file_backoff_base_seconds": 0})
    if away:
        (root / MOVED).rename(root.parent / "gone")
    note(root, 0, f"Ada Quill said {LATER}.\n")
    assert compile_store(root, Creating({}, name="Ada Quill"), monkeypatch, batch=batch) == 0
    first = _load(root)[NAME]["last_error"]

    class Broken(Creating):
        def respond(self, params: dict[str, Any]) -> str:
            raise ValueError("an answer nobody can read")

    broken = Broken({})
    if batch:  # every request of the batch comes back errored
        broken = Creating({}, name="Ada Quill")
        broken.client = _FakeClient(broken.respond, fail_marker=LATER)
    compile_store(root, broken, monkeypatch, batch=batch)
    entry = _load(root)[NAME]
    assert entry["last_error"] != first  # the ledger keeps only the newer reason
    assert not _shown(root)
    committed = root / "wiki" / "_stuck_files.json"
    assert NAME not in (committed.read_text(encoding="utf-8") if committed.exists() else "")


@pytest.mark.parametrize(
    "error", ["private-page-exists", "private-store-away", "NotPlacedError", "PointerRefused"]
)
def test_the_mark_outlasts_another_failure(root: Path, error: str) -> None:
    _setup(root, privacy={"rules": [LABEL_RULE], "labels": _labels()})
    note(root, 0, "Ada Quill said hello.\n")
    ledger: dict[str, Any] = {}
    _record(ledger, _raw(), error)
    _record(ledger, _raw(), "ValueError")
    _write(root, ledger)
    assert not _shown(root)


def _labels() -> dict[str, Any]:
    return {
        "order": ["internal", "personal"],
        "unlabelled": "internal",
        "private_part": {"store": "vault"},
    }


def test_an_old_entry_that_says_private_counts_as_marked(root: Path) -> None:
    _setup(root)
    note(root, 0, "Ada Quill said hello.\n")
    hashed = stuck_ledger.stuck_content_hash(_raw())
    old = {"hash": hashed, "failures": 1, "last_error": "private-page-exists"}
    ledger = {NAME: dict(old)}
    _record(ledger, _raw(), "ValueError")
    assert ledger[NAME]["about_private_page"] is True


def test_a_changed_note_that_fails_again_starts_without_the_mark() -> None:
    ledger: dict[str, Any] = {}
    _record(ledger, _raw(), "private-page-exists")
    _record(ledger, _raw("Rewritten.\n"), "ValueError")
    assert "about_private_page" not in ledger[NAME]


def test_a_marked_entry_is_never_committed_whatever_the_rules_say(root: Path) -> None:
    _setup(root)
    ledger: dict[str, Any] = {}
    _record(ledger, _raw(), "private-page-exists")
    _record(ledger, _raw(), "ValueError")
    with opened(root) as at:
        run_bookkeeping.write_stuck_ledger(at, ledger, config={"search_backend": "fts5"})
    committed = root / "wiki" / "_stuck_files.json"
    assert not committed.exists()


@pytest.mark.parametrize("how", ["held", "retained", "queue", "retired"])
def test_what_drops_an_entry_of_a_note_that_stays_keeps_the_mark(root: Path, how: str) -> None:
    _setup(root)
    note(root, 0, "Ada Quill said hello.\n")
    ledger: dict[str, Any] = {}
    _record(ledger, _raw(), "private-page-exists")
    if how == "held":  # a privacy hold remembered elsewhere
        stuck_ledger.forget_failures(ledger, NAME)
        _write(root, ledger)
    elif how == "retained":  # a batch collect that gave no error for the file
        _write(root, ledger)
        with opened(root) as at:
            ctx = SimpleNamespace(
                dry_run=False,
                knowledge_root=root,
                wiki_root=root / "wiki",
                config=load_config(root),
            )
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    run_bookkeeping,
                    "wiki_res_or_none",
                    lambda _ctx: _Wiki(at, None),
                )
                run_bookkeeping.record_request_errors(ctx, {}, [NAME], retained={NAME})
    elif how == "queue":
        _record(ledger, _raw(), stuck_ledger.QUEUE_UNREADABLE)
        _write(root, ledger)
        with opened(root) as at:
            ctx = SimpleNamespace(wiki_root=root / "wiki", config=load_config(root))
            run_bookkeeping._release_queue_waits(ctx, _load(root), _Wiki(at, None))
    else:
        ledger[NAME]["last_error"] = "PersonNeverLLMRewriteError"
        _write(root, ledger)
    assert not _shown(root)


class _Wiki(tuple):
    def __new__(cls, store: Any, location: str | None) -> _Wiki:
        return super().__new__(cls, (store, location))

    store = property(lambda self: self[0])
    location = property(lambda self: self[1])


# -- a damaged or missing list -------------------------------------------------------------


def _private_list(cache: Path) -> Path:
    (found,) = [p for p in cache.rglob("*stuck_files*") if p.is_file()]
    return found


@pytest.mark.parametrize(
    "damage", [None, "{", "[]", json.dumps({NAME: {"hash": "x"}}), json.dumps({NAME: 1})]
)
def test_a_damaged_or_missing_list_hides_the_notes(
    root: Path, cache: Path, damage: str | None
) -> None:
    _setup(root)
    note(root, 0, "Ada Quill said hello.\n")
    assert _shown(root)
    if damage is None:
        _private_list(cache).unlink()
    else:
        _private_list(cache).write_text(damage, encoding="utf-8")
    assert not _shown(root)


def test_a_list_made_again_in_the_middle_of_a_run_counts_only_once_a_run_finished(
    root: Path, cache: Path
) -> None:
    _setup(root)
    note(root, 0, "Ada Quill said hello.\n")
    _private_list(cache).write_text("{", encoding="utf-8")
    ledger: dict[str, Any] = {}
    _record(ledger, SimpleNamespace(ref="sessions/other.md", content="x"), "private-page-exists")
    _write(root, ledger)
    assert not _shown(root)
    with opened(root) as at:
        start_private_list(at)  # what the end of a run does
    assert _shown(root)
    assert not _shown(root, "sessions/other.md")


# -- the saved labels ----------------------------------------------------------------------


def _files(root: Path, count: int = 3) -> list[str]:
    names = []
    for number in range(count):
        label = "access: personal\n" if number == 0 else ""
        note(root, number, f"---\n{label}type: person\nname: t{number}\n---\nzzbody {number}\n")
        names.append(f"sessions/2024041{number}T120000Z-aabbccd{number}.md")
    time.sleep(0.1)  # past the window in which a file time is not trusted
    return names


def _build(root: Path, cache_dir: Path, **options: Any) -> None:
    with opened(root) as at:
        cfg = load_config(root)
        build_fts5_index(
            at,
            cache_dir,
            indexed_roots=resolve_indexed_surfaces(root, cfg),
            config=cfg,
            **options,
        )


def _reads(root: Path, cache_dir: Path, names: list[str]) -> tuple[list[str], list[bool]]:
    """As the first call after a start: ``(files read, what is shown)``."""
    raw_access._stores_of.cache_clear()
    read: list[str] = []
    real = storage.read_file
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            storage,
            "read_file",
            lambda path, *a: read.append(Path(path).name) or real(path, *a),
        )
        ask = _ask(root, cache_dir)
        with storage.acting_as(REMOTE):
            shown = [ask(name) for name in names]
    return read, shown


def test_the_first_call_after_a_start_reads_no_file(root: Path, cache: Path) -> None:
    _setup(root)
    names = _files(root)
    _build(root, cache)
    assert _reads(root, cache, names) == ([], [False, True, True])


def test_only_a_changed_file_is_read_again(root: Path, cache: Path) -> None:
    _setup(root)
    names = _files(root)
    _build(root, cache)
    (root / "raw" / names[1]).write_text("---\naccess: personal\n---\nnow\n", encoding="utf-8")
    assert _reads(root, cache, names) == ([Path(names[1]).name], [False, False, True])


def test_a_refresh_saves_the_changed_file(root: Path, cache: Path) -> None:
    _setup(root)
    names = _files(root)
    _build(root, cache)
    (root / "raw" / names[1]).write_text("---\naccess: personal\n---\nnow\n", encoding="utf-8")
    time.sleep(0.1)
    _build(root, cache)
    assert _reads(root, cache, names) == ([], [False, False, True])


@pytest.mark.parametrize("damage", ["gone", "{", "format", "settings", "entry"])
def test_saved_data_that_cannot_be_trusted_is_not_used(
    root: Path, cache: Path, damage: str
) -> None:
    _setup(root)
    names = _files(root)
    _build(root, cache)
    saved = cache / "raw-labels.json"
    value = json.loads(saved.read_text(encoding="utf-8"))
    if damage == "gone":
        saved.unlink()
    elif damage == "{":
        saved.write_text("{", encoding="utf-8")
    elif damage == "entry":
        for entry in value["files"].values():
            entry["stores"] = "vault"
        saved.write_text(json.dumps(value), encoding="utf-8")
    else:
        value[damage] = "other"
        saved.write_text(json.dumps(value), encoding="utf-8")
    read, shown = _reads(root, cache, names)
    assert (len(read), shown) == (3, [False, True, True])


def test_changed_rules_read_the_files_again(root: Path, cache: Path) -> None:
    _setup(root)
    names = _files(root)
    _build(root, cache)
    cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    cfg["privacy"]["rules"] = [{**LABEL_RULE, "select": {"label": "other"}}]
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    read, shown = _reads(root, cache, names)
    assert (len(read), shown) == (3, [True, True, True])


def test_a_file_time_too_close_to_now_is_not_saved(root: Path, cache: Path) -> None:
    _setup(root)
    names = _files(root)
    later = time.time() + 3600
    os.utime(root / "raw" / names[0], (later, later))
    _build(root, cache)
    assert _reads(root, cache, names)[0] == [Path(names[0]).name]


def test_a_list_that_cannot_be_made_does_not_stop_the_index(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no")

    monkeypatch.setattr(raw_access, "_stores_of", broken)
    _setup(root)
    _files(root)
    _build(root, cache)
    assert list(cache.glob("raw-labels*")) == []


def test_the_vector_build_saves_the_labels(root: Path, cache: Path) -> None:
    pytest.importorskip("chromadb")
    _setup(root)
    names = _files(root)
    with opened(root) as at:
        cfg = load_config(root)
        build_vector_index(
            at, cache, indexed_roots=resolve_indexed_surfaces(root, cfg), config=cfg
        )
    assert _reads(root, cache, names) == ([], [False, True, True])


@pytest.mark.parametrize("call", ["recall", "enumerate"])
def test_recall_and_the_listing_use_the_saved_labels(root: Path, cache: Path, call: str) -> None:
    _setup(root)
    _files(root)
    _build(root, cache)
    cfg = load_config(root)
    surfaces = resolve_indexed_surfaces(root, cfg)
    store = facade.open_store(cfg, root, vault_read_allowed=lambda caller, vault: False)
    raw_access._stores_of.cache_clear()
    with storage.acting_as(REMOTE):
        if call == "recall":
            recall_search(
                store,
                "zzbody",
                search_backend="fts5",
                cache_dir=cache,
                indexed_roots=surfaces,
                config=cfg,
            )
        else:
            enumerate_entities(
                store, cache, entity_type="person", indexed_roots=surfaces, config=cfg
            )
    assert raw_access._stores_of.cache_info().misses == 0


# -- doctor --------------------------------------------------------------------------------


def test_doctor_names_a_picked_memory_file_it_cannot_read(root: Path) -> None:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(LABEL_RULE)), encoding="utf-8")
    move(root)
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    (folder / "user_zz.md").write_text("---\nname: a: b\n---\nx\n", encoding="utf-8")
    (folder / "user_ok.md").write_text("---\naccess: personal\n---\nx\n", encoding="utf-8")
    with opened(root) as store:
        row = check_held_notes(store, load_config(root), root / "wiki")
    assert (
        "2 memory file(s) that a privacy rule picks, or whose type is kept in a location "
        "outside the index, stay in raw/: no page is made of them. The frontmatter of 1 of "
        "them cannot be read, and a file whose label cannot be told is picked by a rule for "
        "a label: scope/user_zz.md"
    ) in row.detail
