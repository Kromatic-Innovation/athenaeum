# SPDX-License-Identifier: Apache-2.0
"""No step starts a public copy of a page a privacy rule keeps private (athenaeum#4486).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import cli, storage
from athenaeum.batch import BatchCollectResult, _updates_page_that_moved, collect_pending_batches
from athenaeum.models import TokenUsage, WikiEntity
from athenaeum.storage.loading import load_config
from athenaeum.storage_move import move_ruled_pages
from athenaeum.store_links import admit_page_write
from tests import test_page_rules as rules
from tests.privacy_support import (
    COMPANY_PAGE,
    PERSON_PAGE,
    PERSON_UID,
    VAULT_ADAPTER,
    Model,
    compile_store,
    note,
    opened,
    page,
)
from tests.store_support import wiki_index
from tests.test_batch_mode import _open_stores  # noqa: F401 - its stores end with the test
from tests.test_page_rules import LABEL_RULE, MOVED, config, git, holding, labelled, move

cache, root, git_root = rules.cache, rules.root, rules.git_root

LATER = "zzlaternote"


class Counting(Model):
    """The scripted model, and how often it was asked."""

    questions = 0

    def respond(self, params: dict[str, Any]) -> str:
        self.questions += 1
        return super().respond(params)


def _raws(root: Path) -> list[Path]:
    return sorted((root / "raw" / "sessions").glob("*.md"))


def _only_private_or_raw(root: Path, value: str) -> None:
    """*value* is in no file but a note and the private store, and in no commit of the wiki."""
    assert {name.split("/")[0] for name in holding(root, value)} <= {"raw", "vault"}
    assert git(root, "log", "--all", "--format=%h", "-S", value, "--", "wiki") == ""


# -- structured notes ----------------------------------------------------------------------


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize(
    "text",
    [
        labelled(body=f"Changed: {LATER}."),
        labelled("internal", body=f"Changed: {LATER}."),
        page(PERSON_UID, "person", "Ada Quill", LATER).replace("name: Ada Quill\n", ""),
        page(PERSON_UID, "person", "Ada Quill", f"Do not email ada@home.example.com {LATER}."),
    ],
    ids=["label", "other-label", "no-name", "do-not-email"],
)
def test_a_structured_note_for_a_moved_page_stays_raw(
    git_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, text: str, batch: bool
) -> None:
    assert compile_store(git_root, Model({}), monkeypatch) == 0
    before = (git_root / MOVED / PERSON_PAGE).read_bytes()
    note(git_root, 0, text)
    caplog.clear()
    caplog.set_level("INFO")
    model = Counting({})
    for _ in range(2):
        compile_store(git_root, model, monkeypatch, batch=batch)
    assert len(_raws(git_root)) == 1 and LATER in _raws(git_root)[0].read_text(encoding="utf-8")
    assert (git_root / MOVED / PERSON_PAGE).read_bytes() == before
    assert not (git_root / "wiki" / PERSON_PAGE).exists()
    _only_private_or_raw(git_root, LATER)
    assert model.questions == 0
    assert "is kept: the page is in a private store" in caplog.text
    assert not any("Quill" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("by", ["label", "type"])
def test_a_new_selected_note_goes_straight_to_the_private_store(
    git_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, by: str, batch: bool
) -> None:
    select = {"label": "personal"} if by == "label" else {"page_type": "person"}
    cfg = config({**LABEL_RULE, "select": select}, history="git")
    (git_root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    label = "personal" if by == "label" else "internal"
    text = page("cccc0001", "person", "Neo Newcomer", LATER).replace(
        "type: person\n", f"type: person\naccess: {label}\nshoe_size: 42\n"
    )
    note(git_root, 0, text)
    caplog.set_level("INFO")
    assert cli.main(["run", "--dry-run", "--path", str(git_root)]) == 0
    assert "T0 passthrough: a page in a private store" in caplog.text
    assert not (git_root / MOVED).exists() and len(_raws(git_root)) == 1
    assert compile_store(git_root, Model({}), monkeypatch, batch=batch) == 0
    made = git_root / MOVED / "cccc0001-neo-newcomer.md"
    assert LATER in made.read_text(encoding="utf-8") and "shoe_size: 42" in made.read_text()
    assert _raws(git_root) == []
    _only_private_or_raw(git_root, LATER)
    assert not any("Newcomer" in r.getMessage() for r in caplog.records)
    assert not any("newcomer" in p.read_text().lower() for p in (git_root / "wiki").glob("_*"))


def test_a_new_note_waits_while_its_store_takes_no_page(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shut = {"vault": {**VAULT_ADAPTER["vault"], "read_only": True}}
    cfg = config(LABEL_RULE, adapters=shut)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    text = labelled(body=LATER).replace(PERSON_UID, "cccc0001")
    note(root, 0, text)
    model = Counting({})
    compile_store(root, model, monkeypatch)
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    assert model.questions == 0


def test_a_note_no_rule_selects_starts_a_public_page_as_before(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    move(root)
    note(root, 0, page("cccc0002", "person", "Pat Public", LATER))
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert (root / "wiki" / "cccc0002-pat-public.md").is_file() and _raws(root) == []


# -- the one question before a page is started, and the other writers -----------------------------


def test_the_shared_check_refuses_a_public_copy_and_parks_nothing(root: Path) -> None:
    text = labelled("internal", body=LATER)
    wiki = root / "wiki"
    with opened(root) as store:
        assert admit_page_write(store, wiki / PERSON_PAGE, text)  # there, so an update
    move(root)
    with opened(root) as store:
        assert not admit_page_write(store, wiki / PERSON_PAGE, text)
        assert not admit_page_write(store, wiki / "n.md", labelled().replace(PERSON_UID, "c1"))
        assert admit_page_write(store, wiki / "n.md", page("c2", "concept", "Nothing private"))
        assert admit_page_write(store, wiki / "s.md", "---\nname: No uid\naccess: personal\n---\n")
    assert holding(root, LATER) == set()


def test_the_owner_page_is_made_in_the_private_store_and_not_made_twice(
    root: Path, capsys: Any
) -> None:
    """`owner set` labels the page "personal"."""
    command = ["owner", "set", "--name", "Olive Owner", "--path", str(root)]
    assert cli.main([*command, "--alias", "Olive Ann Owner"]) == 0
    (made,) = (root / MOVED).glob("*olive-owner.md")
    before = made.read_bytes()
    assert cli.main([*command, "--alias", "Olive B. Owner"]) == 0
    assert "add it to the page yourself" in capsys.readouterr().err
    assert made.read_bytes() == before
    assert not list((root / "wiki").glob("*olive*"))
    assert "Olive B. Owner" in (root / "athenaeum.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("uid", [PERSON_UID, "cccc0003"], ids=["moved-page", "new-labelled"])
def test_a_merge_answer_starts_no_public_copy(root: Path, uid: str) -> None:
    from athenaeum.merge_resolution import _private_page_refusal
    from athenaeum.pending_merges import PendingMerge

    move(root)
    text = labelled("internal" if uid == PERSON_UID else "personal", body=LATER)
    merge = PendingMerge.__new__(PendingMerge)
    object.__setattr__(merge, "draft_merged_body", text.replace(PERSON_UID, uid))
    with opened(root) as store:
        refusal = _private_page_refusal(store, merge, None)
        assert refusal is not None and refusal["error_code"] == "private_page"
        assert LATER not in json.dumps(refusal)
        object.__setattr__(merge, "draft_merged_body", page("cccc0004", "concept", "Open"))
        assert _private_page_refusal(store, merge, None) is None


@pytest.mark.parametrize("known", [True, False], ids=["moved-page", "private-type"])
def test_a_correction_starts_no_public_page(root: Path, content_reader: Any, known: bool) -> None:
    """One that names its page by a handle makes the page when no page has the handle."""
    from athenaeum.corrections import process_correction_record
    from tests.test_corrections import _envelope, _fields_config

    rule = LABEL_RULE if known else {**LABEL_RULE, "select": {"page_type": "company"}}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(rule)), encoding="utf-8")
    company = root / "wiki" / COMPANY_PAGE
    if known:
        text = company.read_text(encoding="utf-8")
        text = text.replace("type: company\n", "type: company\naccess: personal\n")
        company.write_text(text.replace("name:", "domains: [Acme.example]\nname:"), "utf-8")
    else:
        company.unlink()
    move(root)
    assert not company.exists()
    record = {
        "record": "correction",
        "target": {"type": "company", "handle": {"domains": "acme.example"}},
        "op": "set",
        "field": "industry",
        "value": "Software",
        "source": "api:example",
        "observed_at": "2026-08-06T00:00:00Z",
    }
    fields = _fields_config(industry={"shape": "scalar", "writers": ["feed"]})
    with opened(root) as store:
        result = process_correction_record(
            record, _envelope(submitter="feed"), store=store, registry_entities={},
            index=wiki_index(root / "wiki", reader=content_reader),
            config={**load_config(root), **fields},
        )  # fmt: skip
    assert result.disposition == "raised-tier" and "private store" in result.reason
    assert not [p for p in (root / "wiki").glob("*.md") if "acme" in p.name.lower()]


def test_a_new_page_of_a_private_type_has_its_place(root: Path) -> None:
    cfg = config({**LABEL_RULE, "select": {"page_type": "person"}})
    with opened(root) as store:
        place = storage.place_of_new_page(store, cfg, {"uid": "c9", "type": "person"})
        assert place is not None and place.root == root / MOVED
        assert storage.place_of_new_page(store, cfg, {"uid": "c9", "type": "company"}) is None


def test_the_uids_of_private_pages_follow_the_files(root: Path) -> None:
    move(root)
    with opened(root) as store:
        cfg = load_config(root)
        there = root / MOVED / PERSON_PAGE
        assert storage.private_page_with(store, cfg, PERSON_UID) == there
        there.write_text(labelled().replace(PERSON_UID, "dddd0001"), encoding="utf-8")
        assert storage.private_page_with(store, cfg, PERSON_UID) is None
        assert storage.private_page_with(store, cfg, "dddd0001") == there
        there.unlink()
        assert storage.private_page_with(store, cfg, "dddd0001") is None
        assert storage.private_page_with(store, cfg, "") is None


# -- a batch that was sent before its page moved ---------------------------------------------------


@pytest.mark.parametrize("same_page_twice", [False, True], ids=["batched", "one-by-one"])
def test_a_batch_whose_page_moved_keeps_the_note_and_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any, same_page_twice: bool
) -> None:
    from tests import test_batch_deadline_4159 as late
    from tests import test_batch_mode as mode

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    mode._patch_uids(monkeypatch)
    secret = f"Acme Corp shipped a WidgetZ gadget. {LATER} salary is 12.\n"
    texts = [late._CONTENTS[0], secret, *([secret] if same_page_twice else [])]
    root = mode._seed_root(tmp_path, "m", texts, with_acme=True)
    acme = root / "wiki" / "acme1234-acme-corp.md"
    text = acme.read_text(encoding="utf-8").replace("access: internal", "access: personal")
    acme.write_text(text, encoding="utf-8")
    clock = late._Clock(monkeypatch)
    client = mode._FakeClient(mode._scripted_responder, allow_sync=False)
    clock.slow(monkeypatch, "remove_file", 100.0)
    sent = late._apply(
        root, client, TokenUsage(), content_reader, deadline=time.monotonic() + 50
    )
    waiting = set(sent.in_flight_refs)
    assert waiting
    storage.close_facade(mode._store_over(root))
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(LABEL_RULE)), encoding="utf-8")
    with opened(root) as store:
        cfg = load_config(root)
        assert [p.name for p in move_ruled_pages(cfg, store).moved] == [acme.name]
        moved = (root / MOVED / acme.name).read_bytes()
        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader), store, client,
            mode.FALLBACK_TYPES, mode.FALLBACK_TAGS, mode.FALLBACK_ACCESS,
            usage=TokenUsage(), config=cfg, max_api_calls=100, sleep=lambda s: None,
        )  # fmt: skip
    assert set(out.kept_refs) == waiting and out.failed_refs == [] and out.collected_refs == []
    assert out.reconciliation["page-moved"] == len(waiting)
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    assert not acme.exists() and (root / MOVED / acme.name).read_bytes() == moved
    assert out.retired_handles  # the batch is not asked for again


def test_every_kind_of_update_in_a_waiting_batch_counts() -> None:
    action = {"kind": "update", "name": "Acme", "existing_uid": "acme1234"}
    new = {"kind": "create", "name": "New"}
    moved = {"acme1234"}.__contains__
    assert _updates_page_that_moved({"merges": {"m": {"action": action}}}, moved)
    assert _updates_page_that_moved({"sync_merges": [action]}, moved)
    assert not _updates_page_that_moved({"creates": {"c": new}, "sync_merges": [new]}, moved)
    assert not _updates_page_that_moved({"merges": None, "sync_merges": "x"}, moved)
    assert BatchCollectResult().kept_refs == []


def test_no_private_name_is_noted_for_a_later_comparison(root: Path) -> None:
    from types import SimpleNamespace

    from athenaeum import librarian

    move(root)
    saved: dict[str, Any] = {}
    entities = [
        WikiEntity(uid=PERSON_UID, type="person", name="Ada Quill"),
        WikiEntity(uid="cccc0009", type="person", name="Pat Public"),
    ]
    with opened(root) as store, pytest.MonkeyPatch.context() as patched:
        wiki = SimpleNamespace(store=store, location=None)
        patched.setattr(librarian, "run_wiki", lambda ctx: wiki)
        patched.setattr(librarian, "_save_uncompared", lambda ctx: None)
        ctx: Any = SimpleNamespace(
            config=load_config(root), uncompared_unsaved=saved, names_not_compared=0, now=None
        )
        librarian._record_uncompared(ctx, entities)
    assert set(saved) == {"cccc0009"}


# -- a private store that is not there ----------------------------------------------------------


@pytest.fixture()
def away(root: Path) -> Path:
    """The store of the moved page is on a disk that was taken away. Opening the knowledge
    folder makes an empty folder at its path again."""
    disk = root.parent / "disk"
    disk.mkdir()
    over = {"vault": {**VAULT_ADAPTER["vault"], "surface_root": str(disk)}}
    cfg = config(LABEL_RULE, adapters=over)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert len(move(root).moved) == 1
    disk.rename(root.parent / "unplugged")
    return disk


def test_while_the_store_is_away_a_note_starts_no_public_page(
    root: Path, cache: Path, away: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.intake_destination import destination_for_new_entity, vault_page_exists

    note(root, 0, labelled("internal", body=LATER))
    note(root, 1, page("cccc0005", "person", "Pat Public", "Nothing private."))
    compile_store(root, Counting({}), monkeypatch)
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    assert (root / "wiki" / "cccc0005-pat-public.md").is_file()  # another page is made
    assert not (root / "wiki" / PERSON_PAGE).exists()
    assert not (away / "whole-pages").exists()
    with opened(root) as store:
        cfg = load_config(root)
        reader = store.content_reader()
        for name in ("ada quill", f"Q. {rules.MARKER}"):  # as the model names it, or an alias
            made = WikiEntity(uid="n1", type="person", name=name, access="internal")
            dest = destination_for_new_entity(made, cfg, store)
            assert dest.root == root / "wiki" and vault_page_exists(dest, name, reader=reader)
        with pytest.raises(storage.ReadOnlySurfaceError, match="is not there"):
            private = WikiEntity(uid="n2", type="person", name="Bo Reed", access="personal")
            destination_for_new_entity(private, cfg, store)
    report = move(root)
    assert report.left == [] and report.moved == []
    away.rmdir()
    (root.parent / "unplugged").rename(away)
    with opened(root) as store:
        found = storage.private_page_with(store, load_config(root), PERSON_UID)
        assert found == away / "whole-pages" / PERSON_PAGE
    assert rules.holding(cache) == set()  # what is remembered holds no text of the page


def test_a_new_page_of_the_wiki_waits_while_its_store_is_away(root: Path, away: Path) -> None:
    text = labelled(body=LATER).replace(PERSON_UID, "cccc0006")
    (root / "wiki" / "cccc0006-new.md").write_text(text, encoding="utf-8")
    report = move(root)
    assert report.moved == [] and "is not there" in report.left[0].reason
    assert (root / "wiki" / "cccc0006-new.md").read_text(encoding="utf-8") == text
    (away / "whole-pages").mkdir()  # the owner says that the pages are gone for good
    assert len(move(root).moved) == 1


@pytest.mark.parametrize("named", [True, False], ids=["names-the-page", "about-another"])
def test_a_waiting_question_about_a_page_that_moved_is_asked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any, named: bool
) -> None:
    """The batch asked which pages a note is about, and said that Acme is known already."""
    from tests import test_batch_deadline_4159 as late
    from tests import test_batch_mode as mode

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    mode._patch_uids(monkeypatch)
    said = f"Acme Corp pays {LATER}.\n" if named else f"The WidgetZ gadget is {LATER}.\n"
    root = mode._seed_root(tmp_path, "m", [said], with_acme=True)
    acme = root / "wiki" / "acme1234-acme-corp.md"
    text = acme.read_text(encoding="utf-8").replace("access: internal", "access: personal")
    acme.write_text(text, encoding="utf-8")
    client = mode._FakeClient(mode._scripted_responder, allow_sync=False, never_end=True)
    sent = late._apply(root, client, TokenUsage(), content_reader, deadline=time.monotonic())
    assert len(sent.in_flight_refs) == 1
    storage.close_facade(mode._store_over(root))
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(LABEL_RULE)), encoding="utf-8")
    client.batches._never_end = False
    with opened(root) as store:
        cfg = load_config(root)
        assert len(move_ruled_pages(cfg, store).moved) == 1
        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader), store, client,
            mode.FALLBACK_TYPES, mode.FALLBACK_TAGS, mode.FALLBACK_ACCESS,
            usage=TokenUsage(), config=cfg, max_api_calls=100, sleep=lambda s: None,
        )  # fmt: skip
    if named:
        assert out.kept_refs == sent.in_flight_refs and out.collected_refs == []
        assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    else:
        assert out.kept_refs == [] and _raws(root) == []
