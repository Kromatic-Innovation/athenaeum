# SPDX-License-Identifier: Apache-2.0
"""Whole pages that a privacy rule keeps in a private store (athenaeum#4486).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import cli, storage, storage_move
from athenaeum.intake_destination import destination_for_new_entity, vault_page_exists
from athenaeum.librarian import reindex
from athenaeum.models import WikiEntity
from athenaeum.recall_service import entity_read
from athenaeum.search import FTS5Backend, query_fts5_index
from athenaeum.storage import UndoError, content_reader_for
from athenaeum.storage.loading import load_config
from athenaeum.storage_move import move_ruled_pages, plan_ruled_pages
from athenaeum.store_links import admit_page_write
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    PERSON_PAGE,
    PERSON_UID,
    VAULT_ADAPTER,
    Model,
    compile_store,
    note,
    opened,
    page,
    seed,
)
from tests.store_support import wiki_index

MARKER = "zzquince"
SECRET = f"She keeps the {MARKER} orchard key under the third blue stone."
#: Frontmatter is text of the page too.
EXTRA = f"aliases:\n- Q. {MARKER}\ndescription: She minds the {MARKER} trees.\n"
LABEL_RULE = {"name": "own", "select": {"label": "personal"}, "to": {"store": "vault"}}
TYPE_RULE = {"name": "staff", "select": {"page_type": "staff-file"}, "to": {"store": "vault"}}
MOVED = "vault/whole-pages"


def config(*rules: dict[str, Any], labels: Any = None, **over: Any) -> dict[str, Any]:
    privacy: dict[str, Any] = {"rules": list(rules)}
    if labels is not None:
        privacy["labels"] = labels
    return {
        "storage": {"history": "none", "adapters": VAULT_ADAPTER, **over},
        "privacy": privacy,
        "search_backend": "fts5",
    }


def labelled(label: str = "personal", body: str = SECRET, key: str = "access") -> str:
    text = page(PERSON_UID, "person", "Ada Quill", body)
    if MARKER in body:
        text = text.replace("name: Ada Quill\n", f"name: Ada Quill\n{EXTRA}")
    return text.replace("type: person\n", f"type: person\n{key}: {label}\n")


@pytest.fixture()
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(path))
    return path


@pytest.fixture()
def root(tmp_path: Path, cache: Path) -> Path:
    return seed(
        tmp_path / "k",
        config(LABEL_RULE),
        pages={
            PERSON_PAGE: labelled(),
            COMPANY_PAGE: page(COMPANY_UID, "company", "Larkspur Press"),
        },
    )


def move(root: Path, **options: Any) -> Any:
    with opened(root) as store:
        return move_ruled_pages(load_config(root), store, **options)


def holding(folder: Path, value: str = MARKER) -> set[str]:
    """The files under *folder* with *value* in their bytes, git objects left out."""
    return {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() and ".git" not in path.parts and value.encode() in path.read_bytes()
    }


def records(cache: Path) -> list[Path]:
    """The reports and the open records, without the lists of what is in a private store."""
    found = (cache / "storage_moves").iterdir()
    lists = ("places-", "held-locations-", "routed-pages-", "pages-with-pointers-")
    return [path for path in found if not path.name.startswith(lists)]


def git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root, check=True, capture_output=True, text=True,
    )  # fmt: skip
    return done.stdout


def read(root: Path, uid: str, **options: Any) -> dict[str, Any]:
    options.setdefault("page_class", "person")
    with opened(root) as store:
        return json.loads(entity_read(store, uid, config=load_config(root), **options))


# -- the move -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "text"),
    [
        (LABEL_RULE, labelled()),
        (LABEL_RULE, labelled("Personal")),
        (TYPE_RULE, page(PERSON_UID, "staff-file", "Ada Quill", SECRET)),
    ],
    ids=["label", "label-other-case", "type"],
)
def test_a_selected_page_is_moved_whole_and_leaves_nothing(
    root: Path, cache: Path, rule: dict[str, Any], text: str
) -> None:
    settings = root / "athenaeum.yaml"
    settings.write_text(yaml.safe_dump(config()), encoding="utf-8")
    (root / "wiki" / PERSON_PAGE).write_text(text, encoding="utf-8")
    for folder in ("_type_rejected", "_store_link_rejected", "_field_constraint_rejected"):
        (root / "wiki" / folder).mkdir()
        (root / "wiki" / folder / PERSON_PAGE).write_text(text, encoding="utf-8")
    refused = root / "wiki" / "_type_rejected" / PERSON_PAGE
    refused.write_text(text.replace("third", "fifth"), encoding="utf-8")
    with opened(root) as store:
        store.pages.put(PERSON_PAGE, text.replace("third", "fourth").encode())
        store.pages.put(PERSON_PAGE, text.encode())  # each files an undo copy
        reindex(store, config=load_config(root))
        read(root, PERSON_UID, cache_dir=cache)  # fills the list of pages by uid
        assert query_fts5_index(MARKER, cache)
        assert holding(cache)
    settings.write_text(yaml.safe_dump(config(rule)), encoding="utf-8")
    with opened(root) as store:
        report = move_ruled_pages(load_config(root), store)
        assert [(p.uid, p.name, p.target) for p in report.moved] == [
            (PERSON_UID, PERSON_PAGE, "vault")
        ]
        assert not query_fts5_index(MARKER, cache)
        reindex(store, config=load_config(root))
        assert not query_fts5_index(MARKER, cache)
    kept = f"{MOVED}/_type_rejected-{PERSON_PAGE}"
    assert holding(root) == {f"{MOVED}/{PERSON_PAGE}", kept}
    assert "fifth" in (root / kept).read_text(encoding="utf-8")
    assert holding(cache) == set()
    assert (root / MOVED / PERSON_PAGE).read_text(encoding="utf-8") == text
    assert report.unfinished == [] and report.left == []
    assert MARKER in read(root, PERSON_UID, include_excluded=True)["body"]
    shut = read(root, PERSON_UID)
    assert shut["withheld"] is True and MARKER not in json.dumps(shut)


def test_the_label_key_comes_from_the_configuration(root: Path) -> None:
    cfg = config(LABEL_RULE, labels={"key": "shelf"})
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert move(root).moved == []  # its `access:` is no label here
    (root / "wiki" / PERSON_PAGE).write_text(labelled(key="shelf"), encoding="utf-8")
    assert len(move(root).moved) == 1


def test_a_label_rule_comes_before_a_type_rule(root: Path) -> None:
    other = {**VAULT_ADAPTER["vault"], "surface_root": "hr"}
    by_type = {"name": "t", "select": {"page_type": "person"}, "to": {"store": "hr"}}
    cfg = config(by_type, LABEL_RULE, adapters={**VAULT_ADAPTER, "hr": other})
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert [p.target for p in move(root).moved] == ["vault"]


def test_a_second_move_moves_nothing(root: Path) -> None:
    assert len(move(root).moved) == 1
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    again = move(root)
    assert again.silent and again.links == []
    after = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert {p for p in before if before[p] != after.get(p)} <= {
        p for p in before if ".athenaeum" in str(p)
    }


def test_no_rule_reads_and_writes_nothing(root: Path, cache: Path) -> None:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config()), encoding="utf-8")
    with opened(root) as store:
        before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        assert move_ruled_pages(load_config(root), store).silent
        assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


# -- a contact record in the same store -------------------------------------------------


def test_a_page_and_its_contact_record_can_share_a_store(root: Path, cache: Path) -> None:
    fields = ["emails", "phones", "former_emails", "alt_emails"]
    cfg = config(
        LABEL_RULE,
        mapping={"pii": "vault"},
        routes=[{"page_type": "person", "fields": fields, "to": ["vault"]}],
    )
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    record = root / "vault" / PERSON_PAGE
    record.parent.mkdir()
    record.write_text(
        f"---\nuid: {PERSON_UID}\nemails: [ada@home.example.com]\n"
        "do_not_email: true\n---\n\nrecord\n",
        encoding="utf-8",
    )
    kept = record.read_bytes()
    assert len(move(root).moved) == 1
    assert record.read_bytes() == kept
    got = read(root, PERSON_UID, include_excluded=True, page_class="person")
    assert MARKER in got["body"]
    assert got["contact"] == {"emails": ["ada@home.example.com"]}
    assert got["do_not_email"]["marked"] is True
    shut = read(root, PERSON_UID, page_class="person")
    assert shut["withheld"] is True and shut["do_not_email"]["marked"] is True
    assert "ada@home" not in json.dumps(shut) and MARKER not in json.dumps(shut)
    from athenaeum import pii
    from athenaeum.vault_declaration import scan_undeclared_fields

    with opened(root) as store:
        assert pii.iter_contact_records(root / "vault") == [record]
        # The page's own fields are no record's fields, so they need no declaration.
        fields = {found.field for found in scan_undeclared_fields(load_config(root), store)}
        assert fields <= {"do_not_email"}


def test_a_public_page_with_a_contact_record_can_still_be_linked(root: Path) -> None:
    """The record at the top of the store has the uid of a page that is public."""
    record = root / "vault" / COMPANY_PAGE
    record.parent.mkdir()
    record.write_text(f"---\nuid: {COMPANY_UID}\nemails: [a@b.example]\n---\n", encoding="utf-8")
    with opened(root) as store:
        text = page("aaaa0003", "concept", "Presses", f"See [[{COMPANY_UID}]].")
        assert admit_page_write(store, root / "wiki" / "aaaa0003-presses.md", text)


# -- links ------------------------------------------------------------------------------


def test_links_to_a_moved_page_are_listed_and_their_page_can_be_written(root: Path) -> None:
    body = f"Founded by [[Ada Quill]], see [her page]({PERSON_PAGE})."
    linking = page(COMPANY_UID, "company", "Larkspur Press", body).replace(
        "name: Larkspur Press\n", f"name: Larkspur Press\nrelated:\n- uid: {PERSON_UID}\n"
    )
    path = root / "wiki" / COMPANY_PAGE
    path.write_text(linking, encoding="utf-8")
    report = move(root)
    assert {(k.source, k.target_uid, k.kind) for k in report.links} == {
        (COMPANY_PAGE, PERSON_UID, kind) for kind in ("wikilink", "markdown-link", "related-row")
    }
    assert path.read_text(encoding="utf-8") == linking
    with opened(root) as store:
        assert admit_page_write(store, path, linking + "\nOne more line.\n")
        other = root / "wiki" / "aaaa0003-new.md"
        fresh = page("aaaa0003", "concept", "New", "See [[Ada Quill]].")
        assert not admit_page_write(store, other, fresh)  # a new link is still refused
        # ... but not one that came with text of the page that had it (a merge, a split).
        assert admit_page_write(store, other, fresh, text_from=[linking])


# -- a stopped or disturbed move -----------------------------------------------------------


class Killed(BaseException):
    """Stands in for a killed process."""


@pytest.mark.parametrize("at", ["recorded", "step:0", "step:1", "forget", "clean-up"])
def test_a_stopped_move_ends_with_one_copy(
    root: Path, cache: Path, at: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    linking = page(COMPANY_UID, "company", "Larkspur Press", "Founded by [[Ada Quill]].")
    (root / "wiki" / COMPANY_PAGE).write_text(linking, encoding="utf-8")

    def die(*_: Any, **__: Any) -> Any:
        raise Killed

    def on_step(label: str) -> None:
        if label == at:
            raise Killed

    with monkeypatch.context() as patched, pytest.raises(Killed):
        if at == "forget":
            patched.setattr(storage.StorageFacade, "forget_undo", die)
        if at == "clean-up":
            patched.setattr(storage_move._RuledMover, "clean_up", die)
        move(root, on_step=on_step)
    report = move(root)
    assert len(report.moved) + report.finished == 1
    assert report.unfinished == [] and report.left == []
    assert holding(root) == {f"{MOVED}/{PERSON_PAGE}"}
    assert holding(cache) == set()
    kept = [p.name for p in records(cache)]
    assert len(kept) == 1 and kept[0].startswith(storage_move.REPORT_PREFIX)
    assert [link.source for link in report.links] == [COMPANY_PAGE]


def test_a_page_written_during_the_move_goes_as_it_is_now(
    root: Path, cache: Path, caplog: Any
) -> None:
    path = root / "wiki" / PERSON_PAGE

    def on_step(label: str) -> None:
        if label == "step:0" and "later" not in path.read_text(encoding="utf-8"):
            path.write_text(labelled(body=SECRET + " Written later."), encoding="utf-8")

    report = move(root, on_step=on_step)
    assert len(report.moved) == 1 and report.unfinished == []
    assert holding(root) == {f"{MOVED}/{PERSON_PAGE}"}
    assert "Written later." in (root / MOVED / PERSON_PAGE).read_text(encoding="utf-8")
    assert holding(cache) == set()
    assert not any("quill" in each.getMessage().lower() for each in caplog.records)


FLAGGED = "Her mobile is +1 415 555 0134 and her mail is ada.quill@home.example.com."


@pytest.mark.parametrize("at", ["recorded", "step:0", "step:1"])
def test_a_name_another_page_takes_during_the_move_loses_neither(
    root: Path, cache: Path, at: str
) -> None:
    """The page ends in the private store under a free name. It is never written to the wiki
    to save it: a check there may refuse the text."""
    taken = root / MOVED / PERSON_PAGE
    other = page("zzzz9999", "person", "Other Person")
    source = labelled(body=FLAGGED)
    (root / "wiki" / PERSON_PAGE).write_text(source, encoding="utf-8")

    def on_step(label: str) -> None:
        if label == at and (not taken.exists() or taken.read_text(encoding="utf-8") != other):
            taken.parent.mkdir(parents=True, exist_ok=True)
            taken.write_text(other, encoding="utf-8")

    move(root, on_step=on_step)
    report = move(root)  # the page may wait for the next run, in the wiki
    assert report.unfinished == [] and report.left == []
    assert taken.read_text(encoding="utf-8") == other
    second = root / MOVED / PERSON_PAGE.replace(".md", "-2.md")
    assert second.read_text(encoding="utf-8") == source
    assert not (root / "wiki" / PERSON_PAGE).exists()
    assert holding(cache, "555 0134") == set()
    assert "555 0134" in read(root, PERSON_UID, include_excluded=True)["body"]


def test_another_version_that_comes_during_the_move_keeps_both(root: Path) -> None:
    other = labelled(body="Another text.")
    taken = root / MOVED / PERSON_PAGE

    def on_step(label: str) -> None:
        if label == "recorded":
            taken.parent.mkdir(parents=True, exist_ok=True)
            taken.write_text(other, encoding="utf-8")

    report = move(root, on_step=on_step)
    assert report.moved == [] and len(report.left) == 1
    assert taken.read_text(encoding="utf-8") == other
    assert (root / "wiki" / PERSON_PAGE).read_text(encoding="utf-8") == labelled()


def test_a_page_edited_after_it_arrived_is_not_taken_for_another(root: Path, cache: Path) -> None:
    def die(*_: Any, **__: Any) -> Any:
        raise Killed

    with pytest.MonkeyPatch.context() as patched, pytest.raises(Killed):
        patched.setattr(storage_move._RuledMover, "clean_up", die)
        move(root)
    there = root / MOVED / PERSON_PAGE
    there.write_text(labelled(body="Edited there."), encoding="utf-8")
    assert move(root).finished == 1
    assert "Edited there." in there.read_text(encoding="utf-8")
    assert not (root / "wiki" / PERSON_PAGE).exists() and holding(cache) == set()


def test_an_open_move_waits_for_a_store_that_is_not_there(root: Path) -> None:
    def on_step(label: str) -> None:
        if label == "step:1":
            raise Killed

    away = root.parent / "disk"
    away.mkdir()
    cfg = config(LABEL_RULE, adapters={
        "vault": {**VAULT_ADAPTER["vault"], "surface_root": str(away)}
    })  # fmt: skip
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    with pytest.raises(Killed):
        move(root, on_step=on_step)
    away.rename(root.parent / "unplugged")
    with storage.acting_as(storage.Caller.system("cli")):
        report = move_ruled_pages(load_config(root), storage.facade_for(root, load_config(root)))
    assert report.finished == 0 and "is not there" in report.unfinished[0]
    assert not away.exists()
    (root.parent / "unplugged").rename(away)
    assert move(root).finished == 1


def test_an_undo_folder_that_cannot_be_read_keeps_the_move_open(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any, **__: Any) -> Any:
        raise UndoError("unreadable")

    with monkeypatch.context() as patched:
        patched.setattr(storage.StorageFacade, "forget_undo", fail)
        report = move(root)
    assert len(report.unfinished) == 1 and MARKER not in report.unfinished[0]
    report = move(root)
    assert report.finished == 1 and holding(cache) == set()


# -- where a page cannot go -------------------------------------------------------------


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"read_only": True}, "read_only"),
        ({"surface_root": "/athenaeum-not-connected/vault"}, "is not there"),
        ({"surface_root": "wiki/vault"}, "inside wiki/"),
    ],
    ids=["read-only", "not-connected", "inside-wiki"],
)
def test_nothing_moves_to_a_store_that_cannot_take_it(
    root: Path, over: dict[str, Any], reason: str
) -> None:
    cfg = config(LABEL_RULE, adapters={"vault": {**VAULT_ADAPTER["vault"], **over}})
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    with storage.acting_as(storage.Caller.system("cli")):
        store = storage.facade_for(root, load_config(root))
        report = move_ruled_pages(load_config(root), store)
    assert report.moved == [] and reason in report.left[0].reason
    assert (root / "wiki" / PERSON_PAGE).read_text(encoding="utf-8") == labelled()


def test_a_copy_that_arrived_by_sync_is_one_move(root: Path) -> None:
    there = root / MOVED / PERSON_PAGE
    there.parent.mkdir(parents=True)
    there.write_text(labelled(), encoding="utf-8")
    assert len(move(root).moved) == 1
    assert holding(root) == {f"{MOVED}/{PERSON_PAGE}"}


def test_two_different_versions_are_reported_and_kept(root: Path) -> None:
    there = root / MOVED / PERSON_PAGE
    there.parent.mkdir(parents=True)
    there.write_text(labelled(body="Another text."), encoding="utf-8")
    report = move(root)
    assert report.moved == [] and "another version" in report.left[0].reason
    assert "Another text." in there.read_text(encoding="utf-8")
    assert (root / "wiki" / PERSON_PAGE).read_text(encoding="utf-8") == labelled()


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (labelled().replace(f"uid: {PERSON_UID}\n", ""), "no uid"),
        (labelled().replace("access: personal", "access: [personal"), "frontmatter"),
    ],
)
def test_a_page_that_cannot_be_judged_is_reported(root: Path, text: str, reason: str) -> None:
    (root / "wiki" / PERSON_PAGE).write_text(text, encoding="utf-8")
    report = move(root)
    assert report.moved == [] and reason in report.left[0].reason
    assert (root / "wiki" / PERSON_PAGE).read_text(encoding="utf-8") == text


@pytest.mark.parametrize("rules", [[LABEL_RULE], []], ids=["rule", "rule-removed"])
def test_who_may_read_the_store_decides_who_reads_the_page(root: Path, rules: Any) -> None:
    """Also after the rule is gone: the page stays where it is, and stays private."""
    move(root)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(*rules)), encoding="utf-8")
    assert move(root).silent
    asked: list[str] = []

    def answer(allowed: bool) -> Any:
        return lambda vault: asked.append(vault) or allowed

    got = read(root, PERSON_UID, include_excluded=True, vault_read_allowed=answer(True))
    assert MARKER in got["body"]
    shut = read(root, PERSON_UID, include_excluded=True, vault_read_allowed=answer(False))
    assert shut["withheld"] is True and MARKER not in json.dumps(shut)
    assert set(asked) == {"vault"}


# -- questions and records -----------------------------------------------------------------


def test_a_question_that_quotes_the_page_goes_with_it(root: Path, cache: Path) -> None:
    quoting = (
        '## [2026-12-01] Entity: "Ada Quill" (from sessions/a.md)\n\n'
        f"- [ ] Which is right?\n\n**Description**: The page says: {SECRET}\n"
    )
    other = (
        '## [2026-12-02] Entity: "Larkspur Press" (from sessions/b.md)\n\n'
        "- [ ] Is it still open?\n\n**Description**: Nothing else.\n"
    )
    queue = root / "wiki" / "_pending_questions.md"
    with opened(root) as store:
        text = f"# Pending Questions\n\n{quoting}\n---\n\n{other}"
        store.queue.put(queue.name, text.encode())
        store.queue.put(queue.name, (text + "\n").encode())  # an undo copy quotes it too
    (root / "wiki" / "_drops.jsonl").write_text(
        json.dumps({"name": "Ada Quill", "text": SECRET}) + "\n", encoding="utf-8"
    )
    report = move(root)
    assert report.questions == 1 and report.quoted_in == ["_drops.jsonl"]
    assert report.counts()["quoted_in"] == 1
    left = queue.read_text(encoding="utf-8")
    assert "Larkspur Press" in left and MARKER not in left
    assert MARKER in (root / MOVED / "_questions.md").read_text(encoding="utf-8")
    assert holding(cache) == set()


# -- new pages and later notes ----------------------------------------------------------------


def entity(name: str, access: str, uid: str = "aaaa0009", kind: str = "person") -> WikiEntity:
    return WikiEntity(
        uid=uid, type=kind, name=name, access=access, created="2026-01-01",
        updated="2026-01-01", body=f"# {name}\n\n{SECRET}\n",
    )  # fmt: skip


def test_a_new_page_with_the_label_starts_in_the_private_store(root: Path) -> None:
    with opened(root) as store:
        cfg = load_config(root)
        private = destination_for_new_entity(entity("Bo Reed", "personal"), cfg, store)
        assert (private.vault, private.root) == ("vault", root / MOVED)
        public = destination_for_new_entity(entity("Bo Reed", "internal"), cfg, store)
        assert (public.vault, public.root) == (None, root / "wiki")


def test_a_note_without_the_label_starts_no_second_page(root: Path) -> None:
    move(root)
    with opened(root) as store:
        cfg = load_config(root)
        reader = content_reader_for(root, cfg)
        dest = destination_for_new_entity(entity("Ada Quill", "internal"), cfg, store)
        assert dest.vault is None and vault_page_exists(dest, "Ada Quill", reader=reader)
        assert not vault_page_exists(dest, "Bo Reed", reader=reader)


def test_the_compile_writes_a_new_page_there_and_keeps_a_later_note(root: Path) -> None:
    from athenaeum.compile_file import _apply_tier3_results
    from athenaeum.models import ProcessingResult, RawFile

    def apply(store: Any, page_of: WikiEntity) -> ProcessingResult:
        path = root / "raw" / "sessions" / "20260201T000000Z-aabbccdd.md"
        path.write_text("source\n", encoding="utf-8")
        cfg = load_config(root)
        reader = content_reader_for(root, cfg)
        raw = RawFile(path, "sessions", "20260201T000000Z", "aabbccdd", "source\n", reader=reader)
        result = ProcessingResult(raw_file=raw)
        _apply_tier3_results(
            result, new_entities=[page_of], pending_updates=[], updated_uids=[], escalations=[],
            store=store, index=wiki_index(root / "wiki", reader=reader), config=cfg, raw=raw,
        )  # fmt: skip
        return result

    with opened(root) as store:
        assert apply(store, entity("Bo Reed", "personal")).retain_raw is False
        assert [p.name for p in (root / MOVED).glob("*.md")] == ["aaaa0009-bo-reed.md"]
        later = apply(store, entity("Bo Reed", "internal", uid="aaaa0010"))
        assert later.retain_raw is True
    assert not list((root / "wiki").glob("*bo-reed*"))


# -- the run -------------------------------------------------------------------------------


@pytest.fixture()
def git_root(root: Path) -> Iterator[Path]:
    cfg = config(LABEL_RULE, history="git")
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "start")
    yield root


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_two_runs_move_once_and_leave_one_copy(
    git_root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, caplog: Any
) -> None:
    caplog.set_level("INFO")
    linking = page(COMPANY_UID, "company", "Larkspur Press", "Founded by [[Ada Quill]].")
    (git_root / "wiki" / COMPANY_PAGE).write_text(linking, encoding="utf-8")
    note(git_root, 0, "Larkspur Press opened a second shop.\n")
    model = Model({}, merge={"# Larkspur Press": "It has a second shop."})
    assert compile_store(git_root, model, monkeypatch, batch=batch) == 0
    moved = git_root / MOVED / PERSON_PAGE
    text = moved.read_text(encoding="utf-8")
    assert "access: personal" in text and SECRET in text
    assert holding(git_root) == {f"{MOVED}/{PERSON_PAGE}"}
    assert "earlier commits still hold them" in caplog.text
    (kept,) = records(cache)
    assert str(kept) in caplog.text
    full = json.loads(kept.read_text(encoding="utf-8"))
    assert [p["name"] for p in full["moved"]] == [PERSON_PAGE] and full["earlier_commits"] is True
    assert [k["source"] for k in full["links"]] == [COMPANY_PAGE]
    assert MARKER not in kept.read_text(encoding="utf-8") and kept.stat().st_mode & 0o77 == 0
    logged = [r.getMessage() for r in caplog.records if r.getMessage().startswith("page move")]
    # The line names the record, whose random suffix can have these letters (athenaeum#4618).
    left = [line.replace(kept.name, "") for line in logged]
    assert left and not any("Ada" in line or "ada" in line for line in left)
    assert PERSON_PAGE in git(git_root, "show", "--stat", "--format=", "HEAD")
    assert "vault/" in git(git_root, "ls-files") and git(git_root, "status", "--porcelain") == ""
    note(git_root, 1, "Larkspur Press closed on Mondays.\n")
    assert compile_store(git_root, model, monkeypatch, batch=batch) == 0
    assert moved.read_text(encoding="utf-8") == text
    assert holding(git_root) == {f"{MOVED}/{PERSON_PAGE}"}


def test_a_run_that_stops_at_its_deadline_moves_too(
    git_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import librarian

    def out_of_time(ctx: Any) -> int:
        ctx.max_runtime = 1
        return ctx.stop_on_deadline("auto-memory")

    monkeypatch.setattr(librarian, "_run_auto_memory_phase", out_of_time)
    assert compile_store(git_root, Model({}), monkeypatch) == librarian.EXIT_GRACEFUL_PARTIAL
    assert holding(git_root) == {f"{MOVED}/{PERSON_PAGE}"}
    assert git(git_root, "status", "--porcelain") == ""


def test_no_page_label_changes(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from athenaeum.models import parse_frontmatter

    texts = {}
    for number, label in enumerate(["open", "internal", "confidential", "personal", "Odd one"]):
        uid = f"bbbb000{number}"
        body = page(uid, "concept", f"Topic {number}", f"Body {number}.")
        texts[uid] = body.replace("type: concept\n", f"type: concept\naccess: {label}\n")
        (root / "wiki" / f"{uid}-topic.md").write_text(texts[uid], encoding="utf-8")
    assert compile_store(root, Model({}), monkeypatch) == 0
    for uid, text in texts.items():
        now = [p for p in root.rglob(f"{uid}-topic.md")]
        assert len(now) == 1
        meta = parse_frontmatter(now[0].read_text(encoding="utf-8"))[0]
        assert meta["access"] == parse_frontmatter(text)[0]["access"]


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_store_without_a_page_rule_compiles_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """The phase is the only new step of a run, so a run without it is the run before."""
    results = []
    for name in ("with", "without"):
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / f"cache-{name}"))
        root = seed(tmp_path / name / "k", config())
        note(root, 0, "Larkspur Press opened a second shop.\n")
        with monkeypatch.context() as patched:
            if name == "without":
                patched.setattr("athenaeum.librarian._run_page_move_phase", lambda ctx: None)
            model = Model({}, merge={"# Larkspur Press": "It has a second shop."})
            assert compile_store(root, model, patched, batch=batch) == 0
        pages = {
            p.name: re.sub(r"\nlast_audited:.*", "", p.read_text(encoding="utf-8"))
            for p in (root / "wiki").glob("*.md")
        }
        results.append(pages)
        assert not (root / MOVED).exists()
    assert results[0] == results[1]


def test_a_dry_run_counts_and_changes_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    from athenaeum.librarian import run

    caplog.set_level("INFO")
    with opened(root) as store:
        assert run(store, dry_run=True) == 0
    assert "would move 1 page(s)" in caplog.text
    assert (root / "wiki" / PERSON_PAGE).is_file() and not (root / MOVED).exists()


# -- the command --------------------------------------------------------------------------------


def test_the_command_shows_first_and_moves_on_apply(git_root: Path, capsys: Any) -> None:
    command = ["storage", "move-private", "--path", str(git_root)]
    assert cli.main(command) == 0
    out = capsys.readouterr().out
    assert "dry run: 1 page(s) would move" in out and PERSON_PAGE in out
    assert (git_root / "wiki" / PERSON_PAGE).is_file()
    assert cli.main([*command, "--apply"]) == 0
    out = capsys.readouterr().out
    assert "moved 1 page(s)" in out and "Earlier commits" in out
    assert holding(git_root) == {f"{MOVED}/{PERSON_PAGE}"}
    assert cli.main([*command, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["pages"] == []


def test_a_store_without_commits_makes_no_claim_about_them(root: Path) -> None:
    assert move(root).earlier_commits is False


def test_the_plan_writes_nothing(root: Path) -> None:
    with opened(root) as store:
        before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
        plan = plan_ruled_pages(load_config(root), store)
        assert [p.name for p in plan.pages] == [PERSON_PAGE]
        assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


# -- what the clean-up must not lose or miss ----------------------------------------------------


def _refused(root: Path, text: str) -> None:
    folder = root / "wiki" / "_type_rejected"
    folder.mkdir(exist_ok=True)
    (folder / PERSON_PAGE).write_text(text, encoding="utf-8")


def test_a_refused_version_never_replaces_an_earlier_one(root: Path) -> None:
    kept = root / MOVED / f"_type_rejected-{PERSON_PAGE}"
    kept.parent.mkdir(parents=True)
    kept.write_text(labelled(body="The first refused text."), encoding="utf-8")
    _refused(root, labelled(body="The second refused text."))
    assert move(root).unfinished == []
    texts = [p.read_text(encoding="utf-8") for p in kept.parent.glob("_type_rejected-*")]
    assert len(texts) == 2
    assert any("first" in t for t in texts) and any("second" in t for t in texts)
    assert not list((root / "wiki" / "_type_rejected").iterdir())


def test_the_same_page_under_another_name_is_not_copied_again(root: Path) -> None:
    there = root / MOVED / "an-older-name.md"
    there.parent.mkdir(parents=True)
    there.write_text(labelled(), encoding="utf-8")
    report = move(root)
    assert [p.file for p in report.moved] == ["an-older-name.md"]
    assert holding(root) == {f"{MOVED}/an-older-name.md"}


@pytest.mark.parametrize("broken", [False, True], ids=["no-commit", "broken-git"])
def test_git_trouble_only_changes_the_report(
    root: Path, cache: Path, capsys: Any, broken: bool
) -> None:
    cfg = config(LABEL_RULE, history="git")
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    git(root, "init", "-q")
    if broken:
        git(root, "add", "-A")
        git(root, "commit", "-qm", "start")
        (root / ".git" / "HEAD").write_text("ref: refs/heads/not-there\n", encoding="utf-8")
    _refused(root, labelled(body=f"{SECRET} Refused."))
    with opened(root) as store:
        reindex(store, config=load_config(root))
    assert cli.main(["storage", "move-private", "--path", str(root), "--apply"]) == 0
    assert "Git could not say" in capsys.readouterr().out
    assert all(name.startswith(MOVED) for name in holding(root))
    assert holding(cache) == set()


def test_text_a_killed_run_left_in_the_undo_folder_goes(root: Path, cache: Path) -> None:
    """A half-written copy, and the copy of a refused version that is gone from its folder."""
    from athenaeum.storage import undo

    _refused(root, labelled(body=f"{SECRET} Refused."))
    real = undo.forget_undo_for

    def die_after_the_refused_one(ref: Any, *args: Any, **options: Any) -> Any:
        if ref is not None and ref.namespace == "quarantine":
            raise Killed
        return real(ref, *args, **options)

    with pytest.MonkeyPatch.context() as patched, pytest.raises(Killed):
        patched.setattr(undo, "forget_undo_for", die_after_the_refused_one)
        move(root)
    header = json.dumps({"ref": None, "path": "x"}).encode()
    half = cache / "undo" / f".001798611499280-c6db7b5a.undo.4242.{'a' * 32}"
    half.write_bytes(header + b"\n" + labelled().encode()[:-20])
    other = cache / "undo" / f".001798611499281-c6db7b5b.undo.4242.{'b' * 32}"
    other.write_bytes(header + b"\n" + page(COMPANY_UID, "company", "Larkspur Press").encode())
    assert holding(cache)
    report = move(root)
    assert report.finished == 1 and holding(cache) == set() and report.left == []
    assert other.exists()  # not a copy of the page


def test_a_search_index_in_another_folder_is_cleaned_too(root: Path, tmp_path: Path) -> None:
    other = tmp_path / "other-cache"
    with opened(root) as store:
        cfg = load_config(root)
        reindex(store, config=cfg)
        reindex(store, cache_dir=other, config=cfg)
        assert query_fts5_index(MARKER, other)
        move_ruled_pages(cfg, store, cache_dir=other)
    assert holding(other) == set() and not query_fts5_index(MARKER, other)
    assert holding(tmp_path / "cache") == set()


@pytest.mark.parametrize(
    ("who", "body", "said"),
    [
        ("Ada Quill", "She resigned Friday.", "she resigned FRIDAY"),
        ("ADA QUILL", "Le café du château était fermé.", "le café du château était fermé"),
        (f"Q. {MARKER}", SECRET, SECRET),
    ],
    ids=["short", "accents", "by-alias"],
)
def test_a_quote_is_found_in_a_question_and_in_a_json_row(
    root: Path, who: str, body: str, said: str
) -> None:
    (root / "wiki" / PERSON_PAGE).write_text(labelled(body=body), encoding="utf-8")
    block = (
        '## [2026-12-01] Entity: "{}" (from sessions/a.md)\n\n- [ ] Which?\n\n'
        "**Description**: {}\n"
    )
    # In a heading her name is enough; elsewhere the question has to quote the page.
    text = "\n---\n\n".join(
        [
            block.format("Larkspur Press", f"{who}: {said}"),
            block.format("Larkspur Press", f"Is {who} still there?"),
            block.format(who, "Which year?"),
        ]
    )
    with opened(root) as store:
        store.queue.put("_pending_questions.md", f"# Pending Questions\n\n{text}".encode())
    row = json.dumps({"text": f"{who}\n{said}"})  # escapes what is not ASCII
    (root / "wiki" / "_drops.jsonl").write_text(row + "\n", encoding="utf-8")
    report = move(root)
    assert report.questions == 2 and report.quoted_in == ["_drops.jsonl"]
    left = (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    assert "still there?" in left and said not in left and "Which year?" not in left


# -- what the report says ------------------------------------------------------------------------


def test_files_a_rule_selects_and_no_move_takes_are_reported(root: Path, tmp_path: Path) -> None:
    wiki = root / "wiki"
    (wiki / "people").mkdir()
    (wiki / "people" / "n.md").write_text(labelled(), encoding="utf-8")
    (wiki / ".hidden.md").write_text(labelled(), encoding="utf-8")
    (tmp_path / "outside.md").write_text(labelled(), encoding="utf-8")
    (wiki / "linked.md").symlink_to(tmp_path / "outside.md")
    left = {page.name: page.reason for page in move(root).left}
    assert set(left) == {"people/n.md", ".hidden.md", "linked.md"}
    assert "folder" in left["people/n.md"] and "dot" in left[".hidden.md"]
    assert "link" in left["linked.md"]


def test_a_rule_that_selects_no_page_is_named(
    root: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    typo = {**LABEL_RULE, "name": "typing-mistake", "select": {"label": "personnal"}}
    cfg = config(LABEL_RULE, typo)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    command = ["storage", "move-private", "--path", str(root)]
    assert cli.main(command) == 0
    out = capsys.readouterr().out
    assert "rule 'typing-mistake' selects no page" in out and "rule 'own' selects" not in out
    # Also once every page of the other rule has moved.
    assert move(root).unused == ["typing-mistake"] == move(root).unused
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert "privacy rule 'typing-mistake' selects no page" in caplog.text


@pytest.mark.parametrize(
    ("select", "text"),
    [
        ({"page_type": "Person"}, labelled()),
        ({"label": "yes"}, labelled("yes")),
        ({"label": "off"}, labelled("[Off]")),
    ],
    ids=["type-case", "yaml-yes", "yaml-off-in-a-list"],
)
def test_a_rule_reads_labels_and_types_as_they_are_written(
    root: Path, select: dict[str, str], text: str
) -> None:
    cfg = config({**LABEL_RULE, "select": select})
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (root / "wiki" / PERSON_PAGE).write_text(text, encoding="utf-8")
    assert [p.name for p in move(root).moved] == [PERSON_PAGE]


def test_a_page_two_rules_send_to_two_stores_is_named(root: Path, capsys: Any) -> None:
    second = {**VAULT_ADAPTER["vault"], "surface_root": "hr"}
    by_type = {"name": "people", "select": {"page_type": "person"}, "to": {"store": "hr"}}
    cfg = config(by_type, LABEL_RULE, adapters={**VAULT_ADAPTER, "hr": second})
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert cli.main(["storage", "move-private", "--path", str(root)]) == 0
    assert "also selected by 'people' for 'hr'; 'own' comes first" in capsys.readouterr().out
    (moved,) = move(root).moved
    assert (moved.rule, moved.target) == ("own", "vault")


# -- links without a page rule, as before (athenaeum#3174) ---------------------------------


STAFF = [{"page_type": "staff-file", "to": ["vault"]}]
RECORD = f"---\nuid: {PERSON_UID}\nname: Ada Quill\nemails: [a@b.example]\n---\n"


@pytest.mark.parametrize("ruled", [False, True], ids=["no-page-rule", "page-rule"])
@pytest.mark.parametrize(
    "text",
    [
        page(PERSON_UID, "staff-file", "Ada Quill"),
        page(PERSON_UID, "Staff-File", "Ada Quill"),
        page(PERSON_UID, "memo", "Ada Quill"),
        page(PERSON_UID, "memo", "Ada Quill").replace("type: memo\n", ""),
        RECORD,
    ],
    ids=["routed", "other-case", "not-routed", "no-type", "record"],
)
def test_a_new_link_to_a_file_in_a_private_store_is_refused(
    root: Path, text: str, ruled: bool
) -> None:
    cfg = config(*([LABEL_RULE] if ruled else []), routes=STAFF)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (root / "wiki" / PERSON_PAGE).unlink()
    (root / "vault").mkdir()
    (root / "vault" / "x.md").write_text(text, encoding="utf-8")
    source = page("aaaa0003", "concept", "N", f"See [[{PERSON_UID}]].")
    path = root / "wiki" / "aaaa0003-n.md"
    with opened(root) as store:
        assert not admit_page_write(store, path, source)
        # With a public page of the same uid the link leads there, once a page rule makes
        # contact records and pages share a store. Without one it is refused as before.
        public = page(PERSON_UID, "person", "Ada Quill")
        (root / "wiki" / PERSON_PAGE).write_text(public, encoding="utf-8")
        assert admit_page_write(store, path, source) is ruled


# -- a contact record's own right to read (athenaeum#4229) ----------------------------------------


@pytest.mark.parametrize("vault", ["vault", "hr"], ids=["one-store", "two-stores"])
def test_what_only_the_record_holds_needs_the_right_to_the_record(root: Path, vault: str) -> None:
    fields = ["emails", "phones", "former_emails", "alt_emails"]
    cfg = config(
        LABEL_RULE,
        adapters={**VAULT_ADAPTER, "hr": {**VAULT_ADAPTER["vault"], "surface_root": "hr"}},
        mapping={"pii": vault},
        routes=[{"page_type": "person", "fields": fields, "to": [vault]}],
    )
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (root / vault).mkdir()
    (root / vault / "record.md").write_text(
        f"---\nuid: {PERSON_UID}\nemails: [ada@home.example.com]\ndo_not_email: true\n---\n",
        encoding="utf-8",
    )
    move(root)
    for included in (True, False):
        # The page may be read when it is asked for; the server resolves no contact record.
        got = read(root, PERSON_UID, include_excluded=included, contacts_pinned_off=True)
        assert (MARKER in json.dumps(got)) is included
        assert got["contact_details_withheld"] is True
        assert got["do_not_email"]["marked"] is False and got["redactions"] == []
        assert "ada@home" not in json.dumps(got)
        # The owner is told of the mark, as for a public page.
        mine = read(root, PERSON_UID, include_excluded=included)
        assert mine["do_not_email"]["marked"] is True
        assert ("ada@home" in json.dumps(mine)) is (included and vault == "vault")
    there = root / MOVED / PERSON_PAGE
    there.write_text(labelled().replace("type: ", "do_not_email: true\ntype: "), encoding="utf-8")
    shut = read(root, PERSON_UID, contacts_pinned_off=True)
    assert shut["do_not_email"]["marked"] is True  # the page itself says so


def test_a_copy_in_another_private_store_is_named_in_the_report(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hr = {**VAULT_ADAPTER["vault"], "surface_root": "hr"}
    second = {"name": "hr", "select": {"label": "hr"}, "to": {"store": "hr"}}
    cfg = config(LABEL_RULE, second, adapters={**VAULT_ADAPTER, "hr": hr})
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (root / "hr" / "whole-pages").mkdir(parents=True)
    copy = root / "hr" / "whole-pages" / PERSON_PAGE
    copy.write_text(labelled("hr", body="Another version."), encoding="utf-8")
    assert cli.main(["storage", "move-private", "--path", str(root), "--apply"]) == 0
    assert "a page with its uid is in 'hr' too; it stays there" in capsys.readouterr().out
    assert copy.is_file() and (root / MOVED / PERSON_PAGE).is_file()


def test_the_record_of_the_settings_is_no_page_of_the_rules(root: Path, cache: Path) -> None:
    """``wiki/_store/settings-seen`` (athenaeum#4552) stays where it is."""
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(TYPE_RULE, LABEL_RULE)), "utf-8")
    record = root / "wiki" / "_store" / "settings-seen"
    with opened(root) as store:
        store.pages.put("aaaa0008-reed.md", b"---\nuid: aaaa0008\nname: Reed\n---\n\nMats.\n")
    said = record.read_bytes()
    with opened(root) as store:
        plan = plan_ruled_pages(load_config(root), store)
    assert "settings-seen" not in str(plan)
    assert move(root).moved
    assert record.read_bytes() == said
    assert not [p for p in (root / "vault").rglob("*") if "settings-seen" in p.name]
    assert move(root).moved == []
    with opened(root) as store:
        FTS5Backend().build_index(store, cache, config=load_config(root))
    assert not [n for n in FTS5Backend().list_surface(cache, "wiki") if "settings-seen" in n]


def test_a_new_rule_makes_one_index_build_read_every_page(root: Path, cache: Path) -> None:
    """A page a rule selects leaves the index at the next build, and the builds after that are
    as short as before (athenaeum#4552)."""
    from athenaeum import search

    (root / "wiki" / "plans.md").write_text(
        "---\nuid: aaaa0007\nname: Plans\ntype: staff-file\n---\n\nPlans.\n", "utf-8"
    )

    def build() -> tuple[bool, set[str]]:
        """Whether this build had to read every page, and what is in the index after it."""
        settings = load_config(root)
        before = search._load_manifest(cache / search._FTS5_MANIFEST)
        full = search._exclusions_changed(before, settings)
        with opened(root) as store:
            FTS5Backend().build_index(store, cache, config=settings)
        return full, set(FTS5Backend().list_surface(cache, "wiki"))

    assert "plans.md" in build()[1]
    assert build()[0] is False

    rules = config(LABEL_RULE, TYPE_RULE)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(rules), "utf-8")
    full, pages = build()
    assert full and "plans.md" not in pages
    assert build() == (False, pages) and build() == (False, pages)
