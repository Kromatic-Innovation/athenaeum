# SPDX-License-Identifier: Apache-2.0
"""Every way a page can start keeps a type routed whole to a private location there
(athenaeum#3174).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import cli, pii, storage
from athenaeum.batch import collect_pending_batches
from athenaeum.doctor import check_held_notes
from athenaeum.models import TokenUsage
from athenaeum.raw_access import raw_files_shown
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.storage import facade
from athenaeum.storage.loading import load_config
from athenaeum.store_links import admit_page_write
from athenaeum.stuck_ledger import load_stuck_ledger, start_private_list
from tests import test_batch_deadline_4159 as late
from tests import test_batch_mode as mode
from tests import test_page_rules as rules
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    VAULT_ADAPTER,
    compile_store,
    note,
    opened,
    page,
    seed,
)
from tests.store_support import wiki_index
from tests.test_batch_mode import _open_stores  # noqa: F401 - its stores end with the test
from tests.test_page_rules import config, git, holding, move, read
from tests.test_page_rules_notes import LATER, Counting, Creating

cache = rules.cache

BODY = "zzkettle is kept behind the clock"
WHOLE = {"page_type": "person", "to": ["vault"]}
FIELDS = {"page_type": "person", "fields": ["emails"], "to": ["vault"]}
NEW = "n1-neo-newcomer.md"


def text(uid: str = "n1", kind: str = "person", extra: str = "") -> str:
    return page(uid, kind, "Neo Newcomer", BODY).replace("name: ", f"{extra}name: ", 1)


def store_with(tmp_path: Path, *routes: dict[str, Any], **over: Any) -> Path:
    cfg = config(routes=list(routes), **{"history": "git", **over})
    company = page(COMPANY_UID, "company", "Larkspur Press")
    root = seed(tmp_path / "k", cfg, pages={COMPANY_PAGE: company})
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "start")
    return root


@pytest.fixture()
def root(tmp_path: Path, cache: Path) -> Path:
    return store_with(tmp_path, WHOLE)


def _never_public(root: Path) -> None:
    assert not [name for name in holding(root, "zzkettle") if name.startswith("wiki/")]
    assert git(root, "log", "--all", "--format=%h", "-S", "zzkettle", "--", "wiki") == ""


both = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])


# -- structured notes ---------------------------------------------------------------------


@both
def test_a_structured_note_starts_its_page_in_the_private_location(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, batch: bool
) -> None:
    caplog.set_level("INFO")
    note(root, 0, text(extra="shoe_size: 42\n"))
    model = Counting({})
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert "shoe_size: 42" in (root / "vault" / NEW).read_text(encoding="utf-8")
    assert holding(root, "zzkettle") == {f"vault/{NEW}"}
    _never_public(root)
    assert model.questions == 0
    assert not any("newcomer" in each.getMessage().lower() for each in caplog.records)
    assert BODY in read(root, "n1", include_excluded=True)["body"]
    assert read(root, "n1")["withheld"] is True


@both
@pytest.mark.parametrize("kind", ["person", "concept"], ids=["same-type", "other-type"])
def test_a_later_note_with_the_uid_waits_and_starts_no_public_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, kind: str, batch: bool
) -> None:
    (root / "vault").mkdir()
    kept = root / "vault" / NEW
    kept.write_text(text(), encoding="utf-8")
    before = kept.read_bytes()
    note(root, 0, text(kind=kind, extra="nick: again\n"))
    compile_store(root, Counting({}), monkeypatch, batch=batch)
    assert kept.read_bytes() == before
    assert {name.split("/")[0] for name in holding(root, "nick: again")} == {"raw"}
    _never_public(root)
    assert "is kept: the page is in a private store" in caplog.text
    assert git(root, "log", "--all", "--format=%h", "-S", "nick: again") == ""


@both
def test_a_note_waits_while_the_location_takes_no_page(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, batch: bool
) -> None:
    shut = {"vault": {**VAULT_ADAPTER["vault"], "read_only": True}}
    root = store_with(tmp_path, WHOLE, adapters=shut)
    note(root, 0, text())
    model = Counting({})
    compile_store(root, model, monkeypatch, batch=batch)
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw"}
    _never_public(root)
    assert model.questions == 0
    assert "is kept:" in caplog.text and "read_only" in caplog.text


@both
@pytest.mark.parametrize("missing", ["name", "declared-type"])
def test_a_note_no_page_can_be_made_of_waits_and_no_model_places_it(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, missing: str, batch: bool
) -> None:
    kind = "person" if missing == "name" else "dossier"
    root = store_with(tmp_path, {"page_type": kind, "to": ["vault"]})
    said = text(kind=kind)
    note(root, 0, said.replace("name: Neo Newcomer\n", "") if missing == "name" else said)
    model = Counting({})
    compile_store(root, model, monkeypatch, batch=batch)
    assert model.questions == 0
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw"}
    _never_public(root)


@both
def test_a_labelled_note_without_a_name_is_still_compiled(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """Its label is kept whatever type the model reads, so it needs no such wait."""
    rule = {"name": "own", "select": {"label": "personal"}, "to": {"store": "vault"}}
    cfg = config(rule, history="none")
    root = seed(tmp_path / "k", cfg, pages={})
    note(root, 0, text(extra="access: personal\n").replace("name: Neo Newcomer\n", ""))
    compile_store(root, Creating({}, access="internal"), monkeypatch, batch=batch)
    assert {name.rsplit("/", 1)[0] for name in holding(root, LATER)} == {"vault/whole-pages"}
    assert not list((root / "raw" / "sessions").glob("*.md"))


def test_file_names_there_follow_the_setting_of_the_location(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = {"vault": {**VAULT_ADAPTER["vault"], "opaque_filenames": True}}
    root = store_with(tmp_path, WHOLE, adapters=named)
    note(root, 0, text())
    compile_store(root, Counting({}), monkeypatch)
    assert holding(root, "zzkettle") == {"vault/n1.md"}
    with opened(root) as store:
        found = storage.private_page_with(store, load_config(root), "n1")
    assert found == root / "vault" / "n1.md"
    assert cli.main(["owner", "set", "--name", "Olive Owner", "--path", str(root)]) == 0
    assert not list(root.rglob("*olive*")) and len(list((root / "vault").glob("*.md"))) == 2


# -- the other ways a page can start ------------------------------------------------------------


def test_the_owner_page_starts_there_and_is_not_made_twice(root: Path, capsys: Any) -> None:
    command = ["owner", "set", "--name", "Olive Owner", "--path", str(root)]
    assert cli.main(command) == 0
    (made,) = (root / "vault").glob("*olive-owner.md")
    before = made.read_bytes()
    assert cli.main([*command, "--alias", "Olive Ann Owner"]) == 0
    assert "add it to the page yourself" in capsys.readouterr().err
    assert made.read_bytes() == before and not list((root / "wiki").glob("*olive*"))


def test_a_correction_by_handle_starts_no_public_page(
    tmp_path: Path, cache: Path, content_reader: Any
) -> None:
    from athenaeum.corrections import process_correction_record
    from tests.test_corrections import _envelope, _fields_config

    root = store_with(tmp_path, {"page_type": "company", "to": ["vault"]})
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
    assert not list((root / "wiki").glob("*acme*"))


@pytest.mark.parametrize("uid", ["n1", ""], ids=["uid", "no-uid"])
def test_a_merge_answer_starts_no_public_page(root: Path, uid: str) -> None:
    from athenaeum.merge_resolution import _private_page_refusal
    from athenaeum.pending_merges import PendingMerge

    draft = text() if uid else text().replace("uid: n1\n", "")
    merge = PendingMerge.__new__(PendingMerge)
    object.__setattr__(merge, "draft_merged_body", draft)
    with opened(root) as store:
        refusal = _private_page_refusal(store, merge, None)
        assert refusal is not None and refusal["error_code"] == "private_page"
        assert "zzkettle" not in json.dumps(refusal)
        object.__setattr__(merge, "draft_merged_body", draft.replace("person", "concept"))
        assert _private_page_refusal(store, merge, None) is None


def test_the_shared_check_before_a_write_refuses_a_public_page(root: Path) -> None:
    with opened(root) as store:
        assert not admit_page_write(store, root / "wiki" / NEW, text())
        assert admit_page_write(store, root / "wiki" / NEW, text(kind="concept"))
    assert holding(root, "zzkettle") == set()  # the refused text is not parked in the wiki


@pytest.mark.parametrize("routed", [True, False])
def test_a_page_made_of_memories_is_not_written_when_its_type_is_kept_private(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, routed: bool
) -> None:
    kind = "auto-memory" if routed else "reference"
    root = store_with(tmp_path, {"page_type": kind, "to": ["vault"]})
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    for each in "ab":
        (folder / f"feedback_{each}.md").write_text(
            f"---\nname: Kettle habit\ndescription: {BODY}\ntype: feedback\n"
            f"originSessionId: s{each}\n---\n\n{BODY}.\n",
            encoding="utf-8",
        )
    assert compile_store(root, Counting({}), monkeypatch) == 0
    public = [name for name in holding(root, "zzkettle") if name.startswith("wiki/")]
    assert (public == []) is routed
    assert len(list(folder.glob("*.md"))) == 2  # the notes are kept either way
    assert ("is not written" in caplog.text) is routed


# -- a note that says what it is ------------------------------------------------------------------


class Reads(Counting):
    """Reads one new page of the type *kind* in every note."""

    def __init__(self, kind: str) -> None:
        super().__init__({})
        self.kind = kind

    def respond(self, params: dict[str, Any]) -> str:
        self.questions += 1
        said = params["messages"][0]["content"]
        if "## Entity to create" in said:
            return f"# Neo Newcomer\n\n{BODY}.\n"
        if params["model"] == DEFAULT_CLASSIFY_MODEL and "## Person hints" not in said:
            found = {
                "name": "Neo Newcomer", "entity_type": self.kind, "tags": [],
                "access": "internal", "observations": BODY,
            }  # fmt: skip
            return json.dumps([found])
        return super().respond(params)


ARCHIVE = {**VAULT_ADAPTER["vault"], "surface_root": "archive"}
ARCHIVE.pop("sensitive")


@both
@pytest.mark.parametrize("to", ["vault", "archive"])
@pytest.mark.parametrize("said", ["person", "Person"])
def test_the_type_a_note_says_wins_over_another_one_the_model_reads(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, said: str, to: str, batch: bool
) -> None:
    adapters = {**VAULT_ADAPTER, "archive": ARCHIVE}
    root = store_with(tmp_path, {"page_type": "person", "to": [to]}, adapters=adapters)
    cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    cfg["librarian"] = {"stuck_file_backoff_base_seconds": 0}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    note(root, 0, f"---\ntype: {said}\n---\n\nNeo Newcomer: {BODY}.\n")
    model = Reads("concept")
    for _ in range(4):
        assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw"}
    _never_public(root)
    assert model.questions == 3  # then it is left, and doctor says so
    with opened(root) as store:
        found = check_held_notes(store, load_config(root), root / "wiki").detail
    assert "1 note(s) held" in found and "declared-type-not-read=1" in found


@both
@pytest.mark.parametrize("said", ["type: Person\n", ""], ids=["says-so", "says-nothing"])
def test_a_note_in_which_the_model_reads_the_type_goes_on(
    root: Path, monkeypatch: pytest.MonkeyPatch, said: str, batch: bool
) -> None:
    note(root, 0, f"---\n{said}topic: x\n---\n\nNeo Newcomer: {BODY}.\n")
    assert compile_store(root, Reads("person"), monkeypatch, batch=batch) == 0
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"vault"}


@both
def test_a_note_that_says_no_type_is_placed_by_what_the_model_reads(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note(root, 0, f"Neo Newcomer: {BODY}.\n")
    assert compile_store(root, Reads("concept"), monkeypatch, batch=batch) == 0
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"wiki"}


def test_an_answer_that_comes_later_is_held_to_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    """The batch was sent in one run and is collected by another."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    mode._patch_uids(monkeypatch)
    said = f"---\ntype: person\n---\n\nThe WidgetZ gadget: {BODY}.\n"
    root = mode._seed_root(tmp_path, "m", [said], with_acme=True)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(routes=[WHOLE])), encoding="utf-8")
    client = mode._FakeClient(mode._scripted_responder, allow_sync=False, never_end=True)
    sent = late._apply(root, client, TokenUsage(), content_reader, deadline=time.monotonic())
    assert len(sent.in_flight_refs) == 1
    client.batches._never_end = False
    with opened(root) as store:
        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader), store, client,
            mode.FALLBACK_TYPES, mode.FALLBACK_TAGS, mode.FALLBACK_ACCESS,
            usage=TokenUsage(), config=load_config(root), max_api_calls=100,
            sleep=lambda s: None,
        )  # fmt: skip
    assert list(out.kept_notes) == sent.in_flight_refs and out.collected_refs == []
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw"}


# -- nothing of such a note goes to a public place ----------------------------------------------


class Answers(Reads):
    """As :class:`Reads`, with other answers: *also* a second page, *page* for the new one."""

    def __init__(self, kind: str = "person", *, also: Any = None, page: str | None = None) -> None:
        super().__init__(kind)
        self.also, self.page = also, page

    def respond(self, params: dict[str, Any]) -> str:
        said = params["messages"][0]["content"]
        answer = super().respond(params)
        if "## Entity to create" in said and self.page is not None:
            return self.page
        if self.also is not None and answer.startswith("[{"):
            return json.dumps([*json.loads(answer), {**json.loads(answer)[0], **self.also}])
        return answer


class AboutThePerson(Reads):
    """Says that a note is about the person whose page is in the wiki."""

    def respond(self, params: dict[str, Any]) -> str:
        said = params["messages"][0]["content"]
        if params["model"] == DEFAULT_CLASSIFY_MODEL and "## Person hints" in said:
            self.questions += 1
            return json.dumps([{"candidate_uid": "n1", "observations": BODY}])
        return super().respond(params)


def _kept_and_quoted_nowhere(root: Path, caplog: Any = None) -> None:
    """The text is in raw/ only, and in no commit, not even of raw/."""
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw"}
    assert git(root, "log", "--all", "--format=%h", "-S", "zzkettle") == ""
    if caplog is not None:
        assert "zzkettle" not in caplog.text and "Neo Newcomer" not in caplog.text


def _quick(root: Path) -> None:
    cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    cfg["librarian"] = {**cfg.get("librarian", {}), "stuck_file_backoff_base_seconds": 0}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")


def _held(root: Path) -> str:
    with opened(root) as store:
        return check_held_notes(store, load_config(root), root / "wiki").detail


SAID = f"---\ntype: person\n---\n\nNeo Newcomer: {BODY}.\n"
ANOTHER = {"name": "Glaze Method", "entity_type": "concept"}


@both
@pytest.mark.parametrize(
    "model",
    [
        Answers(page="I should plan the page first.\n"),
        Answers(page=""),
        Answers("nonsense", also=ANOTHER),
    ],
    ids=["a-plan-only", "an-empty-page", "no-such-type"],
)
def test_a_note_is_kept_whole_when_less_than_its_page_comes_of_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, model: Any, batch: bool
) -> None:
    caplog.set_level("INFO")
    _quick(root)
    note(root, 0, SAID)
    for _ in range(3):
        compile_store(root, model, monkeypatch, batch=batch)
    _kept_and_quoted_nowhere(root, caplog)
    assert "1 note(s) held" in _held(root)


@both
def test_a_note_with_more_than_its_page_is_kept_whole_where_no_card_can_be(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """A location that is not private takes no card (tests/test_private_type_cards.py)."""
    root = store_with(tmp_path, {**WHOLE, "to": ["archive"]}, adapters={"archive": ARCHIVE})
    before = (root / "wiki" / COMPANY_PAGE).read_bytes()
    note(root, 0, SAID.replace("Neo Newcomer:", "Neo Newcomer of Larkspur Press:"))
    model = Reads("person")
    for _ in range(2):
        compile_store(root, model, monkeypatch, batch=batch)
    assert (root / "wiki" / COMPANY_PAGE).read_bytes() == before
    assert model.questions == 0
    _kept_and_quoted_nowhere(root)


@both
def test_an_unreadable_answer_about_such_a_note_is_not_logged(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, batch: bool
) -> None:
    class Junk(Reads):
        def respond(self, params: dict[str, Any]) -> str:
            super().respond(params)
            return f"The note says that {BODY}"

    note(root, 0, SAID)
    compile_store(root, Junk("person"), monkeypatch, batch=batch)
    _kept_and_quoted_nowhere(root, caplog)


def _shown_to_a_stranger(root: Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Whether recall shows the one waiting note to a caller who may read no private place."""
    cfg = load_config(root)
    (name,) = (f"sessions/{path.name}" for path in (root / "raw" / "sessions").iterdir())
    store = facade.open_store(cfg, root, vault_read_allowed=lambda caller, vault: False)
    with acting_as(RequestContext(principal=("https://idp.example", "bob"), transport="mcp")):
        with monkeypatch.context() as patched:  # nothing private is read, so no audit row
            patched.setattr(type(store), "_audit", lambda *a, **k: pytest.fail("audited"))
            ask = raw_files_shown(store, cfg, storage.resolve_indexed_surfaces(root, cfg))
            return ask is None or ask(name)


@both
@pytest.mark.parametrize("by", ["type", "label"])
def test_a_page_for_a_private_place_that_cannot_be_made_is_quoted_nowhere(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, by: str, batch: bool
) -> None:
    """Also when nothing but the model says that the page is private."""
    caplog.set_level("INFO")
    root = store_with(tmp_path, WHOLE)
    if by == "label":
        rule = {"name": "own", "select": {"label": "internal"}, "to": {"store": "vault"}}
        cfg = config(rule, history="git")
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    note(root, 0, f"Neo Newcomer: {BODY}.\n")
    cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    cfg["recall"] = {"extra_intake_roots": ["raw/sessions"]}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    with opened(root) as at:  # as after a run: this machine has its list
        start_private_list(at)
    assert _shown_to_a_stranger(root, monkeypatch)
    compile_store(root, Answers(page=""), monkeypatch, batch=batch)
    _kept_and_quoted_nowhere(root, caplog)
    assert not _shown_to_a_stranger(root, monkeypatch)


def test_a_page_against_a_field_constraint_is_parked_nowhere(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    rows = (
        "| Type | Field | Rule | Pattern |\n|---|---|---|---|\n"
        "| person | body | deny-pattern | zz.ettle |\n"
    )
    (root / "wiki" / "_schema").mkdir(exist_ok=True)
    (root / "wiki" / "_schema" / "field-constraints.md").write_text(rows, encoding="utf-8")
    from athenaeum.field_constraints import load_field_constraints

    with opened(root) as store:
        assert load_field_constraints(store)
    note(root, 0, SAID)
    compile_store(root, Reads("person"), monkeypatch)
    _kept_and_quoted_nowhere(root, caplog)


@both
def test_a_note_with_the_uid_of_a_public_page_of_another_type_is_kept(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    before = (root / "wiki" / COMPANY_PAGE).read_bytes()
    note(root, 0, text(uid=COMPANY_UID))
    model = Counting({})
    for _ in range(2):
        compile_store(root, model, monkeypatch, batch=batch)
    assert (root / "wiki" / COMPANY_PAGE).read_bytes() == before and model.questions == 0
    _kept_and_quoted_nowhere(root)


@both
@pytest.mark.parametrize("then", ["moved", "setting-changed"])
@pytest.mark.parametrize("said", ["free-text", "structured"])
def test_a_note_about_a_page_of_the_type_in_the_wiki_waits_until_the_page_has_moved(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, said: str, then: str, batch: bool
) -> None:
    public = root / "wiki" / NEW
    public.write_text(page("n1", "person", "Neo Newcomer", "Old."), encoding="utf-8")
    before = public.read_bytes()
    _quick(root)
    note(root, 0, text() if said == "structured" else f"Neo Newcomer: {BODY}.\n")
    model = AboutThePerson("person")
    for _ in range(5):  # more often than the limit of tries
        compile_store(root, model, monkeypatch, batch=batch)
    assert public.read_bytes() == before
    assert said == "free-text" or model.questions == 0
    _kept_and_quoted_nowhere(root)
    assert "Whole pages in a vault" in caplog.text
    assert "1 note(s) wait because they are about pages in wiki/" in _held(root)
    window = "athenaeum.run_bookkeeping.stuck_backoff_window_open"
    monkeypatch.setattr(window, lambda *a, **k: False)
    if then == "moved":
        rule = {"name": "people", "select": {"page_type": "person"}, "to": {"store": "vault"}}
        cfg = config(rule, routes=[WHOLE], history="git")
        cfg["librarian"] = {"stuck_file_backoff_base_seconds": 0}
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        assert len(move(root).moved) == 1
        for _ in range(4):
            compile_store(root, Reads("person"), monkeypatch, batch=batch)
        _kept_and_quoted_nowhere(root)
        found = _held(root)  # tried again, and now told apart: the page is private
        assert "are about pages in wiki/" not in found and "1 note(s)" in found
        return
    # Nothing was edited: the setting changed, and the note is taken.
    cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    cfg["storage"]["routes"] = []
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    compile_store(root, model, monkeypatch, batch=batch)
    assert "are about pages in wiki/" not in _held(root)
    assert not list((root / "raw" / "sessions").glob("*.md")) or said == "structured"


@pytest.mark.parametrize("said", [SAID, f"Neo Newcomer: {BODY}.\n"], ids=["type", "no-type"])
def test_a_note_over_a_limit_is_not_moved_into_the_wiki(
    root: Path, monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    cfg["librarian"] = {"raw_file_max_bytes": 20, "quarantine_threshold": 1}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    note(root, 0, said)
    for _ in range(3):
        compile_store(root, Reads("person"), monkeypatch)
    _kept_and_quoted_nowhere(root)
    assert "1 note(s) that went over a limit stay in raw/" in _held(root)


def test_a_page_of_the_type_that_is_still_in_the_wiki_is_not_split(root: Path) -> None:
    from tests import test_page_recompile_apply as recompile

    wiki = root / "wiki"
    recompile._write_page(wiki, uid="page0001", name="Neo", body=recompile._BODY, type="person")
    recompile._simple_plan(wiki)
    before = {each.name for each in wiki.glob("page*.md")}
    with opened(root) as store:
        done = recompile.write_apply(store, uid="page0001", client=None, config=load_config(root))
    assert [i.code for i in done.issues] == ["belongs-in-a-private-place"]  # it is to be moved
    made = {each.name for each in wiki.glob("*.md")} - before - {COMPANY_PAGE}
    assert [name for name in made if not name.startswith("_")] == []
    assert not list((root / "vault").glob("*.md")) and not done.created_uids


def test_merging_two_public_pages_of_the_type_starts_no_new_page(root: Path) -> None:
    from athenaeum.dedupe import DuplicatePair, merge_duplicate_persons

    paths = [root / "wiki" / f"{uid}-neo.md" for uid in ("ffff6666", "ffff7777")]
    for path in paths:
        path.write_text(text(uid=path.name[:8]), encoding="utf-8")
    pair = DuplicatePair("ffff6666", "ffff7777", "name_exact", "HIGH", *map(str, paths))
    with opened(root) as store:
        report = merge_duplicate_persons([pair], apply=True, store=store)
    assert report.merged == 1
    assert holding(root, "zzkettle") <= {f"wiki/{path.name}" for path in paths}


def test_a_note_released_from_quarantine_goes_where_its_type_is_sent(
    root: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    from athenaeum.intake import discover_raw_files
    from athenaeum.quarantine import quarantine_file, release_quarantine

    note(root, 0, SAID)
    with opened(root) as store:
        (raw,) = discover_raw_files(store, load_config(root), reader=content_reader)
        moved = quarantine_file(
            raw, wiki_store=store, raw_store=store, bound="bytes", detail="x", violations=2
        )
        release_quarantine(store, store, quarantine_id=moved["id"])
    compile_store(root, Reads("person"), monkeypatch)
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"vault"}


def test_the_note_about_refused_corrections_has_no_value_for_a_private_page() -> None:
    from athenaeum import corrections

    kept = corrections.CorrectionRecordResult(
        "c1", "raised-tier", f"{corrections.PRIVATE_PAGE_REASON}x", note="zzkettle",
        target={"type": "person", "name": "Neo Newcomer"}, value="zzkettle",
    )  # fmt: skip
    assert corrections._withholds_value(kept.reason)
    assert corrections._handoff_target_desc(kept) == corrections.TARGET_WITHHELD
    assert not corrections._withholds_value("another reason")


def test_an_answer_that_comes_later_and_is_refused_keeps_the_note_out_of_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    """Sent in one run, collected in the next, and refused for a link."""
    from athenaeum import raw_screening

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    mode._patch_uids(monkeypatch)
    monkeypatch.setattr("athenaeum.batch.admit_page_write", lambda *a, **k: False)
    root = mode._seed_root(tmp_path, "m", [f"The WidgetZ gadget: {BODY}.\n"], with_acme=True)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(routes=[WHOLE])), encoding="utf-8")
    client = mode._FakeClient(mode._scripted_responder, allow_sync=False, never_end=True)
    sent = late._apply(root, client, TokenUsage(), content_reader, deadline=time.monotonic())
    assert len(sent.in_flight_refs) == 1
    client.batches._never_end = False
    with opened(root) as store:
        cfg = load_config(root)
        collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader), store, client,
            mode.FALLBACK_TYPES, mode.FALLBACK_TAGS, mode.FALLBACK_ACCESS,
            usage=TokenUsage(), config=cfg, max_api_calls=100, sleep=lambda s: None,
        )  # fmt: skip
        waiting = raw_screening.unscreened_raw_files(store, cfg)
        assert {f"raw/{ref}" for ref in sent.in_flight_refs} <= set(waiting)


@pytest.mark.parametrize("folder", ["sessions", "sessions/2026/deep"])
def test_a_note_in_a_folder_below_its_source_is_known_as_well(root: Path, folder: str) -> None:
    from athenaeum.strict_notes import note_is_private

    (root / "raw" / folder).mkdir(parents=True, exist_ok=True)
    other = "---\ntype: concept\n---\nx"
    for name, said in (("a.md", SAID), ("b.md", other), ("c.md", "x")):
        (root / "raw" / folder / name).write_text(said, encoding="utf-8")
    with opened(root) as store:
        assert note_is_private(store, "sessions/a.md")
        assert not note_is_private(store, "sessions/b.md")
        # One that gives no type may be, and so may one that is not there.
        assert note_is_private(store, "sessions/c.md")
        assert note_is_private(store, "sessions/none.md")


def test_a_caller_without_the_right_gets_one_answer_for_every_uid(root: Path, cache: Path) -> None:
    from athenaeum.storage import facade

    (root / "vault").mkdir()
    (root / "vault" / NEW).write_text(text(), encoding="utf-8")
    remote = RequestContext(principal=("https://idp.example", "bob"), transport="mcp")
    allowed = [False]
    # The one store of the process, as on a server.
    store = facade.open_store(
        load_config(root), root, vault_read_allowed=lambda caller, vault: allowed[-1]
    )

    def answer(**meta: str) -> tuple[type, str]:
        with acting_as(remote), pytest.raises(storage.ReadOnlySurfaceError) as refused:
            storage.place_of_new_page(store, load_config(root), meta)
        return refused.type, str(refused.value)

    known = answer(uid="n1", type="concept")
    assert known[0] is storage.PrivatePagesUnknown and "vault" not in known[1]
    for other in ({"uid": "n2", "type": "concept"}, {"uid": "n2", "type": "person"},
                  {"type": "person"}):  # fmt: skip
        assert answer(**other) == known
    allowed.append(True)
    assert answer(uid="n1", type="concept")[0] is storage.PrivatePageExists


@both
@pytest.mark.parametrize("said", ["structured", "free-text"])
def test_a_page_kept_whole_keeps_contact_details_and_nobody_is_asked(
    root: Path, monkeypatch: pytest.MonkeyPatch, said: str, batch: bool
) -> None:
    value = "neo@home.example.com"
    whole = text().replace(BODY, f"{BODY} {value}")
    note(root, 0, whole if said == "structured" else f"Neo Newcomer: {BODY} {value}.\n")
    model = Answers(page=f"# Neo Newcomer\n\n{BODY} {value}.\n")
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert {name.split("/")[0] for name in holding(root, value)} == {"vault"}
    assert model.asked == []


@both
@pytest.mark.parametrize(
    ("said", "committed"), [("type: person", False), ("source: x", False), ("type: concept", True)]
)
def test_a_note_the_store_wrote_is_held_like_a_dropped_one(
    root: Path, monkeypatch: pytest.MonkeyPatch, said: str, committed: bool, batch: bool
) -> None:
    from athenaeum.remember import write_raw_intake

    with opened(root):
        write_raw_intake(root / "raw" / "remember", f"---\n{said}\n---\n\nzzwritten.\n")
    for _ in range(2):
        assert compile_store(root, Answers(), monkeypatch, batch=batch) == 0
    found = git(root, "log", "--all", "--format=%h", "-S", "zzwritten", "--", "raw")
    assert (found != "") is committed


# -- how a note says what it is -------------------------------------------------------------------


HEAD, TAIL = "---\ntype: person\n---\n", f"\nNeo Newcomer: {BODY}.\n"
SPELT = {
    "list": HEAD.replace("person", "[concept, Person]"),
    "byte-order-mark": "\ufeff" + HEAD,
    "blank-lines": "\n\n" + HEAD,
    "Type": HEAD.replace("type:", "Type:"),
    "full-width": HEAD.replace("person", "\uff50\uff45\uff52\uff53\uff4f\uff4e"),
    "zero-width": HEAD.replace("person", '"per\\u200bson"'),
    "twice": HEAD.replace("type: person\n", "type: person\ntype: concept\n"),
    "metadata": "---\ntype: concept\nmetadata:\n  type: person\n---\n",
    "unreadable": "---\ntopic: [x\n---\n",
}


@pytest.mark.parametrize("how", SPELT)
def test_a_note_that_says_the_type_in_another_way_is_kept_too(
    root: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    note(root, 0, SPELT[how] + TAIL)
    for _ in range(2):
        compile_store(root, Reads("concept"), monkeypatch)
    _kept_and_quoted_nowhere(root)


@both
def test_rows_of_json_say_their_type_too(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    rows = [{"type": "concept", "note": "x"}, {"type": "person", "note": BODY}]
    lines = "".join(json.dumps(row) + "\n" for row in rows)
    folder = root / "raw" / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "20240410T120000Z-aabbccd5.jsonl").write_text(lines, encoding="utf-8")
    for _ in range(2):
        compile_store(root, Reads("concept"), monkeypatch, batch=batch)
    _kept_and_quoted_nowhere(root)


def test_letters_of_another_alphabet_are_another_type() -> None:
    """A known limit: they are no spelling of the type, and nothing guesses that they are."""
    assert storage.fold_type("\u0440erson") != storage.fold_type("person")
    assert storage.declared_types(HEAD)[0] == {"person"}


@pytest.mark.parametrize("top", [True, False], ids=["type", "metadata.type"])
def test_a_memory_file_of_the_type_is_compiled_into_no_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, top: bool
) -> None:
    kinds = "type: person\nmetadata:\n  type: feedback" if top else (
        "type: feedback\nmetadata:\n  type: person"
    )
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    for n in (1, 2):
        said = f"---\nname: kettle {n}\n{kinds}\n---\n\n{BODY} {n}.\n"
        (folder / f"feedback_kettle{n}.md").write_text(said, encoding="utf-8")
    compile_store(root, Counting({}), monkeypatch)
    _kept_and_quoted_nowhere(root)
    assert "2 memory file(s) that a privacy rule picks, or whose type" in _held(root)


def test_a_question_or_a_record_does_not_quote_such_a_note(root: Path) -> None:
    from athenaeum import drops
    from athenaeum.models import EscalationItem
    from athenaeum.tiers import tier4_escalate

    note(root, 0, SAID)
    (ref,) = [f"sessions/{each.name}" for each in (root / "raw" / "sessions").iterdir()]
    with opened(root) as store:
        drops.record_drop(store, raw_ref=ref, content=BODY, stage="other", reason=None, run_id="r")
        item = EscalationItem(ref, "Neo Newcomer", "ambiguous", BODY)
        tier4_escalate([item], root / "wiki" / "_pending_questions.md", store=store)
    asked = (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    # The name of the note's file can be that of a person too.
    assert "(from private-question:" in asked and ref not in asked and "Newcomer" not in asked
    # The full question is beside the private pages.
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw", "vault"}


@both
def test_a_note_kept_for_a_refused_link_is_in_no_commit(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    for module in ("batch", "compile_file"):
        monkeypatch.setattr(f"athenaeum.{module}.admit_page_write", lambda *a, **k: False)
    note(root, 0, f"Neo Newcomer: {BODY}.\n")
    for _ in range(3):
        compile_store(root, Reads("concept"), monkeypatch, batch=batch)
    assert git(root, "log", "--all", "--format=%h", "-S", "zzkettle", "--", "raw") == ""


# -- other settings -------------------------------------------------------------------------------


@both
@pytest.mark.parametrize("kind", ["structured", "free-text"])
def test_a_location_off_the_index_that_is_not_sensitive_takes_no_page(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, kind: str, batch: bool
) -> None:
    root = store_with(
        tmp_path, {"page_type": "person", "to": ["archive"]}, adapters={"archive": ARCHIVE}
    )
    note(root, 0, text() if kind == "structured" else f"Neo Newcomer: {BODY}.\n")
    compile_store(root, Reads("person"), monkeypatch, batch=batch)
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw"}
    _never_public(root)


@both
@pytest.mark.parametrize("by", ["route", "mapping"])
def test_a_structured_note_of_a_type_kept_in_another_searched_store_starts_there(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, by: str, batch: bool
) -> None:
    route = [{"page_type": "Person", "to": ["shared"]}] if by == "route" else []
    over = {"history": "none"} | ({} if route else {"mapping": {"person": "shared"}})
    root = store_with(
        tmp_path, *route, adapters={"shared": {**SHARED, "opaque_filenames": True}}, **over
    )
    note(root, 0, text())
    assert compile_store(root, Counting({}), monkeypatch, batch=batch) == 0
    assert holding(root, "zzkettle") == {"shared/n1.md"}
    note(root, 1, text(extra="nick: again\n"))  # the page is found there, not made twice
    compile_store(root, Reads("person"), monkeypatch, batch=batch)
    assert {n for n in holding(root, "zzkettle") if not n.startswith("raw/")} == {"shared/n1.md"}


@pytest.mark.parametrize("spelt", ["PERSON", "Person", "person"])
def test_the_letter_case_of_a_type_in_a_rule_does_not_matter(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, spelt: str
) -> None:
    root = store_with(tmp_path, {**WHOLE, "page_type": spelt})
    note(root, 0, text())
    assert compile_store(root, Counting({}), monkeypatch) == 0
    assert holding(root, "zzkettle") == {f"vault/{NEW}"}
    assert BODY in read(root, "n1", include_excluded=True)["body"]
    cfg = config(routes=[{**FIELDS, "page_type": spelt}])
    assert storage.route_for("pErson", "emails", config=cfg).targets == ("vault",)
    drops = config(routes=[{"page_type": spelt, "to": []}])
    assert "person" in storage.discarded_page_types(drops)
    assert storage.route_for("person", config=drops).discarded


def test_two_rules_for_one_type_in_two_spellings_are_not_picked_by_order() -> None:
    other = {**WHOLE, "page_type": "Person"}
    archive = {**VAULT_ADAPTER, "archive": ARCHIVE}
    for to in ([], ["archive"]):
        for two in ([WHOLE, {**other, "to": to}], [{**other, "to": to}, WHOLE]):
            with pytest.raises(storage.StorageConfigError, match="more than once"):
                storage.configured_routes(config(routes=two, adapters=archive))
    with pytest.raises(storage.StorageConfigError, match="keep one"):
        storage.configured_routes(
            config(routes=[WHOLE], mapping={"Person": "archive"}, adapters=archive)
        )
    # Two spellings of one rule with one destination load.
    for two in ([WHOLE, other], [other, WHOLE]):
        assert storage.location_off_the_index("PERSON", config(routes=two)) == "vault"
    twice = config(routes=[WHOLE], mapping={"Person": "vault"})
    assert storage.location_off_the_index("person", twice) == "vault"
    more = {**FIELDS, "page_type": "Person", "fields": ["phones"]}
    cfg = config(routes=[FIELDS, more])  # two rules for other fields are one rule
    for field in ("emails", "phones"):
        assert storage.route_for("person", field, config=cfg).targets == ("vault",)


def test_doctor_counts_pages_in_the_wiki_whose_type_is_kept_elsewhere(root: Path) -> None:
    from athenaeum.doctor import check_pages_kept_elsewhere
    from athenaeum.status import refresh_corpus_figures

    (root / "wiki" / NEW).write_text(text(), encoding="utf-8")
    cfg = load_config(root)
    with opened(root) as store:
        assert check_pages_kept_elsewhere(cfg, root / "wiki").status == "skip"
        with acting_as(RequestContext.system("cli")):
            refresh_corpus_figures(store, root / "wiki")
        found = check_pages_kept_elsewhere(cfg, root / "wiki")
        assert found.status == "warn" and "1 of type 'person' (kept in 'vault')" in found.detail
        assert "Neo" not in found.detail
        assert check_pages_kept_elsewhere(config(), root / "wiki").status == "ok"
        # Counted under other settings, it says nothing about these.
        other = config(routes=[{**WHOLE, "page_type": "company"}])
        assert check_pages_kept_elsewhere(other, root / "wiki").status == "skip"


def _kept_row(root: Path) -> Any:
    from athenaeum.doctor import check_pages_kept_elsewhere
    from athenaeum.status import refresh_corpus_figures

    with opened(root) as store, acting_as(RequestContext.system("cli")):
        refresh_corpus_figures(store, root / "wiki")
    return check_pages_kept_elsewhere(load_config(root), root / "wiki")


def _rule(**select: str) -> dict[str, Any]:
    return {"name": "own", "select": select, "to": {"store": "vault"}}


@pytest.mark.parametrize(
    "kind, cfg",
    [
        ("hr-record", config(routes=[{"page_type": "hr-record", "to": ["vault"]}])),
        ("hr-record", config(_rule(page_type="hr-record"))),
        ("hr-record", config(mapping={"hr-record": "vault"})),
        ("Person", config(_rule(page_type="person"))),
        ("Person", config(routes=[WHOLE])),
        ("Person", config(mapping={"person": "vault"})),
    ],
    ids=["own-route", "own-rule", "own-mapping", "case-rule", "case-route", "case-mapping"],
)
def test_doctor_counts_a_page_whose_type_is_not_declared_or_written_otherwise(
    tmp_path: Path, cache: Path, kind: str, cfg: dict[str, Any]
) -> None:
    root = seed(tmp_path / "k", cfg, pages={NEW: text(kind=kind)})
    found = _kept_row(root)
    assert found.status == "warn"
    assert f"1 of type {kind.lower()!r} (kept in 'vault')" in found.detail


@pytest.mark.parametrize(
    "select, setting",
    [
        ({"page_type": "person"}, {}),
        ({"label": "personal"}, {}),
        ({"page_type": "person"}, {"routes": [WHOLE]}),
        ({"page_type": "person"}, {"mapping": {"person": "vault"}}),
    ],
    ids=["type", "label", "route", "mapping"],
)
def test_doctor_counts_the_pages_that_move_private_lists(
    tmp_path: Path, cache: Path, select: dict[str, str], setting: dict[str, Any]
) -> None:
    from athenaeum.storage_move import plan_ruled_pages

    said = {} if "page_type" in select else {"extra": "access: Personal\n"}
    kind = "person" if "page_type" in select else "concept"
    pages = {
        NEW: text(**said, kind=kind),
        "n2-other.md": text("n2", kind.upper(), **said),
        "n3-no-name.md": text("n3", kind, **said).replace("name: Neo Newcomer\n", ""),
        "n4-no-uid.md": text("n4", kind, **said).replace("uid: n4\n", ""),
        "n5-public.md": page("n5", "company", "Larkspur Press"),
        ".hidden.md": text("n6", kind, **said),
        "team/n7-below.md": text("n7", kind, **said),
    }
    rule = _rule(**select)
    # A route or a mapping moves nothing: what it keeps elsewhere is what a rule would list.
    root = seed(tmp_path / "k", config(**setting) if setting else config(rule), pages={})
    for name, page_text in pages.items():
        (root / "wiki" / name).parent.mkdir(exist_ok=True)
        (root / "wiki" / name).write_text(page_text, encoding="utf-8")
    found = _kept_row(root)
    with opened(root) as store:
        plan = plan_ruled_pages(config(rule), store)
    listed = {each.name for each in (*plan.pages, *plan.left)}
    assert listed == set(pages) - {"n5-public.md"}
    assert found.status == "warn" and f"{len(listed)} " in found.detail
    assert "Neo" not in found.detail and "n1" not in found.detail
    # One whose frontmatter cannot be read may be such a page too: both say so.
    (root / "wiki" / "n8-broken.md").write_text("---\nuid: [n8\n---\n\nText.\n", encoding="utf-8")
    assert "perhaps 1 whose frontmatter cannot be read" in _kept_row(root).detail
    with opened(root) as store:
        assert "n8-broken.md" in {x.name for x in plan_ruled_pages(config(rule), store).left}


@pytest.mark.parametrize("how", ["rule", "route", "mapping"])
@pytest.mark.parametrize(
    "line",
    [
        "type: [person]",
        "type: [concept, person]",
        "type: person, concept",
        "type: \uff50\uff45\uff52\uff53\uff4f\uff4e",
        'type: "per\u200bson"',
        "Type: person",
        "entity_type: person",
    ],
)
def test_a_type_written_in_another_way_is_no_all_clear(
    tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str], how: str, line: str
) -> None:
    cfg = {
        "rule": config(_rule(page_type="person")),
        "route": config(routes=[WHOLE]),
        "mapping": config(mapping={"person": "vault"}),
    }[how]
    root = seed(tmp_path / "k", cfg, pages={NEW: text().replace("type: person", line)})
    found = _kept_row(root)
    assert found.status == "warn" and "perhaps 1 of type 'person'" in found.detail
    assert "Neo" not in found.detail and "n1" not in found.detail
    assert "move-private` names them" in found.fix
    capsys.readouterr()
    command = ["storage", "move-private", "--path", str(root)]
    assert cli.main(command) == 0
    said = capsys.readouterr().out
    assert "0 page(s) would move" in said and f"perhaps {NEW}: of type 'person'?" in said
    assert cli.main([*command, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["written_otherwise"] == [[NEW, "person", "vault"]]


@pytest.mark.parametrize("left", ["", "storage: [\n", None], ids=["empty", "broken", "gone"])
def test_doctor_says_nothing_of_pages_kept_elsewhere_with_settings_it_cannot_use(
    tmp_path: Path, cache: Path, left: str | None
) -> None:
    from athenaeum.doctor import check_pages_kept_elsewhere

    root = store_with(tmp_path, WHOLE)
    (root / "wiki" / NEW).write_text(text(), encoding="utf-8")
    assert _kept_row(root).status == "warn"
    settings = root / "athenaeum.yaml"
    settings.unlink() if left is None else settings.write_text(left, encoding="utf-8")
    found = check_pages_kept_elsewhere(load_config(root), root / "wiki")
    assert found.status == "skip" and "settings cannot be used" in found.detail


def test_doctor_counts_such_a_page_in_another_searchable_store(
    tmp_path: Path, cache: Path
) -> None:
    every = {"embedded": True, "recallable": True, "merge_eligible": True}
    shared = {"backing_store": "markdown", "surface_root": "shared", "corpus_policy": every}
    cfg = config(_rule(page_type="person"), adapters={**VAULT_ADAPTER, "shared": shared})
    company = page(COMPANY_UID, "company", "Larkspur Press")
    root = seed(tmp_path / "k", cfg, pages={COMPANY_PAGE: company})
    (root / "shared").mkdir(exist_ok=True)
    (root / "shared" / NEW).write_text(text(), encoding="utf-8")
    found = _kept_row(root)
    assert found.status == "warn"
    assert "1 of type 'person' in 'shared' (kept in 'vault')" in found.detail
    # Where the setting itself sends the type, it is in its place.
    cfg = config(routes=[{**WHOLE, "to": ["shared"]}], adapters=cfg["storage"]["adapters"])
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert _kept_row(root).status == "ok"


# -- what stays as it was ------------------------------------------------------------------------


SHARED = {
    "backing_store": "markdown",
    "surface_root": "shared",
    "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
}


@both
@pytest.mark.parametrize(
    "routes",
    [[], [FIELDS], [{"page_type": "company", "to": ["vault"]}]],
    ids=["no-route", "fields-only", "another-type"],
)
def test_without_such_a_route_the_page_starts_in_the_wiki(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, routes: Any, batch: bool
) -> None:
    adapters = {**VAULT_ADAPTER, "shared": SHARED}
    root = store_with(tmp_path, *routes, adapters=adapters, history="none")
    note(root, 0, text(extra="emails:\n- neo@home.example.com\n"))
    assert compile_store(root, Counting({}), monkeypatch, batch=batch) == 0
    assert f"wiki/{NEW}" in holding(root, "zzkettle")
    public = "neo@home" in (root / "wiki" / NEW).read_text(encoding="utf-8")
    assert public is (routes != [FIELDS])  # a field rule still takes its field off the page


def test_a_privacy_rule_comes_before_the_route(tmp_path: Path, cache: Path) -> None:
    hr = {**VAULT_ADAPTER["vault"], "surface_root": "hr"}
    rule = {"name": "own", "select": {"label": "personal"}, "to": {"store": "hr"}}
    cfg = config(rule, routes=[WHOLE], adapters={**VAULT_ADAPTER, "hr": hr})
    root = seed(tmp_path / "k", cfg, pages={})
    with opened(root) as store:
        both_say = {"uid": "n9", "type": "person", "access": "personal"}
        place = storage.place_of_new_page(store, load_config(root), both_say)
        assert place is not None and place.root == root / "hr" / "whole-pages"
        place = storage.place_of_new_page(store, load_config(root), {**both_say, "access": "x"})
        assert place is not None and place.root == root / "vault"


def test_a_contact_record_in_the_location_is_not_the_page(root: Path) -> None:
    (root / "vault").mkdir()
    record = "---\nuid: n1\nemails: [neo@home.example.com]\n---\n"
    (root / "vault" / NEW).write_text(record, encoding="utf-8")
    with opened(root) as store:
        assert storage.private_page_with(store, load_config(root), "n1") is None
        assert storage.private_page_with(store, load_config(root), "../n1") is None


@pytest.mark.parametrize("twice", [False, True])
def test_a_page_of_the_type_that_is_in_the_wiki_moves_by_a_privacy_rule(
    root: Path, cache: Path, twice: bool
) -> None:
    """The route places new pages. A page that is in the wiki is moved by a rule for its type."""
    (root / "wiki" / NEW).write_text(text(), encoding="utf-8")
    with opened(root) as store:  # it can still be written until then
        assert admit_page_write(store, root / "wiki" / NEW, text() + "\nMore.\n")
    rule = {"name": "people", "select": {"page_type": "person"}, "to": {"store": "vault"}}
    cfg = config(rule, routes=[WHOLE], history="git")
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    if twice:  # the location has a page with the uid as well: both files are kept
        (root / "vault").mkdir(exist_ok=True)
        (root / "vault" / NEW).write_text(text(extra="nick: first\n"), encoding="utf-8")
    assert [each.name for each in move(root).moved] == [NEW]
    first = {f"vault/{NEW}"} if twice else set()
    assert holding(root, "zzkettle") == {f"vault/whole-pages/{NEW}"} | first
    assert BODY in read(root, "n1", include_excluded=True)["body"]


# -- however the type is said, for every reader --------------------------------------------------

TYPES_SAID = {
    "comma": "type: person, vip",
    "slash": "type: concept/person",
    "entity-type": "entity_type: person",
    "in-metadata": "metadata:\n  entity_type: person",
    "direction-mark": "type: \u200eperson",
    "variation-selector": "type: person\ufe0f",
    "word-joiner-inside": "type: per\u2060son",
}


@pytest.mark.parametrize("said", TYPES_SAID)
def test_a_type_said_in_one_text_or_with_what_nobody_sees_counts(
    root: Path, monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    note(root, 0, f"---\n{TYPES_SAID[said]}\n---\n\nNeo Newcomer: {BODY}.\n")
    _quick(root)
    compile_store(root, Reads("concept"), monkeypatch)
    _kept_and_quoted_nowhere(root)


ROW = {"type": "person", "name": "Neo Newcomer", "text": BODY}


@both
@pytest.mark.parametrize(
    "text",
    [
        json.dumps(ROW, indent=1),
        json.dumps([ROW], indent=1),
        json.dumps({"type": "concept"}) + '\n{"type": "per\n' + json.dumps({"text": BODY}) + "\n",
    ],
    ids=["one-object-over-lines", "a-list", "a-row-that-cannot-be-read"],
)
def test_records_of_json_over_lines_or_broken_are_kept(
    root: Path, monkeypatch: pytest.MonkeyPatch, text: str, batch: bool
) -> None:
    _quick(root)
    (root / "raw" / "sessions").mkdir(exist_ok=True)
    (root / "raw" / "sessions" / "20240410T120000Z-aabbccd0.jsonl").write_text(text + "\n")
    for _ in range(2):
        compile_store(root, Reads("concept"), monkeypatch, batch=batch)
    _kept_and_quoted_nowhere(root)


def test_the_name_of_a_memory_file_counts_for_the_compile_too(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = root / "raw" / "auto-memory" / "scope"
    folder.mkdir(parents=True)
    for name in ("person_a.md", "person_b.md"):
        (folder / name).write_text(
            f"---\nname: Neo\ndescription: d\nmetadata:\n  type: feedback\n---\n\n{BODY}.\n",
            encoding="utf-8",
        )
    for _ in range(2):
        compile_store(root, Reads("concept"), monkeypatch)
    _kept_and_quoted_nowhere(root)


# -- a later note, a stopped run, and a page still in the wiki -----------------------------------


@both
def test_a_later_note_about_a_private_page_stops_and_doctor_names_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    _quick(root)
    note(root, 0, SAID)
    compile_store(root, Reads("person"), monkeypatch, batch=batch)
    note(root, 1, SAID.replace("Neo Newcomer:", "Neo Newcomer again:"))
    model = Reads("person")
    for _ in range(5):
        compile_store(root, model, monkeypatch, batch=batch)
    asked = model.questions
    compile_store(root, model, monkeypatch, batch=batch)
    assert model.questions == asked
    assert "1 note(s) name a page that is in a private store" in _held(root)
    assert "sessions/" in _held(root)
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw", "vault"}


@both
def test_doctor_names_a_waiting_note_and_what_to_do(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """Its entry is not in wiki/, so the advice does not send anybody there."""
    _quick(root)
    said = text("crm:42").replace("name: Neo Newcomer\n", "")
    note(root, 0, said)
    (kept,) = (root / "raw" / "sessions").iterdir()
    compile_store(root, Counting({}), monkeypatch, batch=batch)
    kept.write_text(said + "More.\n", encoding="utf-8")
    ref = f"sessions/{kept.name}"
    compile_store(root, Counting({}), monkeypatch, batch=batch)
    assert f"1 note(s) for a private place wait and are tried again by themselves: {ref} " in (
        _held(root)
    )
    assert "(tried once)" in _held(root)
    compile_store(root, Counting({}), monkeypatch, batch=batch)
    assert "(tried 2 times)" in _held(root)
    compile_store(root, Counting({}), monkeypatch, batch=batch)
    with opened(root) as store:
        found = check_held_notes(store, load_config(root), root / "wiki")
    assert "1 note(s) held" in found.detail and f"For a private place: {ref}" in found.detail
    assert "for a private place wait" not in found.detail
    assert "look for the page of the note in the private store" in found.fix
    assert "_stuck_files.json" not in found.fix
    assert "crm" not in found.detail and "Newcomer" not in found.detail


#: Uids the writer puts in a file name as they are, beside a plain one (athenaeum#4590).
UIDS = ["n1", "joe@example.com", "crm:42", "a.b", "a*", "n?", "[n]1", "crm/42"]


@both
@pytest.mark.parametrize("uid", UIDS)
def test_a_later_note_finds_its_page_by_any_uid(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, uid: str, batch: bool
) -> None:
    """One that says the same is used up, and one that says more waits and is named."""
    _quick(root)
    said = text(json.dumps(uid))
    note(root, 0, said)
    (kept,) = (root / "raw" / "sessions").iterdir()
    compile_store(root, Counting({}), monkeypatch, batch=batch)
    made = root / "vault" / f"{uid}-neo-newcomer.md"
    before = made.read_bytes()
    assert not kept.exists()

    kept.write_text(said, encoding="utf-8")
    compile_store(root, Counting({}), monkeypatch, batch=batch)
    assert not kept.exists()

    kept.write_text(said + "More.\n", encoding="utf-8")
    for _ in range(4):
        compile_store(root, Counting({}), monkeypatch, batch=batch)
    assert kept.is_file() and made.read_bytes() == before
    assert "the page is in a private store" in caplog.text
    assert "without a name and a type" not in caplog.text
    with opened(root) as store:
        found = check_held_notes(store, load_config(root), root / "wiki")
    assert "1 note(s) name a page that is in a private store" in found.detail
    assert f"sessions/{kept.name}" in found.detail
    assert "_stuck_files.json" not in found.fix
    _never_public(root)


@pytest.mark.parametrize(
    "uid",
    ["*", "n*", "n?", "[n]1", "[!x]1", "n", "n1-neo", "n1/", "n1/x", "/n1", "../vault/n1", "..",
     ".", ".git/n1", "https://n1.example.com/x", "a\\b", "n\0", "x" * 300, "x" * 300 + "/n1"],
)  # fmt: skip
def test_a_uid_finds_no_page_of_another(root: Path, uid: str) -> None:
    vault = root / "vault"
    (vault / "n1").mkdir(parents=True)
    for name in (NEW, "n1.md", "n1/n1-neo-newcomer.md", "n1/x-neo-newcomer.md"):
        (vault / name).write_text(text(), encoding="utf-8")
    with opened(root) as store:
        settings = load_config(root)
        assert storage.private_page_with(store, settings, uid) is None
        assert storage.private_page_with(store, settings, "n1") == vault / NEW


@pytest.mark.parametrize("uid", UIDS)
def test_a_page_there_is_read_by_any_uid(root: Path, uid: str) -> None:
    made = root / "vault" / f"{uid}-neo-newcomer.md"
    made.parent.mkdir(parents=True)
    made.write_text(text(json.dumps(uid)), encoding="utf-8")
    assert BODY in read(root, uid, include_excluded=True)["body"]
    assert read(root, uid)["withheld"] is True


@pytest.mark.parametrize(
    "name",
    ["neo-newcomer", "about-N1-today", "Neo_Newcomer-call", "ann@moss.example.com", "Köhler"],
)
def test_doctor_does_not_name_a_note_whose_file_name_tells(
    root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    said = text("n1", extra="aliases: [Köhler]\n")
    note(root, 0, said)
    (kept,) = (root / "raw" / "sessions").iterdir()
    compile_store(root, Counting({}), monkeypatch)
    kept.with_name(f"{name}.md").write_text(said + "More.\n", encoding="utf-8")
    compile_store(root, Counting({}), monkeypatch)
    shown = _held(root)
    assert "a note in raw/sessions/ (tried once)" in shown
    assert name not in shown


def test_a_note_whose_page_was_written_by_a_stopped_run_is_removed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(root, 0, text())
    (kept,) = (root / "raw" / "sessions").iterdir()
    said = kept.read_text(encoding="utf-8")
    compile_store(root, Counting({}), monkeypatch)
    assert not kept.exists() and (root / "vault" / NEW).is_file()
    kept.write_text(said, encoding="utf-8")  # as when the run stopped before it removed it
    compile_store(root, Counting({}), monkeypatch)
    assert not kept.exists()
    kept.write_text(said + "More.\n", encoding="utf-8")
    compile_store(root, Counting({}), monkeypatch)
    assert kept.is_file()


class ReadsKnown(Reads):
    """As :class:`Reads`, also when the question lists people it knows."""

    def respond(self, params: dict[str, Any]) -> str:
        asked = params["messages"][0]
        plain = {**asked, "content": asked["content"].replace("## Person hints", "")}
        return super().respond({**params, "messages": [plain]})


@both
def test_a_note_that_waits_for_a_public_page_is_in_no_commit(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    (root / "wiki" / NEW).write_text(text(), encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "a page from before")
    note(root, 0, f"---\ntype: concept\n---\n\nNeo Newcomer: {BODY}. zzlater news.\n")
    for _ in range(2):
        compile_store(root, ReadsKnown("person"), monkeypatch, batch=batch)
    assert [name.split("/")[0] for name in holding(root, "zzlater")] == ["raw"]
    assert git(root, "log", "--all", "--format=%h", "-S", "zzlater") == ""


@both
def test_no_committed_list_names_a_private_note(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    _quick(root)
    (root / "raw" / "sessions").mkdir(exist_ok=True)
    dropped = root / "raw" / "sessions" / "zznewcomer visit.md"
    dropped.write_text(SAID, encoding="utf-8")
    for _ in range(4):
        compile_store(root, Reads("concept"), monkeypatch, batch=batch)
    assert dropped.is_file()
    assert holding(root, "zznewcomer") == set()
    assert "zznewcomer" not in git(root, "log", "--all", "--name-only", "-p", "--", "wiki")
    assert "1 note(s) held" in _held(root)


# -- who asks, and what an older version left ----------------------------------------------------


def test_the_right_is_asked_for_before_the_uid_is_looked_for(root: Path, cache: Path) -> None:
    (root / "vault").mkdir(exist_ok=True)
    (root / "vault" / NEW).write_text(text(), encoding="utf-8")
    looked: list[str] = []

    def find(folder: Path, uid: str) -> None:
        looked.append(uid)

    cfg = load_config(root)
    store = facade.open_store(cfg, root, vault_read_allowed=lambda caller, vault: False)
    with acting_as(RequestContext(principal=("https://idp.example", "bob"), transport="mcp")):
        for uid in ("n1", "never-there"):
            assert pii.vault_page_path(store, cfg, uid, find_record=find) is None
    assert looked == []


def test_doctor_counts_what_an_older_version_left(root: Path) -> None:
    from athenaeum.doctor import check_raw_values_in_history

    aside = root / "wiki" / "_quarantine" / "sessions"
    aside.mkdir(parents=True)
    (aside / "a.md").write_text(SAID, encoding="utf-8")
    (aside / "b.md").write_text(SAID.replace("person", "concept"), encoding="utf-8")
    memory = "---\ntype: auto-memory\nname: tea\n---\n\n## From `scope/{}`\n\nText.\n"
    (root / "wiki" / "auto-tea.md").write_text(memory.format("person_a.md"), encoding="utf-8")
    (root / "wiki" / "auto-pot.md").write_text(memory.format("feedback_b.md"), encoding="utf-8")
    (root / "raw" / "sessions").mkdir(exist_ok=True)
    (root / "raw" / "sessions" / "c.md").write_text(SAID, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "from before")
    told = _held(root)
    assert "1 file(s) in wiki/_quarantine/ and 1 memory page(s)" in told
    assert "sessions/a.md" in told and "auto-tea.md" in told
    with opened(root) as store:
        found = check_raw_values_in_history(load_config(root), store)
    assert found.status == "warn" and "1 committed raw file(s)" in found.detail
    assert "raw/sessions/c.md" in found.detail


@pytest.mark.parametrize("long", [False, True])
def test_a_public_page_of_the_type_is_seen_past_a_long_frontmatter(root: Path, long: bool) -> None:
    extra = "aliases:\n" + "".join(f"- a{n}\n" for n in range(2000)) if long else ""
    with opened(root) as store:
        assert storage.private_type_in_wiki(store, load_config(root)) is None
        said = text().replace("---\n", "---\n" + extra, 1)
        (root / "wiki" / NEW).write_text(said.replace("type: person", "type: concept"), "utf-8")
        assert storage.private_type_in_wiki(store, load_config(root)) is None
        (root / "wiki" / NEW).write_text(said, "utf-8")
        assert storage.private_type_in_wiki(store, load_config(root)) == NEW


# -- what people write, and what nobody can tell -------------------------------------------------

FIRST_LINES = [
    "[[Larkspur Press]] moved.",
    "[[Home]] | [[Index]]",
    "[[x]] done",
    "{{date}} was a busy day.",
    "{{ title }}",
    "{% raw %} text",
    "{note to self} ask again",
    "{TODO: ask again} later",
    "{} is empty",
    "[the site](https://example.com) is new.",
    "[{name}](https://example.com)",
    "[^1]: the first footnote.",
    "[ ] ask again",
    "[1, 2, 3]",
    "[]",
    '["a", "b"] are letters',
    "```json\n{\n  \"kind\": 1,\n}\n```",
    "```yaml\ntopic: tea\n```",
    "    an indented block",
    "# {{title}}",
    "## Notes {#notes}",
    "- [[Larkspur Press]]",
    "> quoted",
    "| a | b |\n| --- | --- |",
    "---\n\nAfter a line.",
    "---\nAfter a line.\n\n---",
    "***",
    "<div>text</div>",
    "<!-- a comment -->",
    "$E = mc^2$",
    "@ann said so",
    "10:30 a call: nothing new",
    "Re: the kettle",
    "\u201cQuoted\u201d words",
    "\U0001fad6 tea",
    "\ufeffA byte order mark",
]


@pytest.mark.parametrize("rule", ["route", "label"])
@pytest.mark.parametrize("line", FIRST_LINES)
def test_a_first_line_people_write_is_text(line: str, rule: str) -> None:
    routes = [{"page_type": "person", "to": ["vault"]}]
    cfg = config(routes=routes) if rule == "route" else config(rules.LABEL_RULE)
    said = f"{line}\nThe kettle is blue.\n"
    for text in (said, f"\n\n{said}"):
        assert storage.raw_file_types("sessions/a.md", text) == (set(), True)
        assert not storage.gives_private_type(cfg, "raw/sessions/a.md", text)
        assert not storage.raw_file_rules(storage.label_rules(cfg), "a.md", text)
        assert not storage.label_not_told(cfg, text)
    typed = f"---\ntype: concept\n---\n\n{said}"
    assert storage.raw_file_types("sessions/a.md", typed) == ({"concept"}, True)


@both
@pytest.mark.parametrize("rule", ["route", "label"])
def test_notes_people_write_are_all_compiled(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, rule: str, batch: bool
) -> None:
    route = {"page_type": "person", "to": ["vault"]}
    root = store_with(tmp_path, *([route] if rule == "route" else []))
    if rule == "label":
        cfg = config(rules.LABEL_RULE, history="git")
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    _quick(root)
    for n, line in enumerate(FIRST_LINES):
        if line == "---\nAfter a line.\n\n---":
            continue  # the compile fails on text between two lines, as before these rules
        said = f"{line}\n\nNeo Newcomer: {BODY}. Part {n}.\n"
        name = f"20240410T12{n:02d}00Z-aabbcc{n:02d}.md"
        (root / "raw" / "sessions" / name).write_text(said, encoding="utf-8")
    for _ in range(2):
        assert compile_store(root, Reads("concept"), monkeypatch, batch=batch) == 0
    assert [p.name for p in (root / "raw" / "sessions").iterdir()] == []


UNSURE = {
    "keys": "type: {person: true}",
    "bar": "type: person | vip",
    "and": "type: person and vip",
    "brackets": "type: person (vip)",
    "link": "type: '[[person]]'",
    "list-and-more": "type: [concept], person",
    "braces-and-more": "type: {a: concept}, person",
}


@pytest.mark.parametrize("how", UNSURE)
def test_a_type_nobody_can_read_for_sure_is_private(root: Path, how: str) -> None:
    text = f"---\n{UNSURE[how]}\n---\n\nText.\n"
    assert storage.gives_private_type(load_config(root), "raw/sessions/a.md", text)


@pytest.mark.parametrize(
    "between",
    ["", "# A heading\n", "<!-- a comment -->\n", "\n\n"],
    ids=["nothing", "heading", "comment", "blank-lines"],
)
@pytest.mark.parametrize("name", ["Neo", "[Neo"], ids=["read", "broken"])
def test_a_later_block_of_the_type_counts(root: Path, between: str, name: str) -> None:
    cfg = load_config(root)
    second = f"---\ntype: person\nname: {name}\n---\n\nText.\n"
    first = "---\ntype: concept\nname: Tea\n---\n"
    assert storage.gives_private_type(cfg, "raw/sessions/a.md", first + between + second)
    # The end of the first block is the start of the second.
    assert storage.gives_private_type(cfg, "raw/sessions/a.md", first + second[4:]) is (
        name == "Neo"
    )


def test_a_file_that_is_no_text_is_shown_to_those_who_may_read_the_store(root: Path) -> None:
    (root / "raw" / "sessions" / "a.md").write_bytes(SAID.encode("utf-16"))
    (root / "raw" / "sessions" / "b.md").write_bytes(b"---\ntype: concept\n---\n\nText.\n")
    assert _shown(root, "sessions/a.md", allowed=False) is False
    assert _shown(root, "sessions/a.md", allowed=True) is True


def _shown(root: Path, name: str, *, allowed: bool) -> bool:
    cfg = load_config(root)
    cfg["recall"] = {"extra_intake_roots": ["raw/sessions"]}
    store = facade.open_store(cfg, root, vault_read_allowed=lambda caller, vault: allowed)
    remote = RequestContext(principal=("https://idp.example", "bob"), transport="mcp")
    with acting_as(remote):
        ask = raw_files_shown(store, cfg, storage.resolve_indexed_surfaces(root, cfg))
        return ask is None or ask(name)


def test_without_its_list_a_machine_shows_no_note_until_the_next_run(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quick(root)
    note(root, 0, "---\ntype: concept\n---\n\nzztea is green.\n")
    (name,) = (f"sessions/{each.name}" for each in (root / "raw" / "sessions").iterdir())
    assert _shown(root, name, allowed=False) is False
    assert _shown(root, name, allowed=True) is True
    text = (root / "raw" / name).read_text(encoding="utf-8")
    compile_store(root, Reads("concept"), monkeypatch)
    (root / "raw" / name).write_text(text, encoding="utf-8")
    assert _shown(root, name, allowed=False) is True
    for each in cache.rglob("*-stuck_files.json"):
        each.unlink()
    assert _shown(root, name, allowed=False) is False


def test_a_file_no_compile_takes_does_not_wait_and_doctor_names_the_page(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "wiki" / NEW).write_text(text(), encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "a page from before")
    deep = root / "raw" / "sessions" / "one" / "two"
    deep.mkdir(parents=True)
    said = "---\ntype: concept\n---\n\nzzdeep text.\n"
    (deep / "20240410T120000Z-aabbccd0.md").write_text(said, encoding="utf-8")
    (root / "raw" / "sessions" / "list.txt").write_text(said, encoding="utf-8")
    compile_store(root, Reads("concept"), monkeypatch)
    listed = git(root, "ls-files", "raw").split()
    assert {name.rpartition("/")[2] for name in listed} == {
        "20240410T120000Z-aabbccd0.md",
        "list.txt",
    }
    assert f"kept in a private place: wiki/{NEW}" in _held(root)


def test_the_record_of_a_batch_is_private(cache: Path) -> None:
    from athenaeum.storage import local

    local.state("pending_batches", cache_dir=cache).put({"text": "x"}, expect=None)
    (kept,) = cache.rglob("pending_batches.json")
    assert kept.stat().st_mode & 0o777 == 0o600


@both
@pytest.mark.parametrize("inner", ["A plain sentence.", "- tea\n- milk"], ids=["text", "list"])
@pytest.mark.parametrize("rule", ["route", "label"])
def test_what_stands_between_two_lines_of_dashes_ends_no_run(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: Any,
    rule: str,
    inner: str,
    batch: bool,
) -> None:
    route = {"page_type": "person", "to": ["vault"]}
    root = store_with(tmp_path, *([route] if rule == "route" else []))
    if rule == "label":
        cfg = config(rules.LABEL_RULE, history="git")
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    _quick(root)
    note(root, 0, f"---\n{inner}\n---\n\nNeo Newcomer: {BODY}.\n")
    note(root, 1, f"Neo Newcomer: {BODY}.\n")
    compile_store(root, Reads("concept"), monkeypatch, batch=batch)  # comes back
    left = {each.name for each in (root / "raw" / "sessions").iterdir()}
    assert "20240411T120000Z-aabbccd1.md" not in left
    if left:  # until such a note can be compiled, the run tells that it failed
        assert "Failed files" in caplog.text and "aabbccd0.md" in caplog.text
    if left and not batch:  # and a live run lists it
        with opened(root) as store:
            assert len(load_stuck_ledger(store)) == 1


def test_a_typed_note_may_draw_a_line_and_name_a_type_later() -> None:
    text = "---\ntype: company\n---\n\n---\nLarkspur Press\n\nType: workshop\n"
    assert storage.raw_file_types("sessions/a.md", text) == ({"company"}, True)


def test_doctor_says_that_this_machine_has_no_list(root: Path) -> None:
    assert "this machine has no list" in _held(root)
    with opened(root) as store:
        start_private_list(store)
    assert "this machine has no list" not in _held(root)


@both
def test_a_note_tried_again_leaves_its_private_page_alone(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """athenaeum#4562: its raw file could not be removed after the page was made."""
    from athenaeum import batch as batch_module
    from athenaeum import librarian
    from athenaeum.note_progress import NOTE_PROGRESS_NAME

    root = store_with(tmp_path, WHOLE)
    cfg = yaml.safe_load((root / "athenaeum.yaml").read_text(encoding="utf-8"))
    cfg["librarian"] = {"stuck_file_backoff_base_seconds": 0}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    note(root, 0, f"Neo Newcomer: {BODY}.\n")

    def refused(*args: Any, **kwargs: Any) -> None:
        raise OSError("injected")

    where, name = (batch_module, "remove_file") if batch else (librarian, "_remove_raw_with_undo")
    pages = []
    for _ in range(2):
        with monkeypatch.context() as patch:
            patch.setattr(where, name, refused)
            compile_store(root, Reads("person"), patch, batch=batch)
        pages.append([path.read_bytes() for path in sorted((root / "vault").rglob("*.md"))])
        # Nothing in the store says that a private page was made.
        assert not (root / "wiki" / NOTE_PROGRESS_NAME).exists()
        _never_public(root)
    assert pages[0] == pages[1] and len(pages[0]) == 1
    # A page of that name is all that can be told, so the note is kept, as before.
    assert {found.split("/")[0] for found in holding(root, "zzkettle")} == {"raw", "vault"}
