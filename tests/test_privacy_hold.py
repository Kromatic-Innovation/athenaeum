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

from athenaeum import access, doctor, storage
from athenaeum.pii_attribution import build_attribution_context
from athenaeum.privacy_decide import deciding, settle_text
from athenaeum.storage import keep_local, load_config
from athenaeum.storage.backends import git as git_backend
from athenaeum.storage.screen import VAULT_RECORD_DIR
from tests.privacy_support import (
    GENERAL_EMAIL,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    compile_store,
    files_holding,
    ledger_rows,
    opened,
    seed,
    text_of,
    two_notes,
    two_page_model,
)

TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])
STREET = "123 Maple Street, Springfield, IL 62704"
CARDS = "excluded/sensitivity/contact-details"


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
    assert f"wiki/{PERSON_PAGE}" in committed and "wiki/_privacy_clears.jsonl" in committed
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


def test_the_answer_is_for_each_rule(tmp_path: Path) -> None:
    rule = {
        "name": "places",
        "description": "Where somebody lives.",
        "detectors": ["street-address"],
        "to": {"field": "places", "in": "excluded"},
    }
    root = _with_history(seed(tmp_path / "k", {"privacy": {"rules": [rule]}}))
    for name in ("places", "contact-details", "a-rule-since-removed"):
        (root / "excluded" / "sensitivity" / name).mkdir(parents=True)
        (root / "excluded" / "sensitivity" / name / "a.md").write_text("x\n")
    git_backend.commit_repo(root, "x")
    assert {p for p in _committed(root) if p.startswith("excluded/")} == {
        "excluded/sensitivity/places/a.md"
    }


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
    assert f"2 file(s) of values taken off a page are in {folder}, on this machine" in row.detail
    assert "Maple" not in row.detail

    _git(root, "add", "-f", CARDS)
    _git(root, "commit", "-qm", "by hand")
    with opened(root) as store:
        row = doctor.check_attribution_files(load_config(root), store)
    assert f"earlier commits hold 2 file(s) of values taken off a page, under {folder}" in (
        row.detail
    )
    assert "git already tracks 2 of those" in row.detail


# -- the key and the settings file -----------------------------------------------------------


def test_clears_hold_when_the_key_has_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger was written with the key in ``wiki/``, where an earlier version kept it."""
    root = seed(tmp_path / "k", {})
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


def test_a_location_in_use_keeps_its_own_rights(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", {"storage": {"mapping": {"pii": "excluded"}}})
    _settle(root, f"She lives at {STREET}.")
    (held,) = files_holding(root, STREET)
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
