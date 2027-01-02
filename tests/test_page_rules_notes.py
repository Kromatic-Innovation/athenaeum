# SPDX-License-Identifier: Apache-2.0
"""No step starts a public copy of a page a privacy rule keeps private (athenaeum#4486).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import cli, storage
from athenaeum.batch import BatchCollectResult, _updates_page_that_moved, collect_pending_batches
from athenaeum.doctor import check_held_notes
from athenaeum.models import TokenUsage, WikiEntity, parse_frontmatter
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.storage.loading import load_config
from athenaeum.storage_move import move_ruled_pages
from athenaeum.store_links import admit_page_write
from athenaeum.stuck_ledger import start_private_list
from tests import test_page_rules as rules
from tests.privacy_support import (
    COMPANY_PAGE,
    LIVE_AND_BATCH,
    PERSON_PAGE,
    PERSON_UID,
    VAULT_ADAPTER,
    Model,
    compile_store,
    note,
    once_each,
    opened,
    page,
    seed,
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


class Creating(Counting):
    """Reads one new person in every note. A rule keeps a page labelled personal private."""

    def __init__(
        self,
        answers: Any,
        name: str = "Neo Newcomer",
        access: str = "personal",
        also: str | None = None,
    ) -> None:
        super().__init__(answers, merge={"# Larkspur Press": LATER})
        self.name, self.access, self.also = name, access, also

    def respond(self, params: dict[str, Any]) -> str:
        self.questions += 1
        said = params["messages"][0]["content"]
        if "## Entity to create" in said:
            return f"# {self.name}\n\n{LATER}\n"
        if params["model"] == DEFAULT_CLASSIFY_MODEL and "## Person hints" not in said:
            found = {
                "name": self.name, "entity_type": "person", "tags": [], "access": self.access,
                "observations": LATER,
            }  # fmt: skip
            other = {**found, "name": self.also, "entity_type": "concept", "access": "internal"}
            return json.dumps([found, other] if self.also else [found])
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
    written = [p for p in (git_root / "wiki").glob("_*") if p.is_file()]  # _store/ is a folder
    assert not any("newcomer" in p.read_text().lower() for p in written)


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


@pytest.mark.parametrize("rights", [(), ("vault",), ("hr",), ("vault", "hr")], ids=str)
@pytest.mark.parametrize("label", ["internal", "personal", "secret"])
@pytest.mark.parametrize("state", ["there", "away", "damaged", "never"])
def test_a_merge_answer_tells_nobody_without_the_right_that_a_private_page_exists(
    root: Path, cache: Path, state: str, label: str, rights: tuple[str, ...]
) -> None:
    """A merge answer is the one request that starts a page. Its reply is the same for the uid
    of a private page and for one that no page has, whatever the page would be labelled."""
    from athenaeum.merge_resolution import resolve_merge
    from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
    from athenaeum.request_context import RequestContext
    from athenaeum.storage import facade

    vault = VAULT_ADAPTER["vault"]
    other = {"name": "hr", "select": {"label": "secret"}, "to": {"store": "hr"}}
    both = {"vault": vault, "hr": {**vault, "surface_root": "hr"}}
    cfg = config(LABEL_RULE, other, adapters=both)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (root / "hr" / storage.WHOLE_PAGES_DIR).mkdir(parents=True)
    (root / "wiki" / PERSON_PAGE).unlink()
    # The one store of the process, as on a server: each way a folder was opened is asked.
    store = facade.open_store(
        load_config(root), root, vault_read_allowed=lambda caller, name: name in rights
    )
    engine = RequestContext.system("cli")
    if state != "never":
        (root / MOVED).mkdir(parents=True)
        (root / MOVED / PERSON_PAGE).write_text(labelled(), encoding="utf-8")
        with storage.acting_as(engine):
            storage.remember_private_pages(store, load_config(root))
    if state in ("away", "damaged"):
        shutil.rmtree(root / MOVED)
    if state == "damaged":
        (kept,) = (cache / "storage_moves").glob("places-*")
        kept.write_text("{", encoding="utf-8")
    merges = root / "wiki" / "_pending_merges.md"
    remote = RequestContext(principal=("https://idp.example", "bob"), transport="mcp")

    made = root / "wiki" / "merged-page.md"

    def answer(uid: str) -> dict[str, Any]:
        merges.unlink(missing_ok=True)
        made.unlink(missing_ok=True)  # an allowed merge made it; each answer starts a new page
        with storage.acting_as(engine):
            write_pending_merge(
                merges, merge_target_name="Merged Page", sources=[COMPANY_PAGE],
                rationale="same", confidence=0.9, write_kind="create-merged", store=store,
                draft_merged_body=labelled(label, body=LATER).replace(PERSON_UID, uid),
            )  # fmt: skip
            (merge,) = parse_pending_merges(merges)
        with storage.acting_as(remote):
            reply = resolve_merge(merges, merge.id, "approve", store=store)
        assert made.exists() is reply["ok"]
        return reply

    known, unknown = answer(PERSON_UID), answer("cccc0010")
    if len(rights) < 2:
        assert known == unknown
        assert known["ok"] is False and known["error_code"] == "private_store_not_readable"
        said = json.dumps(known)
        assert not any(word in said for word in ("vault", "hr", "Ada"))
        assert holding(root, LATER) <= {"wiki/_pending_merges.md"}
    elif state == "never":
        # No page has either uid, so only the label counts, and for both alike.
        assert known["ok"] is unknown["ok"] is (label == "internal")
    else:  # someone who may read every such store is told why
        assert known["ok"] is False and known["error_code"] == "private_page"


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("away", [False, True], ids=["store-there", "store-away"])
def test_a_waiting_note_is_hidden_once_a_run_found_what_it_is_about(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, away: bool, batch: bool
) -> None:
    """It has no label. Just saved, it is shown to everybody who may use ``recall``."""
    from athenaeum.raw_access import raw_files_shown
    from athenaeum.request_context import RequestContext
    from athenaeum.storage import facade, resolve_indexed_surfaces

    cfg = {**config(LABEL_RULE), "recall": {"extra_intake_roots": ["raw/sessions"]}}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    move(root)
    if away:
        (root / MOVED).rename(root.parent / "gone")
    with opened(root) as at:  # as after a run: this machine has its list
        start_private_list(at)
    note(root, 0, f"Ada Quill said {LATER}.\n")
    (name,) = (f"sessions/{path.name}" for path in (root / "raw" / "sessions").iterdir())
    allowed = [False]
    store = facade.open_store(
        load_config(root), root, vault_read_allowed=lambda caller, vault: allowed[-1]
    )
    remote = RequestContext(principal=("https://idp.example", "bob"), transport="mcp")

    def shown() -> bool:
        surfaces = resolve_indexed_surfaces(root, load_config(root))
        with storage.acting_as(remote):
            ask = raw_files_shown(store, load_config(root), surfaces)
            return ask is None or ask(name)

    assert shown()
    model = Creating({}, name="Ada Quill")
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert (root / "raw" / name).is_file()
    assert not shown()
    allowed.append(True)
    assert shown()
    allowed.append(False)
    ledger = root / "wiki" / "_stuck_files.json"
    if ledger.exists():
        assert name not in ledger.read_text(encoding="utf-8")
    ledger.write_text("{", encoding="utf-8")
    assert not shown()  # what a run found out is kept in the cache of this machine
    ledger.unlink()
    assert not shown()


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
    from athenaeum.intake_destination import destination_for_new_entity

    note(root, 0, labelled("internal", body=LATER))
    note(root, 1, page("cccc0005", "person", "Pat Public", "Nothing private."))
    compile_store(root, Counting({}), monkeypatch)
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    assert (root / "wiki" / "cccc0005-pat-public.md").is_file()  # another page is made
    assert not (root / "wiki" / PERSON_PAGE).exists()
    assert not (away / "whole-pages").exists()
    with opened(root) as store:
        cfg = load_config(root)
        for name in ("ada quill", f"Q. {rules.MARKER}"):  # as the model names it, or an alias
            made = WikiEntity(uid="n1", type="person", name=name, access="internal")
            with pytest.raises(storage.PrivateStoreAway):
                destination_for_new_entity(made, cfg, store)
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


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_free_text_note_that_names_a_page_of_an_away_store_starts_no_page(
    root: Path, away: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note(root, 0, f"Ada Quill {LATER}.\n")
    model = Creating({}, "Ada Quill", access="internal")
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert model.questions and {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    assert not list((root / "wiki").glob("*quill*"))


def _no_pauses(root: Path) -> None:
    """Every run tries a waiting note again."""
    cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    cfg["librarian"] = {"stuck_file_backoff_base_seconds": 0}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")


def _doctor(root: Path) -> str:
    from athenaeum.doctor import check_held_notes

    with opened(root) as store:
        found = check_held_notes(store, load_config(root), root / "wiki")
    return found.detail


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("free_text", [False, True], ids=["structured", "free-text"])
def test_a_note_that_waits_for_a_store_is_taken_when_the_store_is_back(
    root: Path, away: Path, monkeypatch: pytest.MonkeyPatch, free_text: bool, batch: bool
) -> None:
    _no_pauses(root)
    structured = page("cccc0001", "person", "Neo Newcomer", LATER)
    note(root, 0, f"Neo Newcomer {LATER}.\n" if free_text else structured.replace(
        "type: person\n", "type: person\naccess: personal\n"))  # fmt: skip
    model = Creating({}) if free_text else Counting({})
    for _ in range(5):  # more than the tries a note at fault has
        compile_store(root, model, monkeypatch, batch=batch)
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    assert "1 note(s) wait for a private store" in _doctor(root)
    shutil.rmtree(away)
    (root.parent / "unplugged").rename(away)
    compile_store(root, model, monkeypatch, batch=batch)
    assert _raws(root) == [] and len(list((away / "whole-pages").glob("*newcomer.md"))) == 1
    assert _doctor(root) == "no note is held"


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_note_that_waits_adds_nothing_to_a_public_page_meanwhile(
    root: Path, away: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """The note is about a private page, a new public one and one that is there already."""
    _no_pauses(root)
    note(root, 0, f"Larkspur Press: {LATER}.\n")
    model = Creating({}, also="Gadget")
    for _ in range(5):
        compile_store(root, model, monkeypatch, batch=batch)
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    detail = _doctor(root)
    assert "1 note(s) wait for a private store" in detail and "held" not in detail
    shutil.rmtree(away)
    (root.parent / "unplugged").rename(away)
    for _ in range(2):
        compile_store(root, model, monkeypatch, batch=batch)
    public = (root / "wiki" / COMPANY_PAGE).read_text(encoding="utf-8")
    assert public.count(LATER) == 1 and len(list((root / "wiki").glob("*gadget.md"))) == 1
    assert _raws(root) == []


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("public", [False, True], ids=["private-only", "and-a-public-page"])
def test_a_note_that_names_a_private_page_has_a_limit_and_is_added_once(
    root: Path, monkeypatch: pytest.MonkeyPatch, public: bool, batch: bool
) -> None:
    _no_pauses(root)
    move(root)
    note(root, 0, ("Larkspur Press: " if public else "") + f"Ada Quill {LATER}.\n")
    model = Creating({}, "Ada Quill", access="internal")
    asked = []
    for _ in range(5):
        compile_store(root, model, monkeypatch, batch=batch)
        asked.append(model.questions)
    company = (root / "wiki" / COMPANY_PAGE).read_text(encoding="utf-8")
    assert company.count(LATER) == int(public)
    assert len(_raws(root)) == 1 and asked[-1] == asked[0 if public else 2]
    assert "1 note(s) name a page that is in a private store" in _doctor(root)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_doctor_counts_a_note_for_a_page_that_is_private(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    _no_pauses(root)
    move(root)
    note(root, 0, labelled(body=LATER))
    for _ in range(4):
        compile_store(root, Counting({}), monkeypatch, batch=batch)
    found = _doctor(root)
    assert "1 note(s) name a page that is in a private store" in found


def _damage(listed: Path, damage: str) -> None:
    if damage == "no read permission":
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        listed.chmod(0)
    elif damage == "nested without end":
        listed.write_bytes(b"[" * 100_000)
    elif damage == "a folder":
        listed.unlink()
        listed.mkdir()
    elif damage == "a broken link":
        listed.unlink()
        listed.symlink_to(listed.parent / "gone")
    elif damage == "its folder is a file":
        shutil.rmtree(listed.parent)
        listed.parent.write_bytes(b"")
    else:
        listed.write_bytes(damage.encode("latin-1"))


#: Each damage once, live and batch in turn: one reader of the list takes all of them, before
#: anything is sent.
DAMAGE = [
        "{",
        "[]",
        '{"places": {"vault": []}, "moved": {}}',
        '{"places": [], "moved": {}}',
        "\xff",
        "nested without end",
        "no read permission",
        "a folder",
        "a broken link",
        "its folder is a file",
    ]


@once_each(damage=DAMAGE, batch=LIVE_AND_BATCH)
def test_a_damaged_list_makes_the_notes_wait(
    root: Path,
    cache: Path,
    away: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: Any,
    damage: str,
    batch: bool,
) -> None:
    (listed,) = (cache / "storage_moves").glob("places-*.json")
    whole = json.loads(listed.read_bytes())["places"]
    _damage(listed, damage)
    note(root, 0, labelled("internal", body=LATER))
    note(root, 1, f"Ada Quill {LATER}.\n")
    # A flagged uid has a made one, which is looked for in the list too.
    note(root, 2, page(json.dumps("ann@moss.example.com"), "person", "Ada Quill", LATER))
    for _ in range(2):  # the first run must not take the damaged list for an empty one
        assert compile_store(root, Creating({}, "Ada Quill"), monkeypatch, batch=batch) == 0
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    assert "list of pages in private stores is damaged" in caplog.text
    shutil.rmtree(away)
    (root.parent / "unplugged").rename(away)
    move(root)  # no traceback, also where the list cannot be written
    if damage in ("a folder", "its folder is a file"):
        assert "list of pages in private stores cannot be written" in caplog.text
    else:
        assert json.loads(listed.read_bytes())["places"] == whole  # made again


def test_a_damaged_list_stops_nothing_without_a_page_rule(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    move(root)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config()), encoding="utf-8")
    (listed,) = (cache / "storage_moves").glob("places-*.json")
    listed.write_text("{", encoding="utf-8")
    with opened(root) as store:
        cfg, asked = load_config(root), ("2026-01-01T00:00:00Z", "Ada Quill a@example.com")
        assert not storage.may_mean_page_moved_since(store, cfg, *asked)
    assert compile_store(root, Counting({}), monkeypatch) == 0
    assert listed.read_text(encoding="utf-8") == "{"  # kept, for when there is a rule again


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_note_for_a_store_that_takes_no_page_is_written_nowhere_and_counted(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    vault = {**VAULT_ADAPTER["vault"], "read_only": True}
    cfg = config(LABEL_RULE, adapters={"vault": vault}, history="none")
    cfg["librarian"] = {"stuck_file_backoff_base_seconds": 0}
    root = seed(tmp_path / "k", cfg, pages={})
    note(root, 0, f"Neo Newcomer and Glaze Method: {LATER}.\n")
    for _ in range(4):
        compile_store(root, Creating({}, also="Glaze Method"), monkeypatch, batch=batch)
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}
    with opened(root) as store:
        found = check_held_notes(store, load_config(root), root / "wiki")
    assert "1 note(s) wait for a private store" in found.detail
    assert "make the location writable" in str(found.fix)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("label", ["", "access: internal\n"], ids=["no-label", "other-label"])
def test_with_a_label_rule_a_note_that_waits_is_not_committed(
    git_root: Path, monkeypatch: pytest.MonkeyPatch, label: str, batch: bool
) -> None:
    vault = {"vault": {**VAULT_ADAPTER["vault"], "read_only": True}}
    cfg = config(LABEL_RULE, adapters=vault, history="git")
    (git_root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    said = f"---\n{label}topic: x\n---\n\nNeo Newcomer: {LATER}.\n"
    note(git_root, 0, said)
    for _ in range(3):
        compile_store(git_root, Creating({}), monkeypatch, batch=batch)
    if not label:
        assert len(_raws(git_root)) == 1
        assert git(git_root, "log", "--all", "--format=%h", "-S", LATER) == ""
    else:  # it says that it is not of the picked label
        assert git(git_root, "log", "--all", "--format=%h", "-S", LATER, "--", "raw") != ""


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_note_kept_for_a_private_store_is_not_committed(
    git_root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    rule = {"name": "people", "select": {"page_type": "person"}, "to": {"store": "vault"}}
    cfg = config(rule, history="git")
    (git_root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert compile_store(git_root, Counting({}), monkeypatch) == 0
    note(git_root, 0, labelled(body=LATER))
    for _ in range(3):
        compile_store(git_root, Counting({}), monkeypatch, batch=batch)
    assert len(_raws(git_root)) == 1
    assert git(git_root, "log", "--all", "--format=%h", "-S", LATER) == ""


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("before", [False, True], ids=["rule-first", "note-first"])
@pytest.mark.parametrize(
    ("said", "committed"),
    [("access: personal", False), ("source: x", False), ("access: internal", True)],
)
def test_a_note_the_store_wrote_is_held_like_one_that_was_dropped(
    git_root: Path, monkeypatch: pytest.MonkeyPatch,
    said: str, committed: bool, before: bool, batch: bool,
) -> None:  # fmt: skip
    """``remember`` writes through the store, which screens the note as it writes it."""
    from athenaeum.remember import write_raw_intake

    file = git_root / "athenaeum.yaml"
    ruled = file.read_text(encoding="utf-8")
    if before:  # with a route, a note is screened also while there is no such rule
        route = {"page_type": "person", "fields": ["emails"], "to": ["vault"]}
        file.write_text(yaml.safe_dump(config(history="git", routes=[route])), encoding="utf-8")
    with opened(git_root):
        write_raw_intake(git_root / "raw" / "remember", f"---\n{said}\n---\n\n{LATER}.\n")
    file.write_text(ruled, encoding="utf-8")
    for _ in range(2):
        assert compile_store(git_root, Counting({}), monkeypatch, batch=batch) == 0
    found = git(git_root, "log", "--all", "--format=%h", "-S", LATER, "--", "raw")
    assert (found != "") is committed


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("said", ["structured", "free-text"])
def test_a_page_private_as_a_whole_keeps_contact_details_and_nobody_is_asked(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, said: str, batch: bool
) -> None:
    value = "bo.reed@home.example.com"

    class Quoting(Creating):
        def respond(self, params: dict[str, Any]) -> str:
            return super().respond(params).replace(LATER, f"{LATER} {value}")

    if said == "structured":
        text = labelled(body=f"{LATER} {value}").replace(PERSON_UID, "cccc0009")
        note(root, 0, text.replace("Ada Quill", "Bo Reed"))
    else:
        note(root, 0, f"Bo Reed: {LATER} {value}.\n")
    model = Quoting({}, "Bo Reed")
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    (page_name,) = holding(root, value)
    assert page_name.startswith(MOVED) and model.asked == []
    assert not [name for name in holding(cache, value) if not name.startswith("undo/")]
    uid = str(parse_frontmatter((root / page_name).read_text(encoding="utf-8"))[0]["uid"])
    for ask in (
        {},
        {"include_excluded": True, "vault_read_allowed": lambda vault: False},
        {"include_excluded": True, "vault_read_allowed": lambda vault: False,
         "contacts_pinned_off": True},
    ):  # fmt: skip
        shut = rules.read(root, uid, **ask)
        assert shut["withheld"] is True and value not in json.dumps(shut)
    assert value in rules.read(root, uid, include_excluded=True)["body"]


def test_a_uid_that_reads_as_a_number_is_the_same_uid(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YAML reads a plain 01234567 as 342391, and so does every index."""
    old = root / "wiki" / PERSON_PAGE
    old.write_text(labelled().replace(PERSON_UID, "01234567"), encoding="utf-8")
    assert len(move(root).moved) == 1
    note(root, 0, labelled("internal", body=LATER).replace(PERSON_UID, "01234567"))
    compile_store(root, Counting({}), monkeypatch)
    assert {name.split("/")[0] for name in holding(root, LATER)} == {"raw"}


@pytest.mark.parametrize(
    ("line", "uid"),
    [("01234567", "342391"), ("'01234567'", "01234567"), ("aaaa0001 # x", "aaaa0001"),
     ("~", ""), ("12", "12"), ('"7e1"', "7e1")],
)  # fmt: skip
def test_the_uid_of_a_page_is_the_value_yaml_reads(line: str, uid: str) -> None:
    from athenaeum.storage.undo import page_uid

    data = f"---\nuid: {line}\nname: X\n---\n".encode()
    assert page_uid(data) == uid == str(yaml.safe_load(f"uid: {line}")["uid"] or "")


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
