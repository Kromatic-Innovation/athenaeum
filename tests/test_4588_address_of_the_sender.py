# SPDX-License-Identifier: Apache-2.0
"""The address of a note's sender, live and in batch, and after a stop (athenaeum#4588).

Every person, organisation and address is invented.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import tier0_marks
from athenaeum.models import parse_frontmatter
from athenaeum.note_progress import NoteProgress
from athenaeum.stuck_ledger import load_stuck_ledger
from tests.privacy_support import compile_store, opened, page
from tests.test_note_rights import V, _ask, _listed, _note, _Reader, _serve, _store

NEO = "neo@far.example.com"
TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
HIM = [{"name": "Neo Newcomer"}]


class Killed(BaseException):
    """Stands for a process that ends: nothing in the package catches it."""


def _kill(*_args: Any, **_kwargs: Any) -> Any:
    raise Killed


def _start(tmp_path: Path, *, address: str = NEO, name: str = "Neo Newcomer", **who: bool) -> Path:
    root = _store(tmp_path / "store", V)
    fields = {"correspondent_email": address, "correspondent_name": name}
    note = _note("About the boat.", observed_at="2024-04-10", **fields)
    _ask(_serve(root, **(who or {"remote": False})), "remember", content=note)
    return root


def _him(root: Path) -> list[dict[str, Any]]:
    """What the classifier finds: him, by the id of his page once he has one."""
    pages = _pages_called_neo(root)
    return [{"candidate_uid": pages[0].name.split("-")[0]}] if pages else HIM


def _run(
    root: Path, batch: bool, found: list[dict[str, Any]] | None = None, stop: str = ""
) -> None:
    """One run. *stop* is the function of the sender step at whose call the process ends."""
    model = _Reader(_him(root) if found is None else found, {}, "boat")
    with pytest.MonkeyPatch.context() as patch:
        if stop:
            patch.setattr(tier0_marks, stop, _kill)
            with pytest.raises(Killed):
                compile_store(root, model, patch, batch=batch)
        else:
            assert compile_store(root, model, patch, batch=batch) == 0


def _records(root: Path, address: str = NEO) -> list[dict[str, Any]]:
    """The contact records with *address*, without what differs from run to run."""
    found = []
    for path in sorted((root / "vault").rglob("*.md")):
        meta = parse_frontmatter(path.read_text())[0]
        if address in (meta.get("emails") or ()):
            uid = meta.pop("uid")
            assert list((root / "wiki").glob(f"{uid}-*.md"))
            found.append({k: v for k, v in meta.items() if k not in {"created", "updated"}})
    return found


def _raws(root: Path) -> list[Path]:
    return list((root / "raw").rglob("*.md"))


def _pages_called_neo(root: Path) -> list[Path]:
    return list((root / "wiki").glob("*neo-newcomer*.md"))


def test_both_ways_make_the_same_contact_record(tmp_path: Path) -> None:
    records = {}
    for batch in (False, True):
        root = _start(tmp_path / str(batch))
        _run(root, batch)
        records[batch] = _records(root)
        assert len(records[batch]) == 1 and len(_pages_called_neo(root)) == 1
        assert _listed(root) == [] and _raws(root) == []
        assert not [p for p in (root / "wiki").rglob("*") if p.is_file() and NEO in p.read_text()]
    sources = [record.pop("contact_classification", None) for [record] in records.values()]
    assert all(sources)
    assert records[False] == records[True]


@pytest.mark.parametrize(
    "who",
    [{"name": "Somebody Else"}, {"remote": True}],
    ids=["another name", "a writer who may not read"],
)
def test_both_ways_ask_the_same(tmp_path: Path, who: dict[str, Any]) -> None:
    questions = {}
    for batch in (False, True):
        root = _start(tmp_path / str(batch), **who)
        _run(root, batch)
        asked = [item["payload"]["question"] for item in _listed(root)]
        questions[batch] = [re.sub("details:[0-9a-f]+", "details", text) for text in asked]
        assert _records(root) == [] and _raws(root) == []
    assert len(questions[False]) == 1
    assert questions[False] == questions[True]
    assert "did not exist yet" not in questions[False][0]  # it is asked after the page is made


@TRANSPORTS
def test_an_address_of_somebody_else_is_left_with_them(tmp_path: Path, batch: bool) -> None:
    root = _start(tmp_path, address=V)
    before = sorted((p.name, p.read_bytes()) for p in (root / "vault").rglob("*.md"))
    _run(root, batch)
    assert sorted((p.name, p.read_bytes()) for p in (root / "vault").rglob("*.md")) == before
    assert _raws(root) == []


@TRANSPORTS
@pytest.mark.parametrize("again", [None, []], ids=["finds him again", "finds nobody"])
@pytest.mark.parametrize("stop", ["resolve_correspondent_page", "record_observed_contact_value"])
def test_a_run_that_stops_before_the_address_leaves_it_to_the_next(
    tmp_path: Path, batch: bool, again: list[dict[str, Any]] | None, stop: str
) -> None:
    root = _start(tmp_path)
    _run(root, batch, stop=stop)
    assert len(_pages_called_neo(root)) == 1 and _records(root) == [] and len(_raws(root)) == 1

    _run(root, batch, again)

    assert len(_records(root)) == 1 and len(_pages_called_neo(root)) == 1
    assert _listed(root) == [] and _raws(root) == []
    assert not (root / "wiki" / "_note_progress.json").exists()
    drops = root / "wiki" / "_drops.jsonl"
    rows = drops.read_text() if drops.exists() else ""
    assert "About the boat" not in rows


@TRANSPORTS
def test_a_run_that_stops_after_the_address_records_it_once(
    tmp_path: Path, batch: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _start(tmp_path)
    real = tier0_marks.record_observed_contact_value

    def record_and_end(*args: Any, **kwargs: Any) -> Any:
        real(*args, **kwargs)
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(tier0_marks, "record_observed_contact_value", record_and_end)
        with pytest.raises(Killed):
            compile_store(root, _Reader(HIM, {}, "boat"), patch, batch=batch)
    before = _records(root)
    assert len(before) == 1

    _run(root, batch)

    assert _records(root) == before and _listed(root) == [] and _raws(root) == []


@TRANSPORTS
@pytest.mark.parametrize("remote", [False, True], ids=["another name", "may not read"])
def test_a_question_is_asked_once_when_the_run_stops_around_it(
    tmp_path: Path, batch: bool, remote: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _start(tmp_path, name="Somebody Else", remote=remote)
    # Before the question, and after it. The note does not name him, so he is found once.
    for name, asked, found in (("unasked", 0, HIM), ("asked", 1, [])):
        real = getattr(NoteProgress, name)

        def end(
            self: NoteProgress, items: Any, *args: Any, _real: Any = real, **kwargs: Any
        ) -> Any:
            done = _real(self, items, *args, **kwargs)
            if items:
                raise Killed
            return done

        with monkeypatch.context() as patch:
            patch.setattr(NoteProgress, name, end)
            with pytest.raises(Killed):
                compile_store(root, _Reader(found, {}, "boat"), patch, batch=batch)
        assert len(_raws(root)) == 1 and len(_listed(root)) == asked
    _run(root, batch, [])
    assert len(_listed(root)) == 1 and _raws(root) == []


@TRANSPORTS
def test_a_page_the_note_did_not_make_gets_no_address(tmp_path: Path, batch: bool) -> None:
    root = _start(tmp_path, name="Cal Rook")
    _run(root, batch, [{"candidate_uid": "aaaa0004"}])
    assert _records(root) == [] and _listed(root) == []


@TRANSPORTS
def test_an_address_that_could_not_be_written_is_written_by_the_next_run(
    tmp_path: Path, batch: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("the disk is full")

    root = _start(tmp_path)
    config = root / "athenaeum.yaml"
    config.write_text(config.read_text() + "librarian:\n  stuck_file_backoff_base_seconds: 0\n")
    with monkeypatch.context() as patch:
        patch.setattr(tier0_marks, "record_observed_contact_value", refuse)
        compile_store(root, _Reader(HIM, {}, "boat"), patch, batch=batch)
    assert len(_pages_called_neo(root)) == 1 and _records(root) == [] and len(_raws(root)) == 1
    with opened(root) as store:  # counted, so that it is not tried for ever
        assert len(load_stuck_ledger(store)) == 1

    _run(root, batch, [])

    assert len(_records(root)) == 1 and _listed(root) == [] and _raws(root) == []


@TRANSPORTS
@pytest.mark.parametrize("remote", [False, True], ids=["owner", "remote"])
def test_a_person_in_a_private_place_keeps_the_address_and_the_secret(
    tmp_path: Path, batch: bool, remote: bool
) -> None:
    """The pages of people go to the vault, which the index does not have."""
    root = _start(tmp_path, remote=remote)
    path = root / "athenaeum.yaml"
    config = yaml.safe_load(path.read_text())
    config["storage"]["routes"].append({"page_type": "person", "to": ["vault"]})
    path.write_text(yaml.safe_dump(config))
    stop = "_correspondent_question" if remote else "resolve_correspondent_page"
    _run(root, batch, HIM, stop=stop)
    made = [p for p in (root / "vault").rglob("*.md") if "# Bo Lark" in p.read_text()]
    assert len(made) == 1 and _pages_called_neo(root) == [] and len(_raws(root)) == 1

    _run(root, batch, [])

    uid = parse_frontmatter(made[0].read_text())[0]["uid"]
    holds = [
        p for p in (root / "vault").rglob("*.md")
        if NEO in (parse_frontmatter(p.read_text())[0].get("emails") or ())
    ]
    assert [parse_frontmatter(p.read_text())[0]["uid"] for p in holds] == ([] if remote else [uid])
    assert len(_listed(root)) == (1 if remote else 0) and _raws(root) == []
    queue = root / "wiki" / "_pending_questions.md"
    public = queue.read_text() if queue.exists() else ""
    assert not [word for word in ("Neo", NEO, "boat") if word in public]


def _said(caplog: pytest.LogCaptureFixture) -> list[str]:
    lines = [record.getMessage() for record in caplog.records]
    return [line for line in lines if "orrespondent address n***@far.example.com" in line]


@TRANSPORTS
@pytest.mark.parametrize("remote", [False, True], ids=["owner", "remote"])
@pytest.mark.parametrize("case", ["page was there", "nobody found", "edited", "folded"])
def test_an_address_that_is_left_out_is_logged(
    tmp_path: Path, batch: bool, remote: bool, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing says that the person is somebody this note made, so the address is not recorded."""
    root = _start(tmp_path, remote=remote)
    other = root / "wiki" / "bbbb9999-neo-newcomer.md"
    if case == "page was there":
        other.write_text(page("bbbb9999", "person", "Neo Newcomer"))
    elif case != "nobody found":
        stop = "_correspondent_question" if remote else "resolve_correspondent_page"
        _run(root, batch, stop=stop)
        [note], [made] = _raws(root), _pages_called_neo(root)
        if case == "edited":
            note.write_text(note.read_text() + "\nMore about the boat.\n")
        else:
            uid = made.name.split("-")[0]
            other.write_text(made.read_text().replace(uid, "bbbb9999"))
            made.unlink()
    caplog.clear()
    with caplog.at_level("INFO"):
        _run(root, batch, [] if case == "nobody found" else None)
    [line] = _said(caplog)
    assert "not recorded" in line and "no page of a person was made from this note" in line
    assert NEO not in caplog.text
    assert _records(root) == [] and _raws(root) == []


@TRANSPORTS
def test_nothing_is_logged_about_an_address_that_has_its_owner(
    tmp_path: Path, batch: bool, caplog: pytest.LogCaptureFixture
) -> None:
    root = _start(tmp_path, address=V)
    with caplog.at_level("INFO"):
        _run(root, batch, [])
    assert "no page of a person was made from this note" not in caplog.text
