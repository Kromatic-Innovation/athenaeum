# SPDX-License-Identifier: Apache-2.0
"""Withheld values in a location nobody chose stay on this machine (athenaeum#3999).

As the attribution files beside them do (``tests/test_attribution_hold.py``). Every person,
organisation and address here is invented.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import access, cli, doctor, storage
from athenaeum.pii_attribution import build_attribution_context
from athenaeum.privacy_decide import deciding, settle_text
from athenaeum.storage import filestore, keep_local, load_config
from athenaeum.storage.backends import git as git_backend
from athenaeum.storage.backends.files import FilesBackend
from athenaeum.storage.hold_net import Held, describe
from athenaeum.storage.screen import VAULT_RECORD_DIR
from tests.privacy_support import (
    GENERAL_EMAIL,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    Model,
    allow,
    compile_store,
    files_holding,
    ledger_rows,
    note,
    opened,
    page,
    seed,
    text_of,
    two_notes,
    two_page_model,
)

TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])
STREET = "123 Maple Street, Springfield, IL 62704"
CARDS = "excluded/sensitivity/contact-details"
RECORD = f"{'ab' * 16}.md"


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    )
    return done.stdout


def _with_history(root: Path) -> Path:
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    return root


def _committed(root: Path) -> set[str]:
    return set(_git(root, "log", "--all", "--format=", "--name-only").split("\n")) - {""}


def _bytes(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and ".git/" not in p.as_posix()
    }


def _settle(root: Path, text: str) -> str:
    """*text* on Ada's page, with nobody to decide."""
    with opened(root) as store:
        config = load_config(root)
        with deciding(None, config, None):
            return settle_text(
                text, page=PERSON_UID, page_type="person", page_name="Ada Quill",
                source_ref="s", context=build_attribution_context(store, config),
            ).text  # fmt: skip


# -- commits -------------------------------------------------------------------------------


@TRANSPORTS
def test_a_run_on_a_default_store_commits_no_withheld_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    two_notes(root)
    assert compile_store(root, two_page_model(), monkeypatch, batch=batch) == 0

    (held,) = files_holding(root, PRIVATE_EMAIL)
    assert held.startswith(f"{CARDS}/")
    committed = _committed(root)
    assert f"wiki/{PERSON_PAGE}" in committed
    assert not {p for p in committed if p.startswith("excluded/")}
    assert PRIVATE_EMAIL not in _git(root, "log", "--all", "-p")
    with opened(root) as store:
        assert PRIVATE_EMAIL in store.vault.resolve(text_of(root, PERSON_PAGE))

    assert not _git(root, "status", "--porcelain", "excluded")  # nor by hand
    (root / "excluded" / ".gitignore").unlink()
    git_backend.commit_repo(root, "without the ignore file")
    assert not {p for p in _committed(root) if p.startswith("excluded/")}


@pytest.mark.parametrize(
    ("config", "wanted"),
    [
        ({"storage": {"mapping": {"pii": "excluded"}}}, True),
        ({"access": {"contact_details": "readable"}}, False),
        (
            {
                "storage": {
                    "routes": [{"page_type": "*", "fields": ["emails"], "to": ["excluded"]}]
                }
            },
            True,
        ),
    ],
    ids=["mapped-there", "not-placed", "routed-there"],
)
def test_only_the_settings_release_them(
    tmp_path: Path, config: dict[str, Any], wanted: bool
) -> None:
    root = _with_history(seed(tmp_path / "k", config))
    _settle(root, f"She lives at {STREET}.")
    git_backend.commit_repo(root, "x")
    assert any(p.startswith(f"{CARDS}/") for p in _committed(root)) is wanted


def _card(root: Path, name: str, filename: str = RECORD) -> str:
    """Put a file among the cards of *name*; its path in the store."""
    path = root / "excluded" / "sensitivity" / name / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n")
    return path.relative_to(root).as_posix()


def _excluded(root: Path) -> set[str]:
    return {p for p in _committed(root) if p.startswith("excluded/")}


PLACES = {
    "name": "places",
    "description": "Where somebody lives.",
    "detectors": ["street-address"],
    "to": {"field": "places", "in": "excluded"},
}


def test_the_answer_is_for_each_rule(tmp_path: Path) -> None:
    root = _with_history(seed(tmp_path / "k", {"privacy": {"rules": [PLACES]}}))
    chosen = _card(root, "places")
    _card(root, "contact-details")
    _card(root, "a-rule-since-removed")
    git_backend.commit_repo(root, "x")
    assert _excluded(root) == {chosen}


@pytest.mark.parametrize("page_type", ["person", "*"])
def test_a_field_a_route_sends_there_is_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page_type: str
) -> None:
    route = {"page_type": page_type, "fields": ["home_notes"], "to": ["excluded"]}
    root = _with_history(seed(tmp_path / "k", {"storage": {"routes": [route]}}))
    note(root, 1, "---\ntype: person\nhome_notes: feeds the cat\n---\nAda Quill called.\n")
    assert compile_store(root, two_page_model(), monkeypatch) == 0
    (held,) = files_holding(root, "feeds the cat")
    assert held.startswith("excluded/sensitivity/field_person/")
    assert held in _committed(root)


def test_a_class_named_like_a_field_is_not_one(tmp_path: Path) -> None:
    classes = {"field_person": {"patterns": ["zz[0-9]+"]}}
    root = _with_history(seed(tmp_path / "k", {"sensitivity": {"classes": classes}}))
    _card(root, "field_person")
    git_backend.commit_repo(root, "x")
    assert not _excluded(root)


#: Every name a card, its index and what a killed write of either leaves can have.
OURS = [
    RECORD,
    RECORD.upper().replace(".MD", ".md"),
    "_index.jsonl",
    f".{RECORD}.a1b2c3_4.tmp",
    f"{RECORD}.a1b2c3_4.tmp",
    "._index.jsonl.a1b2c3_4.tmp",
    "_index.jsonl.a1b2c3_4.tmp",
]


@pytest.mark.parametrize("folder", ["contact-details", "Contact-Details", "field-person"])
@pytest.mark.parametrize("filename", OURS)
def test_every_file_athenaeum_writes_is_held(tmp_path: Path, folder: str, filename: str) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    _card(root, folder, filename)
    git_backend.commit_repo(root, "x")
    git_backend.commit_paths(root, [root / "excluded"], "y")
    assert not _excluded(root)


def test_the_names_are_the_ones_the_code_makes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that is killed before its rename, for a card and for the index."""
    root = seed(tmp_path / "k", {})
    _settle(root, f"She lives at {STREET}.")
    folder = root / CARDS
    for path in list(folder.iterdir()):
        for temp in (FilesBackend._temp_name(path.name), _killed_write(path, monkeypatch)):
            (folder / temp).write_text("x\n")
    names = {p.name for p in folder.iterdir()}
    assert len(names) == 6
    assert all(keep_local.is_card_path(f"{CARDS}/{name}") for name in names)
    _with_history(root)
    _git(root, "rm", "-rq", "--cached", "--ignore-unmatch", "excluded")
    assert not _git(root, "status", "--porcelain", "excluded")


def _killed_write(path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    left: list[str] = []
    with monkeypatch.context() as patched:
        patched.setattr(filestore.os, "replace", lambda src, _dst: left.append(Path(src).name))
        filestore.atomic_write_bytes(path, b"x")
    return left[0]


def test_the_users_own_files_beside_them_are_committed(tmp_path: Path) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    _settle(root, f"She lives at {STREET}.")
    mine = {
        _card(root, "mine", "a.md"),
        _card(root, "contact-details", "notes.md"),
        _card(root, f"contact-details/{'c' * 32}", "deeper.md"),
        _card(root, ".", "readme.md"),
        _card(root, "contact-details", f"{'d' * 32}.md.bak"),
    }
    assert not {p for p in keep_local.files_in(root) if p in mine}
    with opened(root) as store:
        row = doctor.check_attribution_files(load_config(root), store)
    assert "1 file(s) of values taken off a page" in row.detail  # the index is none
    git_backend.commit_repo(root, "x")
    assert _excluded(root) == mine


def test_a_store_below_a_folder_of_that_name(tmp_path: Path) -> None:
    """The commit functions of the repository around the store hold them too."""
    outer = tmp_path / "repo"
    root = seed(outer / "sensitivity" / "store", {})
    _with_history(outer)
    _settle(root, f"She lives at {STREET}.")
    (root / "excluded" / ".gitignore").unlink()
    git_backend.commit_repo(outer, "x")
    git_backend.commit_paths(outer, [root / "excluded"], "y")
    assert not {p for p in _committed(outer) if "/excluded/" in p}


# -- choosing the place later --------------------------------------------------------------

EVERY_TYPE = {
    "page_type": "*",
    "fields": ["emails", "phones", "former_emails", "alt_emails"],
    "to": ["excluded"],
}
PII_THERE = {
    "storage": {"mapping": {"pii": "excluded"}, "routes": [{**EVERY_TYPE, "page_type": "person"}]}
}


@pytest.mark.parametrize(
    "chosen",
    [{"storage": {"routes": [EVERY_TYPE]}}, PII_THERE],
    ids=["routed", "mapped"],
)
def test_a_place_chosen_later_releases_them_at_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chosen: dict[str, Any]
) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    _settle(root, f"She lives at {STREET}.")
    ignore = root / "excluded" / ".gitignore"
    # The owner's own lines, one of them the same as a line of athenaeum's.
    own = "/sensitivity/mine/\n/sensitivity/contact-details/_index.jsonl*\n"
    ignore.write_text(ignore.read_text() + own)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(chosen))
    assert compile_store(root, two_page_model(), monkeypatch) == 0  # nothing to compile
    (held,) = files_holding(root, STREET)
    assert held in _committed(root)
    assert ignore.read_text().endswith(own)
    assert ignore.read_text().count("contact-details") == 1


def test_a_rule_that_gets_a_place_releases_only_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    placed = _card(root, "places")
    _card(root, "contact-details")
    assert compile_store(root, two_page_model(), monkeypatch) == 0
    assert not _git(root, "status", "--porcelain", "excluded")
    (root / "athenaeum.yaml").write_text(yaml.safe_dump({"privacy": {"rules": [PLACES]}}))
    assert compile_store(root, two_page_model(), monkeypatch) == 0
    assert {p for p in _excluded(root) if not p.endswith(".gitignore")} == {placed}
    assert not _git(root, "status", "--porcelain", "excluded")


def test_choosing_a_place_for_the_attribution_files_keeps_the_lines_of_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    _card(root, "a-rule-since-removed")
    _settle(root, f"She lives at {STREET}.")
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(PII_THERE))
    _settle(root, "Nothing to take off.")  # a use of the key takes its own lines out
    assert compile_store(root, two_page_model(), monkeypatch) == 0
    status = _git(root, "status", "--porcelain", "-uall", "--ignored", "excluded")
    assert status == f"!! excluded/sensitivity/a-rule-since-removed/{RECORD}\n"
    assert "excluded/_attribution/_key" in _committed(root)


def test_the_lines_come_back_with_the_ignore_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    _settle(root, f"She lives at {STREET}.")
    (root / "excluded" / ".gitignore").unlink()
    assert compile_store(root, two_page_model(), monkeypatch) == 0
    assert not _git(root, "status", "--porcelain", "excluded")
    before = (root / "excluded" / ".gitignore").stat().st_mtime_ns
    assert compile_store(root, two_page_model(), monkeypatch) == 0
    assert (root / "excluded" / ".gitignore").stat().st_mtime_ns == before


def test_folders_of_that_name_elsewhere_are_the_users_own(tmp_path: Path) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    names = {"wiki/sensitivity/a.md", "notes/sensitivity/x/a.md"}
    for name in names:
        (root / name).parent.mkdir(parents=True)
        (root / name).write_text("mine\n")
    git_backend.commit_repo(root, "x")
    assert names <= _committed(root)


def test_with_no_answer_they_are_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "excluded"
    monkeypatch.setattr(keep_local, "_CARDS_CHOSEN", None)
    assert keep_local.cards_held(folder, "contact-details")
    monkeypatch.setattr(keep_local, "_CARDS_CHOSEN", lambda *_: 1 / 0)
    assert keep_local.cards_held(folder, "contact-details")
    assert not keep_local.cards_held(tmp_path / "vault", "contact-details")


def test_an_update_from_a_remote_does_not_replace_them(tmp_path: Path) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    _settle(root, f"She lives at {STREET}.")
    assert f"{CARDS}/_index.jsonl" in keep_local.files_in(root)


def test_the_folder_has_one_name() -> None:
    assert keep_local.CARDS_FOLDER == VAULT_RECORD_DIR


# -- doctor --------------------------------------------------------------------------------


def test_doctor_says_that_they_are_on_this_machine_only(tmp_path: Path) -> None:
    root = _with_history(seed(tmp_path / "k", {}))
    _settle(root, f"She lives at {STREET}.")
    with opened(root) as store:
        row = doctor.check_attribution_files(load_config(root), store)
    assert row.status == "warn"
    folder = root / "excluded" / "sensitivity"
    assert f"1 file(s) of values taken off a page are in {folder}, on this machine" in row.detail
    assert "Maple" not in row.detail

    _git(root, "add", "-f", CARDS)
    _git(root, "commit", "-qm", "by hand")
    with opened(root) as store:
        row = doctor.check_attribution_files(load_config(root), store)
    assert f"earlier commits hold 1 file(s) of values taken off a page, under {folder}" in (
        row.detail
    )
    assert "git already tracks 1 of those" in row.detail


def test_a_place_for_one_page_type_is_not_one_for_the_rule(tmp_path: Path) -> None:
    route = {"page_type": "person", "fields": ["emails"], "to": ["excluded"]}
    root = _with_history(seed(tmp_path / "k", {"storage": {"routes": [route]}}))
    _settle(root, f"She lives at {STREET}.")
    with opened(root) as store:
        row = doctor.check_attribution_files(load_config(root), store)
    assert "no setting names a place for the rule that withheld them" in row.detail
    git_backend.commit_repo(root, "x")
    assert not {p for p in _excluded(root) if p.startswith(CARDS)}


# -- the key and the settings file -----------------------------------------------------------


def test_clears_hold_when_the_key_has_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger was written with the key in ``wiki/``, where an earlier version kept it."""
    root = seed(tmp_path / "k", {})
    allow(root, GENERAL_EMAIL)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch)
    before = ledger_rows(root)
    assert len(before) == 1
    (root / "excluded" / "_attribution").rename(root / "wiki" / "_attribution")

    two_notes(root)
    again = two_page_model()
    assert compile_store(root, again, monkeypatch) == 0
    assert again.asked == [] and ledger_rows(root) == before
    assert GENERAL_EMAIL in text_of(root, "aaaa0002-larkspur-press.md")
    assert (root / "excluded" / "_attribution" / "_key").is_file()
    assert not (root / "wiki" / "_attribution").exists()


@TRANSPORTS
@pytest.mark.parametrize("broken", ["key", "settings"])
def test_a_run_that_stops_writes_nothing_of_a_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, broken: str
) -> None:
    root = seed(tmp_path / "k", {})
    two_notes(root)
    if broken == "key":
        key = root / "excluded" / "_attribution" / "_key"
        key.parent.mkdir(parents=True)
        key.write_text("not a key\n")
    else:
        (root / "athenaeum.yaml").write_text("storage: [\n")
    before = _bytes(root)
    model = two_page_model()
    assert compile_store(root, model, monkeypatch, batch=batch) == 1
    after = _bytes(root)
    after.pop("excluded/.gitignore", None)  # what the attribution files put there
    for part in ("wiki/", "raw/", "excluded/"):
        assert {k: v for k, v in after.items() if k.startswith(part)} == {
            k: v for k, v in before.items() if k.startswith(part)
        }
    assert model.asked == []


def test_settings_that_break_while_a_store_is_open_stop_every_write(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", {})
    config = load_config(root)
    with opened(root) as store:
        context = build_attribution_context(store, config)
        (root / "athenaeum.yaml").write_text("storage: [\n")
        before = _bytes(root)
        with deciding(None, config, None), pytest.raises(storage.StorageConfigError):
            settle_text(
                f"She lives at {STREET}.", page=PERSON_UID, page_type="person",
                page_name="Ada Quill", source_ref="s", context=context,
            )  # fmt: skip
        assert _bytes(root) == before


def test_a_writer_of_the_store_needs_no_new_grant(tmp_path: Path) -> None:
    """A policy that grants the default location says nothing about ``excluded``."""
    rights = ["read", "write", "compile", "approve"]
    policy = {
        "version": 2,
        "operator": "person:ada",
        "stores": {"main": {"location": "wiki-markdown-embedded"}},
        "grants": [{"to": "owner", "rights": rights, "on": "main"}],
    }
    root = seed(tmp_path / "k", {"access": policy})
    text = f"She lives at {STREET}."
    with storage.acting_as(access.context.cli()), access.authorizing():
        config = load_config(root)
        store = storage.open_facade(config, root)
        try:
            with deciding(None, config, None):
                page = settle_text(
                    text, page=PERSON_UID, page_type="person", page_name="Ada Quill",
                    source_ref="s", context=build_attribution_context(store, config),
                ).text  # fmt: skip
        finally:
            storage.close_facade(store)
    assert STREET not in page and len(files_holding(root, STREET)) == 1


@pytest.mark.parametrize("own", [False, True], ids=["chosen", "the-users-own"])
def test_a_location_in_use_keeps_its_own_rights(tmp_path: Path, own: bool) -> None:
    config = {} if own else {"storage": {"mapping": {"pii": "excluded"}}}
    root = seed(tmp_path / "k", config)
    _settle(root, f"She lives at {STREET}.")
    (held,) = files_holding(root, STREET)
    if own:
        held = _card(root, "contact-details", "notes.md")
    policy = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    policy["access"] = {
        "version": 2,
        "operator": "person:ada",
        "stores": {"main": {"location": "wiki-markdown-embedded"}},
        "grants": [{"to": "owner", "rights": ["read", "write"], "on": "main"}],
    }
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(policy), encoding="utf-8")
    with storage.acting_as(access.context.cli()), access.authorizing():
        store = storage.open_facade(load_config(root), root)
        try:
            with pytest.raises(storage.AccessDenied):
                storage.read_file(root / held)
        finally:
            storage.close_facade(store)


def test_doctor_warns_when_git_skips_values_in_the_chosen_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#4507: an owner's own line keeps withheld values out of commits."""
    root = _with_history(seed(tmp_path / "k", {"privacy": {"rules": [PLACES]}}))
    _card(root, "places")
    _card(root, "contact-details")  # held by athenaeum itself: not what this is about
    assert compile_store(root, two_page_model(), monkeypatch) == 0
    with opened(root) as store:
        assert "git ignores" not in doctor.check_attribution_files(load_config(root), store).detail
        ignore = root / "excluded" / ".gitignore"
        ignore.write_text(ignore.read_text() + "/sensitivity/places/\n/sensitivity/mine/\n")
        (root / "excluded" / "sensitivity" / "places" / f"{'b' * 32}.md").write_text("y\n")
        row = doctor.check_attribution_files(load_config(root), store)
    assert row.status == "warn"
    assert "git ignores 1 private file(s)" in row.detail
    assert str(ignore.resolve()) in row.detail


def test_doctor_warns_when_windows_line_endings_keep_a_chosen_card_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#4507: lines saved with CRLF count as the owner's, and stay."""
    root = _with_history(seed(tmp_path / "k", {}))
    _settle(root, f"She lives at {STREET}.")
    ignore = root / "excluded" / ".gitignore"
    ignore.write_bytes(ignore.read_bytes().replace(b"\n", b"\r\n"))
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(PII_THERE))
    assert compile_store(root, two_page_model(), monkeypatch) == 0
    before = ignore.read_bytes()
    assert b"contact-details" in before
    with opened(root) as store:
        row = doctor.check_attribution_files(load_config(root), store)
    assert row.status == "warn" and "git ignores" in row.detail
    assert ignore.read_bytes() == before


def test_a_hold_says_how_to_rename_a_page() -> None:
    held = [Held("contact-details", "phone", 1)]
    assert "entity rename --uid abc123 " in describe("abc123", held)
    assert "entity rename" not in describe("name:Pine", held)


@TRANSPORTS
def test_a_run_that_cannot_read_the_allowlist_withholds_and_revokes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    listed, other = "desk@moss.example.com", "hello@moss.example.com"
    # git cannot commit a file it cannot read, whatever the file is
    root = seed(tmp_path / "k", {"storage": {"history": "none"}})
    allowlist = root / "wiki" / "_pii-allowlist.yml"
    allowlist.write_text(f"- value: {listed}\n  reason: the desk\n", encoding="utf-8")
    note(root, 0, page("bbbb0001", "company", "Moss", f"Write {listed}."))
    compile_store(root, Model({}), monkeypatch, batch=batch)
    ledger = root / "wiki" / "_privacy_clears.jsonl"
    before = ledger.read_bytes()
    allowlist.chmod(0)
    try:
        note(root, 1, page("cccc0001", "company", "Reed", f"Write {listed} or {other}."))
        assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    finally:
        allowlist.chmod(0o644)

    (made,) = (root / "wiki").glob("cccc0001*.md")
    text = made.read_text(encoding="utf-8")
    assert listed not in text and other not in text
    assert b"revoked" not in ledger.read_bytes()[len(before) :]


@TRANSPORTS
@pytest.mark.parametrize(
    "field",
    ["description: Reach {value}", "links_to: ['Reach {value}']"],
    ids=["text", "list"],
)
@pytest.mark.parametrize("entry", ["value", "pattern"])
def test_a_listed_value_stays_in_a_field_with_other_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, entry: str, batch: bool
) -> None:
    listed = "desk@moss.example.com"
    root = seed(tmp_path / "k", {})
    written = listed if entry == "value" else r"'desk@moss\.example\.com'"
    (root / "wiki" / "_pii-allowlist.yml").write_text(
        f"- {entry}: {written}\n  reason: the desk\n", encoding="utf-8"
    )
    line = field.format(value=listed)
    note(
        root,
        0,
        f"---\nuid: cccc0077\ntype: company\nname: Fern Co\n{line}\n---\n\n"
        f"# Fern Co\n\nReach {listed}\n",
    )

    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0

    (made,) = (root / "wiki").glob("cccc0077*.md")
    assert made.read_text(encoding="utf-8").count(listed) == 2
    assert "[sensitive:" not in made.read_text(encoding="utf-8")


@TRANSPORTS
def test_a_field_with_a_value_that_is_not_listed_leaves_as_a_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    listed, other = "desk@moss.example.com", "other@moss.example.com"
    root = seed(tmp_path / "k", {})
    (root / "wiki" / "_pii-allowlist.yml").write_text(
        f"- value: {listed}\n  reason: the desk\n", encoding="utf-8"
    )
    note(
        root,
        0,
        f"---\nuid: cccc0077\ntype: company\nname: Fern Co\n"
        f"description: Reach {listed} or {other}\n---\n\n# Fern Co\n\nReach {listed}\n",
    )

    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0

    (made,) = (root / "wiki").glob("cccc0077*.md")
    head, body = made.read_text(encoding="utf-8").split("# Fern Co")
    assert listed not in head and other not in head and "[sensitive:" in head
    assert f"Reach {listed}" in body


@pytest.mark.parametrize("how", ["folder", "broken link"])
def test_no_file_in_place_of_the_allowlist_is_said(tmp_path: Path, how: str) -> None:
    root = seed(tmp_path / "k", {})
    at = root / "wiki" / "_pii-allowlist.yml"
    at.mkdir() if how == "folder" else at.symlink_to(root / "nowhere")
    with opened(root) as store:
        checked = doctor.check_allowlist(store)
    assert checked.status == "warn"


@pytest.mark.parametrize("mode", [0, 0o400], ids=["000", "400"])
def test_a_run_over_a_wiki_it_cannot_read_says_so_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: int
) -> None:
    root = seed(tmp_path / "k", {})
    (root / "wiki").chmod(mode)
    try:
        assert cli.main(["run", "--path", str(root)]) == 1
    finally:
        (root / "wiki").chmod(0o755)
    said = capsys.readouterr().err
    assert "a file or folder athenaeum needs cannot be read" in said and "Traceback" not in said
