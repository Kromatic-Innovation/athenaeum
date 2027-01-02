# SPDX-License-Identifier: Apache-2.0
"""A private location whose folder is missing, or empty, and that held something is not made
anew (athenaeum#4580). Every person and address here is invented."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import doctor, storage
from athenaeum.cli import main
from athenaeum.pii_attribution import build_attribution_context, value_key_for
from athenaeum.storage import local, place, presence
from athenaeum.storage.backends import files as files_backend
from athenaeum.storage.loading import load_config
from tests import test_page_rules as rules
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    GENERAL_EMAIL,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    VAULT_ADAPTER,
    Model,
    compile_store,
    note,
    opened,
    page,
    seed,
    text_of,
    two_page_model,
)
from tests.test_batch_mode import _open_stores  # noqa: F401 - its stores end with the test
from tests.test_page_rules import LABEL_RULE, config, git
from tests.test_page_rules_notes import Creating

cache = rules.cache
both = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])

ROUTE = {"routes": [{"page_type": "person", "to": ["vault"]}]}


def joe(uid: str = "n1", line: str = "Likes tea.", name: str = "Joe Brown") -> str:
    return page(uid, "person", name, line)


def store_with(tmp_path: Path, *privacy: dict[str, Any], **over: Any) -> Path:
    pages = {COMPANY_PAGE: page(COMPANY_UID, "company", "Larkspur Press")}
    return seed(tmp_path / "k", config(*privacy, **over), pages=pages)


@pytest.fixture(autouse=True)
def _opened_as_a_command_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test helpers open a store with ``create=True``, which makes every folder the
    settings name. Only ``athenaeum init`` does that."""
    opener = storage.open_facade

    def without(*args: Any, **kwargs: Any) -> Any:
        return opener(*args, **{**kwargs, "create": False})

    monkeypatch.setattr(storage, "open_facade", without)


@pytest.fixture()
def root(tmp_path: Path, cache: Path) -> Path:
    return store_with(tmp_path, **ROUTE)


def _run(root: Path, patch: pytest.MonkeyPatch, batch: bool, model: Model | None = None) -> int:
    return compile_store(root, model or Model({}), patch, batch=batch)


def _notes(root: Path) -> list[str]:
    return sorted(path.name for path in (root / "raw").rglob("*.md"))


def _files(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def _again_at_once(root: Path, cache: Path) -> None:
    """A note that waits is tried again after an hour: take the list of the waiting away."""
    for path in (*root.glob("wiki/_stuck_files.json"), *cache.rglob("*stuck*.json")):
        path.unlink()


def _take_away(root: Path, *, empty: bool) -> Path:
    """The disk is not connected: its folder is gone, or an empty one is in its place."""
    disk = root.with_name("disk")
    (root / "vault").rename(disk)
    if empty:
        (root / "vault").mkdir()
        (root / "vault" / ".DS_Store").write_bytes(b"x")
    return disk


def _connect(root: Path, disk: Path) -> None:
    if (root / "vault").exists():
        shutil.rmtree(root / "vault")
    disk.rename(root / "vault")


@both
@pytest.mark.parametrize("empty", [False, True], ids=["missing", "empty"])
def test_no_second_page_is_started_while_the_location_is_away(
    root: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
    empty: bool,
) -> None:
    note(root, 0, joe())
    assert _run(root, monkeypatch, batch) == 0
    before = _files(root / "vault")
    assert "n1-joe-brown.md" in before
    disk = _take_away(root, empty=empty)
    note(root, 1, joe(line="Likes coffee."))
    note(root, 2, joe("n2", name="Cal Rook"))
    _run(root, monkeypatch, batch)
    assert (root / "vault").exists() is empty
    assert _files(root / "vault") == ([".DS_Store"] if empty else [])
    assert len(_notes(root)) == 2
    assert "location 'vault' is not there" in caplog.text
    _connect(root, disk)
    _again_at_once(root, cache)
    _run(root, monkeypatch, batch)
    # The new person is placed. A note for a page that is there waits for its owner, as ever.
    assert _files(root / "vault") == sorted([*before, "n2-cal-rook.md"])
    assert len(_notes(root)) == 1
    assert "Likes tea." in (root / "vault" / "n1-joe-brown.md").read_text(encoding="utf-8")


@both
def test_a_location_that_never_held_anything_is_made(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    assert _run(root, monkeypatch, batch) == 0
    assert not (root / "vault").exists()
    note(root, 0, joe())
    assert _run(root, monkeypatch, batch) == 0
    assert (root / "vault" / "n1-joe-brown.md").is_file()


@both
def test_no_second_key_is_made_and_what_needs_none_is_compiled(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill moved.\n")
    assert _run(root, monkeypatch, batch, two_page_model()) == 0
    key = root / "vault" / "_attribution" / "_key"
    secret = key.read_bytes()
    disk = _take_away(root, empty=False)
    plain = Model({}, merge={"# Larkspur Press": "It moved to the harbour."})
    note(root, 1, "Larkspur Press moved.\n")
    _run(root, monkeypatch, batch, plain)
    assert "It moved to the harbour." in text_of(root, COMPANY_PAGE)
    assert _notes(root) == []
    asks = Model(
        {GENERAL_EMAIL: "clear"}, merge={"# Larkspur Press": f"Write to {GENERAL_EMAIL}."}
    )
    note(root, 2, "Larkspur Press published its address.\n")
    assert _run(root, monkeypatch, batch, asks) == 0
    assert GENERAL_EMAIL not in text_of(root, COMPANY_PAGE)
    assert len(_notes(root)) == 1
    assert not (root / "vault").exists()
    _connect(root, disk)
    _again_at_once(root, cache)
    _run(root, monkeypatch, batch, asks)
    assert key.read_bytes() == secret
    assert _notes(root) == []
    assert "value withheld" in text_of(root, COMPANY_PAGE)


def test_a_folder_that_was_emptied_in_place_is_there(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when athenaeum itself takes the last file out of it."""
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    for path in (root / "vault").iterdir():
        path.unlink()
    note(root, 1, joe("n2", name="Cal Rook"))
    _run(root, monkeypatch, False)
    assert (root / "vault" / "n2-cal-rook.md").is_file()


def test_a_store_opened_through_a_link_is_the_same_store(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    link = root.with_name("link")
    link.symlink_to(root)
    for path in (root / "vault").iterdir():
        path.unlink()
    assert _away(link) == []
    disk = _take_away(root, empty=False)
    (by_link,), (by_path,) = _away(link), _away(root)
    assert by_link.sign == by_path.sign
    assert by_link.state == "is missing"
    disk.rename(root / "vault")
    assert presence.why_away(link, load_config(link), "vault", cache_dir=cache) is None


def test_an_empty_folder_with_another_number_is_what_an_unmounted_disk_leaves(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    number = (root / "vault").stat().st_ino
    _take_away(root, empty=True)
    assert (root / "vault").stat().st_ino != number
    (each,) = _away(root)
    assert each.state == "is empty"


@pytest.mark.parametrize("unstable", ["no-number", "top-of-a-disk", "new-number"])
def test_an_emptied_folder_counts_as_away_where_its_number_says_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch, unstable: str
) -> None:
    """The safe side: nothing is made, and ``forget-location`` ends it."""
    if unstable == "no-number":
        monkeypatch.setattr(presence, "_number", lambda _root: 0)
    elif unstable == "top-of-a-disk":
        monkeypatch.setattr(presence.os.path, "ismount", lambda path: Path(path).name == "vault")
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    for path in (root / "vault").iterdir():
        path.unlink()
    if unstable == "new-number":
        monkeypatch.setattr(presence, "_number", lambda _root: 7)
    assert len(_away(root)) == 1


def test_every_write_is_refused_not_only_that_of_a_run(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    _take_away(root, empty=False)
    with opened(root) as store:
        dest = storage.location_destination(store, load_config(root), location="vault")
        with pytest.raises(storage.PrivateStoreAway, match="forget-location vault"):
            storage.put_record(dest, "x.md", "text")
    assert not (root / "vault").exists()


# -- without the memory ------------------------------------------------------------------------


def _away(root: Path) -> list[Any]:
    with opened(root) as store:
        found: list[Any] = storage.private_locations_away(store, load_config(root))
    return found


def test_the_git_history_tells_after_the_cache_was_cleared(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "vault").mkdir()
    (root / "vault" / "n1-joe-brown.md").write_text(joe(), encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-Af")
    git(root, "commit", "-qm", "start")
    shutil.rmtree(root / "vault")
    shutil.rmtree(cache, ignore_errors=True)
    (each,) = _away(root)
    assert each.sign == "the git history has files in it"


@pytest.mark.parametrize("held", [False, True], ids=["never-used", "in-the-history"])
def test_with_a_cache_inside_a_store_only_the_signs_in_the_store_count(
    root: Path, cache: Path, held: bool
) -> None:
    """No machine-local list may be made there. A command goes on without one."""
    if held:
        (root / "vault").mkdir()
        (root / "vault" / "n1-joe-brown.md").write_text(joe(), encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-Af")
    git(root, "commit", "-qm", "start")
    shutil.rmtree(root / "vault", ignore_errors=True)
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal):
        local.area(presence.MEMORY_AREA, cache_dir=cache)
    found = presence.locations_away(root, load_config(root), cache_dir=cache)
    assert [each.sign for each in found] == (["the git history has files in it"] if held else [])


def test_a_list_that_cannot_be_reached_makes_nothing_anew(root: Path, cache: Path) -> None:
    """Its folder is a link to itself: a list may have been there."""
    cache.mkdir(exist_ok=True)
    (cache / presence.MEMORY_AREA).symlink_to(cache / presence.MEMORY_AREA)
    local.register_store_location(root)
    with pytest.raises(local.LocalRefusal):
        local.area(presence.MEMORY_AREA, cache_dir=cache)
    (each,) = presence.locations_away(root, load_config(root), cache_dir=cache)
    assert each.sign == "the list of what was in it was damaged"


def test_recorded_decisions_tell_that_a_key_was_made(tmp_path: Path, cache: Path) -> None:
    root = store_with(tmp_path, mapping={"pii": "vault"})
    assert _away(root) == []
    (root / "wiki" / "_privacy_clears.jsonl").write_text("{}\n", encoding="utf-8")
    (each,) = _away(root)
    assert "store's key" in each.sign


def test_a_pointer_on_a_page_tells(tmp_path: Path, cache: Path) -> None:
    route = {"sensitivity_class": "government_id", "to": ["vault"]}
    root = store_with(tmp_path, routes=[route])
    assert _away(root) == []
    pointer = (
        "[sensitive:government_id:0123456789abcdef0123456789abcdef — value withheld; resolve via "
        "store.vault.resolve()]"
    )
    (root / "wiki" / COMPANY_PAGE).write_text(
        page(COMPANY_UID, "company", "Larkspur Press", pointer), encoding="utf-8"
    )
    (each,) = _away(root)
    assert each.sign == "a page has a pointer to a value kept in it"


def test_what_is_kept_where_it_was_before_the_location_was_chosen_is_no_sign(
    tmp_path: Path, cache: Path
) -> None:
    """Somebody names a private location later: the key and the values are in ``excluded/``."""
    route = {"sensitivity_class": "government_id", "to": ["vault"]}
    root = store_with(tmp_path, routes=[route], mapping={"pii": "vault"})
    (root / "wiki" / "_privacy_clears.jsonl").write_text("{}\n", encoding="utf-8")
    record = "0123456789abcdef0123456789abcdef"
    pointer = f"[sensitive:government_id:{record} \u2014 value withheld; resolve via "
    (root / "wiki" / COMPANY_PAGE).write_text(
        page(COMPANY_UID, "company", "Larkspur Press", pointer + "store.vault.resolve()]"),
        encoding="utf-8",
    )
    assert len(_away(root)) == 1
    for name in ("_attribution/_key", f"sensitivity/government_id/{record}.md"):
        path = root / "excluded" / name
        path.parent.mkdir(parents=True)
        path.write_text("x", encoding="utf-8")
    assert _away(root) == []


def test_a_folder_outside_the_store_alone_is_no_sign(tmp_path: Path, cache: Path) -> None:
    adapters = {"vault": {**VAULT_ADAPTER["vault"], "surface_root": str(tmp_path / "other")}}
    assert _away(store_with(tmp_path, adapters=adapters, **ROUTE)) == []


def test_a_damaged_list_makes_nothing_anew(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    _take_away(root, empty=False)
    (listed,) = cache.rglob("held-locations-*.json")
    listed.write_text('{"held": 3', encoding="utf-8")
    (each,) = _away(root)
    assert each.sign == "the list of what was in it was damaged"


# -- what the owner is told, and what they can say -------------------------------------------


def test_doctor_names_it_and_the_command_makes_it_new(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    command = ["storage", "forget-location", "vault", "--path", str(root)]

    def row() -> Any:
        with opened(root) as store:
            return doctor.check_private_locations(store, load_config(root), root / "wiki", cache)

    assert row().status == "ok"
    assert main(command) == 0
    assert "is not missing" in capsys.readouterr().out
    _take_away(root, empty=False)
    told = row()
    assert told.status == "warn"
    assert f"its folder {root / 'vault'} is missing" in told.detail
    assert "athenaeum storage forget-location vault`" in told.fix
    assert "--apply" not in told.fix
    assert main(command) == 0
    said = capsys.readouterr().out
    assert "dry run" in said
    assert "a new key" in said
    assert row().status == "warn"
    assert main([*command, "--apply"]) == 0
    said = capsys.readouterr().out
    assert "a new key" in said
    assert "would be there twice" in said
    assert row().status == "ok"
    note(root, 1, joe("n2", name="Cal Rook"))
    _run(root, monkeypatch, False)
    assert (root / "vault" / "n2-cal-rook.md").is_file()
    # It holds something again, so it is missed when it goes.
    _take_away_again = root.with_name("disk-2")
    (root / "vault").rename(_take_away_again)
    assert row().status == "warn"


def test_the_command_refuses_a_name_the_settings_do_not_have(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["storage", "forget-location", "volt", "--path", str(root), "--apply"]) == 1
    assert "no location 'volt'" in capsys.readouterr().err


# -- a note about a page that is there ---------------------------------------------------------


class Says(Creating):
    """Reads one new page of the type *kind* in every note, with a label no rule picks."""

    def __init__(self, kind: str) -> None:
        super().__init__({}, "Ada Quill", access="internal")
        self.kind = kind

    def respond(self, params: dict[str, Any]) -> str:
        said = super().respond(params)
        if "It moved." in params["messages"][0]["content"]:
            return "[]"  # nobody new in that one
        return said.replace('"entity_type": "person"', f'"entity_type": "{self.kind}"')


PAGE = "p1p1p1p1"
NEWS = joe(PAGE, line="Likes coffee.")
#: The note, what the model reads in it, and whether it waits while the disk is (there, away).
ABOUT = {
    "other-type": (NEWS.replace("type: person", "type: company"), "person", (True, True)),
    "other-type-and-name": (
        joe(PAGE, line="Likes coffee.", name="Blue Lamp").replace("type: person", "type: concept"),
        "person",
        (True, True),
    ),
    "no-type": (NEWS.replace("type: person\n", ""), "concept", (True, True)),
    "no-type-read-as-person": (NEWS.replace("type: person\n", ""), "person", (True, True)),
    "same-type": (NEWS, "person", (True, True)),
    "name-only-read-as-concept": ("Ada Quill likes coffee.\n", "concept", (False, False)),
    "name-only-read-as-person": ("Ada Quill likes coffee.\n", "person", (None, True)),
    "no-such-uid": (
        joe("q9q9q9q9", name="Blue Lamp").replace("type: person", "type: concept"),
        "person",
        (False, False),
    ),
}
RULES = {
    "route": ROUTE,
    "rule": {"privacy": [{**LABEL_RULE, "name": "people", "select": {"page_type": "person"}}]},
}


def _store_with_a_private_page(
    tmp_path: Path, patch: pytest.MonkeyPatch, by: str, batch: bool, **over: Any
) -> Path:
    patch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    how = {**RULES[by], **over}
    root = store_with(tmp_path, *how.pop("privacy", []), **how)
    note(root, 0, joe(PAGE))
    for _ in range(2):  # a page a rule picks is moved by the run, and listed then
        _run(root, patch, batch)
    assert not [p for p in (root / "wiki").glob("*.md") if PAGE in p.name]
    assert _notes(root) == []
    return root


def _public(root: Path) -> list[str]:
    pages = (root / "wiki").glob("*.md")
    return [p.name for p in pages if p.name[0] != "_" and p.name != COMPANY_PAGE]


@both
@pytest.mark.parametrize("disk", ["there", "missing", "empty"])
@pytest.mark.parametrize("by", list(RULES))
@pytest.mark.parametrize("which", list(ABOUT))
def test_a_note_about_a_page_on_the_missing_disk_starts_no_public_page(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
    disk: str,
    by: str,
    which: str,
) -> None:
    root = _store_with_a_private_page(tmp_path, monkeypatch, by, batch)
    if disk != "there":
        _take_away(root, empty=disk == "empty")
    text, kind, waits = ABOUT[which]
    note(root, 1, text)
    for _ in range(2):
        assert _run(root, monkeypatch, batch, Says(kind)) == 0
    expected = waits[disk != "there"]
    if expected is None:
        assert _public(root) == []
        return
    assert bool(_notes(root)) is expected
    assert bool(_public(root)) is not expected


@both
def test_without_the_list_a_note_with_an_unknown_uid_waits(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """The cache was cleared, and recorded decisions say that the location held something."""
    mapped = {"mapping": {"pii": "vault"}}
    root = _store_with_a_private_page(tmp_path, monkeypatch, "route", batch, **mapped)
    (root / "wiki" / "_privacy_clears.jsonl").write_text("{}\n", encoding="utf-8")
    disk = _take_away(root, empty=False)
    shutil.rmtree(cache)
    note(root, 1, ABOUT["other-type"][0])
    note(root, 2, ABOUT["no-such-uid"][0])
    note(root, 3, page(COMPANY_UID, "company", "Larkspur Press", "It moved."))
    _run(root, monkeypatch, batch, Says("person"))
    assert _public(root) == []
    assert len(_notes(root)) == 2
    _connect(root, disk)
    for _ in range(2):
        _run(root, monkeypatch, batch, Says("person"))
    assert [name.partition("-")[0] for name in _public(root)] == ["q9q9q9q9"]
    assert len(_notes(root)) == 1


def test_only_changed_files_of_the_location_are_opened_for_the_list(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(place, "_SETTLED_NS", 0)
    root = _store_with_a_private_page(tmp_path, monkeypatch, "route", False)
    (root / "vault" / "contact-x.md").write_text(page("c1", "pii", "X"), encoding="utf-8")
    for path in (root / "vault").glob("*.md"):
        os.utime(path, (10**9, 10**9))
    _run(root, monkeypatch, False)
    opened_for: list[bytes] = []
    real = place._routed_uid

    def counted(data: bytes, *more: Any) -> str:
        opened_for.append(data)
        return real(data, *more)

    monkeypatch.setattr(place, "_routed_uid", counted)
    _run(root, monkeypatch, False)
    assert opened_for == []
    (root / "vault" / "n7-new.md").write_text(joe("n7"), encoding="utf-8")
    _run(root, monkeypatch, False)
    assert {data for data in opened_for} == {joe("n7").encode("utf-8")}
    (listed,) = cache.rglob("routed-pages-*.json")
    said = listed.read_text(encoding="utf-8")
    assert "n7" not in said
    assert PAGE not in said
    assert "brown" not in said.casefold()


def test_the_first_write_by_any_command_is_noted(root: Path) -> None:
    with opened(root) as store:
        dest = storage.location_destination(store, load_config(root), location="vault")
        storage.put_record(dest, "x.md", "text")
    shutil.rmtree(root / "vault")
    (each,) = _away(root)
    assert each.sign == "something was in it when it was last seen"


def test_a_first_write_that_failed_is_not_noted(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any) -> None:
        raise OSError("no space")

    with opened(root) as store:
        dest = storage.location_destination(store, load_config(root), location="vault")
        with monkeypatch.context() as patch:
            patch.setattr(files_backend, "_replace", refuse)
            with pytest.raises(OSError, match="no space"):
                storage.put_record(dest, "x.md", "text")
    shutil.rmtree(root / "vault")
    assert _away(root) == []


# -- another location is chosen ---------------------------------------------------------------


def _choose(root: Path, how: str) -> None:
    """The owner names ``strongbox``, as a new location or as the folder of the old one."""
    settings = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    placing = settings["storage"]
    vault = placing["adapters"]["vault"]
    if how == "new folder":
        vault["surface_root"] = "strongbox"
    else:
        placing["adapters"]["strongbox"] = {**vault, "surface_root": "strongbox"}
        placing["mapping"] = {"pii": "strongbox"}
        placing["routes"][0]["to"] = ["strongbox"]
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")


def _moved_by_the_command(text: str) -> None:
    """Do what the message says, as the owner would in a shell."""
    (command,) = {part for part in text.split("`") if "mv " in part}
    subprocess.run(["/bin/sh", "-c", command], check=True)


@both
@pytest.mark.parametrize("decided", [False, True], ids=["", "a-decision"])
@pytest.mark.parametrize("how", ["new name", "new folder"])
def test_the_files_have_to_be_moved_to_a_location_chosen_later(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
    how: str,
    decided: bool,
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill moved.\n")
    assert _run(root, monkeypatch, batch, two_page_model()) == 0
    secret = (root / "vault" / "_attribution" / "_key").read_bytes()
    if decided:
        (root / "wiki" / "_privacy_clears.jsonl").write_text("{}\n", encoding="utf-8")
    _choose(root, how)
    for number in (1, 2):  # the second run says what the first one did
        caplog.clear()
        note(root, number, "Ada Quill moved.\n")
        _run(root, monkeypatch, batch, two_page_model())
        assert not (root / "strongbox").exists()
        assert "at the last run" not in caplog.text
        assert f"are still in {root / 'vault'}" in caplog.text
        assert len(list(root.rglob("_key"))) == 1
    (each,) = _away(root)
    assert each.root == root / "strongbox"
    _moved_by_the_command(str(each))
    assert _away(root) == []
    _again_at_once(root, cache)
    _run(root, monkeypatch, batch, two_page_model())
    assert _notes(root) == []
    assert (root / "strongbox" / "_attribution" / "_key").read_bytes() == secret
    assert _away(root) == []


def test_no_second_key_in_a_location_that_is_in_use(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder chosen for the key has other files already, so only the key is missing."""
    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill moved.\n")
    assert _run(root, monkeypatch, False, two_page_model()) == 0
    (root / "strongbox").mkdir()
    (root / "strongbox" / "other.md").write_text("x", encoding="utf-8")
    _choose(root, "new name")
    note(root, 1, "Ada Quill moved.\n")
    _run(root, monkeypatch, False, two_page_model())
    assert len(list(root.rglob("_key"))) == 1
    assert PRIVATE_EMAIL not in text_of(root, PERSON_PAGE)
    (each,) = _away(root)
    assert "the store's key" in str(each)
    _moved_by_the_command(str(each))
    assert _away(root) == []
    note(root, 2, "Ada Quill moved.\n")
    _run(root, monkeypatch, False, two_page_model())
    assert _notes(root) == []
    assert [path.parent.parent.name for path in root.rglob("_key")] == ["strongbox"]


def test_pages_left_in_the_old_folder_of_a_location_have_to_be_moved(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    _choose(root, "new folder")
    (each,) = _away(root)
    assert str(root / "vault") in str(each)
    command = ["storage", "forget-location", "vault", "--path", str(root)]
    assert main(command) == 0
    assert "mv " in capsys.readouterr().out
    # The owner may also say that the new one starts with nothing.
    assert main([*command, "--apply"]) == 0
    assert _away(root) == []
    note(root, 1, joe("n2", name="Cal Rook"))
    _run(root, monkeypatch, False)
    assert _files(root / "strongbox") == ["n2-cal-rook.md"]


def test_a_sign_is_not_written_down_as_something_seen(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    (root / "wiki" / "_privacy_clears.jsonl").write_text("{}\n", encoding="utf-8")
    (first,) = _away(root)
    for _ in range(2):
        _run(root, monkeypatch, False)
    (root / "wiki" / "_privacy_clears.jsonl").unlink()
    (later,) = _away(root)
    assert later.sign == first.sign
    assert "the store's key" in later.sign


# -- a second computer -------------------------------------------------------------------------


@both
def test_a_clone_without_the_private_folder_makes_no_second_key(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
) -> None:
    """Git leaves the private folder out. A page points to an ordinary contact detail there."""
    settings = copy.deepcopy(MAPPED)
    settings["storage"]["history"] = "git"
    root = seed(tmp_path / "k", settings)
    (root / ".gitignore").write_text("vault/\n", encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "start")
    note(root, 0, "Ada Quill moved.\n")
    _run(root, monkeypatch, batch, two_page_model())
    git(root, "add", "-A")
    git(root, "commit", "-qm", "one", "--allow-empty")
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(root), str(clone))
    git(clone, "config", "user.email", "test@example.com")
    git(clone, "config", "user.name", "Test")
    (clone / "raw" / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "other-computer"))
    caplog.clear()
    note(clone, 1, "Ada Quill moved.\n")
    _run(clone, monkeypatch, batch, two_page_model())
    assert not (clone / "vault").exists()
    assert len(_notes(clone)) == 1
    assert "this computer does not have the private folder" in caplog.text
    shutil.copytree(root / "vault", clone / "vault")
    _again_at_once(clone, tmp_path / "other-computer")
    _run(clone, monkeypatch, batch, two_page_model())
    assert _notes(clone) == []


# -- other commands, and time ------------------------------------------------------------------


@pytest.mark.parametrize("which", [["--all"], ["--page"]])
def test_migrate_pii_says_what_is_missing(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    which: list[str],
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill moved.\n")
    _run(root, monkeypatch, False, two_page_model())
    _take_away(root, empty=False)
    person = root / "wiki" / PERSON_PAGE
    text = page(PERSON_UID, "person", "Ada Quill", f"Mail {PRIVATE_EMAIL}.")
    person.write_text(text, encoding="utf-8")
    capsys.readouterr()
    chosen = which if which == ["--all"] else [*which, str(person)]
    command = ["storage", "migrate-pii", *chosen, "--apply", "--path", str(root)]
    assert main(command) == 1
    said = capsys.readouterr().err
    assert "error: location 'vault' is not there" in said
    assert person.read_text(encoding="utf-8") == text
    assert not (root / "vault").exists()


def _reads_of(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    read: list[str] = []
    real = presence._kinds_on

    def counted(pages: Any, name: str) -> Any:
        read.append(name)
        return real(pages, name)

    monkeypatch.setattr(presence, "_kinds_on", counted)
    return read


@both
def test_a_location_never_used_is_looked_for_once_in_a_run(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    for path in (root / "wiki").glob("*.md"):
        os.utime(path, (10**9, 10**9))
    monkeypatch.setattr(presence, "SETTLED_NS", 0)
    asked, real = [], presence._trace

    def traced(*args: Any) -> Any:
        asked.append(args[2])
        return real(*args)

    monkeypatch.setattr(presence, "_trace", traced)
    read = _reads_of(monkeypatch)
    _run(root, monkeypatch, batch)
    assert asked == ["vault"]
    assert read == [COMPANY_PAGE]
    # The next run opens only what changed since.
    read.clear()
    (root / "wiki" / "n9-new.md").write_text(page("n9", "concept", "New"), encoding="utf-8")
    _run(root, monkeypatch, batch)
    assert read == ["n9-new.md"]
    assert asked == ["vault", "vault"]


def test_the_list_of_pages_goes_once_the_location_is_in_use(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for path in (root / "wiki").glob("*.md"):
        os.utime(path, (10**9, 10**9))
    monkeypatch.setattr(presence, "SETTLED_NS", 0)
    _run(root, monkeypatch, False)
    assert list(cache.rglob("pages-with-pointers-*.json"))
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    assert not list(cache.rglob("pages-with-pointers-*.json"))


def test_a_location_first_used_in_this_run_is_missed_in_this_run(
    root: Path, cache: Path
) -> None:
    def away() -> Any:
        return presence.why_away(root, load_config(root), "vault", cache_dir=cache)

    with presence.asking_once():
        assert away() is None
        (root / "vault").mkdir()
        (root / "vault" / "x.md").write_text("x", encoding="utf-8")
        assert away() is None
        shutil.rmtree(root / "vault")
        assert away() is not None
    with pytest.raises(KeyError), presence.asking_once():
        raise KeyError
    assert presence._THIS_RUN is None


def test_the_list_holds_names_of_locations_and_no_page(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, joe())
    _run(root, monkeypatch, False)
    (listed,) = cache.rglob("held-locations-*.json")
    said = json.loads(listed.read_text(encoding="utf-8"))
    assert list(said["held"]) == ["vault"]
    assert "brown" not in listed.read_text(encoding="utf-8").casefold()


def test_a_folder_that_cannot_be_listed_is_there(tmp_path: Path) -> None:
    folder = tmp_path / "closed"
    folder.mkdir(mode=0o000)
    try:
        assert presence.missing_or_empty(folder) == ""
    finally:
        folder.chmod(0o700)


#: Root writes where it likes, so no folder refuses it.
not_as_root = pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 0)() == 0, reason="needs a folder that refuses a write"
)


@pytest.fixture()
def closed() -> Any:
    """Takes away the right to write in a folder, and gives it back after the test."""
    folders: list[Path] = []

    def close(folder: Path) -> None:
        folders.append(folder)
        folder.chmod(0o500)

    yield close
    for folder in folders:
        folder.chmod(0o700)


@not_as_root
@both
@pytest.mark.parametrize("made", [True, False], ids=["unwritable", "cannot-be-made"])
def test_a_folder_that_takes_no_key_holds_only_the_notes_that_need_it(
    tmp_path: Path,
    cache: Path,
    closed: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    batch: bool,
    made: bool,
) -> None:
    """athenaeum#4596: the run names the folder, keeps those notes, and compiles them once
    it can write there."""
    root = seed(tmp_path / "k", MAPPED)
    if made:
        (root / "vault").mkdir(exist_ok=True)
    refusing = root / "vault" if made else root
    model = two_page_model()
    model.merge["# Larkspur Press"] = "It moved to the harbour."
    note(root, 0, "Ada Quill gave a personal address today.\n")
    note(root, 1, "Larkspur Press moved.\n")
    closed(refusing)

    assert _run(root, monkeypatch, batch, model) == 1

    assert "It moved to the harbour." in text_of(root, COMPANY_PAGE)
    assert _notes(root) == ["20240410T120000Z-aabbccd0.md"]
    assert f"let athenaeum write in this folder: '{refusing}'" in caplog.text
    assert not [r for r in caplog.records if r.exc_info and r.levelname != "DEBUG"]
    assert not (root / "vault" / "_attribution").exists()

    refusing.chmod(0o700)
    if not batch:  # a live run pauses first, and status says until when
        assert main(["status", "--path", str(root)]) == 0
        assert "next try: the first run after " in capsys.readouterr().out
        _again_at_once(root, cache)
    assert _run(root, monkeypatch, batch, model) == 0
    assert _notes(root) == []
    assert (root / "vault" / "_attribution" / "_key").is_file()


@not_as_root
def test_asking_for_a_hash_without_a_key_names_the_folder(
    tmp_path: Path, cache: Path, closed: Any
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    folder = root / "vault" / "_attribution"
    folder.mkdir(parents=True)
    closed(folder)
    with opened(root) as store:
        context = build_attribution_context(store, load_config(root))
        with pytest.raises(PermissionError) as refused:
            value_key_for(context, PRIVATE_EMAIL)
    assert refused.value.filename == str(folder)
    assert "cannot be made" in str(refused.value)


@not_as_root
@both
def test_a_key_folder_that_takes_no_write_makes_a_note_wait_with_no_card(
    tmp_path: Path,
    cache: Path,
    closed: Any,
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
) -> None:
    """athenaeum#4596: the rest of the private place takes a write, and still no card is made
    under a key that stands in for the store's."""
    root = seed(tmp_path / "k", MAPPED)
    folder = root / "vault" / "_attribution"
    folder.mkdir(parents=True)
    note(root, 0, f"Ada Quill gave {PRIVATE_EMAIL} as her own address.\n")
    model = two_page_model()
    closed(folder)

    assert _run(root, monkeypatch, batch, model) == 1

    assert _notes(root) == ["20240410T120000Z-aabbccd0.md"]
    assert _files(root / "vault") == []
    assert PRIVATE_EMAIL not in text_of(root, PERSON_PAGE)

    folder.chmod(0o700)
    _again_at_once(root, cache)
    assert _run(root, monkeypatch, batch, model) == 0
    assert _notes(root) == []
    assert (folder / "_key").is_file()
    assert any((root / "vault" / "sensitivity").rglob("*.md"))
